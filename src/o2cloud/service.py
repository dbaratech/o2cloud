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
from collections.abc import Callable
from pathlib import Path

from .api.auth import AuthApi
from .api.client import SapiClient
from .api.folders import FoldersApi
from .api.media import MediaApi
from .api.models import Account, MediaItem, Plan, Quota
from .api.quota import QuotaApi
from .api.share import ShareApi
from .api.trash import TrashApi
from .config import AppConfig
from .errors import ConflictError, NotFoundError, O2CloudError, ServerError, UsageError
from .logging import get_logger
from .output import BatchItem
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

    # --- listing ----------------------------------------------------------
    def list_dir(self, remote: str, *, detail: bool = True) -> list[MediaItem]:
        """List the entries of a remote folder (folders + media).

        The base media listing is *sparse* (id only, no name). With ``detail`` (the
        default) files are enriched with their name/size via a batch detail call so
        ``ls`` shows filenames; pass ``detail=False`` for the faster raw listing.
        """
        folder_id = self.resolver.resolve_folder(remote)
        # Subfolders surface as folder-typed pseudo media items so ``ls`` shows
        # a unified listing (name + kind), while files come from the media list.
        entries: list[MediaItem] = []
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
        media_items = self.media.list_all(folder_id=folder_id)
        if detail:
            self._enrich_media(media_items)
        entries.extend(media_items)
        return entries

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

    def tree(self, remote: str, *, detail: bool = True) -> list[MediaItem]:
        """Recursively list a remote folder (folders expanded depth-first).

        Tracks visited folder ids so a backend that ignores ``parent_id`` and
        returns root folders again cannot trigger infinite recursion.
        """
        out: list[MediaItem] = []
        start_id = self.resolver.resolve_folder(remote)
        visited: set[str] = {start_id} if start_id is not None else set()
        self._walk(remote, out, detail=detail, visited=visited)
        return out

    def _walk(
        self,
        remote: str,
        out: list[MediaItem],
        *,
        detail: bool = True,
        visited: set[str],
    ) -> None:
        for entry in self.list_dir(remote, detail=detail):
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
                self._walk(entry.path, out, detail=detail, visited=visited)
            else:
                out.append(entry)

    def stat(self, remote: str) -> MediaItem:
        """Return metadata for a remote file or folder."""
        norm = normalize_remote(remote)
        if norm == "/":
            root = self.folders.root()
            return MediaItem(id=root.id, name="/", mediatype="folder", date=root.date)
        try:
            folder_id = self.resolver.resolve_folder(norm)
        except NotFoundError:
            pass
        else:
            return MediaItem(id=folder_id, name=remote_basename(norm), mediatype="folder")
        item = self.resolver.resolve_item(norm)
        if item.name is None or item.size is None:
            try:
                return self.media.get(item.id, mediatype=item.mediatype or "file")
            except O2CloudError:
                return item
        return item

    # --- transfers (batch, conflict-aware) --------------------------------
    def upload(
        self,
        sources: list[Path],
        remote_dest: str,
        *,
        policy: ConflictPolicy,
        recursive: bool = False,
        on_file_progress: FileProgressFactory | None = None,
    ) -> list[BatchItem]:
        """Upload one or more local files (or directories with ``recursive=True``)."""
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

        for source in valid_sources:
            if source.is_dir():
                items.extend(
                    self._upload_dir(
                        source,
                        remote_dest,
                        policy,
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
                    on_file_progress=on_file_progress,
                )
            )
        return items

    def _upload_dir(
        self,
        source_dir: Path,
        remote_dest: str,
        policy: ConflictPolicy,
        *,
        on_file_progress: FileProgressFactory | None = None,
    ) -> list[BatchItem]:
        """Recursively upload *source_dir* under *remote_dest*."""
        root_remote = remote_join(remote_dest, source_dir.name)
        try:
            root_folder_id = self.ensure_folder(root_remote)
        except O2CloudError as exc:
            return [BatchItem.failed(str(source_dir), exc)]

        files = [p for p in sorted(source_dir.rglob("*")) if p.is_file()]
        if not files:
            return [BatchItem.ok(str(source_dir), message=f"created empty dir → {root_remote}")]

        folder_cache: dict[str, str | None] = {root_remote: root_folder_id}
        items: list[BatchItem] = []
        for file_path in files:
            rel_parent = file_path.relative_to(source_dir).parent.as_posix()
            target_remote = (
                remote_join(root_remote, rel_parent) if rel_parent != "." else root_remote
            )
            if target_remote not in folder_cache:
                try:
                    folder_cache[target_remote] = self.ensure_folder(target_remote)
                except O2CloudError as exc:
                    items.append(BatchItem.failed(str(file_path), exc))
                    continue
            items.append(
                self._upload_one(
                    file_path,
                    target_remote,
                    folder_cache[target_remote],
                    policy,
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
        on_file_progress: FileProgressFactory | None = None,
    ) -> BatchItem:
        target = str(source)
        if not source.exists():
            return BatchItem.failed(target, NotFoundError(f"no such local file: {source}"))
        remote_name = source.name
        remote_path = remote_join(remote_dest, remote_name)
        exists = self._remote_exists(remote_path)
        if exists:
            resolved = self._resolve_conflict(
                remote_path,
                remote_name,
                policy,
                exists=lambda cand: self._remote_exists(remote_join(remote_dest, cand)),
            )
            if isinstance(resolved, BatchItem):
                return resolved
            remote_name = resolved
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
            return BatchItem.failed(target, exc)
        except OSError as exc:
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
        resume: bool = False,
        on_file_progress: FileProgressFactory | None = None,
    ) -> list[BatchItem]:
        """Download one or more remote items to a local destination."""
        items: list[BatchItem] = []
        for remote in remotes:
            items.append(
                self._download_one(
                    remote,
                    local_dest,
                    policy,
                    resume=resume,
                    on_file_progress=on_file_progress,
                )
            )
        return items

    def _download_one(
        self,
        remote: str,
        local_dest: Path,
        policy: ConflictPolicy,
        *,
        resume: bool = False,
        on_file_progress: FileProgressFactory | None = None,
    ) -> BatchItem:
        try:
            item = self.resolver.resolve_item(remote)
            # Listings are sparse (no url/name); fetch full detail for the
            # download link. Confirmed: item.url is the direct download link.
            detail = self.media.get(item.id, mediatype=item.mediatype or "file")
        except O2CloudError as exc:
            return BatchItem.failed(remote, exc)

        if not detail.url:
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
    def mkdir(self, remote: str) -> None:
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

        item = self.resolver.resolve_item(src_norm)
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

    def copy(self, src: str, dst: str, *, policy: ConflictPolicy) -> str:
        """Server-side copy a remote item into the destination folder.

        Uses ``POST /sapi/media/file?action=copy {data:{id, parentid, name}}``.
        Returns ``"ok"`` when copied or ``"skipped"`` under ``--skip``.
        """
        src_norm = normalize_remote(src)
        item = self.resolver.resolve_item(src_norm)
        dst_norm = normalize_remote(dst)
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
        item = self.resolver.resolve_item(norm)
        self.media.delete(item.id, permanent=permanent, mediatype=item.mediatype or "file")

    def search(self, query: str) -> list[MediaItem]:
        return list(self.media.search(query))

    def close(self) -> None:
        self._client.close()


__all__ = ["O2CloudService", "ConflictPolicy"]
