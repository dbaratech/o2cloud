"""Directory sync engine — persisted three-way baseline.

Design (plan § sync.py):

* A per-``(profile, local_root, remote_root)`` **manifest** records the last-synced
  state per path (a *local* signature + a *remote* signature + the remote id) plus
  **tombstones** for entries deleted after a prior sync. Stored under the profile
  state dir.
* Each run computes a **three-way diff** (baseline vs current-local vs
  current-remote) to distinguish *created locally* from *deleted remotely* and to
  flag **both-sides-modified conflicts** instead of guessing.
* **First run (no manifest):** union with no deletions; one-sided paths are copied;
  identical same-path objects coalesce into the baseline; differing same-path
  objects are **conflicts** (need ``--prefer-local``/``--prefer-remote``).
* **Deletion propagation** only with ``--delete`` and only for baseline-confirmed
  disappearances.
* **Manifest commit semantics:** the baseline advances **per confirmed action**
  after the mutation is verified; failed/skipped/conflict entries are never
  advanced, so an interrupted run leaves a consistent baseline and retries exactly
  the unfinished work.
* **Concurrency safety:** confirmed actions funnel to a **single serialized
  manifest writer** (atomic temp-write+rename); each sync holds an **exclusive
  lock** on the ``(profile, local_root, remote_root)`` triple so two processes
  cannot corrupt the baseline (a second invocation fails fast).

The pure :func:`diff` function operates on plain snapshots and is fully testable
without any network or filesystem.
"""

from __future__ import annotations

import contextlib
import enum
import fnmatch
import hashlib
import json
import os
import re
import threading
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

from .api.models import MediaItem, SyncAction, SyncPlan
from .config import DEFAULT_PROFILE, state_dir
from .errors import O2CloudError, UsageError
from .logging import get_logger
from .output import matches_size
from .paths import normalize_remote, remote_join
from .progress import FileProgressFactory
from .service import O2CloudService

_log = get_logger()


class SyncDirection(enum.Enum):
    UP = "up"
    DOWN = "down"
    TWO_WAY = "two-way"


class ConflictResolution(enum.Enum):
    NONE = "none"
    PREFER_LOCAL = "prefer-local"
    PREFER_REMOTE = "prefer-remote"


def manifest_path(local_root: Path, remote_root: str, *, profile: str = DEFAULT_PROFILE) -> Path:
    """Deterministic manifest location for a ``(profile, local_root, remote_root)``.

    Uses a stable hash of the local+remote roots so distinct sync pairs never share
    a baseline. Pure/testable (no I/O beyond path construction).
    """
    key = f"{local_root.resolve()}\x00{remote_root}".encode()
    digest = hashlib.sha256(key).hexdigest()[:16]
    return state_dir(profile) / "sync" / f"{digest}.manifest.json"


# --- baseline manifest ------------------------------------------------------
@dataclass
class BaselineEntry:
    """One path's last-synced signatures + remote id."""

    local_sig: str
    remote_sig: str
    remote_id: str | None = None


@dataclass
class Manifest:
    """Persisted three-way baseline: per-path entries + deletion tombstones."""

    entries: dict[str, BaselineEntry] = field(default_factory=dict)
    tombstones: set[str] = field(default_factory=set)

    def to_json(self) -> str:
        return json.dumps(
            {
                "entries": {
                    p: {"local": e.local_sig, "remote": e.remote_sig, "remote_id": e.remote_id}
                    for p, e in self.entries.items()
                },
                "tombstones": sorted(self.tombstones),
            },
            indent=2,
        )

    @classmethod
    def from_json(cls, text: str) -> Manifest:
        raw = json.loads(text)
        entries = {
            p: BaselineEntry(
                local_sig=d.get("local", ""),
                remote_sig=d.get("remote", ""),
                remote_id=d.get("remote_id"),
            )
            for p, d in raw.get("entries", {}).items()
        }
        return cls(entries=entries, tombstones=set(raw.get("tombstones", [])))


