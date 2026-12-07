"""SAPI labels / albums resource — read-only listing.

Confirmed live:
* ``POST /sapi/label?action=get&limit=100&shared_items=true`` with JSON body
  ``{"data":{}}`` → ``data:{ labels[], more(bool) }``.
"""

from __future__ import annotations

import builtins
from typing import Any

from .client import SapiClient
from .models import Label


class LabelsApi:
    """Read-only album/label listing over ``/sapi/label``."""

    def __init__(self, client: SapiClient) -> None:
        self._client = client

    def list(
        self,
        *,
        limit: int = 100,
        shared_items: bool = True,
        max_pages: int = 100,
    ) -> builtins.list[Label]:
        """List albums/labels via ``POST /sapi/label?action=get`` with pagination."""
        collected: builtins.list[Label] = []
        seen_ids: set[str] = set()
        offset = 0

        for _ in range(max_pages):
            params: dict[str, Any] = {
                "action": "get",
                "limit": limit,
                "shared_items": "true" if shared_items else "false",
            }
            if offset > 0:
                params["offset"] = offset
            data = self._client.post("/label", params=params, json_body={"data": {}})
            raw_labels = data.get("labels", []) if isinstance(data, dict) else []
            if not isinstance(raw_labels, list) or not raw_labels:
                break
            added = 0
            for raw in raw_labels:
                if not isinstance(raw, dict):
                    continue
                label = Label.model_validate(raw)
                if label.id and label.id in seen_ids:
                    continue
                if label.id:
                    seen_ids.add(label.id)
                collected.append(label)
                added += 1
            more = bool(data.get("more")) if isinstance(data, dict) else False
            if not more or added == 0:
                break
            offset += len(raw_labels)

        return collected


__all__ = ["LabelsApi"]
