"""SAPI folders resource — root/list/create/rename/delete + item membership.

Confirmed live & against the O2 Cloud web portal bundle:

* root          — ``GET  /sapi/media/folder/root?action=get`` → ``data.folders[0]``
* list children — ``GET  /sapi/media/folder?action=list&parentid=<id>`` → ``data.folders[]``
* list all flat — ``POST /sapi/media/folder?action=get`` → ``data.folders[]`` (entire account)
* create/rename — ``POST /sapi/media/folder?action=save`` → ``data.folder{id, name, ...}``
* soft-delete   — ``POST /sapi/media/folder?action=softdelete`` ``{data:{ids:[id]}}``
* hard-delete   — ``POST /sapi/media/folder?action=delete`` ``{data:{folders:[id]}}`` (empty 200)
* item links    — ``POST /sapi/media/folder?action=add-item|remove-item``
                  ``{data:{items,folderid}}``
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from ..errors import ServerError
from .client import SapiClient
from .models import Folder


def _maybe_int(value: str) -> int | str:
    return int(value) if value.isdigit() else value


class FoldersApi:
    """Folder operations over the ``media/folder`` resource."""

    def __init__(self, client: SapiClient) -> None:
        self._client = client
        self._root_cache: Folder | None = None

    def root(self) -> Folder:
        """Return the account's root folder (``GET /sapi/media/folder/root?action=get``)."""
        if self._root_cache is not None:
            return self._root_cache
        data = self._client.get("/media/folder/root", params={"action": "get"})
        folders = data.get("folders", []) if isinstance(data, dict) else []
        if not folders:
            raise ServerError("SAPI returned no root folder")
        self._root_cache = Folder.model_validate(folders[0])
        return self._root_cache

    def list(self, parent_id: str | None = None) -> Sequence[Folder]:
        """List direct child folders of *parent_id* (or account root when ``None``).

        Uses the confirmed hierarchical endpoint ``GET /sapi/media/folder?action=list&parentid=``.
        """
        pid = parent_id if parent_id is not None else self.root().id
        data = self._client.get("/media/folder", params={"action": "list", "parentid": pid})
        folders = data.get("folders", []) if isinstance(data, dict) else []
        return [Folder.model_validate(f) for f in folders]

    def list_all_flat(self) -> Sequence[Folder]:
        """List every folder across the account (``POST /sapi/media/folder?action=get``)."""
        data = self._client.post("/media/folder", params={"action": "get"})
        folders = data.get("folders", []) if isinstance(data, dict) else []
        return [Folder.model_validate(f) for f in folders]

    def create(self, name: str, *, parent_id: str | None = None) -> Folder:
        """Create a folder under *parent_id* (root if ``None``). ``action=save``."""
        pid = parent_id if parent_id is not None else self.root().id
        folder: dict[str, Any] = {
            "magic": False,
            "offline": False,
            "name": name,
            "parentid": _maybe_int(pid),
        }
        data = self._client.post(
            "/media/folder", params={"action": "save"}, json_body={"data": folder}
        )
        raw = data.get("folder", data) if isinstance(data, dict) else data
        return Folder.model_validate(raw)

    def rename(self, folder_id: str, new_name: str, *, parent_id: str | None = None) -> Folder:
        """Rename a folder. ``POST /sapi/media/folder?action=save``."""
        payload: dict[str, Any] = {
            "magic": False,
            "offline": False,
            "id": _maybe_int(folder_id),
            "name": new_name,
        }
        if parent_id is not None:
            payload["parentid"] = _maybe_int(parent_id)
        data = self._client.post(
            "/media/folder",
            params={"action": "save"},
            json_body={"data": payload},
        )
        raw = data.get("folder", data) if isinstance(data, dict) else data
        return Folder.model_validate(raw)

    def delete(self, folder_id: str, *, permanent: bool = False) -> None:
        """Delete a folder (soft by default → trash; ``permanent`` = hard delete)."""
        fid = _maybe_int(folder_id)
        if permanent:
            self._client.post(
                "/media/folder",
                params={"action": "delete"},
                json_body={"data": {"folders": [fid]}},
            )
        else:
            self._client.post(
                "/media/folder",
                params={"action": "softdelete"},
                json_body={"data": {"ids": [fid]}},
            )

    def add_item(self, folder_id: str, item_id: str) -> None:
        """Attach a media item to a folder. ``action=add-item``."""
        self._client.post(
            "/media/folder",
            params={"action": "add-item"},
            json_body={"data": {"items": [item_id], "folderid": _maybe_int(folder_id)}},
        )

    def remove_item(self, folder_id: str, item_id: str) -> None:
        """Detach a media item from a folder. ``action=remove-item``."""
        self._client.post(
            "/media/folder",
            params={"action": "remove-item"},
            json_body={"data": {"items": [item_id], "folderid": _maybe_int(folder_id)}},
        )


__all__ = ["FoldersApi"]