def load_manifest(path: Path) -> Manifest:
    """Load a manifest, returning an empty one if none exists (first run)."""
    if not path.exists():
        return Manifest()
    try:
        return Manifest.from_json(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return Manifest()


# --- signatures -------------------------------------------------------------
def local_signature(path: Path) -> str:
    """A cheap local change signature: ``size:mtime_ns``."""
    st = path.stat()
    return f"{st.st_size}:{st.st_mtime_ns}"


def remote_signature(item: MediaItem) -> str:
    """A remote change signature: ETag if present, else ``size`` / ``date``."""
    if item.etag:
        return f"etag:{item.etag}"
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
) -> SyncPlan:
    """Compute the three-way action plan. Pure — no I/O.

    ``local``/``remote`` map a relative path to its current signature; ``baseline``
    is the last-synced state. Returns a :class:`SyncPlan` of :class:`SyncAction`.
    """
    actions: list[SyncAction] = []
    paths = set(baseline) | set(local) | set(remote)
    allow_up = direction in (SyncDirection.UP, SyncDirection.TWO_WAY)
    allow_down = direction in (SyncDirection.DOWN, SyncDirection.TWO_WAY)

    for path in sorted(paths):
        b = baseline.get(path)
        lsig = local.get(path)
        rsig = remote.get(path)
        in_l = lsig is not None
        in_r = rsig is not None

        if b is None:
            # No baseline for this path.
            if in_l and in_r:
                if _same(lsig, rsig):
                    actions.append(SyncAction(op="noop", path=path, reason="identical (coalesce)"))
                else:
                    actions.append(
                        _resolved_conflict(path, resolution, allow_up, allow_down)
                        or SyncAction(op="conflict", path=path, reason="differs on both sides")
                    )
            elif in_l and allow_up:
                actions.append(SyncAction(op="upload", path=path, reason="new local"))
            elif in_r and allow_down:
                actions.append(SyncAction(op="download", path=path, reason="new remote"))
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
            if local_changed and allow_up:
                actions.append(SyncAction(op="upload", path=path, reason="re-created local"))
            elif delete and allow_down:
                actions.append(SyncAction(op="delete_local", path=path, reason="deleted remotely"))
            else:
                actions.append(
                    SyncAction(op="noop", path=path, reason="remote deleted (no --delete)")
                )
        elif in_r and not in_l:
            if remote_changed and allow_down:
                actions.append(SyncAction(op="download", path=path, reason="re-created remote"))
            elif delete and allow_up:
                actions.append(SyncAction(op="delete_remote", path=path, reason="deleted locally"))
            else:
                actions.append(
                    SyncAction(op="noop", path=path, reason="local deleted (no --delete)")
                )
        else:
            # Gone from both sides — the baseline entry is stale (tombstone).
            actions.append(SyncAction(op="noop", path=path, reason="removed both sides"))

    return SyncPlan(actions=actions)


def _same(a: str | None, b: str | None) -> bool:
    """Two signatures compare equal only when they encode the same content class.

    Local (``size:mtime``) and remote (``etag:`` / ``size:``) signatures are not
    directly comparable, so first-run coalescing treats a matching *size* as
    identical and everything else as differing.
    """
    if a is None or b is None:
        return False
    if a == b:
        return True
    return _size_of(a) is not None and _size_of(a) == _size_of(b)


def _size_of(sig: str) -> int | None:
    for token in sig.split(":"):
        if token.isdigit():
            return int(token)
    return None


def _resolved_conflict(
    path: str, resolution: ConflictResolution, allow_up: bool, allow_down: bool
) -> SyncAction | None:
    if resolution is ConflictResolution.PREFER_LOCAL and allow_up:
        return SyncAction(op="upload", path=path, reason="conflict → prefer-local")
    if resolution is ConflictResolution.PREFER_REMOTE and allow_down:
        return SyncAction(op="download", path=path, reason="conflict → prefer-remote")
    return None


# --- exclusive lock ---------------------------------------------------------
def _pid_is_alive(pid: int) -> bool:
    """Return True if *pid* appears to be a live process on this host."""
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


class SyncLock:
    """Exclusive lock on a sync pair via ``O_CREAT|O_EXCL`` lockfile.

    Automatically cleans up a stale lockfile if its recorded PID is no longer
    running on this machine.
    """

    def __init__(self, manifest: Path) -> None:
        self.lockfile = manifest.with_suffix(manifest.suffix + ".lock")

    def _try_acquire(self) -> int:
        return os.open(self.lockfile, os.O_CREAT | os.O_EXCL | os.O_WRONLY)

    def _is_stale(self) -> bool:
        try:
            raw = self.lockfile.read_text(encoding="utf-8").strip()
            pid = int(raw)
        except (OSError, ValueError):
            return False
        return not _pid_is_alive(pid)

    def __enter__(self) -> SyncLock:
        self.lockfile.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = self._try_acquire()
        except FileExistsError as exc:
            if self._is_stale():
                with contextlib.suppress(FileNotFoundError):
                    self.lockfile.unlink()
                try:
                    fd = self._try_acquire()
                except FileExistsError as retry_exc:
                    raise O2CloudError(
                        "sync already running for this local/remote pair",
                        detail={"lockfile": str(self.lockfile)},
                    ) from retry_exc
            else:
                raise O2CloudError(
                    "sync already running for this local/remote pair",
                    detail={"lockfile": str(self.lockfile)},
                ) from exc
        os.write(fd, str(os.getpid()).encode())
        os.close(fd)
        return self

    def __exit__(self, *exc: object) -> None:
        with contextlib.suppress(FileNotFoundError):
            self.lockfile.unlink()


