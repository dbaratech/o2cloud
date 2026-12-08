"""Remote path ↔ Funambol folder-id mapping and normalization.

The pure normalization helpers (``normalize_remote`` / ``remote_basename`` /
``remote_join``) are network-free and unit-testable. :class:`PathResolver` walks
the live folder listing to turn a normalized remote path into a concrete folder
id (``None`` = account root), and locates a media item by its remote basename.

Folder listing returns folder **names** (memo § Read endpoints), so folder-path
resolution is exact. Media listings are **sparse** (no name until a detail call),
so item-by-path resolution is best-effort and documented as such.
"""

from __future__ import annotations

import posixpath

from .api.folders import FoldersApi
from .api.media import MediaApi
from .api.models import Folder, MediaItem
from .errors import NotFoundError


def normalize_remote(path: str) -> str:
    """Normalize a remote path to an absolute, POSIX-style, collapsed form.

    ``ls foo/../bar`` → ``/bar``; trailing slashes are stripped (except root).
    Remote paths are always POSIX regardless of the host OS.
    """
    if not path or path == "/":
        return "/"
    text = path.replace("\\", "/")
    if not text.startswith("/"):
        text = "/" + text
    collapsed = posixpath.normpath(text)
    return collapsed if collapsed != "." else "/"


def remote_basename(path: str) -> str:
    """Return the final component of a normalized remote path."""
    return posixpath.basename(normalize_remote(path).rstrip("/")) or "/"


def remote_parent(path: str) -> str:
    """Return the parent of a normalized remote path (root's parent is root)."""
    norm = normalize_remote(path)
    if norm == "/":
        return "/"
    parent = posixpath.dirname(norm)
    return parent or "/"


def remote_join(base: str, *parts: str) -> str:
    """Join remote path components and normalize the result."""
    joined = posixpath.join(normalize_remote(base), *parts)
    return normalize_remote(joined)


def split_segments(path: str) -> list[str]:
    """Return the non-empty path segments of a normalized remote path."""
    norm = normalize_remote(path)
    return [s for s in norm.split("/") if s]


class PathResolver:
    """Resolve normalized remote paths to Funambol folder ids / media items."""

    def __init__(self, folders: FoldersApi, media: MediaApi) -> None:
        self._folders = folders
        self._media = media

    def resolve_folder_meta(self, path: str) -> Folder:
        """Resolve a folder path to its full :class:`Folder` metadata.

        Root (``/``) resolves via ``GET /sapi/media/folder/root?action=get``; each
        segment walks direct children via ``GET /sapi/media/folder?action=list&parentid=``.
        Raises :class:`NotFoundError` if any segment is missing.
        """
        current = self._folders.root()
        for seg in split_segments(path):
            folder = self._find_child(seg, current.id)
            if folder is None:
                raise NotFoundError(
                    f"no such remote folder: {seg!r}",
                    detail={"path": normalize_remote(path), "missing": seg},
                )
            current = folder
        return current

    def resolve_folder(self, path: str) -> str:
        """Resolve a folder path to its concrete SAPI folder id."""
        return self.resolve_folder_meta(path).id

    def _find_child(self, name: str, parent_id: str) -> Folder | None:
        for folder in self._folders.list(parent_id=parent_id):
            if folder.name == name:
                return folder
        return None

    def resolve_item(self, path: str, *, limit: int = 500) -> MediaItem:
        """Locate a media item by remote path or bare item id.

        Lists only the parent folder (``folderid=<parent_id>``) instead of scanning
        the entire account, enriches sparse items on demand for filename matching,
        and falls back to direct id lookup when a bare id is given.
        """
        norm = normalize_remote(path)
        target = remote_basename(norm)
        parent_path = remote_parent(norm)
        parent_id = self.resolve_folder(parent_path)

        items = self._media.list_all(page_size=limit, folder_id=parent_id)
        found = _match_item(items, target)
        if found is not None:
            return found

        sparse = [it for it in items if not it.name and it.mediatype and it.id]
        if sparse:
            self._media.enrich(sparse, only_missing_name=True)
            found = _match_item(sparse, target)
            if found is not None:
                return found

        # Bare numeric id fallback (e.g. `o2cloud stat 1234567890` for a nested item).
        if "/" not in path and target.isdigit():
            for mtype in ("file", "picture", "video", "audio"):
                hits = self._media.get_many([target], mediatype=mtype)
                for hit in hits:
                    if hit.id == target:
                        return hit

        raise NotFoundError(
            f"no such remote item: {target!r}",
            detail={"path": norm},
        )


def _match_item(items: list[MediaItem], target: str) -> MediaItem | None:
    for item in items:
        if item.name == target or item.id == target:
            return item
        if item.path and remote_basename(item.path) == target:
            return item
    return None


__all__ = [
    "normalize_remote",
    "remote_basename",
    "remote_parent",
    "remote_join",
    "split_segments",
    "PathResolver",
]
