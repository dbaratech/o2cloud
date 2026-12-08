"""SAPI media/files resource — list/detail/upload/update/delete/copy/count.

Confirmed live & against the O2 Cloud web portal bundle:

* list     — ``GET /sapi/media?action=get&limit=N&offset=M&folderid=<id>``
             → sparse ``{media[], more}``
* detail   — ``POST /sapi/media/<type>?action=get {data:{ids:[id,…]}}`` → ``data.<plural>[]``
* count    — ``GET /sapi/media/<type>?action=count`` → ``{count: N}``
* upload   — ``POST {UPLOAD_HOST}/sapi/upload?action=save`` (multipart, ``folderid``) then
             ``POST /sapi/media?action=get-validation-status {data:{ids:[{id}]}}``
* metadata — ``POST /sapi/upload/<type>?action=save-metadata`` (rename / move ``folderid``)
* softdel  — ``POST /sapi/media/<type>?action=delete&softdelete=true {data:{<plural>:[id]}}``
* delete   — ``POST /sapi/media?action=delete {data:{ids:[id]}}`` (permanent)
* copy     — ``POST /sapi/media/file?action=copy {data:{id, parentid, name?}}``
"""

from __future__ import annotations

import builtins
import fnmatch
import json
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..errors import O2CloudError
from ..logging import get_logger
from ..progress import ProgressCallback
from .client import SapiClient
from .models import MediaItem, MediaListing, UploadResult, ValidationEntry

_log = get_logger()

# Media-type → per-type SAPI sub-resource and plural response/payload key.
_TYPE_RESOURCE = {
    "file": "file",
    "picture": "picture",
    "video": "video",
    "audio": "audio",
}

_TYPE_PLURAL = {
    "file": "files",
    "picture": "pictures",
    "video": "videos",
    "audio": "audios",
}


@dataclass
class InventoryResult:
    """Paginated listing outcome carrying completeness metadata (P0-02)."""

    items: builtins.list[MediaItem] = field(default_factory=list)
    complete: bool = True
    reasons: builtins.list[str] = field(default_factory=list)


def _maybe_int(value: str) -> int | str:
    return int(value) if value.isdigit() else value


