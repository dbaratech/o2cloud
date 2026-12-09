"""Service layer — orchestrates API calls into user operations.

The API client is dependency-injected so the CLI stays thin and everything is
unit-testable against mocked HTTP. Destination-conflict policy (plan § service):
non-clobbering by default — a pre-existing destination with no override flag is a
``conflict`` (exit 4); ``--force`` overwrites (ok), ``--skip`` intentionally skips
(status ``skipped``, exit 0), ``--rename`` auto-suffixes (ok).
"""

from __future__ import annotations

import enum
import hashlib
import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO, Any

from .api.auth import AuthApi
from .api.client import MAX_UPLOAD_SIZE_BYTES, BandwidthLimiter, SapiClient
from .api.folders import FoldersApi
from .api.labels import LabelsApi
from .api.media import MediaApi
from .api.models import Account, DiskUsage, Label, MediaItem, Plan, Quota
from .api.quota import QuotaApi
from .api.share import ShareApi
from .api.trash import TrashApi
from .config import AppConfig
from .errors import ConflictError, NotFoundError, O2CloudError, QuotaError, ServerError, UsageError
from .fs_mapping import (
    SymlinkPolicy,
    classify_local_entry,
    detect_fs_collisions,
    equivalence_path_key,
    preflight_local_path,
    resolve_fs_profile,
)
from .logging import get_logger
from .output import BatchItem, matches_size
from .pagination import DEFAULT_PAGE_LIMIT, PageResult, paginate_sequence
from .paths import (
    PathResolver,
    normalize_remote,
    remote_basename,
    remote_join,
    remote_parent,
    split_segments,
)
from .progress import FileProgressFactory
from .secrets import SecretStore

_log = get_logger()


class ConflictPolicy(enum.Enum):
    """How to treat a pre-existing destination."""

    FAIL = "fail"  # default: report conflict (exit 4)
    FORCE = "force"  # overwrite → ok
    SKIP = "skip"  # intentional skip → status skipped (exit 0)
    RENAME = "rename"  # auto-suffix → ok

    @classmethod
    def from_flags(cls, *, force: bool, skip: bool, rename: bool) -> ConflictPolicy:
        """Derive a policy from mutually-exclusive CLI flags.

        Raises :class:`~o2cloud.errors.UsageError` if more than one is set.
        """
        chosen = [name for name, on in (("force", force), ("skip", skip), ("rename", rename)) if on]
        if len(chosen) > 1:
            from .errors import UsageError

            raise UsageError(f"--{' and --'.join(chosen)} are mutually exclusive")
        if force:
            return cls.FORCE
        if skip:
            return cls.SKIP
        if rename:
            return cls.RENAME
        return cls.FAIL


def _suffixed(name: str, *, attempt: int = 1) -> str:
    """Return an auto-suffixed variant of a filename for ``--rename``.

    Preserves dotfiles (``.env`` → ``.env (1)``) and splits on the final dot so
    names with dots stay intact (``v1.2.pdf`` → ``v1.2 (1).pdf``).
    """
    if name.startswith(".") and "." not in name[1:]:
        return f"{name} ({attempt})"
    stem, dot, ext = name.rpartition(".")
    if dot and stem:
        return f"{stem} ({attempt}).{ext}"
    return f"{name} ({attempt})"


def _unique_name(name: str, exists: Callable[[str], bool], *, max_attempts: int = 1000) -> str:
    """Find the first ``_suffixed`` candidate that does not already exist."""
    for attempt in range(1, max_attempts + 1):
        candidate = _suffixed(name, attempt=attempt)
        if not exists(candidate):
            return candidate
    raise ConflictError(
        f"could not find an unused filename for {name!r} after {max_attempts} attempts"
    )


_VALID_LS_TYPES = frozenset({"folder", "file", "picture", "video", "audio"})
_VALID_MEDIA_TYPES = frozenset({"file", "picture", "video", "audio"})
_VALID_SORT_KEYS = frozenset({"name", "size", "date"})
_VALID_DEDUPE_BY = frozenset({"etag", "name-size", "name", "size"})
_VALID_DEDUPE_KEEP = frozenset({"oldest", "newest", "shortest", "first"})
MAX_CONCURRENT_JOBS = 8


def compute_dedupe_report(
    entries: Sequence[MediaItem],
    *,
    remote: str = "/",
    by: str = "etag",
    keep: str = "oldest",
    min_size: int | None = None,
    max_size: int | None = None,
) -> dict[str, Any]:
    """Group duplicate non-folder items using pure metadata rules (shared by live & index)."""
    if by not in _VALID_DEDUPE_BY:
        raise UsageError(f"invalid --by value {by!r} (choose from: etag, name-size, name, size)")
    if keep not in _VALID_DEDUPE_KEEP:
        raise UsageError(
            f"invalid --keep value {keep!r} (choose from: oldest, newest, shortest, first)"
        )
    if min_size is not None and max_size is not None and min_size > max_size:
        raise UsageError("--min-size cannot exceed --max-size")

    norm = normalize_remote(remote)
    buckets: dict[str, list[MediaItem]] = {}
    scanned = 0
    skipped_missing_key = 0

    for entry in entries:
        if entry.mediatype == "folder":
            continue
        if not matches_size(entry.size, min_size=min_size, max_size=max_size):
            continue
        scanned += 1
        key: str | None
        if by == "etag":
            key = f"etag:{entry.etag}" if entry.etag else None
        elif by == "name-size":
            key = (
                f"name-size:{entry.name.casefold()}:{entry.size}"
                if (entry.name and entry.size is not None)
                else None
            )
        elif by == "name":
            key = f"name:{entry.name.casefold()}" if entry.name else None
        else:  # size
            key = f"size:{entry.size}" if entry.size is not None else None

        if key is None:
            skipped_missing_key += 1
            continue
        buckets.setdefault(key, []).append(entry)

    def _keep_sort_key(item: MediaItem) -> tuple[object, ...]:
        path = item.path or remote_join(norm, item.name or item.id)
        if keep == "oldest":
            return (item.date if item.date is not None else 2**63, path, item.id)
        if keep == "newest":
            return (-(item.date if item.date is not None else -1), path, item.id)
        if keep == "shortest":
            return (len(path), path, item.id)
        return (path, item.id)

    def _item_summary(item: MediaItem) -> dict[str, Any]:
        return {
            "id": item.id,
            "name": item.name,
            "path": item.path or remote_join(norm, item.name or item.id),
            "mediatype": item.mediatype or "file",
            "size": item.size,
            "etag": item.etag,
            "date": item.date,
        }

    groups: list[dict[str, Any]] = []
    duplicate_files = 0
    wasted_bytes = 0
    for key, members in buckets.items():
        if len(members) < 2:
            continue
        ordered = sorted(members, key=_keep_sort_key)
        keeper = ordered[0]
        dups = ordered[1:]
        group_waste = sum(d.size or 0 for d in dups)
        duplicate_files += len(dups)
        wasted_bytes += group_waste
        groups.append(
            {
                "key": key,
                "count": len(ordered),
                "wasted_bytes": group_waste,
                "keep": _item_summary(keeper),
                "duplicates": [_item_summary(d) for d in dups],
            }
        )

    groups.sort(key=lambda g: (-int(g["wasted_bytes"]), -int(g["count"]), str(g["key"])))
    plan_hasher = hashlib.sha256()
    plan_hasher.update(f"{norm}\x00{by}\x00{keep}\x00".encode())
    for g in groups:
        plan_hasher.update(f"{g['key']}:{g['keep']['id']}:".encode())
        for d in g["duplicates"]:
            plan_hasher.update(f"{d['id']}/{d.get('etag')}/{d.get('size')},".encode())
    return {
        "path": norm,
        "by": by,
        "keep": keep,
        "basis": "candidate_heuristic",
        "content_verified": False,
        "plan_id": plan_hasher.hexdigest()[:12],
        "scanned_files": scanned,
        "skipped_missing_key": skipped_missing_key,
        "duplicate_groups": len(groups),
        "duplicate_files": duplicate_files,
        "wasted_bytes": wasted_bytes,
        "groups": groups,
    }


