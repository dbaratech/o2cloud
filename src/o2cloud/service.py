"""Service layer — orchestrates API calls into user operations.

The API client is dependency-injected so the CLI stays thin and everything is
unit-testable against mocked HTTP. Destination-conflict policy (plan § service):
non-clobbering by default — a pre-existing destination with no override flag is a
``conflict`` (exit 4); ``--force`` overwrites (ok), ``--skip`` intentionally skips
(status ``skipped``, exit 0), ``--rename`` auto-suffixes (ok).
"""

from __future__ import annotations

import enum
import os
import threading
from collections.abc import Callable, Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import IO, Any

from .api.auth import AuthApi
from .api.client import SapiClient
from .api.folders import FoldersApi
from .api.labels import LabelsApi
from .api.media import MediaApi
from .api.models import Account, DiskUsage, Label, MediaItem, Plan, Quota
from .api.quota import QuotaApi
from .api.share import ShareApi
from .api.trash import TrashApi
from .config import AppConfig
from .errors import ConflictError, NotFoundError, O2CloudError, ServerError, UsageError
from .logging import get_logger
from .output import BatchItem, matches_size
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
    return {
        "path": norm,
        "by": by,
        "keep": keep,
        "scanned_files": scanned,
        "skipped_missing_key": skipped_missing_key,
        "duplicate_groups": len(groups),
        "duplicate_files": duplicate_files,
        "wasted_bytes": wasted_bytes,
        "groups": groups,
    }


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
    ) -> dict[str, Any]:
        """Find duplicate files under *remote* and optionally move redundant copies to trash."""
        norm = normalize_remote(remote)
        entries = self.tree(norm, detail=True)
        report = compute_dedupe_report(
            entries,
            remote=norm,
            by=by,
            keep=keep,
            min_size=min_size,
            max_size=max_size,
        )
        trashed = 0
        failed: list[dict[str, str]] = []
        if trash_duplicates:
            if dry_run:
                report["dry_run"] = True
                report["would_trash"] = report["duplicate_files"]
            else:
                for group in report["groups"]:
                    for dup in group["duplicates"]:
                        try:
                            self.media.delete(
                                str(dup["id"]),
                                permanent=False,
                                mediatype=str(dup.get("mediatype") or "file"),
                            )
                            trashed += 1
                        except O2CloudError as exc:
                            failed.append({"id": str(dup["id"]), "error": exc.message})
                report["trashed"] = trashed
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
            media_items = self.media.list_all(folder_id=folder_id)
            if mediatype is not None:
                media_items = [m for m in media_items if m.mediatype == mediatype]
            if detail:
                self._enrich_media(media_items)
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

    def _enrich_media(self, items: list[MediaItem]) -> None:
        """Fill name/size/url/etag on sparse media items via batch detail."""
        self.media.enrich(items)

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
        if max_depth is not None and max_depth < 1:
            raise UsageError("--max-depth must be >= 1")
        if mediatype is not None and mediatype not in _VALID_LS_TYPES:
            raise UsageError(
                f"invalid --type value {mediatype!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        out: list[MediaItem] = []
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
        )
        if mediatype is not None and not folders_only:
            return [e for e in out if e.mediatype == mediatype]
        return out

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
    ) -> None:
        list_type = "folder" if folders_only else None
        for entry in self._list_dir_by_id(folder_id, detail=detail, mediatype=list_type):
            entry.path = remote_join(remote, entry.name or entry.id)
            if entry.mediatype == "folder":
                if entry.id in visited:
                    _log.debug(
                        "tree: skipping already-visited folder id=%s path=%s",
                        entry.id,
                        entry.path,
                    )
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
                    )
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
            assert all(isinstance(t, tuple) for t in tasks)
            with ThreadPoolExecutor(max_workers=jobs) as pool:
                results = list(pool.map(_run_upload, [t for t in tasks if isinstance(t, tuple)]))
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
    ) -> list[BatchItem | tuple[Path, str, str | None]]:
        """Ensure (or probe in dry-run) remote subdirectories and return upload slots."""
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
        for p in sorted(source_dir.rglob("*")):
            if not p.is_file():
                continue
            rel = p.relative_to(source_dir).as_posix()
            if _is_internal_temp_file(rel) or (exclude and is_excluded(rel, exclude)):
                continue
            files.append(p)

        if not files:
            msg = (
                f"would create empty dir → {root_remote}"
                if dry_run
                else f"created empty dir → {root_remote}"
            )
            detail: dict[str, Any] = {"dry_run": True} if dry_run else {}
            return [BatchItem.ok(str(source_dir), message=msg, **detail)]

        folder_cache: dict[str, str | None] = {root_remote: root_folder_id}
        slots: list[BatchItem | tuple[Path, str, str | None]] = []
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
                bytes=source.stat().st_size,
            )
        try:
            cb = (
                on_file_progress(f"↑ {remote_name}", source.stat().st_size)
                if on_file_progress
                else None
            )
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
        return BatchItem.ok(
            target,
            message=f"uploaded → {remote_join(remote_dest, remote_name)}",
            id=result.id,
            etag=result.etag,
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
        on_file_progress: FileProgressFactory | None,
    ) -> BatchItem:
        norm = normalize_remote(remote)
        outcome = self._download_one(
            remote,
            local_dest,
            policy,
            resume=resume,
            dry_run=dry_run,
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
        else:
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
                sub_dir = (resolved_root / Path(*rel_parts)).resolve()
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
            dest = (resolved_root / Path(*parent_parts) / safe_name).resolve()
            if not dest.is_relative_to(resolved_root):
                items.append(
                    BatchItem.failed(
                        full_path,
                        UsageError("refusing to write outside the destination directory"),
                    )
                )
                continue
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

        if dest.exists():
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
        assert detail.url is not None
        try:
            cb = on_file_progress(f"↓ {name}", detail.size) if on_file_progress else None
            written = self._client.stream_download_url(
                detail.url,
                dest,
                resume=resume,
                etag=detail.etag,
                on_progress=cb,
            )
        except O2CloudError as exc:
            return BatchItem.failed(remote_label, exc)
        except OSError as exc:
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
            dest = root / name
            if dest.resolve().parent != root:
                return BatchItem.failed(
                    remote, UsageError("refusing to write outside the destination directory")
                )
        else:
            dest = local_dest
        if dest.exists():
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
        assert detail.url is not None
        try:
            cb = on_file_progress(f"↓ {name}", detail.size) if on_file_progress else None
            written = self._client.stream_download_url(
                detail.url,
                dest,
                resume=resume,
                etag=detail.etag,
                on_progress=cb,
            )
        except O2CloudError as exc:
            return BatchItem.failed(remote, exc)
        except OSError as exc:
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
                    "observed SAPI; only same-parent folder rename is supported"
                )
            parent_id = self.resolver.resolve_folder(src_parent)
            target_name = remote_basename(dst_norm)
            if self._folder_exists(dst_norm):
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
            self.folders.rename(src_folder_id, target_name, parent_id=parent_id)
            return "ok"

        item = self.resolver.resolve_item(src)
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
    ) -> dict[str, Any]:
        """Read-only comparison of a local file or directory against *remote*.

        Compares presence and byte sizes (never mutates local or remote state).
        """
        from .sync import _is_internal_temp_file, is_excluded

        if not local.exists():
            raise NotFoundError(f"no such local path: {local}")

        norm = normalize_remote(remote)
        if local.is_file():
            local_size = local.stat().st_size
            item = self.stat(remote)
            if item.mediatype == "folder":
                raise UsageError(f"{remote} is a remote folder while {local} is a file")
            remote_size = item.size
            mismatch: list[dict[str, Any]] = []
            unknown: list[str] = []
            matched = 0
            if remote_size is None:
                unknown.append(local.name)
            elif remote_size != local_size:
                mismatch.append(
                    {
                        "path": local.name,
                        "local_size": local_size,
                        "remote_size": remote_size,
                    }
                )
            else:
                matched = 1
            verified = not mismatch and not unknown
            return {
                "local": str(local),
                "remote": norm,
                "kind": "file",
                "verified": verified,
                "matched": matched,
                "size_mismatch": mismatch,
                "missing_remote": [],
                "missing_local": [],
                "unknown_size": unknown,
            }

        # Directory verification.
        local_sizes: dict[str, int] = {}
        for path in sorted(local.rglob("*")):
            if path.is_file():
                rel = path.relative_to(local).as_posix()
                if _is_internal_temp_file(rel) or (exclude and is_excluded(rel, exclude)):
                    continue
                local_sizes[rel] = path.stat().st_size

        prefix = norm.rstrip("/")
        remote_sizes: dict[str, int | None] = {}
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
            remote_sizes[rel] = entry.size

        matched = 0
        size_mismatch: list[dict[str, Any]] = []
        missing_remote: list[str] = []
        missing_local: list[str] = []
        unknown_size: list[str] = []

        for rel in sorted(set(local_sizes) | set(remote_sizes)):
            in_l = rel in local_sizes
            in_r = rel in remote_sizes
            if in_l and not in_r:
                missing_remote.append(rel)
            elif in_r and not in_l:
                missing_local.append(rel)
            else:
                rsize = remote_sizes[rel]
                if rsize is None:
                    unknown_size.append(rel)
                elif rsize != local_sizes[rel]:
                    size_mismatch.append(
                        {
                            "path": rel,
                            "local_size": local_sizes[rel],
                            "remote_size": rsize,
                        }
                    )
                else:
                    matched += 1

        verified = (
            not size_mismatch and not missing_remote and not missing_local and not unknown_size
        )
        return {
            "local": str(local),
            "remote": norm,
            "kind": "directory",
            "verified": verified,
            "matched": matched,
            "size_mismatch": size_mismatch,
            "missing_remote": missing_remote,
            "missing_local": missing_local,
            "unknown_size": unknown_size,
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

    def close(self) -> None:
        self._client.close()


__all__ = ["O2CloudService", "ConflictPolicy", "compute_dedupe_report"]
