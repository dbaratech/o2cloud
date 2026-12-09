"""Directory sync engine — hardened three-way baseline with cross-platform locking.

Design (P0-01 & P0-02):

* **Lock before read/scan:** :class:`SyncLock` uses OS kernel advisory locks
  (``fcntl.flock`` on POSIX, ``msvcrt.locking`` on Windows) plus an in-process
  re-entrancy guard — zero ``os.kill`` signals and zero check-then-unlink races.
  :meth:`SyncEngine.run` acquires the lock *before* loading the baseline manifest
  and scanning local/remote roots so two concurrent invocations never read or
  apply the same generation.
* **Corrupt manifest quarantine:** invalid or unreadable manifests are never
  silently replaced with an empty baseline; a backup copy is saved and an
  actionable error is raised with zero local or remote mutations.
* **Local root & volume identity checks:** missing roots when a baseline exists,
  non-directory roots, or unexpected device-id changes (e.g. unmounted external
  drive) halt immediately with zero writes or deletions. Bootstrapping a new
  non-existent local destination requires explicit ``bootstrap_local=True``
  (``--create-local``).
* **Inventory completeness propagation:** pagination truncation, enrichment
  failures, missing item names, folder cycles, or ambiguous remote paths mark
  ``inventory_complete=False`` and block **all** local and remote deletions.
* **Explicit equivalence & edit-vs-delete safety:** matching byte sizes alone
  never coalesce on first sync (optional SHA-256 ``--verify-content`` or
  ``--prefer-local``/``--prefer-remote`` required). Editing one side while the
  other side deletes is always a ``conflict`` across all three directions.
* **Recoverable local deletes & batch guard:** propagated local deletions are
  moved into a per-pair recovery trash directory recorded in a JSONL journal,
  and destructive batches exceeding ``max_deletes`` require confirmation bound
  to ``plan_id``.
"""

from __future__ import annotations

import contextlib
import enum
import hashlib
import json
import os
import shutil
import sys
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .api.models import MediaItem, SyncAction, SyncPlan
from .config import DEFAULT_PROFILE, state_dir
from .errors import AuthError, ConflictError, NotFoundError, O2CloudError, UsageError
from .fs_mapping import classify_local_entry, detect_fs_collisions, resolve_fs_profile
from .logging import get_logger
from .output import matches_size
from .paths import normalize_remote, remote_join
from .progress import FileProgressFactory
from .service import O2CloudService

_log = get_logger()

MANIFEST_SCHEMA_VERSION = 2
DEFAULT_MAX_DELETES = 50


class SyncDirection(enum.Enum):
    UP = "up"
    DOWN = "down"
    TWO_WAY = "two-way"


class ConflictResolution(enum.Enum):
    NONE = "none"
    PREFER_LOCAL = "prefer-local"
    PREFER_REMOTE = "prefer-remote"


def _canonical_local_str(local_root: Path) -> str:
    try:
        return str(local_root.resolve())
    except OSError:
        return str(local_root)


def _get_device_id(path: Path) -> int | None:
    """Return the OS filesystem/volume device id (``st_dev``) for *path*, or ``None``."""
    try:
        return int(path.stat().st_dev)
    except OSError:
        return None


def manifest_path(
    local_root: Path,
    remote_root: str,
    *,
    profile: str = DEFAULT_PROFILE,
    base_url: str | None = None,
    account_id: str | None = None,
) -> Path:
    """Deterministic manifest location for a sync pair.

    Preserves the legacy ``(profile, local_root, remote_root)`` hash when
    *base_url* and *account_id* are omitted (backward-compatible), and scopes
    distinct origins/accounts separately when provided (P0-05).
    """
    norm_remote = normalize_remote(remote_root)
    canonical_local = _canonical_local_str(local_root)
    if base_url or account_id:
        origin = (base_url or "").rstrip("/").lower()
        acct = (account_id or "").strip()
        key = f"{origin}\x00{acct}\x00{canonical_local}\x00{norm_remote}".encode()
    else:
        key = f"{canonical_local}\x00{norm_remote}".encode()
    digest = hashlib.sha256(key).hexdigest()[:16]
    return state_dir(profile) / "sync" / f"{digest}.manifest.json"


def _journal_path(mpath: Path) -> Path:
    return mpath.with_suffix(mpath.suffix + ".journal.jsonl")


def _local_trash_dir(mpath: Path, run_id: str) -> Path:
    stem = mpath.name.replace(".manifest.json", "")
    return mpath.parent / "trash" / stem / run_id


# --- baseline manifest ------------------------------------------------------
@dataclass
class BaselineEntry:
    """One path's last-synced signatures + provider identity metadata."""

    local_sig: str
    remote_sig: str
    remote_id: str | None = None
    remote_size: int | None = None
    remote_date: int | None = None
    remote_mediatype: str | None = None
    content_sha256: str | None = None
    sig_version: int = MANIFEST_SCHEMA_VERSION


@dataclass
class Manifest:
    """Persisted three-way baseline (v2) with generation & canonical roots."""

    entries: dict[str, BaselineEntry] = field(default_factory=dict)
    tombstones: set[str] = field(default_factory=set)
    schema_version: int = MANIFEST_SCHEMA_VERSION
    generation: int = 0
    local_root: str | None = None
    remote_root: str | None = None
    local_device_id: int | None = None
    base_url: str | None = None
    account_id: str | None = None

    def to_json(self) -> str:
        payload: dict[str, Any] = {
            "schema_version": MANIFEST_SCHEMA_VERSION,
            "generation": self.generation,
            "local_root": self.local_root,
            "remote_root": self.remote_root,
            "local_device_id": self.local_device_id,
            "base_url": self.base_url,
            "account_id": self.account_id,
            "entries": {
                p: {
                    "local": e.local_sig,
                    "remote": e.remote_sig,
                    "remote_id": e.remote_id,
                    **({"remote_size": e.remote_size} if e.remote_size is not None else {}),
                    **({"remote_date": e.remote_date} if e.remote_date is not None else {}),
                    **(
                        {"remote_mediatype": e.remote_mediatype}
                        if e.remote_mediatype is not None
                        else {}
                    ),
                    **(
                        {"content_sha256": e.content_sha256} if e.content_sha256 is not None else {}
                    ),
                    "sig_version": e.sig_version,
                }
                for p, e in sorted(self.entries.items())
            },
            "tombstones": sorted(self.tombstones),
        }
        return json.dumps(payload, indent=2)

    @classmethod
    def from_json(cls, text: str) -> Manifest:
        raw = json.loads(text)
        if not isinstance(raw, dict):
            raise ValueError("manifest root must be a JSON object")
        raw_entries = raw.get("entries", {})
        if not isinstance(raw_entries, dict):
            raise ValueError("manifest 'entries' must be a JSON object")
        raw_tombs = raw.get("tombstones", [])
        if not isinstance(raw_tombs, list) or not all(isinstance(t, str) for t in raw_tombs):
            raise ValueError("manifest 'tombstones' must be a list of strings")

        schema_ver = raw.get("schema_version", 1)
        if not isinstance(schema_ver, int) or schema_ver < 1:
            raise ValueError("manifest 'schema_version' must be a positive integer")
        gen = raw.get("generation", 0)
        if not isinstance(gen, int) or gen < 0:
            raise ValueError("manifest 'generation' must be a non-negative integer")

        entries: dict[str, BaselineEntry] = {}
        for p, d in raw_entries.items():
            if not isinstance(p, str) or not isinstance(d, dict):
                raise ValueError(f"invalid manifest entry for {p!r}")
            local_s = d.get("local", "")
            remote_s = d.get("remote", "")
            if not isinstance(local_s, str) or not isinstance(remote_s, str):
                raise ValueError(f"invalid signature types for {p!r}")
            entries[p] = BaselineEntry(
                local_sig=local_s,
                remote_sig=remote_s,
                remote_id=str(d["remote_id"]) if d.get("remote_id") is not None else None,
                remote_size=d.get("remote_size") if isinstance(d.get("remote_size"), int) else None,
                remote_date=d.get("remote_date") if isinstance(d.get("remote_date"), int) else None,
                remote_mediatype=(
                    str(d["remote_mediatype"]) if d.get("remote_mediatype") is not None else None
                ),
                content_sha256=(
                    str(d["content_sha256"]) if d.get("content_sha256") is not None else None
                ),
                sig_version=int(d.get("sig_version", schema_ver)),
            )

        dev_id = raw.get("local_device_id")
        return cls(
            entries=entries,
            tombstones=set(raw_tombs),
            schema_version=schema_ver,
            generation=gen,
            local_root=str(raw["local_root"]) if raw.get("local_root") is not None else None,
            remote_root=str(raw["remote_root"]) if raw.get("remote_root") is not None else None,
            local_device_id=dev_id if isinstance(dev_id, int) else None,
            base_url=str(raw["base_url"]) if raw.get("base_url") is not None else None,
            account_id=str(raw["account_id"]) if raw.get("account_id") is not None else None,
        )