class _LocalDestReservation:
    """Thread-safe local destination reservation preventing concurrent & FS-equivalence races."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._reserved: set[tuple[str, ...]] = set()

    @staticmethod
    def _key(path: Path) -> tuple[str, ...]:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        prof = resolve_fs_profile("auto", root=resolved.parent)
        return equivalence_path_key(resolved.parts, prof)

    def reserve(
        self,
        dest: Path,
        name: str,
        policy: ConflictPolicy,
        *,
        dry_run: bool = False,
    ) -> tuple[Path | BatchItem, bool]:
        """Atomically reserve *dest* (or a suffixed sibling under ``RENAME``)."""
        with self._lock:

            def _is_taken(cand_path: Path) -> bool:
                return self._key(cand_path) in self._reserved or cand_path.exists()

            if _is_taken(dest):
                if policy is ConflictPolicy.FAIL:
                    return BatchItem.conflict(str(dest)), False
                if policy is ConflictPolicy.SKIP:
                    return BatchItem.skipped(str(dest), reason="destination exists"), False
                if policy is ConflictPolicy.RENAME or self._key(dest) in self._reserved:
                    # RENAME auto-suffixes; FORCE also refuses clobbering an in-flight sibling.
                    attempt = 1
                    candidate = _suffixed(name, attempt=attempt)
                    while _is_taken(dest.with_name(candidate)):
                        attempt += 1
                        candidate = _suffixed(name, attempt=attempt)
                    dest = dest.with_name(candidate)

            self._reserved.add(self._key(dest))
            return dest, not dry_run

    def release(self, dest: Path) -> None:
        with self._lock:
            self._reserved.discard(self._key(dest))


def _validate_jobs(jobs: int) -> int:
    if jobs < 1 or jobs > MAX_CONCURRENT_JOBS:
        raise UsageError(f"--jobs must be between 1 and {MAX_CONCURRENT_JOBS} (got {jobs})")
    return jobs


def _sort_entries(entries: list[MediaItem], *, sort: str | None, reverse: bool) -> list[MediaItem]:
    if sort is None:
        return list(reversed(entries)) if reverse else entries
    if sort == "name":
        return sorted(entries, key=lambda e: (e.name or e.id).casefold(), reverse=reverse)
    if sort == "size":
        return sorted(
            entries,
            key=lambda e: (e.size if e.size is not None else -1, (e.name or e.id).casefold()),
            reverse=reverse,
        )
    if sort == "date":
        return sorted(
            entries,
            key=lambda e: (e.date if e.date is not None else -1, (e.name or e.id).casefold()),
            reverse=reverse,
        )
    raise UsageError(f"invalid sort key {sort!r} (expected one of: name, size, date)")


class _RemoteNameCache:
    """Thread-safe per-operation cache of existing remote filenames per folder.

    Eliminates redundant ``GET /sapi/media`` listings during multi-file uploads
    and prevents race conditions when ``--jobs > 1`` uploads colliding names
    with ``--rename``.
    """

    def __init__(self, media: MediaApi) -> None:
        self._media = media
        self._lock = threading.Lock()
        self._names: dict[str, set[str]] = {}

    def _load(self, cache_key: str, folder_id: str | None) -> set[str]:
        existing = self._names.get(cache_key)
        if existing is not None:
            return existing
        if folder_id is None:
            names: set[str] = set()
        else:
            items = self._media.list_all(folder_id=folder_id)
            sparse = [it for it in items if not it.name and it.mediatype and it.id]
            if sparse:
                self._media.enrich(sparse, only_missing_name=True)
            names = set()
            for it in items:
                if it.name:
                    names.add(it.name)
                if it.id:
                    names.add(it.id)
                if it.path:
                    names.add(remote_basename(it.path))
        self._names[cache_key] = names
        return names

    def reserve(
        self,
        remote_dest: str,
        folder_id: str | None,
        name: str,
        policy: ConflictPolicy,
    ) -> tuple[BatchItem | str, bool]:
        """Check destination conflicts and reserve the chosen filename.

        Returns ``(BatchItem | chosen_name, newly_reserved)``.
        """
        if policy is ConflictPolicy.FORCE:
            return name, False
        cache_key = folder_id if folder_id is not None else f"path:{remote_dest}"
        remote_path = remote_join(remote_dest, name)
        with self._lock:
            existing = self._load(cache_key, folder_id)
            if name in existing:
                if policy is ConflictPolicy.SKIP:
                    return BatchItem.skipped(
                        remote_path, message="destination exists (--skip)"
                    ), False
                if policy is ConflictPolicy.RENAME:
                    chosen = _unique_name(name, lambda cand: cand in existing)
                    existing.add(chosen)
                    return chosen, True
                return (
                    BatchItem.conflict(
                        remote_path,
                        message="destination exists (use --force/--skip/--rename)",
                    ),
                    False,
                )
            existing.add(name)
            return name, True

    def release(self, remote_dest: str, folder_id: str | None, name: str) -> None:
        cache_key = folder_id if folder_id is not None else f"path:{remote_dest}"
        with self._lock:
            existing = self._names.get(cache_key)
            if existing is not None:
                existing.discard(name)


class O2CloudService:
    """High-level operations over the injected SAPI client."""

    def __init__(
        self,
        config: AppConfig,
        secret_store: SecretStore,
        *,
        client: SapiClient | None = None,
    ) -> None:
        self.config = config
        self.secrets = secret_store
        self._client = client if client is not None else SapiClient(config, secret_store)
        self.auth = AuthApi(self._client)
        self.media = MediaApi(self._client)
        self.folders = FoldersApi(self._client)
        self.labels = LabelsApi(self._client)
        self.quota = QuotaApi(self._client)
        self.share = ShareApi(self._client)
        self.trash = TrashApi(self._client)
        self.resolver = PathResolver(self.folders, self.media)

    # --- account ----------------------------------------------------------
    def account(self) -> Account:
        return self.quota.get_account()

    def storage_quota(self) -> Quota:
        return self.quota.get_quota()

    def plan(self) -> list[Plan]:
        return self.quota.get_plan()

    def whoami(self) -> Account:
        return self.auth.whoami()

    def end_session(self) -> None:
        """End the current session on O2's server (does not touch local credentials)."""
        self.auth.logout()

    def session_is_active(self) -> bool:
        """Whether O2 still accepts the current session (see :meth:`AuthApi.session_is_active`)."""
        return self.auth.session_is_active()

    def media_counts(self) -> dict[str, int]:
        """Return per-mediatype item counts (confirmed live ``action=count``)."""
        counts: dict[str, int] = {}
        for mtype in ("file", "picture", "video", "audio"):
            counts[mtype] = self.media.count(mediatype=mtype)
        counts["total"] = sum(counts.values())
        return counts

    def list_labels(self, *, shared_items: bool = True) -> list[Label]:
        """List remote albums / labels via ``POST /sapi/label?action=get``."""
        return self.labels.list(shared_items=shared_items)

    def set_bandwidth_limit(self, bytes_per_sec: int | None) -> None:
        """Apply or clear shared byte-throughput throttling on the SAPI client."""
        self._client.set_bandwidth_limit(bytes_per_sec)

    def set_shared_bandwidth_limiter(self, limiter: BandwidthLimiter | None) -> None:
        """Attach a process-wide :class:`BandwidthLimiter` shared across concurrent workers."""
        self._client.set_shared_bandwidth_limiter(limiter)

    def dedupe(
        self,
        remote: str = "/",
        *,
        by: str = "etag",
        keep: str = "oldest",
        trash_duplicates: bool = False,
        dry_run: bool = False,
        min_size: int | None = None,
        max_size: int | None = None,
        expected_plan_id: str | None = None,
        max_content_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Find duplicate candidates under *remote*; cleanup requires content SHA-256 proof (P0-04).

        Heuristics (``etag``, ``name-size``, ``name``, ``size``) produce a candidate
        audit. When ``trash_duplicates=True`` (non-``dry_run``), every keeper and
        candidate is re-checked for live metadata stability and verified byte-for-byte
        via streaming SHA-256 before moving confirmed duplicates to O2 Cloud trash.
        """
        norm = normalize_remote(remote)
        entries = self.tree(norm, detail=True)
        entry_by_id = {e.id: e for e in entries if e.id}
        report = compute_dedupe_report(
            entries,
            remote=norm,
            by=by,
            keep=keep,
            min_size=min_size,
            max_size=max_size,
        )
        if expected_plan_id is not None and report["plan_id"] != expected_plan_id:
            raise ConflictError(
                f"dedupe plan changed since preview (expected {expected_plan_id}, "
                f"observed {report['plan_id']}) — re-run preview before trashing",
                detail={
                    "expected_plan_id": expected_plan_id,
                    "observed_plan_id": report["plan_id"],
                },
            )

        trashed = 0
        failed: list[dict[str, str]] = []
        blocked: list[dict[str, Any]] = []
        results: list[dict[str, Any]] = []
        if trash_duplicates:
            if dry_run:
                report["dry_run"] = True
                report["would_trash"] = report["duplicate_files"]
            else:
                for group in report["groups"]:
                    keeper_info = group["keep"]
                    keeper_id = str(keeper_info["id"])
                    keeper_mtype = str(keeper_info.get("mediatype") or "file")
                    try:
                        live_keeper = self.media.get(keeper_id, mediatype=keeper_mtype)
                    except O2CloudError as exc:
                        for dup in group["duplicates"]:
                            rec = {
                                "id": str(dup["id"]),
                                "path": dup["path"],
                                "status": "blocked",
                                "code": "indeterminate",
                                "reason": f"unable to verify kept item {keeper_id}: {exc.message}",
                            }
                            blocked.append(rec)
                            results.append(rec)
                        continue
                    keeper_url = live_keeper.url or (
                        entry_by_id[keeper_id].url if keeper_id in entry_by_id else None
                    )
                    if not keeper_url:
                        for dup in group["duplicates"]:
                            rec = {
                                "id": str(dup["id"]),
                                "path": dup["path"],
                                "status": "blocked",
                                "code": "indeterminate",
                                "reason": "kept item has no download URL for content verification",
                            }
                            blocked.append(rec)
                            results.append(rec)
                        continue
                    try:
                        keeper_hash, keeper_bytes = self._client.stream_sha256_url(
                            keeper_url, max_bytes=max_content_bytes
                        )
                    except O2CloudError as exc:
                        for dup in group["duplicates"]:
                            rec = {
                                "id": str(dup["id"]),
                                "path": dup["path"],
                                "status": "blocked",
                                "code": "indeterminate",
                                "reason": f"failed content check on kept item: {exc.message}",
                            }
                            blocked.append(rec)
                            results.append(rec)
                        continue

                    for dup in group["duplicates"]:
                        dup_id = str(dup["id"])
                        dup_path = dup["path"]
                        dup_mtype = str(dup.get("mediatype") or "file")
                        try:
                            live_dup = self.media.get(dup_id, mediatype=dup_mtype)
                        except O2CloudError as exc:
                            rec = {
                                "id": dup_id,
                                "path": dup_path,
                                "status": "blocked",
                                "code": "conflict",
                                "reason": (
                                    f"candidate {dup_id} could not be revalidated: {exc.message}"
                                ),
                            }
                            blocked.append(rec)
                            results.append(rec)
                            continue

                        # Verify candidate did not mutate since the audit plan was computed.
                        size_changed = (
                            dup.get("size") is not None
                            and live_dup.size is not None
                            and live_dup.size != dup.get("size")
                        )
                        etag_changed = (
                            dup.get("etag") is not None
                            and live_dup.etag is not None
                            and live_dup.etag != dup.get("etag")
                        )
                        if size_changed or etag_changed:
                            rec = {
                                "id": dup_id,
                                "path": dup_path,
                                "status": "blocked",
                                "code": "conflict",
                                "reason": "candidate metadata changed between scan and cleanup",
                            }
                            blocked.append(rec)
                            results.append(rec)
                            continue

                        dup_url = live_dup.url or (
                            entry_by_id[dup_id].url if dup_id in entry_by_id else None
                        )
                        if not dup_url:
                            rec = {
                                "id": dup_id,
                                "path": dup_path,
                                "status": "blocked",
                                "code": "indeterminate",
                                "reason": "candidate has no download URL for content verification",
                            }
                            blocked.append(rec)
                            results.append(rec)
                            continue

                        try:
                            dup_hash, dup_bytes = self._client.stream_sha256_url(
                                dup_url, max_bytes=max_content_bytes
                            )
                        except O2CloudError as exc:
                            rec = {
                                "id": dup_id,
                                "path": dup_path,
                                "status": "blocked",
                                "code": "indeterminate",
                                "reason": f"failed content verification: {exc.message}",
                            }
                            blocked.append(rec)
                            results.append(rec)
                            continue

                        if dup_hash != keeper_hash or dup_bytes != keeper_bytes:
                            rec = {
                                "id": dup_id,
                                "path": dup_path,
                                "status": "blocked",
                                "code": "content_mismatch",
                                "reason": (
                                    "content SHA-256 differs from kept file (refusing to trash)"
                                ),
                                "keep_sha256": keeper_hash,
                                "candidate_sha256": dup_hash,
                            }
                            blocked.append(rec)
                            results.append(rec)
                            continue

                        try:
                            self.media.delete(dup_id, permanent=False, mediatype=dup_mtype)
                            trashed += 1
                            results.append(
                                {
                                    "id": dup_id,
                                    "path": dup_path,
                                    "status": "ok",
                                    "sha256": dup_hash,
                                    "restore_hint": f"o2cloud trash restore {dup_id}",
                                }
                            )
                        except O2CloudError as exc:
                            failed.append(
                                {"id": dup_id, "path": str(dup_path), "error": exc.message}
                            )
                            results.append(
                                {
                                    "id": dup_id,
                                    "path": dup_path,
                                    "status": "failed",
                                    "code": exc.code,
                                    "error": exc.message,
                                }
                            )
                report["content_verified"] = True
                report["trashed"] = trashed
                report["results"] = results
                if blocked:
                    report["blocked"] = blocked
                if failed:
                    report["failed"] = failed
        return report

    def du(self, remote: str = "/", *, max_depth: int | None = None) -> DiskUsage:
        """Compute recursive storage usage for *remote* (total, by type, per subfolder)."""
        if max_depth is not None and max_depth < 1:
            raise UsageError("--max-depth must be >= 1")
        norm = normalize_remote(remote)
        entries = self.tree(norm, detail=True)
        prefix = norm.rstrip("/")
        depth_limit = max_depth if max_depth is not None else 1

        total_bytes = 0
        file_count = 0
        folder_count = 0
        by_type: dict[str, dict[str, int]] = {}
        folder_totals: dict[str, dict[str, int]] = {}

        for entry in entries:
            full = entry.path or remote_join(norm, entry.name or entry.id)
            rel = (
                full[len(prefix) + 1 :]
                if prefix and full.startswith(prefix + "/")
                else full.lstrip("/")
            )
            parts = [p for p in rel.split("/") if p]
            if entry.mediatype == "folder":
                folder_count += 1
                if parts:
                    folder_totals.setdefault("/".join(parts), {"bytes": 0, "files": 0})
                continue

            size = entry.size or 0
            total_bytes += size
            file_count += 1
            mtype = entry.mediatype or "file"
            bucket = by_type.setdefault(mtype, {"count": 0, "bytes": 0})
            bucket["count"] += 1
            bucket["bytes"] += size

            # Roll up into every ancestor subfolder under *norm*.
            for idx in range(1, len(parts)):
                sub = "/".join(parts[:idx])
                agg = folder_totals.setdefault(sub, {"bytes": 0, "files": 0})
                agg["bytes"] += size
                agg["files"] += 1

        children: list[dict[str, object]] = [
            {
                "path": remote_join(norm, sub),
                "bytes": stats["bytes"],
                "files": stats["files"],
            }
            for sub, stats in sorted(
                (
                    (sub, stats)
                    for sub, stats in folder_totals.items()
                    if len(sub.split("/")) <= depth_limit
                ),
                key=lambda kv: (-kv[1]["bytes"], remote_join(norm, kv[0])),
            )
        ]

        return DiskUsage(
            path=norm,
            total_bytes=total_bytes,
            files=file_count,
            folders=folder_count,
            by_type=dict(sorted(by_type.items())),
            children=children,
        )

    # --- listing ----------------------------------------------------------
    def _list_dir_by_id(
        self,
        folder_id: str,
        *,
        detail: bool = True,
        mediatype: str | None = None,
        issues_out: list[str] | None = None,
    ) -> list[MediaItem]:
        """List direct children of *folder_id* without re-resolving its path."""
        entries: list[MediaItem] = []
        if mediatype is None or mediatype == "folder":
            for folder in self.folders.list(parent_id=folder_id):
                entries.append(
                    MediaItem(
                        id=folder.id,
                        name=folder.name,
                        mediatype="folder",
                        folder_id=folder_id,
                        date=folder.date,
                    )
                )
        if mediatype != "folder":
            inv = self.media.list_all_with_status(folder_id=folder_id)
            if issues_out is not None and not inv.complete:
                for reason in inv.reasons:
                    if reason not in issues_out:
                        issues_out.append(reason)
            media_items = inv.items
            if mediatype is not None:
                media_items = [m for m in media_items if m.mediatype == mediatype]
            if detail:
                self._enrich_media(media_items, errors_out=issues_out)
            entries.extend(media_items)
        return entries

    def list_dir(
        self,
        remote: str,
        *,
        detail: bool = True,
        sort: str | None = None,
        reverse: bool = False,
        mediatype: str | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
    ) -> list[MediaItem]:
        """List the entries of a remote folder (folders + media).

        The base media listing is *sparse* (id only, no name). With ``detail`` (the
        default) files are enriched with their name/size via a batch detail call so
        ``ls`` shows filenames; pass ``detail=False`` for the faster raw listing.
        """
        if sort is not None and sort not in _VALID_SORT_KEYS:
            raise UsageError(f"invalid --sort value {sort!r} (choose from: name, size, date)")
        if mediatype is not None and mediatype not in _VALID_LS_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")
        folder_id = self.resolver.resolve_folder(remote)
        entries = self._list_dir_by_id(folder_id, detail=detail, mediatype=mediatype)
        if min_size is not None or max_size is not None:
            entries = [
                e for e in entries if matches_size(e.size, min_size=min_size, max_size=max_size)
            ]
        return _sort_entries(entries, sort=sort, reverse=reverse)

    def _enrich_media(self, items: list[MediaItem], *, errors_out: list[str] | None = None) -> None:
        """Fill name/size/url/etag on sparse media items via batch detail."""
        self.media.enrich(items, errors_out=errors_out)

    def ensure_folder(self, remote: str) -> str:
        """Ensure *remote* folder (and any missing parents) exist; return its id."""
        parent_id = self.folders.root().id
        for seg in split_segments(remote):
            existing: str | None = None
            for folder in self.folders.list(parent_id=parent_id):
                if folder.name == seg:
                    existing = folder.id
                    break
            if existing is not None:
                parent_id = existing
            else:
                created = self.folders.create(seg, parent_id=parent_id)
                parent_id = created.id
        return parent_id

    def list_dir_page(
        self,
        remote: str,
        *,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
        detail: bool = True,
        sort: str | None = None,
        reverse: bool = False,
        mediatype: str | None = None,
        min_size: int | None = None,
        max_size: int | None = None,
    ) -> PageResult[MediaItem]:
        """Paginated directory listing with opaque cursor and incomplete-provider indicator."""
        norm = normalize_remote(remote)
        if sort is not None and sort not in _VALID_SORT_KEYS:
            raise UsageError(f"invalid --sort value {sort!r} (choose from: name, size, date)")
        if mediatype is not None and mediatype not in _VALID_LS_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")
        folder_id = self.resolver.resolve_folder(norm)
        issues: list[str] = []
        entries = self._list_dir_by_id(
            folder_id, detail=detail, mediatype=mediatype, issues_out=issues
        )
        for entry in entries:
            if not entry.path:
                entry.path = remote_join(norm, entry.name or entry.id)
        if min_size is not None or max_size is not None:
            entries = [
                e for e in entries if matches_size(e.size, min_size=min_size, max_size=max_size)
            ]
        ordered = _sort_entries(entries, sort=sort, reverse=reverse)
        return paginate_sequence(
            ordered,
            limit=limit,
            cursor=cursor,
            scope=f"live:ls:{norm}",
            filters={
                "detail": detail,
                "sort": sort,
                "reverse": reverse,
                "mediatype": mediatype,
                "min_size": min_size,
                "max_size": max_size,
            },
            incomplete=bool(issues),
            truncated_reason="provider_incomplete" if issues else None,
            coverage_state="partial" if issues else "live",
            reasons=issues,
        )

    def tree_with_status(
        self,
        remote: str,
        *,
        detail: bool = True,
        max_depth: int | None = None,
        mediatype: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[list[MediaItem], bool, list[str]]:
        """Like :meth:`tree`, also returning ``(complete, incomplete_reasons)``.

        Upstream listing truncation, enrichment failures, missing item names,
        cancellation, or folder-id cycles mark ``complete=False`` so callers
        (e.g. ``sync``) refuse destructive actions on partial views. A caller-chosen
        *max_depth* truncation is tracked separately in :meth:`tree_page`.
        """
        if max_depth is not None and max_depth < 1:
            raise UsageError("--max-depth must be >= 1")
        if mediatype is not None and mediatype not in _VALID_LS_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        out: list[MediaItem] = []
        issues: list[str] = []
        depth_flag = [False]
        start_id = self.resolver.resolve_folder(remote)
        visited: set[str] = {start_id} if start_id is not None else set()
        folders_only = mediatype == "folder"
        self._walk(
            remote,
            start_id,
            out,
            detail=detail,
            visited=visited,
            depth=1,
            max_depth=max_depth,
            folders_only=folders_only,
            issues_out=issues,
            cancel_event=cancel_event,
            depth_truncated_out=depth_flag,
        )
        if mediatype is not None and not folders_only:
            out = [e for e in out if e.mediatype == mediatype]
        return out, not issues, issues

    def tree_page(
        self,
        remote: str,
        *,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
        detail: bool = True,
        max_depth: int | None = None,
        mediatype: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> PageResult[MediaItem]:
        """Paginated tree crawl distinguishing ``max_depth_limit`` from provider failure."""
        if max_depth is not None and max_depth < 1:
            raise UsageError("--max-depth must be >= 1")
        if mediatype is not None and mediatype not in _VALID_LS_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        norm = normalize_remote(remote)
        out: list[MediaItem] = []
        issues: list[str] = []
        depth_flag = [False]
        start_id = self.resolver.resolve_folder(norm)
        visited: set[str] = {start_id} if start_id is not None else set()
        folders_only = mediatype == "folder"
        self._walk(
            norm,
            start_id,
            out,
            detail=detail,
            visited=visited,
            depth=1,
            max_depth=max_depth,
            folders_only=folders_only,
            issues_out=issues,
            cancel_event=cancel_event,
            depth_truncated_out=depth_flag,
        )
        if mediatype is not None and not folders_only:
            out = [e for e in out if e.mediatype == mediatype]
        trunc_reason: str | None = None
        if issues:
            trunc_reason = "cancelled" if "cancelled" in issues else "provider_incomplete"
        elif depth_flag[0]:
            trunc_reason = "max_depth_limit"
        return paginate_sequence(
            out,
            limit=limit,
            cursor=cursor,
            scope=f"live:tree:{norm}",
            filters={"detail": detail, "max_depth": max_depth, "mediatype": mediatype},
            incomplete=bool(issues),
            truncated_reason=trunc_reason,
            coverage_state="partial" if issues else "live",
            reasons=issues,
        )

    def tree(
        self,
        remote: str,
        *,
        detail: bool = True,
        max_depth: int | None = None,
        mediatype: str | None = None,
    ) -> list[MediaItem]:
        """Recursively list a remote folder (folders expanded depth-first).

        Tracks visited folder ids so a backend that ignores ``parent_id`` and
        returns root folders again cannot trigger infinite recursion. When
        *max_depth* is provided (``>= 1``), stops recursing beyond that depth
        (``1`` returns only immediate children). Optional *mediatype* filters the
        returned entries (when ``"folder"``, skips media listings completely).
        """
        items, _, _ = self.tree_with_status(
            remote, detail=detail, max_depth=max_depth, mediatype=mediatype
        )
        return items

    def _walk(
        self,
        remote: str,
        folder_id: str,
        out: list[MediaItem],
        *,
        detail: bool = True,
        visited: set[str],
        depth: int = 1,
        max_depth: int | None = None,
        folders_only: bool = False,
        issues_out: list[str] | None = None,
        cancel_event: threading.Event | None = None,
        depth_truncated_out: list[bool] | None = None,
    ) -> None:
        if cancel_event is not None and cancel_event.is_set():
            if issues_out is not None and "cancelled" not in issues_out:
                issues_out.append("cancelled")
            return
        list_type = "folder" if folders_only else None
        for entry in self._list_dir_by_id(
            folder_id, detail=detail, mediatype=list_type, issues_out=issues_out
        ):
            if cancel_event is not None and cancel_event.is_set():
                if issues_out is not None and "cancelled" not in issues_out:
                    issues_out.append("cancelled")
                return
            entry.path = remote_join(remote, entry.name or entry.id)
            if entry.mediatype == "folder":
                if entry.id in visited:
                    _log.debug(
                        "tree: skipping already-visited folder id=%s path=%s",
                        entry.id,
                        entry.path,
                    )
                    if issues_out is not None and "folder_cycle_detected" not in issues_out:
                        issues_out.append("folder_cycle_detected")
                    continue
                visited.add(entry.id)
                out.append(entry)
                if max_depth is None or depth < max_depth:
                    self._walk(
                        entry.path,
                        entry.id,
                        out,
                        detail=detail,
                        visited=visited,
                        depth=depth + 1,
                        max_depth=max_depth,
                        folders_only=folders_only,
                        issues_out=issues_out,
                        cancel_event=cancel_event,
                        depth_truncated_out=depth_truncated_out,
                    )
                elif depth_truncated_out is not None:
                    depth_truncated_out[0] = True
            else:
                out.append(entry)

    def stat(self, remote: str) -> MediaItem:
        """Return metadata for a remote file or folder."""
        norm = normalize_remote(remote)
        if norm == "/":
            root = self.folders.root()
            return MediaItem(id=root.id, name="/", mediatype="folder", date=root.date)
        try:
            folder = self.resolver.resolve_folder_meta(norm)
        except NotFoundError:
            pass
        else:
            return MediaItem(
                id=folder.id,
                name=folder.name or remote_basename(norm),
                mediatype="folder",
                folder_id=folder.parent_id,
                date=folder.date,
            )
        item = self.resolver.resolve_item(remote)
        if item.name is None or item.size is None:
            try:
                return self.media.get(item.id, mediatype=item.mediatype or "file")
            except O2CloudError:
                return item
        return item

    # --- transfers (batch, conflict-aware) --------------------------------
    def _try_resolve_folder(self, remote: str) -> str | None:
        try:
            return self.resolver.resolve_folder(remote)
        except NotFoundError:
            return None

    def upload(
        self,
        sources: list[Path],
        remote_dest: str,
        *,
        policy: ConflictPolicy,
        recursive: bool = False,
        dry_run: bool = False,
        exclude: Sequence[str] = (),
        jobs: int = 1,
        on_file_progress: FileProgressFactory | None = None,
    ) -> list[BatchItem]:
        """Upload one or more local files (or directories with ``recursive=True``)."""
        _validate_jobs(jobs)
        items: list[BatchItem] = []
        valid_sources: list[Path] = []
        for source in sources:
            if not source.exists():
                items.append(
                    BatchItem.failed(str(source), NotFoundError(f"no such local file: {source}"))
                )
            elif source.is_dir() and not recursive:
                items.append(
                    BatchItem.failed(
                        str(source),
                        UsageError(
                            f"{source} is a directory (pass --recursive / -r to upload directories)"
                        ),
                    )
                )
            else:
                valid_sources.append(source)

        if not valid_sources:
            return items

        try:
            folder_id = self.resolver.resolve_folder(remote_dest)
        except NotFoundError as exc:
            items.extend(BatchItem.failed(str(s), exc) for s in valid_sources)
            return items

        name_cache = _RemoteNameCache(self.media)

        if jobs == 1 or dry_run:
            for source in valid_sources:
                if source.is_dir():
                    items.extend(
                        self._upload_dir(
                            source,
                            remote_dest,
                            policy,
                            dry_run=dry_run,
                            exclude=exclude,
                            jobs=1,
                            name_cache=name_cache,
                            on_file_progress=on_file_progress,
                        )
                    )
                    continue
                items.append(
                    self._upload_one(
                        source,
                        remote_dest,
                        folder_id,
                        policy,
                        dry_run=dry_run,
                        name_cache=name_cache,
                        on_file_progress=on_file_progress,
                    )
                )
            return items

        # Concurrent path (jobs > 1): pre-create remote folders sequentially so sibling
        # uploads never race on mkdir, then execute file transfers in a bounded pool.
        plan_slots: list[BatchItem | tuple[Path, str, str | None]] = []
        for source in valid_sources:
            if source.is_dir():
                plan_slots.extend(
                    self._prepare_upload_dir(source, remote_dest, dry_run=False, exclude=exclude)
                )
            else:
                plan_slots.append((source, remote_dest, folder_id))

        pending_indices = [
            idx for idx, slot in enumerate(plan_slots) if not isinstance(slot, BatchItem)
        ]
        if pending_indices:

            def _run_upload(slot: tuple[Path, str, str | None]) -> BatchItem:
                src, dest_dir, fid = slot
                return self._upload_one(
                    src,
                    dest_dir,
                    fid,
                    policy,
                    dry_run=False,
                    name_cache=name_cache,
                    on_file_progress=on_file_progress,
                )

            tasks = [plan_slots[idx] for idx in pending_indices]
            tuple_tasks = [t for t in tasks if isinstance(t, tuple)]
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                results = list(pool.map(_run_upload, tuple_tasks))
            for idx, res in zip(pending_indices, results, strict=True):
                plan_slots[idx] = res

        items.extend(slot for slot in plan_slots if isinstance(slot, BatchItem))
        return items

    def _prepare_upload_dir(
        self,
        source_dir: Path,
        remote_dest: str,
        *,
        dry_run: bool = False,
        exclude: Sequence[str] = (),
        symlink_policy: SymlinkPolicy = "skip",
    ) -> list[BatchItem | tuple[Path, str, str | None]]:
        """Ensure (or probe in dry-run) remote subdirectories and return upload slots (P0-06)."""
        from .sync import _is_internal_temp_file, is_excluded

        root_remote = remote_join(remote_dest, source_dir.name)
        if dry_run:
            root_folder_id = self._try_resolve_folder(root_remote)
        else:
            try:
                root_folder_id = self.ensure_folder(root_remote)
            except O2CloudError as exc:
                return [BatchItem.failed(str(source_dir), exc)]

        files: list[Path] = []
        sub_dirs: list[Path] = []
        symlink_errors: list[BatchItem] = []

        def _walk_local(cur: Path) -> None:
            for p in sorted(cur.iterdir()):
                rel = p.relative_to(source_dir).as_posix()
                if _is_internal_temp_file(rel) or (exclude and is_excluded(rel, exclude)):
                    continue
                kind = classify_local_entry(p)
                if kind in ("symlink", "reparse_point", "special"):
                    if symlink_policy == "error":
                        symlink_errors.append(
                            BatchItem.failed(
                                str(p),
                                UsageError(
                                    f"unsupported local entry ({kind}): {p}",
                                    detail={"path": str(p), "kind": kind},
                                ),
                            )
                        )
                    elif symlink_policy == "follow" and kind == "symlink":
                        if p.is_file():
                            files.append(p)
                        elif p.is_dir():
                            sub_dirs.append(p)
                            _walk_local(p)
                    continue
                if kind == "dir":
                    if exclude and is_excluded(rel + "/_", exclude):
                        continue
                    sub_dirs.append(p)
                    _walk_local(p)
                elif kind == "file":
                    files.append(p)

        _walk_local(source_dir)

        folder_cache: dict[str, str | None] = {root_remote: root_folder_id}
        slots: list[BatchItem | tuple[Path, str, str | None]] = list(symlink_errors)

        # Preserve empty subdirectories explicitly during recursive upload.
        for sdir in sub_dirs:
            rel_dir = sdir.relative_to(source_dir).as_posix()
            target_remote = remote_join(root_remote, rel_dir)
            if target_remote not in folder_cache:
                if dry_run:
                    folder_cache[target_remote] = self._try_resolve_folder(target_remote)
                else:
                    try:
                        folder_cache[target_remote] = self.ensure_folder(target_remote)
                    except O2CloudError as exc:
                        slots.append(BatchItem.failed(str(sdir), exc))

        if not files and not slots:
            msg = (
                f"would create empty dir → {root_remote}"
                if dry_run
                else f"created empty dir → {root_remote}"
            )
            detail: dict[str, Any] = {"dry_run": True} if dry_run else {}
            return [BatchItem.ok(str(source_dir), message=msg, **detail)]

        for file_path in files:
            rel_parent = file_path.relative_to(source_dir).parent.as_posix()
            target_remote = (
                remote_join(root_remote, rel_parent) if rel_parent != "." else root_remote
            )
            if target_remote not in folder_cache:
                if dry_run:
                    folder_cache[target_remote] = self._try_resolve_folder(target_remote)
                else:
                    try:
                        folder_cache[target_remote] = self.ensure_folder(target_remote)
                    except O2CloudError as exc:
                        slots.append(BatchItem.failed(str(file_path), exc))
                        continue
            slots.append((file_path, target_remote, folder_cache[target_remote]))
        return slots

    def _upload_dir(
        self,
        source_dir: Path,
        remote_dest: str,
        policy: ConflictPolicy,
        *,
        dry_run: bool = False,
        exclude: Sequence[str] = (),
        jobs: int = 1,
        name_cache: _RemoteNameCache | None = None,
        on_file_progress: FileProgressFactory | None = None,
    ) -> list[BatchItem]:
        """Recursively upload *source_dir* under *remote_dest*."""
        slots = self._prepare_upload_dir(source_dir, remote_dest, dry_run=dry_run, exclude=exclude)
        items: list[BatchItem] = []
        for slot in slots:
            if isinstance(slot, BatchItem):
                items.append(slot)
            else:
                file_path, target_remote, fid = slot
                items.append(
                    self._upload_one(
                        file_path,
                        target_remote,
                        fid,
                        policy,
                        dry_run=dry_run,
                        name_cache=name_cache,
                        on_file_progress=on_file_progress,
                    )
                )
        return items

    def _upload_one(
        self,
        source: Path,
        remote_dest: str,
        folder_id: str | None,
        policy: ConflictPolicy,
        *,
        dry_run: bool = False,
        name_cache: _RemoteNameCache | None = None,
        on_file_progress: FileProgressFactory | None = None,
    ) -> BatchItem:
        target = str(source)
        if not source.exists():
            return BatchItem.failed(target, NotFoundError(f"no such local file: {source}"))
        try:
            file_size = source.stat().st_size
        except OSError as exc:
            return BatchItem.failed(target, UsageError(f"cannot stat local file {source}: {exc}"))
        if file_size > MAX_UPLOAD_SIZE_BYTES:
            return BatchItem.failed(
                target,
                QuotaError(
                    f"file {source.name} ({file_size} bytes) exceeds the 4 GiB O2 Cloud "
                    f"single-file upload limit ({MAX_UPLOAD_SIZE_BYTES} bytes)",
                    detail={"size": file_size, "max_bytes": MAX_UPLOAD_SIZE_BYTES},
                ),
            )
        remote_name = source.name
        reserved = False
        if name_cache is not None:
            resolved, reserved = name_cache.reserve(remote_dest, folder_id, remote_name, policy)
            if isinstance(resolved, BatchItem):
                return resolved
            remote_name = resolved
        elif policy is not ConflictPolicy.FORCE:
            remote_path = remote_join(remote_dest, remote_name)
            if self._remote_exists(remote_path):
                resolved_item = self._resolve_conflict(
                    remote_path,
                    remote_name,
                    policy,
                    exists=lambda cand: self._remote_exists(remote_join(remote_dest, cand)),
                )
                if isinstance(resolved_item, BatchItem):
                    return resolved_item
                remote_name = resolved_item
        if dry_run:
            return BatchItem.ok(
                target,
                message=f"would upload → {remote_join(remote_dest, remote_name)}",
                dry_run=True,
                bytes=file_size,
            )
        try:
            cb = on_file_progress(f"↑ {remote_name}", file_size) if on_file_progress else None
            result = self.media.upload(
                source,
                remote_name=remote_name,
                folder_id=folder_id,
                on_progress=cb,
            )
        except O2CloudError as exc:
            if reserved and name_cache is not None:
                name_cache.release(remote_dest, folder_id, remote_name)
            return BatchItem.failed(target, exc)
        except OSError as exc:
            if reserved and name_cache is not None:
                name_cache.release(remote_dest, folder_id, remote_name)
            return BatchItem.failed(target, UsageError(f"cannot read local file {source}: {exc}"))
        if result.validation_state == "rejected":
            if reserved and name_cache is not None:
                name_cache.release(remote_dest, folder_id, remote_name)
            detail_msg = result.validation_detail or "rejected"
            return BatchItem.failed(
                target,
                ServerError(
                    f"upload rejected by server validation: {detail_msg}",
                    detail={"id": result.id, "validation_state": "rejected"},
                ),
            )
        extra_detail: dict[str, Any] = {
            "id": result.id,
            "etag": result.etag,
            "validation_state": result.validation_state,
        }
        if result.validation_detail is not None:
            extra_detail["validation_detail"] = result.validation_detail
        return BatchItem.ok(
            target,
            message=f"uploaded → {remote_join(remote_dest, remote_name)}",
            **extra_detail,
        )

    def download(
        self,
        remotes: list[str],
        local_dest: Path,
        *,
        policy: ConflictPolicy,
        recursive: bool = False,
        resume: bool = False,
        dry_run: bool = False,
        exclude: Sequence[str] = (),
        jobs: int = 1,
        on_file_progress: FileProgressFactory | None = None,
    ) -> list[BatchItem]:
        """Download one or more remote files (or directories with ``recursive=True``)."""
        _validate_jobs(jobs)
        items: list[BatchItem] = []
        multi = len(remotes) > 1
        reservations = _LocalDestReservation()
        single_remotes: list[tuple[int, str]] = []
        slots: list[BatchItem | list[BatchItem] | None] = []

        for remote in remotes:
            norm = normalize_remote(remote)
            if norm == "/":
                if not recursive:
                    slots.append(
                        BatchItem.failed(
                            remote,
                            UsageError(
                                f"{remote} is a remote folder "
                                "(pass --recursive / -r to download directories)"
                            ),
                        )
                    )
                    continue
                slots.append(
                    self._download_dir(
                        norm,
                        local_dest,
                        policy,
                        multi=multi,
                        resume=resume,
                        dry_run=dry_run,
                        exclude=exclude,
                        jobs=jobs,
                        reservations=reservations,
                        on_file_progress=on_file_progress,
                    )
                )
                continue

            if recursive and self._folder_exists(norm):
                slots.append(
                    self._download_dir(
                        norm,
                        local_dest,
                        policy,
                        multi=multi,
                        resume=resume,
                        dry_run=dry_run,
                        exclude=exclude,
                        jobs=jobs,
                        reservations=reservations,
                        on_file_progress=on_file_progress,
                    )
                )
                continue

            if jobs > 1 and not dry_run:
                single_remotes.append((len(slots), remote))
                slots.append(None)
            else:
                slots.append(
                    self._download_single_checked(
                        remote,
                        local_dest,
                        policy,
                        recursive=recursive,
                        resume=resume,
                        dry_run=dry_run,
                        reservations=reservations,
                        on_file_progress=on_file_progress,
                    )
                )

        if single_remotes:
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                results = list(
                    pool.map(
                        lambda rem: self._download_single_checked(
                            rem,
                            local_dest,
                            policy,
                            recursive=recursive,
                            resume=resume,
                            dry_run=False,
                            reservations=reservations,
                            on_file_progress=on_file_progress,
                        ),
                        [rem for _, rem in single_remotes],
                    )
                )
            for (idx, _), res in zip(single_remotes, results, strict=True):
                slots[idx] = res

        for slot in slots:
            if isinstance(slot, list):
                items.extend(slot)
            elif isinstance(slot, BatchItem):
                items.append(slot)
        return items

    def _download_single_checked(
        self,
        remote: str,
        local_dest: Path,
        policy: ConflictPolicy,
        *,
        recursive: bool,
        resume: bool,
        dry_run: bool = False,
        reservations: _LocalDestReservation | None = None,
        on_file_progress: FileProgressFactory | None,
    ) -> BatchItem:
        norm = normalize_remote(remote)
        outcome = self._download_one(
            remote,
            local_dest,
            policy,
            resume=resume,
            dry_run=dry_run,
            reservations=reservations,
            on_file_progress=on_file_progress,
        )
        if (
            not recursive
            and outcome.status == "failed"
            and outcome.code == "not_found"
            and self._safe_folder_exists(norm)
        ):
            return BatchItem.failed(
                remote,
                UsageError(
                    f"{remote} is a remote folder (pass --recursive / -r to download directories)"
                ),
            )
        return outcome

    def _download_dir(
        self,
        remote_dir: str,
        local_dest: Path,
        policy: ConflictPolicy,
        *,
        multi: bool = False,
        resume: bool = False,
        dry_run: bool = False,
        exclude: Sequence[str] = (),
        jobs: int = 1,
        reservations: _LocalDestReservation | None = None,
        on_file_progress: FileProgressFactory | None = None,
    ) -> list[BatchItem]:
        """Recursively download *remote_dir* into *local_dest* preserving layout."""
        from .sync import is_excluded

        if local_dest.exists() and not local_dest.is_dir():
            return [
                BatchItem.failed(
                    remote_dir,
                    UsageError(f"destination {local_dest} is a file, not a directory"),
                )
            ]

        if remote_dir == "/":
            target_root = local_dest
        elif local_dest.exists() or multi:
            folder_name = os.path.basename(remote_basename(remote_dir))
            if folder_name in ("", ".", ".."):
                return [
                    BatchItem.failed(
                        remote_dir,
                        UsageError("refusing to write outside the destination directory"),
                    )
                ]
            target_root = local_dest / folder_name
            if classify_local_entry(target_root) in ("symlink", "reparse_point"):
                return [
                    BatchItem.failed(
                        remote_dir,
                        UsageError("refusing to write through a symlink destination directory"),
                    )
                ]
            if not target_root.resolve().is_relative_to(local_dest.resolve()):
                return [
                    BatchItem.failed(
                        remote_dir,
                        UsageError("refusing to write outside the destination directory"),
                    )
                ]
        else:
            if classify_local_entry(local_dest) in ("symlink", "reparse_point"):
                return [
                    BatchItem.failed(
                        remote_dir,
                        UsageError("refusing to write through a symlink destination directory"),
                    )
                ]
            target_root = local_dest

        try:
            entries = self.tree(remote_dir, detail=True)
        except O2CloudError as exc:
            return [BatchItem.failed(remote_dir, exc)]

        if not dry_run:
            try:
                target_root.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                return [
                    BatchItem.failed(
                        remote_dir,
                        UsageError(f"cannot create local directory {target_root}: {exc}"),
                    )
                ]

        resolved_root = target_root.resolve()
        prefix = remote_dir.rstrip("/")
        files: list[tuple[str, MediaItem]] = []
        items: list[BatchItem] = []

        for entry in entries:
            full_path = entry.path or remote_join(remote_dir, entry.name or entry.id)
            if prefix:
                if not full_path.startswith(prefix + "/"):
                    items.append(
                        BatchItem.failed(
                            full_path,
                            UsageError("refusing to write outside the destination directory"),
                        )
                    )
                    continue
                rel = full_path[len(prefix) + 1 :]
            else:
                rel = full_path.lstrip("/")
            if not rel:
                continue
            rel_parts = [p for p in rel.split("/") if p]
            if any(p in (".", "..") for p in rel_parts):
                items.append(
                    BatchItem.failed(
                        full_path,
                        UsageError("refusing to write outside the destination directory"),
                    )
                )
                continue
            if entry.mediatype == "folder":
                if exclude and is_excluded(rel + "/_", exclude):
                    continue
                raw_sub = resolved_root / Path(*rel_parts)
                if classify_local_entry(raw_sub) in ("symlink", "reparse_point"):
                    items.append(
                        BatchItem.failed(
                            full_path,
                            UsageError("refusing to write through a symlink subdirectory"),
                        )
                    )
                    continue
                sub_dir = raw_sub.resolve()
                if not sub_dir.is_relative_to(resolved_root):
                    items.append(
                        BatchItem.failed(
                            full_path,
                            UsageError("refusing to write outside the destination directory"),
                        )
                    )
                    continue
                if not dry_run:
                    try:
                        sub_dir.mkdir(parents=True, exist_ok=True)
                    except OSError as exc:
                        items.append(
                            BatchItem.failed(
                                full_path,
                                UsageError(f"cannot create local directory {sub_dir}: {exc}"),
                            )
                        )
            else:
                if exclude and is_excluded(rel, exclude):
                    continue
                files.append((full_path, entry))

        if not files and not items:
            msg = (
                f"would download empty dir → {target_root}"
                if dry_run
                else f"downloaded empty dir → {target_root}"
            )
            extra: dict[str, Any] = {"path": str(target_root)}
            if dry_run:
                extra["dry_run"] = True
            return [BatchItem.ok(remote_dir, message=msg, **extra)]

        # Preflight local filenames & detect case/Unicode collisions before writing (P0-06).
        fs_prof = resolve_fs_profile("auto", root=resolved_root)
        rel_list_for_collisions = [
            (fp[len(prefix) + 1 :] if prefix and fp.startswith(prefix + "/") else fp.lstrip("/"))
            for fp, _ in files
        ]
        fs_collisions = detect_fs_collisions(rel_list_for_collisions, profile=fs_prof)  # type: ignore[arg-type]
        colliding_rels: set[str] = {r for grp in fs_collisions.values() for r in grp}

        file_tasks: list[tuple[str, MediaItem, Path, str]] = []
        for full_path, entry in files:
            rel = (
                full_path[len(prefix) + 1 :]
                if prefix and full_path.startswith(prefix + "/")
                else full_path.lstrip("/")
            )
            rel_parts = [p for p in rel.split("/") if p]
            raw_name = entry.name or rel_parts[-1]
            safe_name = os.path.basename(raw_name)
            if safe_name in ("", ".", ".."):
                safe_name = entry.id
            parent_parts = rel_parts[:-1]
            pf = preflight_local_path(
                resolved_root,
                [*parent_parts, safe_name],
                remote_path=full_path,
                item_id=entry.id,
                profile=fs_prof,  # type: ignore[arg-type]
                auto_map=(policy is ConflictPolicy.RENAME),
            )
            if not pf.ok or pf.target_path is None:
                items.append(
                    BatchItem.failed(
                        full_path,
                        UsageError(
                            "; ".join(i.message for i in pf.issues)
                            or "refusing to write outside the destination directory"
                        ),
                    )
                )
                continue
            if rel in colliding_rels and policy is ConflictPolicy.FAIL:
                items.append(
                    BatchItem.conflict(
                        full_path,
                        reason=f"filesystem case/Unicode collision on {fs_prof} for {rel!r}",
                    )
                )
                continue
            dest = pf.target_path
            safe_name = dest.name
            if not dry_run:
                try:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    items.append(
                        BatchItem.failed(
                            full_path,
                            UsageError(f"cannot create local directory {dest.parent}: {exc}"),
                        )
                    )
                    continue
            file_tasks.append((full_path, entry, dest, safe_name))

        if jobs > 1 and not dry_run and len(file_tasks) > 1:
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                items.extend(
                    pool.map(
                        lambda task: self._download_resolved_item(
                            task[0],
                            task[1],
                            task[2],
                            task[3],
                            policy,
                            resume=resume,
                            dry_run=False,
                            reservations=reservations,
                            on_file_progress=on_file_progress,
                        ),
                        file_tasks,
                    )
                )
        else:
            for full_path, entry, dest, safe_name in file_tasks:
                items.append(
                    self._download_resolved_item(
                        full_path,
                        entry,
                        dest,
                        safe_name,
                        policy,
                        resume=resume,
                        dry_run=dry_run,
                        reservations=reservations,
                        on_file_progress=on_file_progress,
                    )
                )
        return items

    def _download_resolved_item(
        self,
        remote_label: str,
        item: MediaItem,
        dest: Path,
        name: str,
        policy: ConflictPolicy,
        *,
        resume: bool = False,
        dry_run: bool = False,
        reservations: _LocalDestReservation | None = None,
        on_file_progress: FileProgressFactory | None = None,
    ) -> BatchItem:
        detail = item
        if not detail.url and not dry_run:
            try:
                detail = self.media.get(item.id, mediatype=item.mediatype or "file")
            except O2CloudError as exc:
                return BatchItem.failed(remote_label, exc)
        if not detail.url and not dry_run:
            return BatchItem.failed(
                remote_label, ServerError("media detail returned no download url")
            )

        reserved = False
        if reservations is not None:
            resolved_dest, reserved = reservations.reserve(dest, name, policy, dry_run=dry_run)
            if isinstance(resolved_dest, BatchItem):
                return resolved_dest
            dest = resolved_dest
        elif dest.exists():
            resolved = self._resolve_conflict(
                str(dest),
                name,
                policy,
                exists=lambda cand: dest.with_name(cand).exists(),
            )
            if isinstance(resolved, BatchItem):
                return resolved
            dest = dest.with_name(resolved)
        if dry_run:
            return BatchItem.ok(
                remote_label,
                message=f"would download → {dest}",
                dry_run=True,
                path=str(dest),
                bytes=detail.size,
            )
        if detail.url is None:
            return BatchItem.failed(
                remote_label, ServerError(f"download URL missing for {remote_label}")
            )
        try:
            cb = on_file_progress(f"↓ {name}", detail.size) if on_file_progress else None
            written = self._client.stream_download_url(
                detail.url,
                dest,
                resume=resume,
                etag=detail.etag,
                item_id=detail.id,
                expected_size=detail.size,
                origin=self.config.base_url,
                on_progress=cb,
            )
        except O2CloudError as exc:
            if reserved and reservations is not None:
                reservations.release(dest)
            return BatchItem.failed(remote_label, exc)
        except OSError as exc:
            if reserved and reservations is not None:
                reservations.release(dest)
            return BatchItem.failed(
                remote_label, UsageError(f"cannot write local file {dest}: {exc}")
            )
        return BatchItem.ok(
            remote_label,
            message=f"downloaded → {dest}",
            path=str(dest),
            bytes=written,
        )

    def _safe_folder_exists(self, remote_path: str) -> bool:
        try:
            return self._folder_exists(remote_path)
        except O2CloudError:
            return False

    def _download_one(
        self,
        remote: str,
        local_dest: Path,
        policy: ConflictPolicy,
        *,
        resume: bool = False,
        dry_run: bool = False,
        reservations: _LocalDestReservation | None = None,
        on_file_progress: FileProgressFactory | None = None,
    ) -> BatchItem:
        try:
            item = self.resolver.resolve_item(remote)
            # Listings are sparse (no url/name); fetch full detail for the
            # download link. Confirmed: item.url is the direct download link.
            detail = self.media.get(item.id, mediatype=item.mediatype or "file")
        except O2CloudError as exc:
            return BatchItem.failed(remote, exc)

        if not detail.url and not dry_run:
            return BatchItem.failed(remote, ServerError("media detail returned no download url"))

        # The name comes from the SAPI response (untrusted): reduce it to a bare
        # basename so a crafted "../.." or absolute name cannot escape the
        # destination directory (M1), and confine the resolved path to local_dest.
        raw_name = detail.name or item.name or remote_basename(remote)
        name = os.path.basename(raw_name) or remote_basename(remote)
        if name in ("", ".", ".."):
            name = remote_basename(remote)
        if local_dest.is_dir():
            root = local_dest.resolve()
            pf = preflight_local_path(
                root,
                [name],
                remote_path=remote,
                item_id=detail.id,
                profile="windows_ntfs",
                auto_map=(policy is ConflictPolicy.RENAME),
            )
            if not pf.ok or pf.target_path is None:
                return BatchItem.failed(
                    remote,
                    UsageError(
                        "; ".join(i.message for i in pf.issues)
                        or "refusing to write invalid or out-of-root filename"
                    ),
                )
            dest = pf.target_path
            name = dest.name
            if classify_local_entry(dest) in ("symlink", "reparse_point"):
                return BatchItem.failed(
                    remote, UsageError("refusing to overwrite symlink destination")
                )
            if dest.resolve().parent != root:
                return BatchItem.failed(
                    remote, UsageError("refusing to write outside the destination directory")
                )
        else:
            if classify_local_entry(local_dest) in ("symlink", "reparse_point"):
                return BatchItem.failed(
                    remote, UsageError("refusing to overwrite symlink destination")
                )
            dest = local_dest
        reserved = False
        if reservations is not None:
            resolved_dest, reserved = reservations.reserve(dest, name, policy, dry_run=dry_run)
            if isinstance(resolved_dest, BatchItem):
                return resolved_dest
            dest = resolved_dest
        elif dest.exists():
            resolved = self._resolve_conflict(
                str(dest),
                name,
                policy,
                exists=lambda cand: dest.with_name(cand).exists(),
            )
            if isinstance(resolved, BatchItem):
                return resolved
            dest = dest.with_name(resolved)
        if dry_run:
            return BatchItem.ok(
                remote,
                message=f"would download → {dest}",
                dry_run=True,
                path=str(dest),
                bytes=detail.size,
            )
        if detail.url is None:
            return BatchItem.failed(remote, ServerError(f"download URL missing for {remote}"))
        try:
            cb = on_file_progress(f"↓ {name}", detail.size) if on_file_progress else None
            written = self._client.stream_download_url(
                detail.url,
                dest,
                resume=resume,
                etag=detail.etag,
                item_id=detail.id,
                expected_size=detail.size,
                origin=self.config.base_url,
                on_progress=cb,
            )
        except O2CloudError as exc:
            if reserved and reservations is not None:
                reservations.release(dest)
            return BatchItem.failed(remote, exc)
        except OSError as exc:
            if reserved and reservations is not None:
                reservations.release(dest)
            return BatchItem.failed(remote, UsageError(f"cannot write local file {dest}: {exc}"))
        return BatchItem.ok(
            remote,
            message=f"downloaded → {dest}",
            path=str(dest),
            bytes=written,
        )

    # --- conflict helpers -------------------------------------------------
    def _remote_exists(self, remote_path: str) -> bool:
        try:
            self.resolver.resolve_item(remote_path)
        except NotFoundError:
            return False
        return True

    def _folder_exists(self, remote_path: str) -> bool:
        try:
            folder_id = self.resolver.resolve_folder(remote_path)
        except NotFoundError:
            return False
        return folder_id is not None

    def _resolve_conflict(
        self,
        target: str,
        name: str,
        policy: ConflictPolicy,
        *,
        exists: Callable[[str], bool] | None = None,
    ) -> BatchItem | str:
        """Apply the conflict policy; return a terminal BatchItem or a new name."""
        if policy is ConflictPolicy.FORCE:
            return name
        if policy is ConflictPolicy.SKIP:
            return BatchItem.skipped(target, message="destination exists (--skip)")
        if policy is ConflictPolicy.RENAME:
            if exists is not None:
                return _unique_name(name, exists)
            return _suffixed(name)
        return BatchItem.conflict(
            target, message="destination exists (use --force/--skip/--rename)"
        )

    # --- single-item mutations -------------------------------------------
    def mkdir(self, remote: str, *, parents: bool = False) -> None:
        if parents:
            self.ensure_folder(remote)
            return
        norm = normalize_remote(remote)
        parent = remote_parent(norm)
        name = remote_basename(norm)
        parent_id = self.resolver.resolve_folder(parent)
        self.folders.create(name, parent_id=parent_id)

    def move(self, src: str, dst: str, *, policy: ConflictPolicy) -> str:
        """Move and/or rename a remote file, or rename a folder in place.

        Files use the confirmed ``POST /sapi/upload/<type>?action=save-metadata``
        endpoint (updating ``folderid`` and/or ``name``). Folders use
        ``POST /sapi/media/folder?action=save``. Returns ``"ok"`` or ``"skipped"``.
        """
        src_norm = normalize_remote(src)
        dst_norm = normalize_remote(dst)
        if src_norm == "/":
            raise UsageError("cannot move the root folder '/'")

        # Folder path? Only same-parent rename is supported by the observed SAPI.
        try:
            src_folder_id: str | None = self.resolver.resolve_folder(src_norm)
        except NotFoundError:
            src_folder_id = None

        if src_folder_id is not None:
            src_parent = remote_parent(src_norm)
            dst_parent = remote_parent(dst_norm)
            if src_parent != dst_parent:
                raise UsageError(
                    "moving a folder to a different parent is not supported by the "
                    "observed SAPI; only same-parent folder rename is supported "
                    "(or pass --copy-and-trash for the safe copy → verify → trash workflow)"
                )
            parent_id = self.resolver.resolve_folder(src_parent)
            target_name = remote_basename(dst_norm)
            if self._folder_exists(dst_norm):
                if dst_norm != src_norm:
                    if policy is ConflictPolicy.FAIL:
                        raise ConflictError(
                            f"destination folder exists: {dst_norm}", detail={"dst": dst_norm}
                        )
                    if policy is ConflictPolicy.SKIP:
                        return "skipped"
                    if policy is ConflictPolicy.RENAME:
                        target_name = _unique_name(
                            target_name,
                            lambda cand: self._folder_exists(remote_join(dst_parent, cand)),
                        )
            elif self._remote_exists(dst_norm):
                raise ConflictError(
                    f"destination file/folder type collision: file exists at {dst_norm}",
                    detail={"dst": dst_norm, "collision": "folder_onto_file"},
                )
            self.folders.rename(src_folder_id, target_name, parent_id=parent_id)
            return "ok"

        item = self.resolver.resolve_item(src)
        # Moving a file onto an existing folder path raises a file/folder collision.
        if self._safe_folder_exists(dst_norm):
            raise ConflictError(
                f"destination file/folder type collision: folder exists at {dst_norm} "
                f"(pass '{remote_join(dst_norm, item.name or remote_basename(src_norm))}' "
                "to move inside the folder)",
                detail={"dst": dst_norm, "collision": "file_onto_folder"},
            )
        dst_parent = remote_parent(dst_norm)
        dst_folder = self.resolver.resolve_folder(dst_parent)
        target_name = remote_basename(dst_norm)

        try:
            existing = self.resolver.resolve_item(dst_norm)
        except NotFoundError:
            existing = None
        if existing is not None and existing.id != item.id:
            if policy is ConflictPolicy.FAIL:
                raise ConflictError(f"destination exists: {dst_norm}", detail={"dst": dst_norm})
            if policy is ConflictPolicy.SKIP:
                return "skipped"
            if policy is ConflictPolicy.RENAME:
                target_name = _unique_name(
                    target_name,
                    lambda cand: self._remote_exists(remote_join(dst_parent, cand)),
                )

        src_folder = item.folder_id or self.resolver.resolve_folder(remote_parent(src_norm))
        name_changed = target_name != (item.name or remote_basename(src_norm))
        folder_changed = dst_folder != src_folder
        if not name_changed and not folder_changed:
            return "ok"

        self.media.update_metadata(
            item.id,
            mediatype=item.mediatype or "file",
            name=target_name if name_changed else None,
            folder_id=dst_folder if folder_changed else None,
        )
        return "ok"

    def download_url(self, remote: str) -> dict[str, Any]:
        """Return the self-authenticated absolute download URL for a remote file."""
        norm = normalize_remote(remote)
        if norm == "/":
            raise UsageError("'/' is a remote folder, not a file")
        try:
            item = self.resolver.resolve_item(remote)
        except NotFoundError:
            if self._safe_folder_exists(norm):
                raise UsageError(f"{remote} is a remote folder, not a file") from None
            raise
        detail = self.media.get(item.id, mediatype=item.mediatype or "file")
        if not detail.url:
            raise ServerError("media detail returned no download url")
        return {
            "id": detail.id,
            "name": detail.name or item.name,
            "size": detail.size,
            "mediatype": detail.mediatype or item.mediatype,
            "url": self._client.resolve_download_url(detail.url),
        }

    def verify(
        self,
        local: Path,
        remote: str,
        *,
        exclude: Sequence[str] = (),
        verify_content: bool = False,
        max_content_bytes: int | None = None,
    ) -> dict[str, Any]:
        """Read-only comparison of a local file or directory against *remote* (P0-04).

        Explicitly distinguishes ``verification_mode="metadata_only"`` (presence +
        byte size) from ``verification_mode="content_sha256"`` (streaming SHA-256
        content proof). Never mutates local or remote state.
        """
        from .sync import _is_internal_temp_file, file_sha256, is_excluded

        if not local.exists():
            raise NotFoundError(f"no such local path: {local}")

        mode = "content_sha256" if verify_content else "metadata_only"
        norm = normalize_remote(remote)

        def _compare_pair(
            rel_label: str, lpath: Path, lsize: int, ritem: MediaItem
        ) -> tuple[str, dict[str, Any]]:
            rsize = ritem.size
            if rsize is None:
                return "indeterminate", {
                    "path": rel_label,
                    "status": "indeterminate",
                    "reason": "remote size unavailable",
                }
            if rsize != lsize:
                return "size_mismatch", {
                    "path": rel_label,
                    "status": "size_mismatch",
                    "local_size": lsize,
                    "remote_size": rsize,
                }
            if not verify_content:
                return "metadata_match", {
                    "path": rel_label,
                    "status": "metadata_match",
                    "size": lsize,
                }
            if max_content_bytes is not None and lsize > max_content_bytes:
                return "indeterminate", {
                    "path": rel_label,
                    "status": "indeterminate",
                    "reason": f"size {lsize} exceeds --max-content-bytes={max_content_bytes}",
                }
            dl_url = ritem.url
            if not dl_url:
                try:
                    det = self.media.get(ritem.id, mediatype=ritem.mediatype or "file")
                    dl_url = det.url
                except O2CloudError as exc:
                    return "indeterminate", {
                        "path": rel_label,
                        "status": "indeterminate",
                        "reason": f"unable to fetch remote URL: {exc.message}",
                    }
            if not dl_url:
                return "indeterminate", {
                    "path": rel_label,
                    "status": "indeterminate",
                    "reason": "remote item has no download URL",
                }
            try:
                lhash = file_sha256(lpath)
                rhash, rbytes = self._client.stream_sha256_url(dl_url, max_bytes=max_content_bytes)
            except (O2CloudError, OSError) as exc:
                msg = exc.message if isinstance(exc, O2CloudError) else str(exc)
                return "indeterminate", {
                    "path": rel_label,
                    "status": "indeterminate",
                    "reason": f"content check failed: {msg}",
                }
            if lhash != rhash or lsize != rbytes:
                return "content_mismatch", {
                    "path": rel_label,
                    "status": "content_mismatch",
                    "size": lsize,
                    "local_sha256": lhash,
                    "remote_sha256": rhash,
                }
            return "content_verified", {
                "path": rel_label,
                "status": "content_verified",
                "size": lsize,
                "sha256": lhash,
            }

        local_kind = classify_local_entry(local)
        if local_kind in ("symlink", "reparse_point", "special"):
            raise UsageError(f"refusing to verify symlink or special local entry: {local}")
        if local_kind == "file":
            local_size = local.stat().st_size
            item = self.stat(remote)
            if item.mediatype == "folder":
                raise UsageError(f"{remote} is a remote folder while {local} is a file")
            kind_status, rec = _compare_pair(local.name, local, local_size, item)
            size_mismatch: list[dict[str, Any]] = []
            content_mismatch: list[dict[str, Any]] = []
            unknown: list[str] = []
            indeterminate: list[dict[str, Any]] = []
            content_verified_count = 0
            metadata_matched_count = 0
            if kind_status == "size_mismatch":
                size_mismatch.append(
                    {
                        "path": local.name,
                        "local_size": local_size,
                        "remote_size": item.size,
                    }
                )
            elif kind_status == "content_mismatch":
                content_mismatch.append(rec)
            elif kind_status == "indeterminate":
                unknown.append(local.name)
                indeterminate.append(rec)
            elif kind_status == "content_verified":
                content_verified_count = 1
            else:
                metadata_matched_count = 1
            matched = content_verified_count + metadata_matched_count
            verified = not size_mismatch and not content_mismatch and not indeterminate
            return {
                "local": str(local),
                "remote": norm,
                "kind": "file",
                "verification_mode": mode,
                "verified": verified,
                "matched": matched,
                "content_verified": content_verified_count,
                "metadata_matched": metadata_matched_count,
                "size_mismatch": size_mismatch,
                "content_mismatch": content_mismatch,
                "missing_remote": [],
                "missing_local": [],
                "unknown_size": unknown,
                "indeterminate": indeterminate,
                "items": [rec],
            }

        # Directory verification (explicit non-symlink walk using classify_local_entry).
        local_files: dict[str, tuple[Path, int]] = {}
        walk_stack: list[Path] = [local]
        while walk_stack:
            cur_dir = walk_stack.pop()
            try:
                children = sorted(cur_dir.iterdir(), key=lambda p: p.name)
            except OSError:
                continue
            for child in children:
                kind = classify_local_entry(child)
                if kind == "dir":
                    walk_stack.append(child)
                elif kind == "file":
                    rel = child.relative_to(local).as_posix()
                    if _is_internal_temp_file(rel) or (exclude and is_excluded(rel, exclude)):
                        continue
                    local_files[rel] = (child, child.stat().st_size)

        prefix = norm.rstrip("/")
        remote_items: dict[str, MediaItem] = {}
        for entry in self.tree(norm, detail=True):
            if entry.mediatype == "folder":
                continue
            full = entry.path or remote_join(norm, entry.name or entry.id)
            rel = (
                full[len(prefix) + 1 :]
                if prefix and full.startswith(prefix + "/")
                else full.lstrip("/")
            )
            if not rel or (exclude and is_excluded(rel, exclude)):
                continue
            remote_items[rel] = entry

        content_verified_count = 0
        metadata_matched_count = 0
        size_mismatch = []
        content_mismatch = []
        missing_remote: list[str] = []
        missing_local: list[str] = []
        unknown_size: list[str] = []
        indeterminate = []
        typed_items: list[dict[str, Any]] = []

        for rel in sorted(set(local_files) | set(remote_items)):
            in_l = rel in local_files
            in_r = rel in remote_items
            if in_l and not in_r:
                missing_remote.append(rel)
                typed_items.append({"path": rel, "status": "missing_remote"})
            elif in_r and not in_l:
                missing_local.append(rel)
                typed_items.append({"path": rel, "status": "missing_local"})
            else:
                lpath, lsize = local_files[rel]
                ritem = remote_items[rel]
                kind_status, rec = _compare_pair(rel, lpath, lsize, ritem)
                typed_items.append(rec)
                if kind_status == "size_mismatch":
                    size_mismatch.append(
                        {"path": rel, "local_size": lsize, "remote_size": ritem.size}
                    )
                elif kind_status == "content_mismatch":
                    content_mismatch.append(rec)
                elif kind_status == "indeterminate":
                    unknown_size.append(rel)
                    indeterminate.append(rec)
                elif kind_status == "content_verified":
                    content_verified_count += 1
                else:
                    metadata_matched_count += 1

        matched = content_verified_count + metadata_matched_count
        verified = (
            not size_mismatch
            and not content_mismatch
            and not missing_remote
            and not missing_local
            and not indeterminate
        )
        return {
            "local": str(local),
            "remote": norm,
            "kind": "directory",
            "verification_mode": mode,
            "verified": verified,
            "matched": matched,
            "content_verified": content_verified_count,
            "metadata_matched": metadata_matched_count,
            "size_mismatch": size_mismatch,
            "content_mismatch": content_mismatch,
            "missing_remote": missing_remote,
            "missing_local": missing_local,
            "unknown_size": unknown_size,
            "indeterminate": indeterminate,
            "items": typed_items,
        }

    def cat(self, remote: str, out: IO[bytes]) -> int:
        """Stream raw bytes of a single remote file to binary stream *out*."""
        norm = normalize_remote(remote)
        if norm == "/":
            raise UsageError("'/' is a remote folder, not a file")
        try:
            item = self.resolver.resolve_item(remote)
        except NotFoundError:
            if self._safe_folder_exists(norm):
                raise UsageError(f"{remote} is a remote folder, not a file") from None
            raise
        detail = self.media.get(item.id, mediatype=item.mediatype or "file")
        if not detail.url:
            raise ServerError("media detail returned no download url")
        return self._client.stream_download_to(detail.url, out)

    def copy(
        self,
        src: str,
        dst: str,
        *,
        policy: ConflictPolicy,
        recursive: bool = False,
    ) -> str:
        """Server-side copy a remote file (or folder with ``recursive=True``).

        Uses ``POST /sapi/media/file?action=copy {data:{id, parentid, name}}``.
        Returns ``"ok"`` when copied or ``"skipped"`` under ``--skip``.
        """
        src_norm = normalize_remote(src)
        dst_norm = normalize_remote(dst)
        if src_norm == "/":
            raise UsageError("cannot copy the root folder '/'")

        if recursive and self._folder_exists(src_norm):
            return self._copy_dir(src_norm, dst_norm, policy=policy)

        try:
            item = self.resolver.resolve_item(src)
        except NotFoundError:
            if not recursive and self._safe_folder_exists(src_norm):
                raise UsageError(
                    f"{src} is a remote folder (pass --recursive / -r to copy directories)"
                ) from None
            raise

        dst_parent = remote_parent(dst_norm)
        dst_folder = self.resolver.resolve_folder(dst_parent)
        src_folder = item.folder_id or self.resolver.resolve_folder(remote_parent(src_norm))
        target_name = remote_basename(dst_norm)

        try:
            existing = self.resolver.resolve_item(dst_norm)
        except NotFoundError:
            existing = None
        if existing is not None and (existing.id != item.id or src_folder == dst_folder):
            if policy is ConflictPolicy.FAIL:
                raise ConflictError(f"destination exists: {dst_norm}", detail={"dst": dst_norm})
            if policy is ConflictPolicy.SKIP:
                return "skipped"
            if policy is ConflictPolicy.RENAME:
                target_name = _unique_name(
                    target_name,
                    lambda cand: self._remote_exists(remote_join(dst_parent, cand)),
                )

        self.media.copy(item.id, folder_id=dst_folder, name=target_name)
        return "ok"

    def copy_detailed(
        self,
        src: str,
        dst: str,
        *,
        policy: ConflictPolicy = ConflictPolicy.FAIL,
        recursive: bool = True,
    ) -> list[BatchItem]:
        """Copy a file or folder tree returning typed per-item :class:`BatchItem` outcomes."""
        src_norm = normalize_remote(src)
        dst_norm = normalize_remote(dst)
        if src_norm == "/":
            raise UsageError("cannot copy the root folder '/'")

        if not (recursive and self._folder_exists(src_norm)):
            try:
                status = self.copy(src, dst, policy=policy, recursive=recursive)
                return [
                    BatchItem(
                        target=src_norm,
                        status="skipped" if status == "skipped" else "ok",
                        message=dst_norm,
                    )
                ]
            except O2CloudError as exc:
                return [
                    BatchItem(
                        target=src_norm,
                        status="conflict" if isinstance(exc, ConflictError) else "failed",
                        code=exc.code,
                        exit_code=exc.exit_code,
                        message=exc.message,
                    )
                ]

        if dst_norm == src_norm or dst_norm.startswith(src_norm + "/"):
            raise UsageError(f"cannot copy folder {src_norm} into itself ({dst_norm})")

        target_root = dst_norm
        if self._folder_exists(target_root):
            if policy is ConflictPolicy.FAIL:
                return [
                    BatchItem(
                        target=src_norm,
                        status="conflict",
                        code="conflict",
                        message=f"destination folder exists: {target_root}",
                    )
                ]
            if policy is ConflictPolicy.SKIP:
                return [BatchItem(target=src_norm, status="skipped", message=target_root)]
            if policy is ConflictPolicy.RENAME:
                parent = remote_parent(target_root)
                new_name = _unique_name(
                    remote_basename(target_root),
                    lambda cand: self._folder_exists(remote_join(parent, cand)),
                )
                target_root = remote_join(parent, new_name)

        entries, complete, issues = self.tree_with_status(src_norm, detail=True)
        if not complete:
            return [
                BatchItem(
                    target=src_norm,
                    status="failed",
                    code="server",
                    message=f"incomplete source listing: {', '.join(issues)}",
                )
            ]

        results: list[BatchItem] = []
        root_id = self.ensure_folder(target_root)
        folder_ids: dict[str, str] = {target_root: root_id}
        prefix = src_norm.rstrip("/")

        for entry in entries:
            full = entry.path or remote_join(src_norm, entry.name or entry.id)
            rel = full[len(prefix) + 1 :] if full.startswith(prefix + "/") else full.lstrip("/")
            if not rel:
                continue
            target_path = remote_join(target_root, rel)
            if entry.mediatype == "folder":
                try:
                    folder_ids[target_path] = self.ensure_folder(target_path)
                    results.append(BatchItem(target=full, status="ok", message=target_path))
                except O2CloudError as exc:
                    results.append(
                        BatchItem(
                            target=full,
                            status="failed",
                            code=exc.code,
                            exit_code=exc.exit_code,
                            message=exc.message,
                        )
                    )
                continue

            parent_dir = remote_parent(target_path)
            if parent_dir not in folder_ids:
                folder_ids[parent_dir] = self.ensure_folder(parent_dir)
            target_name = entry.name or remote_basename(target_path)
            if self._remote_exists(target_path):
                if policy is ConflictPolicy.FAIL:
                    results.append(
                        BatchItem(
                            target=full,
                            status="conflict",
                            code="conflict",
                            message=f"destination exists: {target_path}",
                        )
                    )
                    continue
                if policy is ConflictPolicy.SKIP:
                    results.append(BatchItem(target=full, status="skipped", message=target_path))
                    continue
                if policy is ConflictPolicy.RENAME:

                    def _target_exists(cand: str, *, _dir: str = parent_dir) -> bool:
                        return self._remote_exists(remote_join(_dir, cand))

                    target_name = _unique_name(target_name, _target_exists)
            try:
                self.media.copy(entry.id, folder_id=folder_ids[parent_dir], name=target_name)
                results.append(
                    BatchItem(
                        target=full, status="ok", message=remote_join(parent_dir, target_name)
                    )
                )
            except O2CloudError as exc:
                results.append(
                    BatchItem(
                        target=full,
                        status="failed",
                        code=exc.code,
                        exit_code=exc.exit_code,
                        message=exc.message,
                    )
                )
        return results

    def move_folder_safe(
        self,
        src: str,
        dst: str,
        *,
        policy: ConflictPolicy = ConflictPolicy.FAIL,
        confirm_trash_source: bool = False,
    ) -> dict[str, Any]:
        """Safe 3-step cross-parent folder move: copy -> verify -> soft-delete source (P1-04).

        If step 1 (copy) or step 2 (verify) fails for any item, the source folder is
        NEVER trashed, keeping both source and any partial destination intact and reported.
        """
        src_norm = normalize_remote(src)
        dst_norm = normalize_remote(dst)
        if not confirm_trash_source:
            raise UsageError(
                "cross-parent folder move requires explicit confirmation of the "
                "copy → verify → trash-source workflow (pass --copy-and-trash)"
            )
        src_folder_id = self.resolver.resolve_folder(src_norm)
        src_entries, src_complete, src_issues = self.tree_with_status(src_norm, detail=True)
        if not src_complete:
            raise ConflictError(
                f"refusing folder move: incomplete source listing ({', '.join(src_issues)})",
                detail={"src": src_norm, "issues": src_issues},
            )

        copy_results = self.copy_detailed(src_norm, dst_norm, policy=policy, recursive=True)
        bad = [r for r in copy_results if r.status in ("failed", "conflict")]
        if bad:
            raise ConflictError(
                f"folder copy step had {len(bad)} failure/conflict(s); source '{src_norm}' "
                "left untouched",
                detail={
                    "src": src_norm,
                    "dst": dst_norm,
                    "source_trashed": False,
                    "items": [r.to_dict() for r in copy_results],
                },
            )

        # Step 2: verify every source file exists in destination with matching byte size.
        dst_entries, dst_complete, dst_issues = self.tree_with_status(dst_norm, detail=True)
        if not dst_complete:
            raise ConflictError(
                f"verification step incomplete ({', '.join(dst_issues)}); source '{src_norm}' "
                "left untouched",
                detail={"src": src_norm, "dst": dst_norm, "source_trashed": False},
            )
        src_prefix = src_norm.rstrip("/")
        dst_prefix = dst_norm.rstrip("/")
        dst_by_rel = {
            (
                (e.path or "")[len(dst_prefix) + 1 :]
                if (e.path or "").startswith(dst_prefix + "/")
                else (e.path or "").lstrip("/")
            ): e
            for e in dst_entries
            if e.mediatype != "folder"
        }
        missing_or_mismatch: list[str] = []
        verified_files = 0
        for e in src_entries:
            if e.mediatype == "folder":
                continue
            rel = (
                (e.path or "")[len(src_prefix) + 1 :]
                if (e.path or "").startswith(src_prefix + "/")
                else (e.path or "").lstrip("/")
            )
            dst_e = dst_by_rel.get(rel)
            if dst_e is None or (
                e.size is not None and dst_e.size is not None and dst_e.size != e.size
            ):
                missing_or_mismatch.append(rel)
            else:
                verified_files += 1

        if missing_or_mismatch:
            raise ConflictError(
                f"post-copy verification failed for {len(missing_or_mismatch)} file(s); "
                f"source '{src_norm}' left untouched",
                detail={
                    "src": src_norm,
                    "dst": dst_norm,
                    "source_trashed": False,
                    "missing_or_mismatch": missing_or_mismatch,
                },
            )

        # Step 3: soft-delete (trash) original folder — recoverable via trash restore!
        self.folders.delete(src_folder_id, permanent=False)
        return {
            "moved": src_norm,
            "to": dst_norm,
            "status": "ok",
            "workflow": "copy_verify_trash",
            "verified_files": verified_files,
            "source_trashed": True,
            "source_folder_id": src_folder_id,
            "restore_hint": f"o2cloud trash restore {src_folder_id}",
            "items": [r.to_dict() for r in copy_results],
        }

    def _copy_dir(self, src_norm: str, dst_norm: str, *, policy: ConflictPolicy) -> str:
        """Recursively copy a remote folder tree to *dst_norm*."""
        if dst_norm == src_norm or dst_norm.startswith(src_norm + "/"):
            raise UsageError(f"cannot copy folder {src_norm} into itself ({dst_norm})")

        target_root = dst_norm
        if self._folder_exists(target_root):
            if policy is ConflictPolicy.FAIL:
                raise ConflictError(
                    f"destination folder exists: {target_root}", detail={"dst": target_root}
                )
            if policy is ConflictPolicy.SKIP:
                return "skipped"
            if policy is ConflictPolicy.RENAME:
                parent = remote_parent(target_root)
                new_name = _unique_name(
                    remote_basename(target_root),
                    lambda cand: self._folder_exists(remote_join(parent, cand)),
                )
                target_root = remote_join(parent, new_name)

        entries = self.tree(src_norm, detail=True)
        root_id = self.ensure_folder(target_root)
        folder_ids: dict[str, str] = {target_root: root_id}
        prefix = src_norm.rstrip("/")

        for entry in entries:
            full = entry.path or remote_join(src_norm, entry.name or entry.id)
            rel = full[len(prefix) + 1 :] if full.startswith(prefix + "/") else full.lstrip("/")
            if not rel:
                continue
            target_path = remote_join(target_root, rel)
            if entry.mediatype == "folder":
                folder_ids[target_path] = self.ensure_folder(target_path)
                continue

            parent_dir = remote_parent(target_path)
            if parent_dir not in folder_ids:
                folder_ids[parent_dir] = self.ensure_folder(parent_dir)
            target_name = entry.name or remote_basename(target_path)
            if self._remote_exists(target_path):
                if policy is ConflictPolicy.FAIL:
                    raise ConflictError(
                        f"destination exists: {target_path}", detail={"dst": target_path}
                    )
                if policy is ConflictPolicy.SKIP:
                    continue
                if policy is ConflictPolicy.RENAME:

                    def _target_exists(cand: str, *, _dir: str = parent_dir) -> bool:
                        return self._remote_exists(remote_join(_dir, cand))

                    target_name = _unique_name(target_name, _target_exists)
            self.media.copy(entry.id, folder_id=folder_ids[parent_dir], name=target_name)
        return "ok"

    def remove(self, remote: str, *, permanent: bool = False) -> None:
        """Delete a remote file or folder (soft-delete to trash by default)."""
        norm = normalize_remote(remote)
        if norm == "/":
            raise UsageError("cannot remove the root folder '/'")
        try:
            folder_id = self.resolver.resolve_folder(norm)
        except NotFoundError:
            folder_id = None
        if folder_id is not None:
            self.folders.delete(folder_id, permanent=permanent)
            return
        item = self.resolver.resolve_item(remote)
        self.media.delete(item.id, permanent=permanent, mediatype=item.mediatype or "file")

    def search(
        self,
        query: str,
        *,
        folder: str | None = None,
        mediatype: str | None = None,
        use_glob: bool = False,
        min_size: int | None = None,
        max_size: int | None = None,
    ) -> list[MediaItem]:
        if mediatype is not None and mediatype not in _VALID_MEDIA_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} (choose from: file, picture, video, audio)"
            )
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")
        folder_id = self.resolver.resolve_folder(folder) if folder is not None else None
        results = list(
            self.media.search(
                query,
                folder_id=folder_id,
                mediatype=mediatype,
                use_glob=use_glob,
            )
        )
        if min_size is not None or max_size is not None:
            results = [
                r for r in results if matches_size(r.size, min_size=min_size, max_size=max_size)
            ]
        return results

    def search_page(
        self,
        query: str,
        *,
        folder: str | None = None,
        mediatype: str | None = None,
        use_glob: bool = False,
        min_size: int | None = None,
        max_size: int | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
    ) -> PageResult[MediaItem]:
        """Paginated live search matching SQLite index cursor semantics."""
        results = self.search(
            query,
            folder=folder,
            mediatype=mediatype,
            use_glob=use_glob,
            min_size=min_size,
            max_size=max_size,
        )
        results.sort(key=lambda i: (i.path or "", i.name or "", i.id))
        norm_folder = normalize_remote(folder or "/")
        return paginate_sequence(
            results,
            limit=limit,
            cursor=cursor,
            scope=f"live:search:{norm_folder}",
            filters={
                "query": query,
                "mediatype": mediatype,
                "use_glob": use_glob,
                "min_size": min_size,
                "max_size": max_size,
            },
            coverage_state="live",
        )

    def close(self) -> None:
        self._client.close()


__all__ = ["O2CloudService", "ConflictPolicy", "compute_dedupe_report"]
