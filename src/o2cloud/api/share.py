"""SAPI share resource — media-set links & shared folder links (P1-04).

Confirmed live (folder links) & against the O2 Cloud web portal bundle (media sets):

* list media links  — ``GET  /sapi/media/set?action=list-media-sets`` → ``data.links[]``
* list folder links — ``POST /sapi/link?action=get`` ``{data:{}}`` → ``data.links[]``
* create media link — ``POST /sapi/media/set?action=save``
                      ``{data:{set:{items:[id,...],description}}}``
                      (+ optional ``POST /sapi/media/set?action=update`` for expiration)
* create folder link— ``POST /sapi/link/folder?action=save`` ``{data:{folderid}}``
* revoke media link — ``POST /sapi/media/set?action=delete`` ``{data:{ids:[id]}}``
* revoke folder link— ``POST /sapi/link?action=delete`` ``{data:{ids:[id]}}``
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from ..errors import O2CloudError, UsageError
from .client import SapiClient
from .models import ShareLink


def _maybe_int(value: str) -> int | str:
    return int(value) if value.isdigit() else value


def _parse_expiry(raw: Any) -> datetime | None:
    if isinstance(raw, datetime):
        return raw
    if isinstance(raw, str) and raw.strip():
        text = raw.strip().replace("Z", "+00:00")
        try:
            return datetime.fromisoformat(text)
        except ValueError:
            return None
    return None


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
        """Create a share link for a single media item or folder."""
        if is_folder:
            payload: dict[str, Any] = {"folderid": _maybe_int(item_id)}
            if expires_at is not None:
                payload["expiration_date"] = expires_at
            data = self._client.post(
                "/link/folder",
                params={"action": "save"},
                json_body={"data": payload},
            )
            link = _to_share_link(
                data if isinstance(data, dict) else {},
                kind="folder",
                fallback_folder=item_id,
            )
            link.scope = "folder"
            if expires_at is not None:
                if link.expires_at is not None:
                    link.expiry_confirmed = True
                    link.expiry_status = "confirmed"
                else:
                    link.expiry_confirmed = False
                    link.expiry_status = "unconfirmed"
            return link

        return self.create_media_set([item_id], expires_at=expires_at, description=description)

    def create_media_set(
        self,
        item_ids: Sequence[str],
        *,
        expires_at: str | None = None,
        description: str = "",
    ) -> ShareLink:
        """Create a media-set share link for 1 or more media items with verified expiry."""
        ids = [str(i) for i in item_ids if str(i).strip()]
        if not ids:
            raise UsageError("share create requires at least one media item id")
        body: dict[str, Any] = {
            "data": {
                "set": {
                    "items": [_maybe_int(i) for i in ids],
                    "description": description,
                }
            }
        }
        data = self._client.post("/media/set", params={"action": "save"}, json_body=body)
        link = _to_share_link(
            data if isinstance(data, dict) else {},
            kind="media",
            fallback_item=ids[0],
            fallback_items=ids,
        )
        link.scope = "multi_item_set" if len(ids) > 1 else "single_file"
        if expires_at is not None:
            if not link.id:
                link.expiry_confirmed = False
                link.expiry_status = "update_failed"
                link.expiry_error = "share created without an id; cannot apply expiration update"
                return link
            try:
                upd = self._client.post(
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
            except O2CloudError as exc:
                # Preserve created link id so caller can revoke or reconcile!
                link.expiry_confirmed = False
                link.expiry_status = "update_failed"
                link.expiry_error = exc.message
                return link

            returned_exp = None
            if isinstance(upd, dict):
                returned_exp = _parse_expiry(
                    upd.get("expiration_date")
                    or upd.get("expires_at")
                    or (
                        upd.get("set", {}).get("expiration_date")
                        if isinstance(upd.get("set"), dict)
                        else None
                    )
                )
            if returned_exp is not None:
                link.expires_at = returned_exp
                link.expiry_confirmed = True
                link.expiry_status = "confirmed"
            else:
                link.expiry_confirmed = False
                link.expiry_status = "unconfirmed"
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
    fallback_items: list[str] | None = None,
    fallback_folder: str | None = None,
) -> ShareLink:
    folder_val = raw.get("folderid", fallback_folder)
    item_val = raw.get("item_id", fallback_item)
    raw_items = raw.get("items")
    if isinstance(raw_items, list) and raw_items:
        item_ids = [str(x) for x in raw_items]
    elif fallback_items:
        item_ids = list(fallback_items)
    elif item_val is not None:
        item_ids = [str(item_val)]
    else:
        item_ids = []
    parsed_exp = _parse_expiry(raw.get("expiration_date") or raw.get("expires_at"))
    return ShareLink(
        id=str(raw.get("id", raw.get("setid", ""))),
        kind="folder" if kind == "folder" else "media",
        name=raw.get("name") or raw.get("foldername"),
        item_id=str(item_val) if item_val is not None else (item_ids[0] if item_ids else None),
        item_ids=item_ids,
        folder_id=str(folder_val) if folder_val is not None else None,
        url=raw.get("url") or raw.get("link"),
        expires_at=parsed_exp,
        expiry_confirmed=parsed_exp is not None,
        expiry_status="confirmed" if parsed_exp is not None else "not_requested",
        scope="folder"
        if kind == "folder"
        else ("multi_item_set" if len(item_ids) > 1 else "single_file"),
    )


__all__ = ["ShareApi"]