class MediaApi:
    """Media/file operations over the ``media`` resource."""

    def __init__(self, client: SapiClient) -> None:
        self._client = client

    # --- reads ------------------------------------------------------------
    def list(
        self,
        *,
        limit: int = 100,
        folder_id: str | None = None,
        offset: int | None = None,
    ) -> MediaListing:
        """``GET /sapi/media?action=get&limit=N`` → sparse ``{media[], more}``.

        Confirmed live: ``folderid`` filters to a single folder and ``offset``
        paginates when ``more`` is ``True``.
        """
        params: dict[str, Any] = {"action": "get", "limit": limit}
        if folder_id is not None:
            params["folderid"] = folder_id
        if offset is not None and offset > 0:
            params["offset"] = offset
        data = self._client.get("/media", params=params)
        return MediaListing.model_validate(data)

    def list_all_with_status(
        self,
        *,
        page_size: int = 100,
        folder_id: str | None = None,
        max_pages: int = 1000,
    ) -> InventoryResult:
        """Paginate through :meth:`list` while ``more`` is ``True``, tracking completeness.

        Any early stop while ``more`` is still ``True`` (empty page, repeated page
        with zero new ids, or hitting *max_pages*) marks ``complete=False`` with an
        explicit machine-readable reason so callers like ``sync`` refuse destructive
        deletions on partial inventories.
        """
        collected: builtins.list[MediaItem] = []
        seen_ids: set[str] = set()
        reasons: builtins.list[str] = []
        offset = 0
        more_remaining = False
        for _ in range(max_pages):
            listing = self.list(
                limit=page_size,
                folder_id=folder_id,
                offset=offset if offset > 0 else None,
            )
            if not listing.media:
                if listing.more:
                    reasons.append("empty_page_with_more")
                more_remaining = False
                break
            added = 0
            for item in listing.media:
                if item.id and item.id in seen_ids:
                    continue
                if item.id:
                    seen_ids.add(item.id)
                collected.append(item)
                added += 1
            if not listing.more:
                more_remaining = False
                break
            if added == 0:
                reasons.append("repeated_page_with_more")
                more_remaining = False
                break
            more_remaining = True
            offset += len(listing.media)
        if more_remaining:
            reasons.append("max_pages_reached")
        return InventoryResult(items=collected, complete=not reasons, reasons=reasons)

    def list_all(
        self,
        *,
        page_size: int = 100,
        folder_id: str | None = None,
        max_pages: int = 1000,
    ) -> builtins.list[MediaItem]:
        """Paginate through :meth:`list` while ``more`` is ``True``."""
        return self.list_all_with_status(
            page_size=page_size, folder_id=folder_id, max_pages=max_pages
        ).items

    def count(self, *, mediatype: str = "file") -> int:
        """Confirmed live: ``GET /sapi/media/<type>?action=count`` → integer count."""
        resource = _TYPE_RESOURCE.get(mediatype, "file")
        data = self._client.get(f"/media/{resource}", params={"action": "count"})
        return int(data.get("count", 0)) if isinstance(data, dict) else 0

    def get(self, item_id: str, *, mediatype: str = "file") -> MediaItem:
        """Fetch a single item's full metadata (confirmed live across all 4 types).

        ``POST /sapi/media/<type>?action=get {data:{ids:[id]}}`` →
        ``data.<plural>[0]`` with ``{id, url, name, size, etag, mediatype, folder,
        creationdate, modificationdate, uploaded, status, softdeleted}``.
        """
        resource = _TYPE_RESOURCE.get(mediatype, "file")
        plural = _TYPE_PLURAL.get(resource, "files")
        data = self._client.post(
            f"/media/{resource}",
            params={"action": "get"},
            json_body={"data": {"ids": [item_id]}},
        )
        item = _first_item(data, item_id, preferred_key=plural)
        return MediaItem.model_validate(item)

    def get_many(
        self,
        item_ids: Sequence[str],
        *,
        mediatype: str = "file",
        chunk_size: int = 50,
    ) -> Sequence[MediaItem]:
        """Batch-fetch full metadata for several items of the **same** mediatype.

        Confirmed live: ``POST /sapi/media/<type>?action=get {data:{ids:[id,…]}}``
        returns items under ``data.<plural>`` (``files`` / ``pictures`` / ``videos``
        / ``audios``). Requests are chunked to avoid oversized payloads.
        """
        ids = [i for i in item_ids if i]
        if not ids:
            return []
        resource = _TYPE_RESOURCE.get(mediatype, "file")
        plural = _TYPE_PLURAL.get(resource, "files")
        out: builtins.list[MediaItem] = []
        for idx in range(0, len(ids), chunk_size):
            batch = ids[idx : idx + chunk_size]
            data = self._client.post(
                f"/media/{resource}",
                params={"action": "get"},
                json_body={"data": {"ids": batch}},
            )
            raw = _extract_list(data, preferred_key=plural)
            out.extend(MediaItem.model_validate(x) for x in raw)
        return out

    def enrich(
        self,
        items: Sequence[MediaItem],
        *,
        only_missing_name: bool = False,
        errors_out: builtins.list[str] | None = None,
    ) -> None:
        """Populate ``name``/``size``/``url``/``etag``/``folder_id`` on sparse items.

        Groups items by ``mediatype``, runs batch :meth:`get_many` per type, and
        merges returned fields by id. When *errors_out* is provided, any failed
        per-type detail fetch or unresolved item name is appended so callers can
        detect incomplete metadata instead of silently treating items as renamed.
        """
        groups: dict[str, builtins.list[str]] = {}
        for it in items:
            if only_missing_name and it.name:
                continue
            if it.mediatype and it.mediatype != "folder" and it.id:
                groups.setdefault(it.mediatype, []).append(it.id)
        enriched: dict[str, MediaItem] = {}
        for mtype, ids in groups.items():
            try:
                for det in self.get_many(ids, mediatype=mtype):
                    if det.id:
                        enriched[det.id] = det
            except O2CloudError as exc:
                _log.debug("enrich: skipping mediatype=%s due to %s", mtype, exc.code)
                if errors_out is not None:
                    errors_out.append(f"enrich_failed:{mtype}:{exc.code}")
                continue
        for it in items:
            d = enriched.get(it.id)
            if d is None:
                if (
                    errors_out is not None
                    and it.mediatype != "folder"
                    and not it.name
                    and "missing_detail_metadata" not in errors_out
                ):
                    errors_out.append("missing_detail_metadata")
                continue
            it.name = d.name or it.name
            it.size = d.size if d.size is not None else it.size
            it.url = d.url or it.url
            it.etag = d.etag or it.etag
            it.contenttype = d.contenttype or it.contenttype
            it.folder_id = d.folder_id or it.folder_id
            if d.date is not None and it.date is None:
                it.date = d.date
            if (
                errors_out is not None
                and it.mediatype != "folder"
                and not it.name
                and "missing_item_name" not in errors_out
            ):
                errors_out.append("missing_item_name")

    # --- upload choreography ---------------------------------------------
    def upload(
        self,
        source: Path,
        *,
        remote_name: str | None = None,
        folder_id: str | None = None,
        on_progress: ProgressCallback | None = None,
        poll_attempts: int = 3,
        poll_interval_s: float = 0.0,
    ) -> UploadResult:
        """Upload a file, then inspect and classify ``get-validation-status`` (P0-03).

        1. ``POST {UPLOAD_HOST}/sapi/upload?action=save`` (multipart, ``folderid``)
           → ``{success, id, etag, status, type}``.
        2. Bounded poll of ``POST /sapi/media?action=get-validation-status`` to
           classify ``validation_state`` as ``validated``, ``validation_pending``,
           ``rejected``, or ``unknown`` (preserving ``id`` for reconciliation).
        """
        extra: dict[str, Any] = {}
        if folder_id is not None:
            extra["folderid"] = _maybe_int(folder_id)
        raw = self._client.upload_save(
            source,
            remote_name=remote_name,
            extra_metadata=extra or None,
            on_progress=on_progress,
        )
        result = UploadResult.model_validate(raw)
        if not result.id:
            result.validation_state = "unknown"
            return result

        valid_codes = {"U", "VALID", "VALIDATED", "OK", "UPLOADED", "COMPLETED", "SUCCESS"}
        reject_codes = {"E", "ERROR", "FAILED", "REJECTED", "INVALID", "INFECTED", "CORRUPT"}
        attempts = max(1, poll_attempts)
        for attempt in range(attempts):
            try:
                entries = self.validation_status([result.id])
            except O2CloudError as exc:
                result.validation_state = "unknown"
                result.validation_detail = exc.message
                return result

            matched = next(
                (e for e in entries if e.id == result.id), entries[0] if entries else None
            )
            if matched is None:
                # Server returned empty validation list (async queue not yet visible or test mock).
                if result.status and result.status.upper() in reject_codes:
                    result.validation_state = "rejected"
                    result.validation_detail = f"upload status={result.status}"
                    return result
                result.validation_state = "validated" if result.success else "validation_pending"
                return result

            raw_status = (matched.status or "").strip().upper()
            if raw_status in valid_codes:
                result.validation_state = "validated"
                result.validation_detail = matched.status
                return result
            if raw_status in reject_codes:
                result.validation_state = "rejected"
                result.validation_detail = matched.status or "rejected by server validation"
                return result
            # Pending / processing status -> bounded retry.
            result.validation_state = "validation_pending"
            result.validation_detail = matched.status or "pending"
            if attempt + 1 < attempts and poll_interval_s > 0:
                time.sleep(poll_interval_s)
        return result

    def validation_status(self, ids: Sequence[str]) -> Sequence[ValidationEntry]:
        """``POST /sapi/media?action=get-validation-status {data:{ids:[{id}]}}``."""
        body = {"data": {"ids": [{"id": i} for i in ids]}}
        data = self._client.post(
            "/media", params={"action": "get-validation-status"}, json_body=body
        )
        entries = data.get("ids", []) if isinstance(data, dict) else []
        return [ValidationEntry.model_validate(e) for e in entries]

    # --- mutations --------------------------------------------------------
    def update_metadata(
        self,
        item_id: str,
        *,
        mediatype: str = "file",
        name: str | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any]:
        """Update item metadata (rename and/or move folder).

        Confirmed from web portal bundle: ``POST /sapi/upload/<type>?action=save-metadata``
        with form-encoded ``data=<json {"data": {"id": ..., "name"?: ..., "folderid"?: ...}}>``.
        """
        resource = _TYPE_RESOURCE.get(mediatype, "file")
        inner: dict[str, Any] = {"id": item_id}
        if name is not None:
            inner["name"] = name
        if folder_id is not None:
            inner["folderid"] = _maybe_int(folder_id)
        payload = json.dumps({"data": inner}, ensure_ascii=False)
        return self._client.post(
            f"/upload/{resource}",
            params={"action": "save-metadata"},
            form_data={"data": payload},
        )

    def delete(self, item_id: str, *, permanent: bool = False, mediatype: str = "file") -> None:
        """Delete a media item (soft-delete to trash by default; ``permanent`` = hard).

        Confirmed from web portal bundle:
        * soft-delete: ``POST /sapi/media/<type>?action=delete&softdelete=true``
          with ``{data:{<plural>:[id]}}``.
        * hard-delete: ``POST /sapi/media?action=delete`` with ``{data:{ids:[id]}}``.
        """
        if permanent:
            self._client.post(
                "/media",
                params={"action": "delete"},
                json_body={"data": {"ids": [item_id]}},
            )
            return
        resource = _TYPE_RESOURCE.get(mediatype, "file")
        plural = _TYPE_PLURAL.get(resource, "files")
        self._client.post(
            f"/media/{resource}",
            params={"action": "delete", "softdelete": "true"},
            json_body={"data": {plural: [item_id]}},
        )

    def copy(
        self,
        item_id: str,
        *,
        folder_id: str | None = None,
        name: str | None = None,
    ) -> MediaItem:
        """Server-side copy. ``POST /sapi/media/file?action=copy``.

        Confirmed from web portal bundle: ``{data:{id, parentid, name?}}``.
        """
        inner: dict[str, Any] = {"id": item_id}
        if folder_id is not None:
            inner["parentid"] = _maybe_int(folder_id)
        if name is not None:
            inner["name"] = name
        data = self._client.post(
            "/media/file", params={"action": "copy"}, json_body={"data": inner}
        )
        item = _first_item(data, item_id, preferred_key="files")
        return MediaItem.model_validate(item)

    # --- search (client-side fallback) -----------------------------------
    def search(
        self,
        query: str,
        *,
        limit: int = 500,
        folder_id: str | None = None,
        mediatype: str | None = None,
        use_glob: bool = False,
    ) -> Sequence[MediaItem]:
        """Client-side search (confirmed: the web portal has no server search endpoint).

        Optionally scopes to *folder_id* and filters by *mediatype* before batch
        enrichment to minimize detail API calls. Matches case-insensitively by
        substring (default) or glob pattern (``use_glob=True``) over ``name``,
        ``id``, and ``path``.
        """
        needle = unicodedata.normalize("NFC", query).casefold()
        items = self.list_all(page_size=limit, folder_id=folder_id)
        if mediatype is not None:
            items = [it for it in items if it.mediatype == mediatype]
        self.enrich(items, only_missing_name=True)
        out: builtins.list[MediaItem] = []
        for item in items:
            haystacks = [item.name or "", item.id, item.path or ""]
            if use_glob:
                matched = any(
                    fnmatch.fnmatchcase(unicodedata.normalize("NFC", h).casefold(), needle)
                    for h in haystacks
                    if h
                )
            else:
                matched = any(
                    needle in unicodedata.normalize("NFC", h).casefold() for h in haystacks if h
                )
            if matched:
                out.append(item)
        return out


def _extract_list(data: Any, *, preferred_key: str) -> builtins.list[dict[str, Any]]:
    if not isinstance(data, dict):
        return []
    for key in (preferred_key, "files", "pictures", "videos", "audios", "media", "items"):
        seq = data.get(key)
        if isinstance(seq, list):
            return [x for x in seq if isinstance(x, dict)]
    return []


def _first_item(data: Any, item_id: str, *, preferred_key: str = "files") -> dict[str, Any]:
    """Extract a single item dict from a detail/copy response."""
    if isinstance(data, dict):
        for key in (preferred_key, "files", "pictures", "videos", "audios", "media", "items"):
            seq = data.get(key)
            if isinstance(seq, list) and seq and isinstance(seq[0], dict):
                return seq[0]
        file_obj = data.get("file")
        if isinstance(file_obj, dict):
            return file_obj
        if "id" in data:
            return data
    return {"id": item_id}


__all__ = ["MediaApi"]
