"""Opaque cursor pagination primitives shared across Index, Service, CLI, MCP, SDK, and Web API."""

from __future__ import annotations

import base64
import hashlib
import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Generic, TypeVar

from .errors import UsageError

T = TypeVar("T")

DEFAULT_PAGE_LIMIT = 100
MAX_PAGE_LIMIT = 1000
MAX_CURSOR_OFFSET = 10_000_000


def validate_limit(limit: int | None, *, default: int = DEFAULT_PAGE_LIMIT) -> int:
    """Validate and return a bounded page size."""
    eff = default if limit is None else limit
    if isinstance(eff, bool) or not isinstance(eff, int) or eff < 1 or eff > MAX_PAGE_LIMIT:
        raise UsageError(
            f"invalid --limit value {limit!r} (must be an integer between 1 and {MAX_PAGE_LIMIT})"
        )
    return eff


def compute_filters_hash(filters: dict[str, Any]) -> str:
    """Compute a stable short fingerprint for pagination filter arguments."""
    canonical = json.dumps(filters, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class CursorToken:
    """Decoded contents of an opaque pagination cursor."""

    offset: int
    scope: str
    filters_hash: str
    generation: int | None = None


def encode_cursor(
    *,
    offset: int,
    scope: str,
    filters_hash: str,
    generation: int | None = None,
) -> str:
    """Encode pagination state into an opaque URL-safe cursor string."""
    payload: dict[str, Any] = {
        "v": 1,
        "o": offset,
        "s": scope,
        "f": filters_hash,
    }
    if generation is not None:
        payload["g"] = generation
    raw = json.dumps(payload, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def decode_cursor(
    cursor: str | None,
    *,
    expected_scope: str,
    expected_filters_hash: str,
    expected_generation: int | None = None,
) -> CursorToken:
    """Decode and strictly validate *cursor* against scope, filters, and optional generation."""
    if not cursor:
        return CursorToken(
            offset=0,
            scope=expected_scope,
            filters_hash=expected_filters_hash,
            generation=expected_generation,
        )
    if not isinstance(cursor, str) or len(cursor) > 512:
        raise UsageError("invalid pagination cursor")
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        decoded = base64.urlsafe_b64decode(padded.encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except Exception as exc:
        raise UsageError("malformed pagination cursor") from exc
    if not isinstance(data, dict) or data.get("v") != 1:
        raise UsageError("unsupported pagination cursor version")
    offset = data.get("o")
    scope = data.get("s")
    fhash = data.get("f")
    gen = data.get("g")
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or offset < 0
        or offset > MAX_CURSOR_OFFSET
    ):
        raise UsageError("invalid pagination cursor offset")
    if scope != expected_scope:
        raise UsageError(
            "pagination cursor does not match the requested scope/path — restart from page 1",
            detail={"cursor_scope": scope, "expected_scope": expected_scope},
        )
    if fhash != expected_filters_hash:
        raise UsageError(
            "pagination cursor does not match the current query/filters — restart from page 1",
            detail={"cursor_filters": fhash, "expected_filters": expected_filters_hash},
        )
    if expected_generation is not None and gen is not None and int(gen) != expected_generation:
        raise UsageError(
            "pagination cursor refers to an older cache generation — restart from page 1",
            detail={"cursor_generation": gen, "current_generation": expected_generation},
        )
    return CursorToken(
        offset=offset,
        scope=str(scope),
        filters_hash=str(fhash),
        generation=int(gen) if gen is not None else None,
    )


@dataclass
class PageResult(Generic[T]):
    """Typed page envelope returned by paginated index, service, SDK, CLI, MCP, and API calls."""

    items: list[T]
    next_cursor: str | None = None
    limit: int = DEFAULT_PAGE_LIMIT
    total_scanned: int | None = None
    incomplete: bool = False
    truncated_reason: str | None = None
    coverage_state: str | None = None
    generation: int | None = None
    reasons: list[str] = field(default_factory=list)

    def to_dict(
        self,
        item_serializer: Callable[[T], Any] | None = None,
    ) -> dict[str, Any]:
        serialized = (
            [item_serializer(i) for i in self.items] if item_serializer is not None else self.items
        )
        out: dict[str, Any] = {
            "items": serialized,
            "count": len(self.items),
            "limit": self.limit,
            "next_cursor": self.next_cursor,
            "has_more": self.next_cursor is not None,
            "incomplete": self.incomplete,
        }
        if self.total_scanned is not None:
            out["total_scanned"] = self.total_scanned
        if self.truncated_reason is not None:
            out["truncated_reason"] = self.truncated_reason
        if self.coverage_state is not None:
            out["coverage_state"] = self.coverage_state
        if self.generation is not None:
            out["generation"] = self.generation
        if self.reasons:
            out["reasons"] = list(self.reasons)
        return out


def paginate_sequence(
    items: Sequence[T],
    *,
    limit: int | None,
    cursor: str | None,
    scope: str,
    filters: dict[str, Any],
    incomplete: bool = False,
    truncated_reason: str | None = None,
    coverage_state: str | None = None,
    generation: int | None = None,
    reasons: list[str] | None = None,
) -> PageResult[T]:
    """Slice an already-ordered sequence using validated opaque cursor pagination."""
    eff_limit = validate_limit(limit)
    fhash = compute_filters_hash(filters)
    tok = decode_cursor(
        cursor,
        expected_scope=scope,
        expected_filters_hash=fhash,
        expected_generation=generation,
    )
    page_items = list(items[tok.offset : tok.offset + eff_limit])
    has_more = (tok.offset + eff_limit) < len(items)
    next_cur = (
        encode_cursor(
            offset=tok.offset + eff_limit,
            scope=scope,
            filters_hash=fhash,
            generation=generation,
        )
        if has_more
        else None
    )
    eff_trunc = truncated_reason
    if eff_trunc is None and has_more:
        eff_trunc = "page_limit"
    return PageResult(
        items=page_items,
        next_cursor=next_cur,
        limit=eff_limit,
        total_scanned=len(items),
        incomplete=incomplete,
        truncated_reason=eff_trunc,
        coverage_state=coverage_state,
        generation=generation,
        reasons=list(reasons or []),
    )


__all__ = [
    "CursorToken",
    "DEFAULT_PAGE_LIMIT",
    "MAX_PAGE_LIMIT",
    "PageResult",
    "compute_filters_hash",
    "decode_cursor",
    "encode_cursor",
    "paginate_sequence",
    "validate_limit",
]
