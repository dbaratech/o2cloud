"""Durable persistent job queue, applicable sync plans, event log, and restore dry-run (P1-02).

Shared by CLI (``o2cloud jobs`` / ``o2cloud sync``), SDK, MCP, Local Web Console
(P2-02), and User Daemon / Desktop App (P2-03).
"""

from __future__ import annotations

import builtins
import contextlib
import json
import logging
import os
import secrets
import tempfile
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from .config import DEFAULT_PROFILE, state_dir
from .errors import ConflictError, NotFoundError, UsageError
from .fs_mapping import FsProfileName, detect_fs_collisions, preflight_local_path
from .pagination import PageResult, paginate_sequence
from .paths import normalize_remote

JobState = Literal[
    "queued",
    "active",
    "paused",
    "needs_session",
    "conflict",
    "partial",
    "failed",
    "completed",
    "cancelled",
]

JobItemStatus = Literal[
    "pending",
    "ok",
    "skipped",
    "conflict",
    "failed",
    "needs_session",
    "cancelled",
]

ConflictChoice = Literal["keep_local", "keep_remote", "keep_both", "skip"]

VALID_JOB_STATES: frozenset[str] = frozenset(
    {
        "queued",
        "active",
        "paused",
        "needs_session",
        "conflict",
        "partial",
        "failed",
        "completed",
        "cancelled",
    }
)

VALID_CONFLICT_CHOICES: frozenset[str] = frozenset(
    {"keep_local", "keep_remote", "keep_both", "skip"}
)

MAX_EVENT_LOG_LINES = 500
DEFAULT_PLAN_TTL_SECONDS = 1800  # 30 minutes


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        path.parent.chmod(0o700)
    data = json.dumps(payload, indent=2, ensure_ascii=False).encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        with contextlib.suppress(OSError):
            tmp_path.chmod(0o600)
        os.replace(tmp_path, path)
    except Exception:
        with contextlib.suppress(OSError):
            tmp_path.unlink()
        raise


