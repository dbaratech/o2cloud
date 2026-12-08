"""SAPI trash resource — paginated list / batch restore / confirmed empty (P1-04).

Confirmed live & against the O2 Cloud web portal bundle:

* list           — ``POST /sapi/media/trash?action=get`` ``{data:{"max-page-size":200}}``
                   (cursor-paginated via ``{data:{cursor}}``) → ``data.entries[]``
* restore media  — ``POST /sapi/media?action=restore`` ``{data:{<plural>:[id]}}``
* restore folder — ``POST /sapi/trash/folder?action=restore`` ``{data:{id:folder_id}}``
* empty          — ``POST /sapi/media/trash?action=empty``
"""

from __future__ import annotations

import builtins
from collections.abc import Sequence
from typing import Any

from ..errors import ConflictError, O2CloudError, UsageError
from ..output import BatchItem
from ..pagination import DEFAULT_PAGE_LIMIT, PageResult, paginate_sequence
from .client import SapiClient
from .models import TrashItem

_TYPE_PLURAL = {
    "file": "files",
    "picture": "pictures",
    "video": "videos",
    "audio": "audios",
}

_VALID_TRASH_TYPES = frozenset({"folder", "file", "picture", "video", "audio"})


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

    def list_page(
        self,
        *,
        item_type: str | None = None,
        limit: int = DEFAULT_PAGE_LIMIT,
        cursor: str | None = None,
    ) -> PageResult[TrashItem]:
        """Paginated trash listing with optional type filter."""
        if item_type is not None and item_type not in _VALID_TRASH_TYPES:
            raise UsageError(
                f"invalid --type value {item_type!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        entries = self.list()
        if item_type is not None:
            entries = [e for e in entries if e.mediatype == item_type]
        return paginate_sequence(
            entries,
            limit=limit,
            cursor=cursor,
            scope="live:trash",
            filters={"item_type": item_type},
            coverage_state="live",
        )

    def restore(
        self,
        item_id: str,
        *,
        is_folder: bool | None = None,
        mediatype: str | None = None,
        _cached_entries: builtins.list[TrashItem] | None = None,
    ) -> TrashItem | None:
        """Restore a trashed media item or folder.

        When *is_folder* / *mediatype* are omitted, inspects :meth:`list` to
        dispatch automatically to ``/trash/folder?action=restore`` (for folders)
        or ``/media?action=restore`` with the matching plural media key. Raises
        :class:`ConflictError` if the same numeric id matches both a folder and
        a media item without an explicit type hint.
        """
        resolved_folder = is_folder
        resolved_type = mediatype
        matched_entry: TrashItem | None = None

        if resolved_folder is None or (not resolved_folder and resolved_type is None):
            entries = _cached_entries if _cached_entries is not None else self.list()
            matches = [e for e in entries if e.id == str(item_id)]
            if len(matches) > 1 and resolved_folder is None and resolved_type is None:
                raise ConflictError(
                    f"ambiguous trash id {item_id!r}: matches multiple entries — "
                    "pass --type folder|file|picture|video|audio",
                    detail={
                        "id": str(item_id),
                        "candidates": [m.model_dump(mode="json") for m in matches],
                    },
                )
            if matches:
                matched_entry = matches[0]
                if resolved_folder is None:
                    resolved_folder = matched_entry.kind == "folder"
                if resolved_type is None:
                    resolved_type = matched_entry.mediatype or "file"

        if resolved_folder:
            self._client.post(
                "/trash/folder",
                params={"action": "restore"},
                json_body={"data": {"id": _maybe_int(str(item_id))}},
            )
            return matched_entry

        plural = _TYPE_PLURAL.get(resolved_type or "file", "files")
        self._client.post(
            "/media",
            params={"action": "restore"},
            json_body={"data": {plural: [str(item_id)]}},
        )
        return matched_entry

    def restore_many(
        self,
        item_ids: Sequence[str],
        *,
        item_type: str | None = None,
    ) -> builtins.list[BatchItem]:
        """Batch-restore trashed items returning per-item outcomes and original paths."""
        if item_type is not None and item_type not in _VALID_TRASH_TYPES:
            raise UsageError(
                f"invalid --type value {item_type!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        cached = self.list()
        is_folder = (item_type == "folder") if item_type is not None else None
        mtype = None if (item_type is None or item_type == "folder") else item_type
        results: builtins.list[BatchItem] = []
        for raw_id in item_ids:
            sid = str(raw_id)
            try:
                entry = self.restore(
                    sid, is_folder=is_folder, mediatype=mtype, _cached_entries=cached
                )
                results.append(
                    BatchItem(
                        target=sid,
                        status="ok",
                        message=(
                            f"restored to {entry.original_path}"
                            if entry and entry.original_path
                            else "restored"
                        ),
                    )
                )
            except O2CloudError as exc:
                results.append(
                    BatchItem(
                        target=sid,
                        status="failed",
                        code=exc.code,
                        exit_code=exc.exit_code,
                        message=exc.message,
                    )
                )
        return results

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
