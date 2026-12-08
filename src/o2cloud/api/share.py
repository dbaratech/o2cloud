"""SAPI share resource — media-set links & shared folder links.

Confirmed live (folder links) & against the O2 Cloud web portal bundle (media sets):

* list media links  — ``GET  /sapi/media/set?action=list-media-sets`` → ``data.links[]``
* list folder links — ``POST /sapi/link?action=get`` ``{data:{}}`` → ``data.links[]``
* create media link — ``POST /sapi/media/set?action=save`` ``{data:{set:{items:[id],description}}}``
                      (+ optional ``POST /sapi/media/set?action=update`` for expiration)
* create folder link— ``POST /sapi/link/folder?action=save`` ``{data:{folderid}}``
* revoke media link — ``POST /sapi/media/set?action=delete`` ``{data:{ids:[id]}}``
* revoke folder link— ``POST /sapi/link?action=delete`` ``{data:{ids:[id]}}``
"""

from __future__ import annotations

from typing import Any

from ..errors import UsageError
from .client import SapiClient
from .models import ShareLink


def _maybe_int(value: str) -> int | str:
    return int(value) if value.isdigit() else value


class ShareApi:
    """Share-link operations over ``media/set`` (media) and ``link`` (folders)."""

    def __init__(self, client: SapiClient) -> None:
        self._client = client

    def list(self, *, kind: str | None = None) -> list[ShareLink]:
        """List active media-set links and/or shared-folder links."""
        if kind is not None and kind not in ("media", "folder"):
            raise UsageError(f"invalid --type value {kind!r} (choose from: media, folder)")
        out: list[ShareLink] = []
        if kind in (None, "media"):
            media_data = self._client.get("/media/set", params={"action": "list-media-sets"})
            for link in media_data.get("links", []) if isinstance(media_data, dict) else []:
                if isinstance(link, dict):
                    out.append(_to_share_link(link, kind="media"))

        if kind in (None, "folder"):
            folder_data = self._client.post(
                "/link", params={"action": "get"}, json_body={"data": {}}
            )
            for link in folder_data.get("links", []) if isinstance(folder_data, dict) else []:
                if isinstance(link, dict):
                    out.append(_to_share_link(link, kind="folder"))
        return out

    def create(
        self,
        item_id: str,
        *,
        expires_at: str | None = None,
        description: str = "",
        is_folder: bool = False,
    ) -> ShareLink:
        """Create a share link for a media item or folder."""
        if is_folder:
            payload: dict[str, Any] = {"folderid": _maybe_int(item_id)}
            if expires_at is not None:
                payload["expiration_date"] = expires_at
            data = self._client.post(
                "/link/folder",
                params={"action": "save"},
                json_body={"data": payload},
            )
            return _to_share_link(
                data if isinstance(data, dict) else {},
                kind="folder",
                fallback_folder=item_id,
            )

        body: dict[str, Any] = {
            "data": {
                "set": {
                    "items": [_maybe_int(item_id)],
                    "description": description,
                }
            }
        }
        data = self._client.post("/media/set", params={"action": "save"}, json_body=body)
        link = _to_share_link(
            data if isinstance(data, dict) else {},
            kind="media",
            fallback_item=item_id,
        )
        if expires_at is not None and link.id:
            self._client.post(
                "/media/set",
                params={"action": "update"},
                json_body={
                    "data": {
                        "set": {
                            "id": _maybe_int(link.id),
                            "expiration_date": expires_at,
                        }
                    }
                },
            )
        return link

    def revoke(self, share_id: str, *, is_folder: bool = False) -> None:
        """Revoke a media-set link (``media/set``) or folder link (``link``)."""
        endpoint = "/link" if is_folder else "/media/set"
        self._client.post(
            endpoint,
            params={"action": "delete"},
            json_body={"data": {"ids": [_maybe_int(share_id)]}},
        )


def _to_share_link(
    raw: dict[str, Any],
    *,
    kind: str = "media",
    fallback_item: str | None = None,
    fallback_folder: str | None = None,
) -> ShareLink:
    folder_val = raw.get("folderid", fallback_folder)
    item_val = raw.get("item_id", fallback_item)
    return ShareLink(
        id=str(raw.get("id", raw.get("setid", ""))),
        kind="folder" if kind == "folder" else "media",
        name=raw.get("name") or raw.get("foldername"),
        item_id=str(item_val) if item_val is not None else None,
        folder_id=str(folder_val) if folder_val is not None else None,
        url=raw.get("url") or raw.get("link"),
    )


__all__ = ["ShareApi"]