@dataclass
class JobItem:
    """One tracked unit of work inside a persistent :class:`JobRecord`."""

    item_key: str
    action: str
    local_path: str | None = None
    remote_path: str | None = None
    remote_id: str | None = None
    status: JobItemStatus = "pending"
    attempts: int = 0
    bytes_total: int = 0
    bytes_done: int = 0
    validation_state: str | None = None
    resolution: ConflictChoice | None = None
    error_code: str | None = None
    error_message: str | None = None
    detail: dict[str, Any] = field(default_factory=dict)
    updated_at: str = field(default_factory=_utc_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return {
            "item_key": self.item_key,
            "action": self.action,
            "local_path": self.local_path,
            "remote_path": self.remote_path,
            "remote_id": self.remote_id,
            "status": self.status,
            "attempts": self.attempts,
            "bytes_total": self.bytes_total,
            "bytes_done": self.bytes_done,
            "validation_state": self.validation_state,
            "resolution": self.resolution,
            "error_code": self.error_code,
            "error_message": self.error_message,
            "detail": self.detail,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobItem:
        return cls(
            item_key=str(data["item_key"]),
            action=str(data.get("action", "transfer")),
            local_path=data.get("local_path"),
            remote_path=data.get("remote_path"),
            remote_id=data.get("remote_id"),
            status=data.get("status", "pending"),
            attempts=int(data.get("attempts", 0)),
            bytes_total=int(data.get("bytes_total", 0)),
            bytes_done=int(data.get("bytes_done", 0)),
            validation_state=data.get("validation_state"),
            resolution=data.get("resolution"),
            error_code=data.get("error_code"),
            error_message=data.get("error_message"),
            detail=dict(data.get("detail") or {}),
            updated_at=str(data.get("updated_at") or _utc_now_iso()),
        )


@dataclass
class JobRecord:
    """Durable job record persisted across restarts, interruptions, and session expiry."""

    job_id: str
    kind: str
    profile: str
    state: JobState = "queued"
    base_url: str | None = None
    account_id: str | None = None
    local_root: str | None = None
    remote_root: str | None = None
    plan_id: str | None = None
    plan_expires_at: str | None = None
    preconditions: dict[str, Any] = field(default_factory=dict)
    items: list[JobItem] = field(default_factory=list)
    next_action: str | None = None
    error: dict[str, Any] | None = None
    created_at: str = field(default_factory=_utc_now_iso)
    updated_at: str = field(default_factory=_utc_now_iso)

    def progress(self) -> dict[str, int]:
        total = len(self.items)
        done = sum(1 for i in self.items if i.status in ("ok", "skipped"))
        failed = sum(1 for i in self.items if i.status in ("failed", "needs_session"))
        conflicts = sum(1 for i in self.items if i.status == "conflict")
        pending = sum(1 for i in self.items if i.status == "pending")
        cancelled = sum(1 for i in self.items if i.status == "cancelled")
        bytes_total = sum(max(0, i.bytes_total) for i in self.items)
        bytes_done = sum(max(0, i.bytes_done) for i in self.items)
        return {
            "total": total,
            "done": done,
            "failed": failed,
            "conflicts": conflicts,
            "pending": pending,
            "cancelled": cancelled,
            "bytes_total": bytes_total,
            "bytes_done": bytes_done,
        }

    def recompute_state(self) -> JobState:
        """Derive the canonical user-facing :data:`JobState` from item statuses."""
        if self.state in ("paused", "cancelled"):
            return self.state
        if any(i.status == "needs_session" for i in self.items):
            self.state = "needs_session"
            self.next_action = f"Run 'o2cloud login' then 'o2cloud jobs retry {self.job_id}'."
            return self.state
        if any(i.status == "conflict" for i in self.items):
            self.state = "conflict"
            self.next_action = (
                f"Resolve conflicts with 'o2cloud jobs resolve {self.job_id} <item_key> "
                "--choose keep-local|keep-remote|keep-both|skip'."
            )
            return self.state
        if any(i.status == "pending" for i in self.items):
            self.state = "active" if any(i.attempts > 0 for i in self.items) else "queued"
            return self.state
        failed = [i for i in self.items if i.status == "failed"]
        succeeded = [i for i in self.items if i.status in ("ok", "skipped")]
        if failed and succeeded:
            self.state = "partial"
            self.next_action = f"Retry failed items with 'o2cloud jobs retry {self.job_id}'."
        elif failed:
            self.state = "failed"
            self.next_action = (
                f"Inspect failure details and retry 'o2cloud jobs retry {self.job_id}'."
            )
        else:
            self.state = "completed"
            self.next_action = None
            self.error = None
        return self.state

    def to_dict(self, *, include_items: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            "job_id": self.job_id,
            "kind": self.kind,
            "profile": self.profile,
            "state": self.state,
            "base_url": self.base_url,
            "account_id": self.account_id,
            "local_root": self.local_root,
            "remote_root": self.remote_root,
            "plan_id": self.plan_id,
            "plan_expires_at": self.plan_expires_at,
            "preconditions": self.preconditions,
            "progress": self.progress(),
            "next_action": self.next_action,
            "error": self.error,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if include_items:
            out["items"] = [i.to_dict() for i in self.items]
        return out

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> JobRecord:
        return cls(
            job_id=str(data["job_id"]),
            kind=str(data.get("kind", "sync")),
            profile=str(data.get("profile", DEFAULT_PROFILE)),
            state=data.get("state", "queued"),
            base_url=data.get("base_url"),
            account_id=data.get("account_id"),
            local_root=data.get("local_root"),
            remote_root=data.get("remote_root"),
            plan_id=data.get("plan_id"),
            plan_expires_at=data.get("plan_expires_at"),
            preconditions=dict(data.get("preconditions") or {}),
            items=[JobItem.from_dict(i) for i in (data.get("items") or [])],
            next_action=data.get("next_action"),
            error=data.get("error"),
            created_at=str(data.get("created_at") or _utc_now_iso()),
            updated_at=str(data.get("updated_at") or _utc_now_iso()),
        )


def jobs_dir(profile: str = DEFAULT_PROFILE) -> Path:
    return state_dir(profile) / "jobs"


def plans_dir(profile: str = DEFAULT_PROFILE) -> Path:
    return state_dir(profile) / "plans"


class JobStore:
    """Filesystem-backed durable job & event store isolated per profile."""

    def __init__(self, profile: str = DEFAULT_PROFILE, *, root: Path | None = None) -> None:
        from .secrets import normalize_profile

        self.profile = normalize_profile(profile)
        self.root = root if root is not None else jobs_dir(self.profile)

    def _job_path(self, job_id: str) -> Path:
        safe = "".join(c for c in job_id if c.isalnum() or c in ("-", "_"))
        if not safe or safe != job_id:
            raise UsageError(f"invalid job id {job_id!r}")
        return self.root / f"{safe}.json"

    def _events_path(self, job_id: str) -> Path:
        safe = "".join(c for c in job_id if c.isalnum() or c in ("-", "_"))
        if not safe or safe != job_id:
            raise UsageError(f"invalid job id {job_id!r}")
        return self.root / f"{safe}.events.jsonl"

    def create(
        self,
        *,
        kind: str,
        items: list[JobItem] | None = None,
        local_root: str | None = None,
        remote_root: str | None = None,
        base_url: str | None = None,
        account_id: str | None = None,
        plan_id: str | None = None,
        plan_ttl_seconds: int | None = None,
        preconditions: dict[str, Any] | None = None,
        state: JobState = "queued",
    ) -> JobRecord:
        now = datetime.now(UTC)
        job_id = f"job-{now.strftime('%Y%m%d%H%M%S')}-{secrets.token_hex(4)}"
        expires = (
            (now + timedelta(seconds=plan_ttl_seconds)).isoformat()
            if plan_ttl_seconds is not None and plan_ttl_seconds > 0
            else None
        )
        rec = JobRecord(
            job_id=job_id,
            kind=kind,
            profile=self.profile,
            state=state,
            base_url=base_url,
            account_id=account_id,
            local_root=local_root,
            remote_root=remote_root,
            plan_id=plan_id,
            plan_expires_at=expires,
            preconditions=dict(preconditions or {}),
            items=list(items or []),
            created_at=now.isoformat(),
            updated_at=now.isoformat(),
        )
        self.save(rec)
        self.append_event(job_id, "job_created", {"kind": kind, "items": len(rec.items)})
        return rec

    def save(self, job: JobRecord) -> None:
        job.updated_at = _utc_now_iso()
        _atomic_write_json(self._job_path(job.job_id), job.to_dict(include_items=True))

    def get(self, job_id: str) -> JobRecord:
        p = self._job_path(job_id)
        if not p.is_file():
            raise NotFoundError(f"job not found: {job_id}", detail={"job_id": job_id})
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
        except Exception as exc:
            raise ConflictError(
                f"job file for {job_id!r} is corrupt — inspect {p}",
                detail={"job_id": job_id, "path": str(p)},
            ) from exc
        return JobRecord.from_dict(raw)

    def list(
        self,
        *,
        state: str | None = None,
        limit: int = 50,
        cursor: str | None = None,
    ) -> PageResult[JobRecord]:
        if state is not None and state not in VALID_JOB_STATES:
            choices = ", ".join(sorted(VALID_JOB_STATES))
            raise UsageError(f"invalid job --state {state!r} (choose from: {choices})")
        records: list[JobRecord] = []
        try:
            has_dir = self.root.is_dir()
        except OSError:
            has_dir = False
        if has_dir:
            for path in sorted(self.root.glob("*.json"), reverse=True):
                try:
                    rec = JobRecord.from_dict(json.loads(path.read_text(encoding="utf-8")))
                except (OSError, ValueError, KeyError, TypeError) as exc:
                    logging.getLogger(__name__).debug("skipping unreadable job %s: %s", path, exc)
                    continue
                if state is not None and rec.state != state:
                    continue
                records.append(rec)
        records.sort(key=lambda r: (r.updated_at, r.job_id), reverse=True)
        return paginate_sequence(
            records,
            limit=limit,
            cursor=cursor,
            scope=f"jobs:{self.profile}",
            filters={"state": state},
        )

    def append_event(
        self,
        job_id: str,
        event: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        entry = {
            "ts": _utc_now_iso(),
            "job_id": job_id,
            "event": event,
            "data": dict(payload or {}),
        }
        p = self._events_path(job_id)
        p.parent.mkdir(parents=True, exist_ok=True)
        with contextlib.suppress(OSError):
            p.parent.chmod(0o700)
        lines: deque[str] = deque(maxlen=MAX_EVENT_LOG_LINES)
        if p.is_file():
            with contextlib.suppress(OSError):
                for existing in p.read_text(encoding="utf-8").splitlines():
                    if existing.strip():
                        lines.append(existing)
        lines.append(json.dumps(entry, ensure_ascii=False))
        fd, tmp = tempfile.mkstemp(dir=str(p.parent), prefix=f".{p.name}.", suffix=".tmp")
        tmp_path = Path(tmp)
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(("\n".join(lines) + "\n").encode("utf-8"))
                fh.flush()
                os.fsync(fh.fileno())
            with contextlib.suppress(OSError):
                tmp_path.chmod(0o600)
            os.replace(tmp_path, p)
        except Exception:
            with contextlib.suppress(OSError):
                tmp_path.unlink()
            raise
        return entry

    def read_events(self, job_id: str, *, limit: int = 100) -> builtins.list[dict[str, Any]]:
        p = self._events_path(job_id)
        if not p.is_file():
            return []
        out: list[dict[str, Any]] = []
        for line in p.read_text(encoding="utf-8").splitlines()[-max(1, limit) :]:
            if not line.strip():
                continue
            with contextlib.suppress(json.JSONDecodeError):
                out.append(json.loads(line))
        return out

    def pause(self, job_id: str) -> JobRecord:
        job = self.get(job_id)
        if job.state in ("completed", "cancelled"):
            raise ConflictError(f"cannot pause job in terminal state '{job.state}'")
        job.state = "paused"
        job.next_action = f"Resume with 'o2cloud jobs retry {job.job_id}'."
        self.save(job)
        self.append_event(job_id, "job_paused", {"state": job.state})
        return job

    def cancel(self, job_id: str) -> JobRecord:
        job = self.get(job_id)
        if job.state == "completed":
            raise ConflictError("cannot cancel a completed job")
        for item in job.items:
            if item.status in ("pending", "needs_session"):
                item.status = "cancelled"
                item.updated_at = _utc_now_iso()
        job.state = "cancelled"
        job.next_action = None
        self.save(job)
        self.append_event(job_id, "job_cancelled", {"progress": job.progress()})
        return job

    def mark_needs_session(
        self,
        job_id: str,
        *,
        item_key: str | None = None,
        detail: str = "session expired (401)",
    ) -> JobRecord:
        from .logging import redact

        safe_detail = redact(detail)
        job = self.get(job_id)
        if item_key is not None:
            for item in job.items:
                if item.item_key == item_key:
                    item.status = "needs_session"
                    item.error_code = "auth"
                    item.error_message = safe_detail
                    item.updated_at = _utc_now_iso()
                    break
        job.state = "needs_session"
        job.error = {"code": "auth", "message": safe_detail}
        job.next_action = f"Run 'o2cloud login' then 'o2cloud jobs retry {job.job_id}'."
        self.save(job)
        self.append_event(job_id, "needs_session", {"item_key": item_key, "message": safe_detail})
        return job

    def resolve_conflict(
        self,
        job_id: str,
        item_key: str,
        choice: ConflictChoice,
    ) -> JobRecord:
        if choice not in VALID_CONFLICT_CHOICES:
            raise UsageError(
                f"invalid conflict resolution {choice!r} "
                f"(choose from: {', '.join(sorted(VALID_CONFLICT_CHOICES))})"
            )
        job = self.get(job_id)
        found = False
        for item in job.items:
            if item.item_key == item_key:
                found = True
                item.resolution = choice
                item.status = "skipped" if choice == "skip" else "pending"
                item.error_code = None
                item.error_message = None
                item.updated_at = _utc_now_iso()
                break
        if not found:
            raise NotFoundError(f"item {item_key!r} not found in job {job_id!r}")
        if job.state == "conflict":
            job.state = "queued"
        job.recompute_state()
        self.save(job)
        self.append_event(job_id, "conflict_resolved", {"item_key": item_key, "choice": choice})
        return job

    def prepare_retry(
        self,
        job_id: str,
        *,
        check_expiry: bool = True,
    ) -> tuple[JobRecord, builtins.list[JobItem]]:
        """Re-queue only unfinished items (never duplicating already-``ok`` items)."""
        job = self.get(job_id)
        if job.state == "cancelled":
            raise ConflictError(f"cannot retry cancelled job {job_id!r}")
        if check_expiry and job.plan_expires_at:
            try:
                exp = datetime.fromisoformat(job.plan_expires_at)
                if datetime.now(UTC) > exp:
                    raise ConflictError(
                        f"plan {job.plan_id or job_id!r} expired at {job.plan_expires_at} — "
                        "generate a fresh dry-run plan before retrying",
                        detail={"job_id": job_id, "plan_expires_at": job.plan_expires_at},
                    )
            except ValueError:
                pass
        retryable: list[JobItem] = []
        for item in job.items:
            if item.status in ("pending", "failed", "needs_session"):
                item.status = "pending"
                item.error_code = None
                item.error_message = None
                item.updated_at = _utc_now_iso()
                retryable.append(item)
        if not retryable and any(i.status == "conflict" for i in job.items):
            raise ConflictError(
                f"job {job_id!r} still has unresolved conflicts — resolve them before retrying",
                detail={"job_id": job_id, "progress": job.progress()},
            )
        job.state = "queued" if retryable else "completed"
        job.error = None
        if not retryable:
            job.next_action = None
        self.save(job)
        self.append_event(job_id, "job_retry_prepared", {"retryable_items": len(retryable)})
        return job, retryable


@dataclass
class SavedPlan:
    """Applicable dry-run sync plan with explicit TTL and manifest preconditions."""

    plan_id: str
    profile: str
    direction: str
    local_root: str
    remote_root: str
    generation: int
    delete: bool
    preconditions: dict[str, Any]
    plan_payload: dict[str, Any]
    created_at: str
    expires_at: str

    def is_expired(self) -> bool:
        try:
            return datetime.now(UTC) > datetime.fromisoformat(self.expires_at)
        except ValueError:
            return False

    def to_dict(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "profile": self.profile,
            "direction": self.direction,
            "local_root": self.local_root,
            "remote_root": self.remote_root,
            "generation": self.generation,
            "delete": self.delete,
            "preconditions": self.preconditions,
            "plan_payload": self.plan_payload,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> SavedPlan:
        return cls(
            plan_id=str(data["plan_id"]),
            profile=str(data.get("profile", DEFAULT_PROFILE)),
            direction=str(data.get("direction", "two-way")),
            local_root=str(data["local_root"]),
            remote_root=str(data["remote_root"]),
            generation=int(data.get("generation", 0)),
            delete=bool(data.get("delete", False)),
            preconditions=dict(data.get("preconditions") or {}),
            plan_payload=dict(data.get("plan_payload") or {}),
            created_at=str(data["created_at"]),
            expires_at=str(data["expires_at"]),
        )


class PlanStore:
    """Persist and validate applicable plans by ``plan_id``."""

    def __init__(self, profile: str = DEFAULT_PROFILE, *, root: Path | None = None) -> None:
        from .secrets import normalize_profile

        self.profile = normalize_profile(profile)
        self.root = root if root is not None else plans_dir(self.profile)

    def _plan_path(self, plan_id: str) -> Path:
        safe = "".join(c for c in plan_id if c.isalnum() or c in ("-", "_"))
        if not safe or safe != plan_id:
            raise UsageError(f"invalid plan_id {plan_id!r}")
        return self.root / f"{safe}.json"

    def save_plan(
        self,
        *,
        plan_id: str,
        direction: str,
        local_root: str,
        remote_root: str,
        generation: int,
        delete: bool,
        preconditions: dict[str, Any],
        plan_payload: dict[str, Any],
        ttl_seconds: int = DEFAULT_PLAN_TTL_SECONDS,
    ) -> SavedPlan:
        now = datetime.now(UTC)
        rec = SavedPlan(
            plan_id=plan_id,
            profile=self.profile,
            direction=direction,
            local_root=local_root,
            remote_root=remote_root,
            generation=generation,
            delete=delete,
            preconditions=dict(preconditions),
            plan_payload=dict(plan_payload),
            created_at=now.isoformat(),
            expires_at=(now + timedelta(seconds=max(1, ttl_seconds))).isoformat(),
        )
        _atomic_write_json(self._plan_path(plan_id), rec.to_dict())
        return rec

    def load_and_validate(
        self,
        plan_id: str,
        *,
        expected_local_root: str | None = None,
        expected_remote_root: str | None = None,
        current_generation: int | None = None,
    ) -> SavedPlan:
        p = self._plan_path(plan_id)
        if not p.is_file():
            raise NotFoundError(f"saved plan not found: {plan_id}", detail={"plan_id": plan_id})
        rec = SavedPlan.from_dict(json.loads(p.read_text(encoding="utf-8")))
        if rec.is_expired():
            raise ConflictError(
                f"saved plan {plan_id!r} expired at {rec.expires_at} — "
                "re-run --dry-run --save-plan",
                detail={"plan_id": plan_id, "expires_at": rec.expires_at},
            )
        if expected_local_root is not None and rec.local_root != expected_local_root:
            raise ConflictError(
                f"saved plan {plan_id!r} targets local_root {rec.local_root!r}, "
                f"not {expected_local_root!r}",
                detail={"plan_id": plan_id},
            )
        if expected_remote_root is not None and normalize_remote(
            rec.remote_root
        ) != normalize_remote(expected_remote_root):
            raise ConflictError(
                f"saved plan {plan_id!r} targets remote_root {rec.remote_root!r}, "
                f"not {expected_remote_root!r}",
                detail={"plan_id": plan_id},
            )
        if current_generation is not None and rec.generation != current_generation:
            raise ConflictError(
                f"saved plan {plan_id!r} was built on generation {rec.generation}, "
                f"but current baseline is generation {current_generation} — re-plan first",
                detail={
                    "plan_id": plan_id,
                    "plan_generation": rec.generation,
                    "current_generation": current_generation,
                },
            )
        return rec


RESTORE_ATTRIBUTE_CONTRACT: dict[str, list[str]] = {
    "preserved": [
        "relative_path",
        "filename",
        "file_bytes",
        "folder_hierarchy",
        "mediatype_classification",
    ],
    "transformed": [
        "filesystem_incompatible_names_via_fs_mapping",
        "remote_timestamp_as_local_mtime_best_effort",
    ],
    "unsupported": [
        "remote_share_links",
        "remote_albums_membership",
        "remote_revisions",
        "remote_trash_state",
        "posix_mode_bits_and_acls",
    ],
}


def build_restore_dry_run(
    inventory_path: Path,
    target_dir: Path,
    *,
    fs_profile: FsProfileName = "auto",
) -> dict[str, Any]:
    """Simulate restoring an exported inventory into an empty target directory (P1-02).

    Validates target emptiness, runs cross-OS filesystem mapping preflight and
    collision checks, and explicitly declares which attributes are preserved,
    transformed, or unsupported during restore.
    """
    if not inventory_path.is_file():
        raise NotFoundError(f"inventory file not found: {inventory_path}")
    try:
        inv = json.loads(inventory_path.read_text(encoding="utf-8"))
    except Exception as exc:
        raise UsageError(f"invalid inventory JSON: {inventory_path}") from exc

    entries = inv.get("entries")
    if not isinstance(entries, list):
        raise UsageError("inventory file is missing 'entries' list")

    target_exists = target_dir.exists()
    target_non_empty = target_exists and target_dir.is_dir() and any(target_dir.iterdir())
    if target_exists and not target_dir.is_dir():
        raise UsageError(f"restore target is not a directory: {target_dir}")

    inv_root = normalize_remote(str(inv.get("remote") or "/"))
    prefix = inv_root.rstrip("/")
    rel_paths: list[str] = []
    mapped_entries: list[dict[str, Any]] = []
    total_bytes = 0
    files = 0
    folders = 0
    transformed_count = 0

    for raw in entries:
        full_path = normalize_remote(str(raw.get("path") or ""))
        if not full_path or full_path == "/":
            continue
        rel = (
            full_path[len(prefix) + 1 :]
            if prefix and full_path.startswith(prefix + "/")
            else full_path.lstrip("/")
        )
        if not rel:
            continue
        rel_paths.append(rel)
        rel_parts = [p for p in rel.split("/") if p]
        mtype = str(raw.get("mediatype") or "file")
        size = int(raw.get("size") or 0)
        preflight = preflight_local_path(
            target_dir,
            rel_parts,
            remote_path=full_path,
            item_id=str(raw.get("id") or "") or None,
            profile=fs_profile,
            auto_map=True,
        )
        mapped_rel = "/".join(preflight.local_rel_parts)
        if preflight.mapped or mapped_rel != rel:
            transformed_count += 1
        if mtype == "folder":
            folders += 1
        else:
            files += 1
            total_bytes += size
        mapped_entries.append(
            {
                "remote_path": full_path,
                "remote_id": raw.get("id"),
                "mediatype": mtype,
                "size": size,
                "date": raw.get("date"),
                "target_rel": mapped_rel,
                "transformed": preflight.mapped or (mapped_rel != rel),
                "issues": [i.message for i in preflight.issues],
            }
        )

    collisions = detect_fs_collisions(rel_paths, profile=fs_profile)
    return {
        "dry_run": True,
        "inventory": str(inventory_path),
        "source_profile": inv.get("profile"),
        "source_base_url": inv.get("base_url"),
        "source_remote": inv_root,
        "target_dir": str(target_dir),
        "target_empty": not target_non_empty,
        "fs_profile": fs_profile,
        "files": files,
        "folders": folders,
        "total_bytes": total_bytes,
        "transformed_names": transformed_count,
        "collisions": [
            {"canonical": "/".join(k), "originals": list(v)} for k, v in collisions.items()
        ],
        "safe_to_restore": (not target_non_empty) and len(collisions) == 0,
        "attributes": RESTORE_ATTRIBUTE_CONTRACT,
        "items": mapped_entries,
    }


__all__ = [
    "ConflictChoice",
    "DEFAULT_PLAN_TTL_SECONDS",
    "JobItem",
    "JobItemStatus",
    "JobRecord",
    "JobState",
    "JobStore",
    "MAX_EVENT_LOG_LINES",
    "PlanStore",
    "RESTORE_ATTRIBUTE_CONTRACT",
    "SavedPlan",
    "VALID_CONFLICT_CHOICES",
    "VALID_JOB_STATES",
    "build_restore_dry_run",
    "jobs_dir",
    "plans_dir",
]