# --- serialized manifest writer --------------------------------------------
class ManifestWriter:
    """Single owner that applies confirmed actions and atomically persists.

    All confirmed baseline advances funnel through :meth:`commit` under one lock,
    eliminating read-modify-write races when transfers are concurrent.
    """

    def __init__(self, path: Path, manifest: Manifest) -> None:
        self._path = path
        self._manifest = manifest
        self._lock = threading.Lock()

    def commit(
        self,
        path: str,
        *,
        local_sig: str | None,
        remote_sig: str | None,
        remote_id: str | None = None,
    ) -> None:
        """Advance the baseline for one confirmed path and persist atomically."""
        with self._lock:
            if local_sig is None and remote_sig is None:
                self._manifest.entries.pop(path, None)
                self._manifest.tombstones.add(path)
            else:
                self._manifest.entries[path] = BaselineEntry(
                    local_sig=local_sig or "",
                    remote_sig=remote_sig or "",
                    remote_id=remote_id,
                )
                self._manifest.tombstones.discard(path)
            self._flush()

    def _flush(self) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self._path.with_suffix(self._path.suffix + ".tmp")
        tmp.write_text(self._manifest.to_json(), encoding="utf-8")
        tmp.replace(self._path)


def load_ignore_patterns(path: Path) -> list[str]:
    """Read exclude patterns from an ignore file (skipping blank lines and ``#`` comments)."""
    patterns: list[str] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        patterns.append(line)
    return patterns


def _is_internal_temp_file(rel_path: str) -> bool:
    """Return True for o2cloud's own download ``.part`` sidecar/temp files."""
    name = rel_path.rsplit("/", 1)[-1]
    return (name.startswith(".o2cloud-") and name.endswith(".part")) or (
        name.startswith(".") and name.endswith(".o2cloud.part")
    )


