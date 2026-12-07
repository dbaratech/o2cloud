"""SAPI trash resource — list / restore / empty.

Confirmed live & against the O2 Cloud web portal bundle:

* list           — ``POST /sapi/media/trash?action=get`` ``{data:{"max-page-size":200}}``
                   (cursor-paginated via ``{data:{cursor}}``) → ``data.entries[]``
* restore media  — ``POST /sapi/media?action=restore`` ``{data:{<plural>:[id]}}``
* restore folder — ``POST /sapi/trash/folder?action=restore`` ``{data:{id:folder_id}}``
* empty          — ``POST /sapi/media/trash?action=empty``
"""

from __future__ import annotations

from typing import Any

from .client import SapiClient
from .models import TrashItem

_TYPE_PLURAL = {
    "file": "files",
    "picture": "pictures",
    "video": "videos",
    "audio": "audios",
}


def _maybe_int(value: str) -> int | str:
    return int(value) if value.isdigit() else value


class TrashApi:
    """Trash operations over ``/sapi/media/trash``, ``/sapi/media``, and ``/sapi/trash/folder``."""

    def __init__(self, client: SapiClient) -> None:
        self._client = client

    def list(self, *, page_size: int = 200, max_pages: int = 500) -> list[TrashItem]:
        """List soft-deleted items and folders via ``POST /sapi/media/trash?action=get``."""
        items: list[TrashItem] = []
        seen: set[tuple[str, str]] = set()
        cursor: str | None = None

        for _ in range(max_pages):
            payload: dict[str, Any] = {"cursor": cursor} if cursor else {"max-page-size": page_size}
            data = self._client.post(
                "/media/trash",
                params={"action": "get"},
                json_body={"data": payload},
            )
            entries = data.get("entries", []) if isinstance(data, dict) else []
            if not entries:
                break
            added = 0
            for raw in entries:
                if not isinstance(raw, dict):
                    continue
                item = _to_trash_item(raw)
                key = (item.kind, item.id)
                if key in seen:
                    continue
                seen.add(key)
                items.append(item)
                added += 1
            next_cursor = data.get("cursor") if isinstance(data, dict) else None
            if not next_cursor or next_cursor == cursor or added == 0:
                break
            cursor = str(next_cursor)

        return items

    def restore(
        self,
        item_id: str,
        *,
        is_folder: bool | None = None,
        mediatype: str | None = None,
    ) -> None:
        """Restore a trashed media item or folder.

        When *is_folder* / *mediatype* are omitted, inspects :meth:`list` to
        dispatch automatically to ``/trash/folder?action=restore`` (for folders)
        or ``/media?action=restore`` with the matching plural media key.
        """
        resolved_folder = is_folder
        resolved_type = mediatype
        if resolved_folder is None or (not resolved_folder and resolved_type is None):
            for entry in self.list():
                if entry.id == str(item_id):
                    resolved_folder = entry.kind == "folder"
                    resolved_type = entry.mediatype or "file"
                    break

        if resolved_folder:
            self._client.post(
                "/trash/folder",
                params={"action": "restore"},
                json_body={"data": {"id": _maybe_int(str(item_id))}},
            )
            return

        plural = _TYPE_PLURAL.get(resolved_type or "file", "files")
        self._client.post(
            "/media",
            params={"action": "restore"},
            json_body={"data": {plural: [str(item_id)]}},
        )

    def empty(self) -> int:
        """Permanently empty the trash via ``POST /sapi/media/trash?action=empty``.

        Returns the number of entries that were present prior to emptying.
        """
        count = len(self.list())
        self._client.post("/media/trash", params={"action": "empty"})
        return count


def _to_trash_item(raw: dict[str, Any]) -> TrashItem:
    is_folder = raw.get("type") == "folder"
    return TrashItem(
        id=str(raw.get("id", "")),
        kind="folder" if is_folder else "media",
        name=raw.get("name"),
        mediatype="folder" if is_folder else raw.get("mediatype"),
        original_path=raw.get("path") or raw.get("origin"),
    )


__all__ = ["TrashApi"]