def _quarantine_corrupt_manifest(path: Path) -> Path | None:
    """Save a non-destructive copy of a corrupt manifest for user recovery."""
    from ._fs_private import atomic_write_private_text

    ts = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    backup = path.with_name(f"{path.name}.corrupt.{ts}.bak")
    try:
        atomic_write_private_text(backup, path.read_text(encoding="utf-8", errors="replace"))
        return backup
    except OSError:
        return None


def load_manifest(path: Path, *, quarantine_corrupt: bool = True) -> Manifest:
    """Load a manifest, returning an empty one if none exists (first run).

    Corrupt JSON, invalid structure, or unreadable files NEVER fall back to an
    empty baseline: a backup copy is saved (when *quarantine_corrupt* is True)
    and an :class:`O2CloudError` with recovery instructions is raised.
    """
    if not path.exists():
        return Manifest()
    try:
        raw_text = path.read_text(encoding="utf-8")
        return Manifest.from_json(raw_text)
    except (json.JSONDecodeError, ValueError, OSError) as exc:
        backup = _quarantine_corrupt_manifest(path) if quarantine_corrupt else None
        recovery = (
            "Inspect the backup or run 'o2cloud sync <local> <remote> --reset-baseline' "
            "after confirming local and remote state."
        )
        detail: dict[str, Any] = {
            "manifest": str(path),
            "cause": str(exc),
            "recovery": recovery,
        }
        if backup is not None:
            detail["backup"] = str(backup)
        raise O2CloudError(
            f"corrupt or unreadable sync manifest ({path}): {exc}. {recovery}",
            detail=detail,
        ) from exc