def _compile_glob(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob with ``**`` support into an anchored regex."""
    out: list[str] = ["^"]
    i = 0
    n = len(pattern)
    while i < n:
        ch = pattern[i]
        if ch == "*":
            if i + 1 < n and pattern[i + 1] == "*":
                if i + 2 < n and pattern[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def is_excluded(rel_path: str, patterns: Sequence[str]) -> bool:
    """Return True if *rel_path* (POSIX relative path) matches any exclude pattern.

    Supports:
    * Bare name/glob patterns (no ``/``): e.g. ``*.tmp``, ``.DS_Store``, ``.git``
      — matches any path segment so ``.git`` excludes ``.git/HEAD`` and ``sub/.git/config``.
    * Trailing-slash directory patterns: e.g. ``node_modules/``, ``build/out/``
      — matches everything beneath that directory.
    * Path globs (with ``/`` and optional ``**``): e.g. ``docs/*.draft``, ``**/cache/**``.
    """
    norm = rel_path.replace("\\", "/").lstrip("/")
    if not norm:
        return False
    segments = norm.split("/")
    for raw in patterns:
        pat = raw.strip().replace("\\", "/")
        if not pat or pat.startswith("#"):
            continue
        dir_only = pat.endswith("/")
        while pat.startswith("./"):
            pat = pat[2:]
        pat = pat.lstrip("/")
        if dir_only:
            pat = pat.rstrip("/")
        if not pat:
            continue
        if "/" not in pat:
            # Directory-only bare pattern matches any parent folder segment (not the leaf file).
            target_segments = segments[:-1] if dir_only else segments
            if any(fnmatch.fnmatchcase(seg, pat) for seg in target_segments):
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
) -> dict[str, object]:
    """Inspect local baseline manifest and lock state for a sync pair (no network)."""
    mpath = manifest_path(local_root, remote_root, profile=profile)
    exists = mpath.exists()
    manifest = load_manifest(mpath) if exists else Manifest()
    lock = SyncLock(mpath)
    lock_exists = lock.lockfile.exists()
    lock_stale = lock._is_stale() if lock_exists else False
    return {
        "profile": profile,
        "local": str(local_root),
        "remote": remote_root,
        "manifest": str(mpath),
        "initialized": exists,
        "entries": len(manifest.entries),
        "tombstones": len(manifest.tombstones),
        "locked": lock_exists and not lock_stale,
        "stale_lock": lock_stale,
    }


def reset_baseline(
    local_root: Path,
    remote_root: str,
    *,
    profile: str = DEFAULT_PROFILE,
) -> dict[str, object]:
    """Delete the local sync manifest under lock without touching local or remote files."""
    mpath = manifest_path(local_root, remote_root, profile=profile)
    removed = False
    with SyncLock(mpath):
        if mpath.exists():
            mpath.unlink()
            removed = True
    return {
        "profile": profile,
        "local": str(local_root),
        "remote": remote_root,
        "manifest": str(mpath),
        "removed": removed,
    }


# --- engine -----------------------------------------------------------------
class SyncEngine:
    """Three-way directory sync over the injected service."""

    def __init__(self, service: O2CloudService, *, profile: str = DEFAULT_PROFILE) -> None:
        self.service = service
        self.profile = profile

    # --- snapshots --------------------------------------------------------
    def _scan_local(
        self,
        local_root: Path,
        *,
        exclude: Sequence[str] = (),
        min_size: int | None = None,
        max_size: int | None = None,
        skipped_out: set[str] | None = None,
    ) -> tuple[dict[str, str], dict[str, Path]]:
        sigs: dict[str, str] = {}
        files: dict[str, Path] = {}
        if not local_root.exists():
            return sigs, files
        for path in sorted(local_root.rglob("*")):
            if path.is_file():
                rel = path.relative_to(local_root).as_posix()
                if _is_internal_temp_file(rel) or (exclude and is_excluded(rel, exclude)):
                    continue
                if (min_size is not None or max_size is not None) and not matches_size(
                    path.stat().st_size, min_size=min_size, max_size=max_size
                ):
                    if skipped_out is not None:
                        skipped_out.add(rel)
                    continue
                sigs[rel] = local_signature(path)
                files[rel] = path
        return sigs, files

    def _scan_remote(
        self,
        remote_root: str,
        *,
        exclude: Sequence[str] = (),
        min_size: int | None = None,
        max_size: int | None = None,
        skipped_out: set[str] | None = None,
    ) -> tuple[dict[str, str], dict[str, MediaItem]]:
        sigs: dict[str, str] = {}
        items: dict[str, MediaItem] = {}
        for item in self.service.tree(remote_root):
            if item.mediatype == "folder":
                continue
            name = item.name or item.id
            full = item.path or remote_join(remote_root, name)
            rel = _relativize(full, remote_root)
            if exclude and is_excluded(rel, exclude):
                continue
            if (min_size is not None or max_size is not None) and not matches_size(
                item.size, min_size=min_size, max_size=max_size
            ):
                if skipped_out is not None:
                    skipped_out.add(rel)
                continue
            sigs[rel] = remote_signature(item)
            items[rel] = item
        return sigs, items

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
    ) -> SyncPlan:
        """Compute the three-way action plan (``--dry-run`` renders this)."""
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")
        manifest = load_manifest(manifest_path(local_root, remote_root, profile=self.profile))
        size_skipped: set[str] = set()
        local_sigs, _ = self._scan_local(
            local_root,
            exclude=exclude,
            min_size=min_size,
            max_size=max_size,
            skipped_out=size_skipped,
        )
        remote_sigs, _ = self._scan_remote(
            remote_root,
            exclude=exclude,
            min_size=min_size,
            max_size=max_size,
            skipped_out=size_skipped,
        )
        baseline = (
            {
                p: e
                for p, e in manifest.entries.items()
                if p not in size_skipped and not (exclude and is_excluded(p, exclude))
            }
            if (exclude or size_skipped)
            else manifest.entries
        )
        return diff(
            baseline,
            local_sigs,
            remote_sigs,
            direction=direction,
            delete=delete,
            resolution=resolution,
        )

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
    ) -> SyncPlan:
        """Execute the sync plan with per-action manifest commits under a lock."""
        if jobs < 1 or jobs > 8:
            raise UsageError(f"--jobs must be between 1 and 8 (got {jobs})")
        if min_size is not None and max_size is not None and min_size > max_size:
            raise UsageError("--min-size cannot exceed --max-size")
        mpath = manifest_path(local_root, remote_root, profile=self.profile)
        manifest = load_manifest(mpath)
        size_skipped: set[str] = set()
        local_sigs, _ = self._scan_local(
            local_root,
            exclude=exclude,
            min_size=min_size,
            max_size=max_size,
            skipped_out=size_skipped,
        )
        remote_sigs, remote_items = self._scan_remote(
            remote_root,
            exclude=exclude,
            min_size=min_size,
            max_size=max_size,
            skipped_out=size_skipped,
        )
        baseline = (
            {
                p: e
                for p, e in manifest.entries.items()
                if p not in size_skipped and not (exclude and is_excluded(p, exclude))
            }
            if (exclude or size_skipped)
            else manifest.entries
        )
        computed = diff(
            baseline,
            local_sigs,
            remote_sigs,
            direction=direction,
            delete=delete,
            resolution=resolution,
        )
        if dry_run:
            return computed

        executed: list[SyncAction] = []
        with SyncLock(mpath):
            writer = ManifestWriter(mpath, manifest)
            if jobs > 1 and len(computed.actions) > 1:
                # Pre-create required remote upload directories sequentially so sibling
                # transfers never race to create the same folder twice.
                upload_dirs = sorted(
                    {
                        remote_join(remote_root, _dirname(a.path))
                        if _dirname(a.path)
                        else normalize_remote(remote_root)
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
                                remote_root,
                                local_sigs,
                                remote_sigs,
                                remote_items,
                                writer,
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
                            remote_root,
                            local_sigs,
                            remote_sigs,
                            remote_items,
                            writer,
                            on_file_progress=on_file_progress,
                        )
                    )
        return SyncPlan(actions=executed)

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
        on_file_progress: FileProgressFactory | None = None,
    ) -> SyncAction:
        """Execute one action; advance the baseline only on confirmed success."""
        from .service import ConflictPolicy

        path = action.path
        _log.info("sync %s %s (%s)", action.op, path, action.reason or "")
        remote_item = remote_items.get(path)
        remote_id = remote_item.id if remote_item is not None else None
        try:
            if action.op == "upload":
                local_file = local_root / path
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
                    reason = (
                        outcome.message if outcome and outcome.message else "upload did not succeed"
                    )
                    return SyncAction(op="failed", path=path, reason=reason)
                detail = outcome.detail or {}
                uploaded_id = str(detail["id"]) if detail.get("id") else remote_id
                uploaded_etag = detail.get("etag")
                new_local_sig = local_signature(local_file)
                new_remote_sig = (
                    f"etag:{uploaded_etag}"
                    if uploaded_etag
                    else f"size:{local_file.stat().st_size}"
                )
                writer.commit(
                    path,
                    local_sig=new_local_sig,
                    remote_sig=new_remote_sig,
                    remote_id=uploaded_id,
                )
            elif action.op == "download":
                resolved_root = local_root.resolve()
                target_file = (resolved_root / path).resolve()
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
                )
            elif action.op == "delete_local":
                resolved_root = local_root.resolve()
                target = (resolved_root / path).resolve()
                if not target.is_relative_to(resolved_root):
                    return SyncAction(
                        op="failed",
                        path=path,
                        reason="refusing to delete outside sync local root",
                    )
                if target.exists():
                    target.unlink()
                writer.commit(path, local_sig=None, remote_sig=None)
            elif action.op == "delete_remote":
                remote_target = remote_id or remote_join(remote_root, path)
                self.service.remove(remote_target, permanent=False)
                writer.commit(path, local_sig=None, remote_sig=None)
            elif action.op == "noop":
                if action.reason == "identical (coalesce)":
                    writer.commit(
                        path,
                        local_sig=local_sigs.get(path),
                        remote_sig=remote_sigs.get(path),
                        remote_id=remote_id,
                    )
                elif action.reason == "removed both sides":
                    writer.commit(path, local_sig=None, remote_sig=None)
                return action
            elif action.op in ("conflict", "failed"):
                return action
        except (O2CloudError, OSError) as exc:
            reason = exc.message if isinstance(exc, O2CloudError) else str(exc)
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
    "remote_signature",
    "load_ignore_patterns",
    "is_excluded",
    "sync_status",
    "reset_baseline",
    "diff",
]