# --- signatures -------------------------------------------------------------
def local_signature(path: Path) -> str:
    """A cheap local change signature: ``size:mtime_ns``."""
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def file_sha256(path: Path, *, chunk_size: int = 65536) -> str:
    """Compute hex SHA-256 digest of a local file in bounded memory."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def remote_signature(item: MediaItem) -> str:
    """A remote change signature preserving version/modification evidence (P0-02).

    * When ``etag`` is present: ``etag:<etag>`` (opaque provider validator).
    * Otherwise when both ``size`` and ``date`` exist: ``meta:size=<size>:date=<date>``
      so a same-size modification with an updated timestamp is never masked.
    * Otherwise falls back to ``size:<size>`` or ``date:<date>``.
    """
    if item.etag:
        return f"etag:{item.etag}"
    if item.size is not None and item.date is not None:
        return f"meta:size={item.size}:date={item.date}"
    if item.size is not None:
        return f"size:{item.size}"
    return f"date:{item.date}"


# --- pure three-way diff ----------------------------------------------------
def diff(
    baseline: dict[str, BaselineEntry],
    local: dict[str, str],
    remote: dict[str, str],
    *,
    direction: SyncDirection,
    delete: bool = False,
    resolution: ConflictResolution = ConflictResolution.NONE,
    content_equal: set[str] | None = None,
    inventory_complete: bool = True,
    incomplete_reasons: Sequence[str] = (),
    ambiguous_remote: dict[str, list[str]] | None = None,
    type_collisions: set[str] | None = None,
    remote_moved_from: dict[str, tuple[str, str]] | None = None,
) -> SyncPlan:
    """Compute the three-way action plan. Pure — no I/O.

    Safety invariants (P0-02):
    * First-run same-path files NEVER coalesce on matching byte size alone; they
      coalesce only when content equivalence is proven (matching ``sha256:`` or
      membership in *content_equal*).
    * Edit vs delete is a ``conflict`` in ALL three directions unless explicitly
      resolved via ``resolution``.
    * When *inventory_complete* is ``False``, **zero** ``delete_local`` or
      ``delete_remote`` actions are emitted; any suppressed deletion becomes a
      ``conflict`` counted in ``blocked_deletes``.
    """
    actions: list[SyncAction] = []
    blocked_deletes = 0
    ambiguous = ambiguous_remote or {}
    collisions = type_collisions or set()
    moved_map = remote_moved_from or {}
    verified_equal = content_equal or set()
    reasons_list = list(incomplete_reasons)
    reason_suffix = ", ".join(reasons_list) if reasons_list else "incomplete inventory"

    paths = set(baseline) | set(local) | set(remote) | set(ambiguous) | set(collisions)
    allow_up = direction in (SyncDirection.UP, SyncDirection.TWO_WAY)
    allow_down = direction in (SyncDirection.DOWN, SyncDirection.TWO_WAY)

    for path in sorted(paths):
        if path in collisions:
            actions.append(
                SyncAction(op="conflict", path=path, reason="file/directory type collision")
            )
            continue
        if path in ambiguous:
            ids_str = ", ".join(ambiguous[path])
            actions.append(
                SyncAction(
                    op="conflict",
                    path=path,
                    reason=f"ambiguous remote path: multiple items ({ids_str})",
                )
            )
            continue

        b = baseline.get(path)
        lsig = local.get(path)
        rsig = remote.get(path)
        in_l = lsig is not None
        in_r = rsig is not None

        if b is None:
            # First encounter (no baseline for this path).
            if in_l and in_r:
                if path in verified_equal or _content_same(lsig, rsig):
                    actions.append(
                        SyncAction(
                            op="noop", path=path, reason="identical content verified (coalesce)"
                        )
                    )
                else:
                    actions.append(
                        _resolved_conflict(path, resolution, allow_up, allow_down)
                        or SyncAction(
                            op="conflict",
                            path=path,
                            reason=(
                                "indeterminate equivalence on first sync "
                                "(use --prefer-local, --prefer-remote, or --verify-content)"
                            ),
                        )
                    )
            elif in_l and allow_up:
                actions.append(SyncAction(op="upload", path=path, reason="new local"))
            elif in_r and allow_down:
                move_info = moved_map.get(path)
                reason = (
                    f"remote moved from {move_info[0]} (id={move_info[1]})"
                    if move_info
                    else "new remote"
                )
                actions.append(SyncAction(op="download", path=path, reason=reason))
            continue

        # A baseline exists.
        local_changed = in_l and b.local_sig != lsig
        remote_changed = in_r and b.remote_sig != rsig

        if in_l and in_r:
            if local_changed and remote_changed:
                actions.append(
                    _resolved_conflict(path, resolution, allow_up, allow_down)
                    or SyncAction(op="conflict", path=path, reason="both sides modified")
                )
            elif local_changed and allow_up:
                actions.append(SyncAction(op="upload", path=path, reason="local modified"))
            elif remote_changed and allow_down:
                actions.append(SyncAction(op="download", path=path, reason="remote modified"))
            else:
                actions.append(SyncAction(op="noop", path=path, reason="unchanged"))
        elif in_l and not in_r:
            # Disappeared remotely since baseline.
            if local_changed:
                # Edit vs delete: NEVER silently delete the locally modified file!
                if resolution is ConflictResolution.PREFER_LOCAL and allow_up:
                    actions.append(
                        SyncAction(
                            op="upload",
                            path=path,
                            reason="edit vs remote delete → prefer-local",
                        )
                    )
                elif (
                    resolution is ConflictResolution.PREFER_REMOTE
                    and delete
                    and allow_down
                    and inventory_complete
                ):
                    actions.append(
                        SyncAction(
                            op="delete_local",
                            path=path,
                            reason="edit vs remote delete → prefer-remote",
                        )
                    )
                else:
                    actions.append(
                        SyncAction(
                            op="conflict",
                            path=path,
                            reason="local modified while remote deleted",
                        )
                    )
            elif delete and allow_down:
                if not inventory_complete:
                    blocked_deletes += 1
                    actions.append(
                        SyncAction(
                            op="conflict",
                            path=path,
                            reason=f"deletion blocked: incomplete inventory ({reason_suffix})",
                        )
                    )
                else:
                    actions.append(
                        SyncAction(op="delete_local", path=path, reason="deleted remotely")
                    )
            else:
                actions.append(
                    SyncAction(op="noop", path=path, reason="remote deleted (no --delete)")
                )
        elif in_r and not in_l:
            # Disappeared locally since baseline.
            if remote_changed:
                # Edit vs delete: NEVER silently delete the remotely modified file!
                if resolution is ConflictResolution.PREFER_REMOTE and allow_down:
                    actions.append(
                        SyncAction(
                            op="download",
                            path=path,
                            reason="edit vs local delete → prefer-remote",
                        )
                    )
                elif (
                    resolution is ConflictResolution.PREFER_LOCAL
                    and delete
                    and allow_up
                    and inventory_complete
                ):
                    actions.append(
                        SyncAction(
                            op="delete_remote",
                            path=path,
                            reason="edit vs local delete → prefer-local",
                        )
                    )
                else:
                    actions.append(
                        SyncAction(
                            op="conflict",
                            path=path,
                            reason="remote modified while local deleted",
                        )
                    )
            elif delete and allow_up:
                if not inventory_complete:
                    blocked_deletes += 1
                    actions.append(
                        SyncAction(
                            op="conflict",
                            path=path,
                            reason=f"deletion blocked: incomplete inventory ({reason_suffix})",
                        )
                    )
                else:
                    actions.append(
                        SyncAction(op="delete_remote", path=path, reason="deleted locally")
                    )
            else:
                actions.append(
                    SyncAction(op="noop", path=path, reason="local deleted (no --delete)")
                )
        else:
            # Gone from both sides — stale baseline entry (tombstone).
            if not inventory_complete:
                actions.append(
                    SyncAction(
                        op="noop",
                        path=path,
                        reason=f"deferred cleanup: incomplete inventory ({reason_suffix})",
                    )
                )
            else:
                actions.append(SyncAction(op="noop", path=path, reason="removed both sides"))

    return SyncPlan(
        actions=actions,
        inventory_complete=inventory_complete,
        incomplete_reasons=reasons_list,
        blocked_deletes=blocked_deletes,
    )


def _content_same(a: str | None, b: str | None) -> bool:
    """Return True ONLY when both signatures carry identical cryptographic hashes."""
    if not a or not b:
        return False
    return a == b and a.startswith("sha256:")


def _resolved_conflict(
    path: str, resolution: ConflictResolution, allow_up: bool, allow_down: bool
) -> SyncAction | None:
    if resolution is ConflictResolution.PREFER_LOCAL and allow_up:
        return SyncAction(op="upload", path=path, reason="conflict → prefer-local")
    if resolution is ConflictResolution.PREFER_REMOTE and allow_down:
        return SyncAction(op="download", path=path, reason="conflict → prefer-remote")
    return None


# --- cross-platform exclusive lock (zero os.kill signals) -------------------
_PROCESS_LOCKS_GUARD = threading.Lock()
_PROCESS_HELD_LOCKS: set[Path] = set()


def _lock_fd_nonblocking(fd: int) -> None:
    """Acquire an exclusive non-blocking OS advisory lock on *fd*."""
    if sys.platform == "win32":  # pragma: no cover - Windows kernel lock
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        if os.fstat(fd).st_size == 0:
            os.write(fd, b" ")
            os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        import fcntl

        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_fd(fd: int) -> None:
    """Release an OS advisory lock on *fd*."""
    if sys.platform == "win32":  # pragma: no cover - Windows kernel lock
        import msvcrt

        with contextlib.suppress(OSError):
            os.lseek(fd, 0, os.SEEK_SET)
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        with contextlib.suppress(OSError):
            fcntl.flock(fd, fcntl.LOCK_UN)


def _probe_lock_state(lockfile: Path) -> tuple[bool, bool]:
    """Return ``(is_actively_locked, is_stale_file)`` without sending signals."""
    if not lockfile.exists():
        return False, False
    resolved = lockfile.resolve()
    with _PROCESS_LOCKS_GUARD:
        if resolved in _PROCESS_HELD_LOCKS:
            return True, False
    fd: int | None = None
    try:
        fd = os.open(lockfile, os.O_RDWR)
        _lock_fd_nonblocking(fd)
    except (BlockingIOError, PermissionError):
        return True, False
    except OSError:
        return True, False
    else:
        _unlock_fd(fd)
        return False, True
    finally:
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)


class SyncLock:
    """Cross-platform exclusive lock on a sync pair using OS advisory file locks.

    * Uses ``fcntl.flock`` on Unix and ``msvcrt.locking`` on Windows, plus an
      in-process held-set guard for threads/re-entrancy.
    * Never calls ``os.kill`` (safe on Windows & avoids PID reuse / TOCTOU races).
    * Automatically recovers orphaned lockfiles left by crashed processes because
      the OS kernel releases the advisory lock immediately on process exit.
    """

    def __init__(self, manifest: Path) -> None:
        self.lockfile = manifest.with_suffix(manifest.suffix + ".lock")
        self._fd: int | None = None
        self._resolved: Path | None = None

    def _is_stale(self) -> bool:
        active, stale = _probe_lock_state(self.lockfile)
        return stale and not active

    def __enter__(self) -> SyncLock:
        from ._fs_private import ensure_private_dir

        ensure_private_dir(self.lockfile.parent)
        resolved = self.lockfile.resolve()
        with _PROCESS_LOCKS_GUARD:
            if resolved in _PROCESS_HELD_LOCKS:
                raise O2CloudError(
                    "sync already running for this local/remote pair",
                    detail={"lockfile": str(self.lockfile)},
                )
            _PROCESS_HELD_LOCKS.add(resolved)

        fd: int | None = None
        try:
            fd = os.open(self.lockfile, os.O_CREAT | os.O_RDWR, 0o600)
            _lock_fd_nonblocking(fd)
            # Re-verify inode matches path in case a concurrent unlinker raced on POSIX.
            if os.name != "nt":
                try:
                    fd_stat = os.fstat(fd)
                    path_stat = os.stat(self.lockfile)
                    if (fd_stat.st_dev, fd_stat.st_ino) != (path_stat.st_dev, path_stat.st_ino):
                        raise BlockingIOError("lockfile inode changed during acquisition")
                except FileNotFoundError as exc:
                    raise BlockingIOError("lockfile unlinked during acquisition") from exc

            payload = json.dumps(
                {
                    "pid": os.getpid(),
                    "acquired_at": datetime.now(UTC).isoformat(),
                }
            ).encode("utf-8")
            os.lseek(fd, 0, os.SEEK_SET)
            os.ftruncate(fd, 0)
            os.write(fd, payload)
            with contextlib.suppress(OSError):
                os.fsync(fd)
            self._fd = fd
            self._resolved = resolved
            return self
        except (BlockingIOError, PermissionError, OSError) as exc:
            if fd is not None:
                _unlock_fd(fd)
                with contextlib.suppress(OSError):
                    os.close(fd)
            with _PROCESS_LOCKS_GUARD:
                _PROCESS_HELD_LOCKS.discard(resolved)
            raise O2CloudError(
                "sync already running for this local/remote pair",
                detail={"lockfile": str(self.lockfile)},
            ) from exc

    def __exit__(self, *exc: object) -> None:
        fd = self._fd
        resolved = self._resolved
        self._fd = None
        self._resolved = None
        if fd is not None:
            # Unlink only if path still points to our exact locked inode.
            if os.name != "nt":
                try:
                    fd_stat = os.fstat(fd)
                    path_stat = os.stat(self.lockfile)
                    if (fd_stat.st_dev, fd_stat.st_ino) == (path_stat.st_dev, path_stat.st_ino):
                        with contextlib.suppress(FileNotFoundError, OSError):
                            self.lockfile.unlink()
                except OSError:
                    pass
            _unlock_fd(fd)
            with contextlib.suppress(OSError):
                os.close(fd)
            if os.name == "nt":  # pragma: no cover - Windows unlink after close
                with contextlib.suppress(FileNotFoundError, OSError):
                    self.lockfile.unlink()
        if resolved is not None:
            with _PROCESS_LOCKS_GUARD:
                _PROCESS_HELD_LOCKS.discard(resolved)


# --- serialized manifest writer --------------------------------------------
class ManifestWriter:
    """Single owner that applies confirmed actions, increments generation, and persists."""

    def __init__(self, path: Path, manifest: Manifest) -> None:
        self._path = path
        self._manifest = manifest
        self._lock = threading.Lock()
        self._bumped = False

    @property
    def generation(self) -> int:
        return self._manifest.generation

    def bump_generation(self) -> int:
        """Increment manifest generation once per sync run and flush."""
        with self._lock:
            if not self._bumped:
                self._manifest.generation += 1
                self._bumped = True
                self._flush()
            return self._manifest.generation

    def append_journal(self, record: dict[str, Any]) -> None:
        """Append a structured recovery/audit entry to the sync journal."""
        from ._fs_private import append_private_line

        jpath = _journal_path(self._path)
        entry = {
            "ts": datetime.now(UTC).isoformat(),
            "generation": self._manifest.generation,
            **record,
        }
        with self._lock:
            append_private_line(jpath, json.dumps(entry, ensure_ascii=False))

    def commit(
        self,
        path: str,
        *,
        local_sig: str | None,
        remote_sig: str | None,
        remote_id: str | None = None,
        remote_size: int | None = None,
        remote_date: int | None = None,
        remote_mediatype: str | None = None,
        content_sha256: str | None = None,
    ) -> None:
        """Advance the baseline for one confirmed path and persist atomically."""
        with self._lock:
            if not self._bumped:
                self._manifest.generation += 1
                self._bumped = True
            if local_sig is None and remote_sig is None:
                self._manifest.entries.pop(path, None)
                self._manifest.tombstones.add(path)
            else:
                self._manifest.entries[path] = BaselineEntry(
                    local_sig=local_sig or "",
                    remote_sig=remote_sig or "",
                    remote_id=remote_id,
                    remote_size=remote_size,
                    remote_date=remote_date,
                    remote_mediatype=remote_mediatype,
                    content_sha256=content_sha256,
                )
                self._manifest.tombstones.discard(path)
            self._flush()

    def _flush(self) -> None:
        from ._fs_private import atomic_write_private_text

        atomic_write_private_text(self._path, self._manifest.to_json())


MAX_IGNORE_PATTERN_LEN = 256
MAX_IGNORE_PATTERNS = 500


def load_ignore_patterns(path: Path) -> list[str]:
    """Read exclude patterns from an ignore file (skipping blank lines and ``#`` comments)."""
    patterns: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if len(line) > MAX_IGNORE_PATTERN_LEN:
            raise UsageError(f"exclude pattern exceeds max length ({MAX_IGNORE_PATTERN_LEN} chars)")
        patterns.append(line)
        if len(patterns) > MAX_IGNORE_PATTERNS:
            raise UsageError(f"exclude file exceeds max pattern count ({MAX_IGNORE_PATTERNS})")
    return patterns


def _is_internal_temp_file(rel_path: str) -> bool:
    """Return True for o2cloud's own download ``.part`` / metadata sidecar files."""
    name = rel_path.rsplit("/", 1)[-1]
    return (
        (name.startswith(".o2cloud-") and name.endswith(".part"))
        or (name.startswith(".") and name.endswith(".o2cloud.part"))
        or (name.startswith(".") and name.endswith(".o2cloud.part.meta.json"))
    )


class _GlobMatcher:
    """Linear-time O(N*M) Thompson-NFA POSIX glob matcher (immune to ReDoS backtracking)."""

    __slots__ = ("_tokens",)

    def __init__(self, tokens: tuple[tuple[str, str], ...]) -> None:
        self._tokens = tokens

    def match(self, text: str) -> bool:
        tokens = self._tokens
        m = len(tokens)
        states: set[int] = set()

        def _add_closure(target: set[int], idx: int) -> None:
            while idx <= m and idx not in target:
                target.add(idx)
                if idx < m and tokens[idx][0] in ("any_dir", "any_all", "any_seg"):
                    idx += 1
                else:
                    break

        _add_closure(states, 0)
        for ch in text:
            nxt: set[int] = set()
            for idx in states:
                if idx >= m:
                    continue
                kind, val = tokens[idx]
                if kind == "any_dir":
                    _add_closure(nxt, idx)
                    if ch == "/":
                        _add_closure(nxt, idx + 1)
                elif kind == "any_all":
                    _add_closure(nxt, idx)
                elif kind == "any_seg":
                    if ch != "/":
                        _add_closure(nxt, idx)
                elif kind == "one_seg":
                    if ch != "/":
                        _add_closure(nxt, idx + 1)
                elif kind == "lit" and ch == val:
                    _add_closure(nxt, idx + 1)
            states = nxt
            if not states:
                return False
        return m in states


def _compile_glob(pattern: str) -> _GlobMatcher:
    """Compile a POSIX glob with ``**`` support into a non-backtracking NFA matcher."""
    if len(pattern) > MAX_IGNORE_PATTERN_LEN:
        raise UsageError(f"exclude pattern exceeds max length ({MAX_IGNORE_PATTERN_LEN} chars)")
    tokens: list[tuple[str, str]] = []
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                # Collapse runs of 2+ '*' into '**'.
                while i + 1 < n and pattern[i + 1] == "*":
                    i += 1
                if i + 1 < n and pattern[i + 1] == "/":
                    if not tokens or tokens[-1][0] != "any_dir":
                        tokens.append(("any_dir", ""))
                    i += 2
                else:
                    if not tokens or tokens[-1][0] != "any_all":
                        tokens.append(("any_all", ""))
                    i += 1
            else:
                if not tokens or tokens[-1][0] not in ("any_seg", "any_all"):
                    tokens.append(("any_seg", ""))
                i += 1
        elif ch == "?":
            tokens.append(("one_seg", ""))
            i += 1
        else:
            tokens.append(("lit", ch))
            i += 1
    return _GlobMatcher(tuple(tokens))


def is_excluded(rel_path: str, patterns: Sequence[str]) -> bool:
    """Return True if *rel_path* (POSIX relative path) matches any exclude pattern."""
    if len(patterns) > MAX_IGNORE_PATTERNS:
        raise UsageError(f"too many exclude patterns (max {MAX_IGNORE_PATTERNS})")
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm:
        return False
    segments = norm.split("/")
    for raw in patterns:
        pat = raw.strip().replace("\\", "/")
        if not pat or pat.startswith("#"):
            continue
        if len(pat) > MAX_IGNORE_PATTERN_LEN:
            raise UsageError(f"exclude pattern exceeds max length ({MAX_IGNORE_PATTERN_LEN} chars)")
        dir_only = pat.endswith("/")
        while pat.startswith("./"):
            pat = pat[2:]
        pat = pat.lstrip("/")
        if dir_only:
            pat = pat.rstrip("/")
        if not pat:
            continue
        if "/" not in pat:
            target_segments = segments[:-1] if dir_only else segments
            matcher = _compile_glob(pat)
            if any(matcher.match(seg) for seg in target_segments):
                return True
        else:
            if dir_only:
                if _compile_glob(pat + "/**").match(norm):
                    return True
            elif _compile_glob(pat).match(norm):
                return True
    return False


def sync_status(
    local_root: Path,
    remote_root: str,
    *,
    profile: str = DEFAULT_PROFILE,
    base_url: str | None = None,
    account_id: str | None = None,
) -> dict[str, object]:
    """Inspect local baseline manifest and lock state for a sync pair (no network)."""
    from .secrets import normalize_profile

    norm_profile = normalize_profile(profile)
    mpath = manifest_path(
        local_root,
        remote_root,
        profile=norm_profile,
        base_url=base_url,
        account_id=account_id,
    )
    exists = mpath.exists()
    corrupt_error: str | None = None
    manifest = Manifest()
    if exists:
        try:
            manifest = load_manifest(mpath, quarantine_corrupt=False)
        except O2CloudError as exc:
            corrupt_error = exc.message
    lock = SyncLock(mpath)
    locked, stale = _probe_lock_state(lock.lockfile)
    return {
        "profile": norm_profile,
        "local": str(local_root),
        "remote": normalize_remote(remote_root),
        "manifest": str(mpath),
        "initialized": exists,
        "corrupt": corrupt_error is not None,
        **({"corrupt_error": corrupt_error} if corrupt_error else {}),
        "schema_version": manifest.schema_version,
        "generation": manifest.generation,
        "base_url": manifest.base_url or None,
        "account_id": manifest.account_id,
        "entries": len(manifest.entries),
        "tombstones": len(manifest.tombstones),
        "locked": locked,
        "stale_lock": stale,
    }


def reset_baseline(
    local_root: Path,
    remote_root: str,
    *,
    profile: str = DEFAULT_PROFILE,
    base_url: str | None = None,
    account_id: str | None = None,
) -> dict[str, object]:
    """Delete the local sync manifest under lock without touching local or remote files."""
    from .secrets import normalize_profile

    norm_profile = normalize_profile(profile)
    mpath = manifest_path(
        local_root,
        remote_root,
        profile=norm_profile,
        base_url=base_url,
        account_id=account_id,
    )
    removed = False
    with SyncLock(mpath):
        if mpath.exists():
            mpath.unlink()
            removed = True
    return {
        "profile": norm_profile,
        "local": str(local_root),
        "remote": normalize_remote(remote_root),
        "manifest": str(mpath),
        "removed": removed,
    }


def _compute_plan_id(
    *,
    profile: str,
    local_root: Path,
    remote_root: str,
    generation: int,
    actions: Sequence[SyncAction],
) -> str:
    """Stable short plan token bound to profile, canonical roots, generation, and actions."""
    h = hashlib.sha256()
    h.update(
        f"{profile}\x00{_canonical_local_str(local_root)}\x00{remote_root}\x00{generation}\x00".encode()
    )
    for a in actions:
        h.update(f"{a.op}:{a.path}\n".encode())
    return h.hexdigest()[:12]


# --- engine -----------------------------------------------------------------
class SyncEngine:
    """Three-way directory sync over the injected service."""

    def __init__(
        self,
        service: O2CloudService,
        *,
        profile: str = DEFAULT_PROFILE,
        account_id: str | None = None,
    ) -> None:
        from .secrets import normalize_profile

        self.service = service
        self.profile = normalize_profile(profile)
        self._explicit_account_id = account_id.strip() if account_id else None

    def _active_account_id(self) -> str | None:
        if self._explicit_account_id:
            return self._explicit_account_id
        from .session import load_session

        meta = load_session(self.profile)
        if meta is not None and meta.account_id:
            return meta.account_id.strip() or None
        return None

    # --- root validation --------------------------------------------------
    def _validate_local_root(
        self,
        local_root: Path,
        manifest: Manifest,
        *,
        direction: SyncDirection,
        bootstrap_local: bool = False,
        allow_volume_change: bool = False,
    ) -> int | None:
        """Verify local root type, existence, origin/account scope, and volume identity."""
        # Refuse silent cross-origin or cross-account baseline reuse on the same profile (P0-05).
        current_origin = self.service.config.base_url.rstrip("/").lower()
        if manifest.base_url:
            stored_origin = manifest.base_url.rstrip("/").lower()
            if stored_origin != current_origin:
                raise ConflictError(
                    f"sync manifest belongs to origin {manifest.base_url!r}, not "
                    f"{self.service.config.base_url!r} — use a separate --profile or "
                    "run --reset-baseline",
                    detail={
                        "stored_base_url": manifest.base_url,
                        "current_base_url": self.service.config.base_url,
                    },
                )
        current_account = self._active_account_id()
        if (
            manifest.account_id
            and current_account
            and manifest.account_id.strip() != current_account
        ):
            raise ConflictError(
                f"sync manifest belongs to account {manifest.account_id!r}, not "
                f"{current_account!r} — use a separate --profile or run --reset-baseline",
                detail={
                    "stored_account_id": manifest.account_id,
                    "current_account_id": current_account,
                },
            )
        if local_root.exists():
            if not local_root.is_dir():
                raise UsageError(
                    f"local sync root is not a directory: {local_root}",
                    detail={"local": str(local_root)},
                )
            dev_id = _get_device_id(local_root)
            if (
                manifest.entries
                and manifest.local_device_id is not None
                and dev_id is not None
                and dev_id != manifest.local_device_id
                and not allow_volume_change
            ):
                raise O2CloudError(
                    "local sync root moved to a different filesystem/volume "
                    "(possible unmounted external drive) — refusing to propagate changes. "
                    "Remount the drive or re-run with --allow-volume-change.",
                    detail={
                        "local": str(local_root),
                        "expected_device_id": manifest.local_device_id,
                        "observed_device_id": dev_id,
                    },
                )
            return dev_id

        # Local root does not exist.
        if manifest.entries:
            raise O2CloudError(
                f"local sync root does not exist ({local_root}) while a baseline with "
                f"{len(manifest.entries)} entries exists (drive unmounted or directory moved?). "
                "Refusing to run or delete remote files. Restore/remount the directory or run "
                "'o2cloud sync <local> <remote> --reset-baseline' if intentional.",
                detail={"local": str(local_root), "baseline_entries": len(manifest.entries)},
            )
        if bootstrap_local and direction in (SyncDirection.DOWN, SyncDirection.TWO_WAY):
            return None
        raise NotFoundError(
            f"local sync root does not exist: {local_root} "
            "(pass --create-local to bootstrap a new empty destination)",
            detail={"local": str(local_root)},
        )

    # --- snapshots --------------------------------------------------------
    def _scan_local(
        self,
        local_root: Path,
        *,
        exclude: Sequence[str] = (),
        min_size: int | None = None,
        max_size: int | None = None,
        skipped_out: set[str] | None = None,
        dirs_out: set[str] | None = None,
    ) -> tuple[dict[str, str], dict[str, Path]]:
        sigs: dict[str, str] = {}
        files: dict[str, Path] = {}
        if not local_root.exists():
            return sigs, files

        def _walk(cur: Path) -> None:
            for path in sorted(cur.iterdir()):
                rel = path.relative_to(local_root).as_posix()
                if _is_internal_temp_file(rel) or (exclude and is_excluded(rel, exclude)):
                    continue
                kind = classify_local_entry(path)
                if kind in ("symlink", "reparse_point", "special", "missing"):
                    _log.debug("sync: skipping %s entry %s", kind, rel)
                    continue
                if kind == "dir":
                    if dirs_out is not None:
                        dirs_out.add(rel)
                    _walk(path)
                    continue
                if kind == "file":
                    if (min_size is not None or max_size is not None) and not matches_size(
                        path.stat().st_size, min_size=min_size, max_size=max_size
                    ):
                        if skipped_out is not None:
                            skipped_out.add(rel)
                        continue
                    sigs[rel] = local_signature(path)
                    files[rel] = path

        _walk(local_root)
        return sigs, files

    def _scan_remote(
        self,
        remote_root: str,
        *,
        exclude: Sequence[str] = (),
        min_size: int | None = None,
        max_size: int | None = None,
        skipped_out: set[str] | None = None,
        dirs_out: set[str] | None = None,
        ambiguous_out: dict[str, list[str]] | None = None,
        issues_out: list[str] | None = None,
    ) -> tuple[dict[str, str], dict[str, MediaItem]]:
        sigs: dict[str, str] = {}
        items: dict[str, MediaItem] = {}
        seen_by_rel: dict[str, list[MediaItem]] = {}

        entries, complete, tree_issues = self.service.tree_with_status(remote_root)
        if issues_out is not None and not complete:
            for issue in tree_issues:
                if issue not in issues_out:
                    issues_out.append(issue)

        for item in entries:
            if (
                item.mediatype != "folder"
                and not item.name
                and issues_out is not None
                and "missing_item_name" not in issues_out
            ):
                issues_out.append("missing_item_name")
            name = item.name or item.id
            full = item.path or remote_join(remote_root, name)
            rel = _relativize(full, remote_root)
            if exclude and is_excluded(rel, exclude):
                continue
            if item.mediatype == "folder":
                if dirs_out is not None:
                    dirs_out.add(rel)
                continue
            if (min_size is not None or max_size is not None) and not matches_size(
                item.size, min_size=min_size, max_size=max_size
            ):
                if skipped_out is not None:
                    skipped_out.add(rel)
                continue
            seen_by_rel.setdefault(rel, []).append(item)

        for rel, group in seen_by_rel.items():
            if len(group) > 1:
                ids = [it.id for it in group]
                if ambiguous_out is not None:
                    ambiguous_out[rel] = ids
                if issues_out is not None and "ambiguous_paths" not in issues_out:
                    issues_out.append("ambiguous_paths")
                continue
            item = group[0]
            sigs[rel] = remote_signature(item)
            items[rel] = item
        return sigs, items

    def _compute_plan_locked(
        self,
        local_root: Path,
        remote_root: str,
        manifest: Manifest,
        *,
        direction: SyncDirection,
        delete: bool,
        resolution: ConflictResolution,
        exclude: Sequence[str],
        min_size: int | None,
        max_size: int | None,
        verify_content: bool,
        bootstrap_local: bool,
        allow_volume_change: bool,
    ) -> tuple[
        SyncPlan,
        dict[str, str],
        dict[str, str],
        dict[str, MediaItem],
        dict[str, str],
        int | None,
    ]:
        norm_remote = normalize_remote(remote_root)
        dev_id = self._validate_local_root(
            local_root,
            manifest,
            direction=direction,
            bootstrap_local=bootstrap_local,
            allow_volume_change=allow_volume_change,
        )
        size_skipped: set[str] = set()
        local_dirs: set[str] = set()
        remote_dirs: set[str] = set()
        ambiguous_remote: dict[str, list[str]] = {}
        inventory_issues: list[str] = []

        local_sigs, local_files = self._scan_local(
            local_root,
            exclude=exclude,
            min_size=min_size,
            max_size=max_size,
            skipped_out=size_skipped,
            dirs_out=local_dirs,
        )
        remote_sigs, remote_items = self._scan_remote(
            norm_remote,
            exclude=exclude,
            min_size=min_size,
            max_size=max_size,
            skipped_out=size_skipped,
            dirs_out=remote_dirs,
            ambiguous_out=ambiguous_remote,
            issues_out=inventory_issues,
        )

        # File/directory collisions and filesystem case/Unicode equivalence collisions (P0-06).
        type_collisions = (set(local_sigs) & remote_dirs) | (set(remote_sigs) & local_dirs)
        fs_prof = resolve_fs_profile("auto", root=local_root if local_root.exists() else None)
        fs_collisions = detect_fs_collisions(list(remote_sigs), profile=fs_prof)  # type: ignore[arg-type]
        for group_paths in fs_collisions.values():
            ids_for_group = [remote_items[p].id for p in group_paths if p in remote_items]
            for p in group_paths:
                ambiguous_remote[p] = ids_for_group
                remote_sigs.pop(p, None)
            if "fs_equivalence_collision" not in inventory_issues:
                inventory_issues.append("fs_equivalence_collision")

        baseline = (
            {
                p: e
                for p, e in manifest.entries.items()
                if p not in size_skipped and not (exclude and is_excluded(p, exclude))
            }
            if (exclude or size_skipped)
            else manifest.entries
        )

        # Detect remote moves by stable remote_id.
        baseline_id_to_path: dict[str, str] = {
            e.remote_id: p for p, e in baseline.items() if e.remote_id
        }
        remote_moved_from: dict[str, tuple[str, str]] = {}
        for rel, item in remote_items.items():
            old_path = baseline_id_to_path.get(item.id)
            if old_path and old_path != rel and old_path not in remote_items:
                remote_moved_from[rel] = (old_path, item.id)

        # Optional first-run content verification when both sides exist with equal size.
        content_equal: set[str] = set()
        verified_hashes: dict[str, str] = {}
        if verify_content:
            for rel in sorted(set(local_sigs) & set(remote_sigs)):
                if rel in baseline or rel in type_collisions or rel in ambiguous_remote:
                    continue
                lpath = local_files[rel]
                ritem = remote_items[rel]
                lsize = lpath.stat().st_size
                if ritem.size is not None and ritem.size != lsize:
                    continue
                try:
                    lhash = file_sha256(lpath)
                    rhash = self._remote_sha256(ritem)
                    if rhash is not None and lhash == rhash:
                        content_equal.add(rel)
                        verified_hashes[rel] = lhash
                except AuthError:
                    raise
                except (O2CloudError, OSError) as exc:
                    _log.debug("sync verify_content failed for %s: %s", rel, exc)

        inventory_complete = not inventory_issues
        computed = diff(
            baseline,
            local_sigs,
            remote_sigs,
            direction=direction,
            delete=delete,
            resolution=resolution,
            content_equal=content_equal,
            inventory_complete=inventory_complete,
            incomplete_reasons=inventory_issues,
            ambiguous_remote=ambiguous_remote,
            type_collisions=type_collisions,
            remote_moved_from=remote_moved_from,
        )
        computed.generation = manifest.generation
        computed.plan_id = _compute_plan_id(
            profile=self.profile,
            local_root=local_root,
            remote_root=norm_remote,
            generation=manifest.generation,
            actions=computed.actions,
        )
        return computed, local_sigs, remote_sigs, remote_items, verified_hashes, dev_id

    def _remote_sha256(self, item: MediaItem) -> str | None:
        """Stream a remote item's bytes to compute SHA-256 without buffering in RAM."""
        if item.url:
            digest, _ = self.service._client.stream_sha256_url(item.url)
            return digest
        detailed = self.service.media.get(item.id, mediatype=item.mediatype or "file")
        if detailed.url:
            digest, _ = self.service._client.stream_sha256_url(detailed.url)
            return digest
        return None

    # --- plan -------------------------------------------------------------
    def plan(
        self,
        local_root: Path,
        remote_root: str,
        *,
        direction: SyncDirection,
        delete: bool = False,
        resolution: ConflictResolution = ConflictResolution.NONE,
        exclude: Sequence[str] = (),
        min_size: int | None = None,
        max_size: int | None = None,
        verify_content: bool = False,
        bootstrap_local: bool = False,
        allow_volume_change: bool = False,
    ) -> SyncPlan:
        """Compute the three-way action plan without mutating disk, manifest, or remote."""
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")
        mpath = manifest_path(local_root, remote_root, profile=self.profile)
        manifest = load_manifest(mpath)
        computed, *_ = self._compute_plan_locked(
            local_root,
            remote_root,
            manifest,
            direction=direction,
            delete=delete,
            resolution=resolution,
            exclude=exclude,
            min_size=min_size,
            max_size=max_size,
            verify_content=verify_content,
            bootstrap_local=bootstrap_local,
            allow_volume_change=allow_volume_change,
        )
        return computed

    # --- run --------------------------------------------------------------
    def run(
        self,
        local_root: Path,
        remote_root: str,
        *,
        direction: SyncDirection,
        delete: bool = False,
        dry_run: bool = False,
        resolution: ConflictResolution = ConflictResolution.NONE,
        exclude: Sequence[str] = (),
        min_size: int | None = None,
        max_size: int | None = None,
        jobs: int = 1,
        on_file_progress: FileProgressFactory | None = None,
        verify_content: bool = False,
        bootstrap_local: bool = False,
        allow_volume_change: bool = False,
        max_deletes: int | None = DEFAULT_MAX_DELETES,
        confirm_deletes: str | None = None,
    ) -> SyncPlan:
        """Execute sync under exclusive lock acquired BEFORE reading baseline or scanning."""
        if jobs < 1 or jobs > 8:
            raise UsageError(f"--jobs must be between 1 and 8 (got {jobs})")
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")
        if max_deletes is not None and max_deletes < 0:
            raise UsageError("--max-deletes must be >= 0")

        norm_remote = normalize_remote(remote_root)
        mpath = manifest_path(local_root, norm_remote, profile=self.profile)

        if dry_run:
            # Preview NEVER creates a lock, NEVER creates baseline, NEVER mutates.
            manifest = load_manifest(mpath)
            computed, *_ = self._compute_plan_locked(
                local_root,
                norm_remote,
                manifest,
                direction=direction,
                delete=delete,
                resolution=resolution,
                exclude=exclude,
                min_size=min_size,
                max_size=max_size,
                verify_content=verify_content,
                bootstrap_local=bootstrap_local,
                allow_volume_change=allow_volume_change,
            )
            return computed

        # Acquire lock BEFORE loading manifest and scanning so two concurrent runs
        # can NEVER observe or apply the same baseline generation (P0-01).
        with SyncLock(mpath):
            manifest = load_manifest(mpath)
            (
                computed,
                local_sigs,
                remote_sigs,
                remote_items,
                verified_hashes,
                dev_id,
            ) = self._compute_plan_locked(
                local_root,
                norm_remote,
                manifest,
                direction=direction,
                delete=delete,
                resolution=resolution,
                exclude=exclude,
                min_size=min_size,
                max_size=max_size,
                verify_content=verify_content,
                bootstrap_local=bootstrap_local,
                allow_volume_change=allow_volume_change,
            )

            # Destructive batch guard bound to plan_id, profile, and roots (P0-01).
            delete_actions = [
                a for a in computed.actions if a.op in ("delete_local", "delete_remote")
            ]
            if (
                delete
                and max_deletes
                and len(delete_actions) > max_deletes
                and confirm_deletes != computed.plan_id
            ):
                raise ConflictError(
                    f"destructive batch guard: {len(delete_actions)} deletions exceed "
                    f"--max-deletes={max_deletes} (plan_id={computed.plan_id}). "
                    f"Re-run with --confirm-deletes {computed.plan_id} or raise --max-deletes.",
                    detail={
                        "plan_id": computed.plan_id,
                        "profile": self.profile,
                        "local": _canonical_local_str(local_root),
                        "remote": norm_remote,
                        "deletes": len(delete_actions),
                        "max_deletes": max_deletes,
                        "generation": computed.generation,
                    },
                )

            if bootstrap_local and not local_root.exists():
                local_root.mkdir(parents=True, exist_ok=True)
                dev_id = _get_device_id(local_root)

            # Record canonical roots, volume identity, origin & account in manifest metadata.
            manifest.local_root = _canonical_local_str(local_root)
            manifest.remote_root = norm_remote
            if dev_id is not None:
                manifest.local_device_id = dev_id
            manifest.base_url = self.service.config.base_url
            active_account = self._active_account_id()
            if active_account:
                manifest.account_id = active_account

            writer = ManifestWriter(mpath, manifest)
            run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ") + f"-g{manifest.generation + 1}"
            trash_dir = _local_trash_dir(mpath, run_id)
            used_trash = [False]
            executed: list[SyncAction] = []

            if jobs > 1 and len(computed.actions) > 1:
                upload_dirs = sorted(
                    {
                        remote_join(norm_remote, _dirname(a.path))
                        if _dirname(a.path)
                        else norm_remote
                        for a in computed.actions
                        if a.op == "upload"
                    }
                )
                for remote_dir in upload_dirs:
                    with contextlib.suppress(O2CloudError):
                        self.service.ensure_folder(remote_dir)

                with ThreadPoolExecutor(max_workers=jobs) as pool:
                    executed = list(
                        pool.map(
                            lambda action: self._apply(
                                action,
                                local_root,
                                norm_remote,
                                local_sigs,
                                remote_sigs,
                                remote_items,
                                writer,
                                verified_hashes=verified_hashes,
                                trash_dir=trash_dir,
                                used_trash=used_trash,
                                on_file_progress=on_file_progress,
                            ),
                            computed.actions,
                        )
                    )
            else:
                for action in computed.actions:
                    executed.append(
                        self._apply(
                            action,
                            local_root,
                            norm_remote,
                            local_sigs,
                            remote_sigs,
                            remote_items,
                            writer,
                            verified_hashes=verified_hashes,
                            trash_dir=trash_dir,
                            used_trash=used_trash,
                            on_file_progress=on_file_progress,
                        )
                    )

            return SyncPlan(
                actions=executed,
                generation=writer.generation,
                plan_id=computed.plan_id,
                inventory_complete=computed.inventory_complete,
                incomplete_reasons=computed.incomplete_reasons,
                blocked_deletes=computed.blocked_deletes,
                local_trash_dir=str(trash_dir) if used_trash[0] else None,
            )

    def _apply(
        self,
        action: SyncAction,
        local_root: Path,
        remote_root: str,
        local_sigs: dict[str, str],
        remote_sigs: dict[str, str],
        remote_items: dict[str, MediaItem],
        writer: ManifestWriter,
        *,
        verified_hashes: dict[str, str] | None = None,
        trash_dir: Path | None = None,
        used_trash: list[bool] | None = None,
        on_file_progress: FileProgressFactory | None = None,
    ) -> SyncAction:
        """Execute one action; revalidate preconditions and advance baseline only on success."""
        from .service import ConflictPolicy

        path = action.path
        _log.info("sync %s %s (%s)", action.op, path, action.reason or "")
        remote_item = remote_items.get(path)
        remote_id = remote_item.id if remote_item is not None else None
        try:
            if action.op == "upload":
                resolved_root = local_root.resolve()
                local_file = local_root / path
                cur = local_root
                for part in Path(path).parts[:-1]:
                    cur = cur / part
                    if classify_local_entry(cur) != "dir":
                        return SyncAction(
                            op="failed",
                            path=path,
                            reason="refusing to traverse symlink or non-directory ancestor",
                        )
                kind = classify_local_entry(local_file)
                if kind == "missing":
                    return SyncAction(
                        op="conflict",
                        path=path,
                        reason="local file disappeared before upload",
                    )
                if kind != "file" or not local_file.resolve().is_relative_to(resolved_root):
                    return SyncAction(
                        op="failed",
                        path=path,
                        reason="refusing to upload symlink, special entry, or out-of-root path",
                    )
                sub = _dirname(path)
                target_remote_dir = (
                    remote_join(remote_root, sub) if sub else normalize_remote(remote_root)
                )
                self.service.ensure_folder(target_remote_dir)
                batch = self.service.upload(
                    [local_file],
                    target_remote_dir,
                    policy=ConflictPolicy.FORCE,
                    on_file_progress=on_file_progress,
                )
                outcome = batch[0] if batch else None
                if outcome is None or outcome.status != "ok":
                    if outcome is not None and outcome.code == "auth":
                        raise AuthError(outcome.message or "authentication expired during upload")
                    reason = (
                        outcome.message if outcome and outcome.message else "upload did not succeed"
                    )
                    return SyncAction(op="failed", path=path, reason=reason)
                detail = outcome.detail or {}
                uploaded_id = str(detail["id"]) if detail.get("id") else remote_id
                uploaded_etag = detail.get("etag")
                new_local_sig = local_signature(local_file)
                new_size = local_file.stat().st_size
                new_remote_sig = f"etag:{uploaded_etag}" if uploaded_etag else f"size:{new_size}"
                writer.commit(
                    path,
                    local_sig=new_local_sig,
                    remote_sig=new_remote_sig,
                    remote_id=uploaded_id,
                    remote_size=new_size,
                )
            elif action.op == "download":
                from .fs_mapping import preflight_local_path

                resolved_root = local_root.resolve()
                rel_parts = [p for p in path.split("/") if p]
                pf = preflight_local_path(
                    resolved_root,
                    rel_parts,
                    remote_path=remote_join(remote_root, path),
                    item_id=remote_id,
                    profile="windows_ntfs",
                    auto_map=False,
                )
                if not pf.ok or pf.target_path is None:
                    detail_msg = "; ".join(i.message for i in pf.issues)
                    prefix_msg = (
                        "refusing to write outside sync local root"
                        if any(i.code == "traversal_segment" for i in pf.issues)
                        else "invalid local sync target filename"
                    )
                    return SyncAction(
                        op="failed",
                        path=path,
                        reason=f"{prefix_msg}: {detail_msg}" if detail_msg else prefix_msg,
                    )
                raw_target = resolved_root / Path(*rel_parts)
                cur = resolved_root
                for part in rel_parts[:-1]:
                    cur = cur / part
                    if classify_local_entry(cur) not in ("dir", "missing"):
                        return SyncAction(
                            op="failed",
                            path=path,
                            reason="refusing to traverse symlink or non-directory ancestor",
                        )
                if classify_local_entry(raw_target) in ("symlink", "reparse_point"):
                    return SyncAction(
                        op="failed",
                        path=path,
                        reason="refusing to overwrite symlink during sync download",
                    )
                target_file = raw_target.resolve()
                if not target_file.is_relative_to(resolved_root):
                    return SyncAction(
                        op="failed",
                        path=path,
                        reason="refusing to write outside sync local root",
                    )
                target_file.parent.mkdir(parents=True, exist_ok=True)
                remote_target = remote_id or remote_join(remote_root, path)
                batch = self.service.download(
                    [remote_target],
                    target_file,
                    policy=ConflictPolicy.FORCE,
                    resume=True,
                    on_file_progress=on_file_progress,
                )
                outcome = batch[0] if batch else None
                if outcome is None or outcome.status != "ok":
                    if outcome is not None and outcome.code == "auth":
                        raise AuthError(outcome.message or "authentication expired during download")
                    reason = (
                        outcome.message
                        if outcome and outcome.message
                        else "download did not succeed"
                    )
                    return SyncAction(op="failed", path=path, reason=reason)
                new_local_sig = local_signature(target_file)
                writer.commit(
                    path,
                    local_sig=new_local_sig,
                    remote_sig=remote_sigs.get(path),
                    remote_id=remote_id,
                    remote_size=remote_item.size if remote_item else None,
                    remote_date=remote_item.date if remote_item else None,
                    remote_mediatype=remote_item.mediatype if remote_item else None,
                )
            elif action.op == "delete_local":
                resolved_root = local_root.resolve()
                raw_target = resolved_root / path
                cur = resolved_root
                for part in Path(path).parts[:-1]:
                    cur = cur / part
                    if classify_local_entry(cur) not in ("dir", "missing"):
                        return SyncAction(
                            op="failed",
                            path=path,
                            reason="refusing to traverse symlink or non-directory ancestor",
                        )
                raw_kind = classify_local_entry(raw_target)
                if raw_kind not in ("file", "missing"):
                    return SyncAction(
                        op="failed",
                        path=path,
                        reason="refusing to delete symlink or non-regular local entry",
                    )
                target = raw_target.resolve()
                if not target.is_relative_to(resolved_root):
                    return SyncAction(
                        op="failed",
                        path=path,
                        reason="refusing to delete outside sync local root",
                    )
                if raw_kind == "file" and target.exists():
                    # Revalidate precondition: abort if local file changed since scan!
                    expected_sig = local_sigs.get(path)
                    if expected_sig is not None and local_signature(target) != expected_sig:
                        return SyncAction(
                            op="conflict",
                            path=path,
                            reason="local file changed since scan; deletion aborted",
                        )
                    # Move to recoverable sync trash instead of irrecoverable unlink.
                    if trash_dir is not None:
                        from ._fs_private import ensure_private_dir

                        ensure_private_dir(trash_dir.parent.parent)
                        ensure_private_dir(trash_dir.parent)
                        ensure_private_dir(trash_dir)
                        backup_dest = (trash_dir / path).resolve()
                        trash_root_resolved = trash_dir.resolve()
                        if backup_dest.is_relative_to(trash_root_resolved):
                            ensure_private_dir(backup_dest.parent)
                            shutil.move(str(target), str(backup_dest))
                            with contextlib.suppress(OSError):
                                backup_dest.chmod(0o600)
                            if used_trash is not None:
                                used_trash[0] = True
                            writer.append_journal(
                                {
                                    "op": "delete_local",
                                    "path": path,
                                    "recovery_path": str(backup_dest),
                                }
                            )
                        else:
                            target.unlink()
                    else:
                        target.unlink()
                writer.commit(path, local_sig=None, remote_sig=None)
            elif action.op == "delete_remote":
                remote_target = remote_id or remote_join(remote_root, path)
                self.service.remove(remote_target, permanent=False)
                writer.append_journal({"op": "delete_remote", "path": path, "remote_id": remote_id})
                writer.commit(path, local_sig=None, remote_sig=None)
            elif action.op == "noop":
                if action.reason in (
                    "identical (coalesce)",
                    "identical content verified (coalesce)",
                ):
                    writer.commit(
                        path,
                        local_sig=local_sigs.get(path),
                        remote_sig=remote_sigs.get(path),
                        remote_id=remote_id,
                        remote_size=remote_item.size if remote_item else None,
                        remote_date=remote_item.date if remote_item else None,
                        remote_mediatype=remote_item.mediatype if remote_item else None,
                        content_sha256=(verified_hashes or {}).get(path),
                    )
                elif action.reason == "removed both sides":
                    writer.commit(path, local_sig=None, remote_sig=None)
                return action
            elif action.op in ("conflict", "failed"):
                return action
        except AuthError:
            raise
        except (O2CloudError, OSError) as exc:
            from .logging import redact

            reason = redact(exc.message if isinstance(exc, O2CloudError) else str(exc))
            return SyncAction(op="failed", path=path, reason=reason)
        return action


def _relativize(full: str, root: str) -> str:
    root_norm = root.rstrip("/")
    if root_norm and full.startswith(root_norm + "/"):
        return full[len(root_norm) + 1 :]
    return full.lstrip("/")


def _dirname(rel: str) -> str:
    return rel.rsplit("/", 1)[0] if "/" in rel else ""


__all__ = [
    "MANIFEST_SCHEMA_VERSION",
    "DEFAULT_MAX_DELETES",
    "SyncEngine",
    "SyncDirection",
    "ConflictResolution",
    "Manifest",
    "BaselineEntry",
    "ManifestWriter",
    "SyncLock",
    "manifest_path",
    "load_manifest",
    "local_signature",
    "file_sha256",
    "remote_signature",
    "load_ignore_patterns",
    "is_excluded",
    "sync_status",
    "reset_baseline",
    "diff",
]
