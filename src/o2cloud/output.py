"""Agent interface contract — JSON envelopes, batch aggregation, stream rules.

This module is the single source of truth for the machine interface described in
``docs/agent-usage.md``. It is deliberately free of Typer/CLI coupling so the
envelope + exit-code logic is unit testable in isolation.

Stream rule
-----------
With ``--json`` **only** the JSON result goes to **stdout**; every log line,
progress bar, and prompt goes to **stderr**. ``--json`` implies non-interactive.
The :func:`emit_success` / :func:`emit_error` / :func:`emit_batch` helpers honour
this by writing the envelope to the *out* stream and nothing else.

Envelopes
---------
Success (single)::

    {"ok": true, "command": "<name>", "data": <result>}

Error (single)::

    {"ok": false, "command": "<name>",
     "error": {"code": "<slug>", "message": "...", "detail": {...}}}

Batch — ``data`` is **always** the per-item array (so it survives a nonzero
outcome). ``ok`` is ``true`` only when every item is ``ok``/``skipped``. When
``ok`` is ``false`` an aggregate ``error`` (code + ``counts`` breakdown)
accompanies the retained ``data``.

Batch aggregation precedence (deterministic process exit code)
--------------------------------------------------------------
* **single item** → that item's code.
* **batch, all same outcome** → that outcome's code
  (all ``ok`` → 0; all ``skipped`` → 0; all ``conflict`` → 4;
  all ``failed`` with **one** common cause → that cause's code).
* **batch, mixed** → any hard ``failed`` ⇒ 8; else any ``conflict`` ⇒ 4;
  else (only ``ok`` + intentional ``skipped``) ⇒ 0.

``skipped`` (intentional ``--skip``) and ``conflict`` (unresolved collision)
never collapse together.
"""

from __future__ import annotations

import dataclasses
import json
import re
import sys
from collections import Counter
from typing import IO, Any, Literal

from .errors import (
    EXIT_CONFLICT,
    EXIT_OK,
    EXIT_PARTIAL_BATCH,
    EXIT_USAGE,
    O2CloudError,
    UsageError,
    _redact_detail,
)
from .logging import redact

ItemStatus = Literal["ok", "skipped", "conflict", "failed"]

_STATUS_EXIT: dict[str, int] = {
    "ok": EXIT_OK,
    "skipped": EXIT_OK,
    "conflict": EXIT_CONFLICT,
}


@dataclasses.dataclass
class BatchItem:
    """One entry in a batch result.

    ``target`` names the item (a path/id). ``failed`` items additionally carry a
    ``code`` slug and an ``exit_code`` (usually derived from the causing
    :class:`~o2cloud.errors.O2CloudError`) so the aggregate exit code can honour
    the "single common cause" rule.
    """

    target: str
    status: ItemStatus
    message: str | None = None
    code: str | None = None
    exit_code: int | None = None
    detail: dict[str, Any] | None = None

    @classmethod
    def ok(cls, target: str, *, message: str | None = None, **detail: Any) -> BatchItem:
        return cls(target=target, status="ok", message=message, detail=detail or None)

    @classmethod
    def skipped(cls, target: str, *, message: str | None = None, **detail: Any) -> BatchItem:
        return cls(target=target, status="skipped", message=message, detail=detail or None)

    @classmethod
    def conflict(cls, target: str, *, message: str | None = None, **detail: Any) -> BatchItem:
        return cls(target=target, status="conflict", message=message, detail=detail or None)

    @classmethod
    def failed(cls, target: str, error: O2CloudError, **detail: Any) -> BatchItem:
        merged = {**error.detail, **detail} if (error.detail or detail) else None
        redacted_detail = _redact_detail(merged) if merged is not None else None
        return cls(
            target=target,
            status="failed",
            message=redact(error.message),
            code=error.code,
            exit_code=error.exit_code,
            detail=redacted_detail,
        )

    def item_exit_code(self) -> int:
        """The exit code this single item would produce on its own."""
        if self.status == "failed":
            return self.exit_code if self.exit_code is not None else EXIT_USAGE
        return _STATUS_EXIT[self.status]

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {"target": self.target, "status": self.status}
        if self.message is not None:
            payload["message"] = redact(self.message)
        if self.code is not None:
            payload["code"] = self.code
        if self.detail:
            payload["detail"] = _redact_detail(self.detail)
        return payload


# --- Pure envelope builders -------------------------------------------------
def success_envelope(command: str, data: Any) -> dict[str, Any]:
    """Build the single-result success envelope."""
    return {"ok": True, "command": command, "data": data}


def error_envelope(command: str, error: O2CloudError) -> dict[str, Any]:
    """Build the single-error envelope."""
    return {"ok": False, "command": command, "error": error.to_error_dict()}


def aggregate_exit_code(items: list[BatchItem]) -> int:
    """Compute the deterministic process exit code for a batch.

    Implements the batch aggregation precedence documented at module level.
    """
    if not items:
        return EXIT_OK
    if len(items) == 1:
        return items[0].item_exit_code()

    statuses = {it.status for it in items}

    # Homogeneous batches.
    if statuses == {"ok"} or statuses == {"skipped"} or statuses <= {"ok", "skipped"}:
        return EXIT_OK
    if statuses == {"conflict"}:
        return EXIT_CONFLICT
    if statuses == {"failed"}:
        failure_codes = {it.item_exit_code() for it in items}
        if len(failure_codes) == 1:
            return failure_codes.pop()
        return EXIT_PARTIAL_BATCH

    # Mixed batches: precedence failed > conflict > ok/skipped.
    if any(it.status == "failed" for it in items):
        return EXIT_PARTIAL_BATCH
    if any(it.status == "conflict" for it in items):
        return EXIT_CONFLICT
    return EXIT_OK


def _aggregate_error(command: str, items: list[BatchItem], exit_code: int) -> dict[str, Any]:
    counts = dict(Counter(it.status for it in items))
    failed = [it for it in items if it.status == "failed"]
    failure_codes = {it.code for it in failed if it.code}

    if exit_code == EXIT_CONFLICT and not failed:
        code = "conflict"
        message = "one or more destinations already exist (use --force/--skip/--rename)"
    elif exit_code == EXIT_PARTIAL_BATCH:
        code = "partial_failure"
        message = "batch completed with mixed failures"
    elif len(failure_codes) == 1:
        code = next(iter(failure_codes))
        message = "all items failed with a common cause"
    else:
        code = "partial_failure"
        message = "batch completed with failures"

    return {"code": code, "message": message, "counts": counts}


def batch_envelope(command: str, items: list[BatchItem]) -> tuple[dict[str, Any], int]:
    """Build the batch envelope and its deterministic exit code.

    Returns ``(envelope, exit_code)``. ``ok`` is ``True`` only when every item is
    ``ok``/``skipped``; otherwise an aggregate ``error`` (with a ``counts``
    breakdown) accompanies the always-present ``data`` array.
    """
    exit_code = aggregate_exit_code(items)
    data = [it.to_dict() for it in items]
    aggregate_ok = all(it.status in ("ok", "skipped") for it in items)

    envelope: dict[str, Any] = {"ok": aggregate_ok, "command": command, "data": data}
    if not aggregate_ok:
        envelope["error"] = _aggregate_error(command, items, exit_code)
    return envelope, exit_code


# --- Emission helpers -------------------------------------------------------
def _write_json(payload: dict[str, Any], out: IO[str]) -> None:
    json.dump(payload, out, ensure_ascii=False, indent=2, sort_keys=False)
    out.write("\n")
    out.flush()


def emit_success(
    command: str,
    data: Any,
    *,
    json_mode: bool,
    out: IO[str] | None = None,
    human: str | None = None,
) -> int:
    """Emit a single success result. Returns exit code 0."""
    stream = out if out is not None else sys.stdout
    if json_mode:
        _write_json(success_envelope(command, data), stream)
    else:
        stream.write((human if human is not None else _human_repr(data, command=command)) + "\n")
        stream.flush()
    return EXIT_OK


def emit_error(
    command: str,
    error: O2CloudError,
    *,
    json_mode: bool,
    out: IO[str] | None = None,
) -> int:
    """Emit a single error. Returns the error's exit code.

    Per the stream rule, the JSON error envelope goes to stdout so an agent can
    always parse a machine-readable result; the human form does too (it *is* the
    command's result), while logs live on stderr.
    """
    stream = out if out is not None else sys.stdout
    if json_mode:
        _write_json(error_envelope(command, error), stream)
    else:
        stream.write(f"error [{error.code}]: {sanitize_terminal_text(redact(error.message))}\n")
        stream.flush()
    return error.exit_code


def emit_batch(
    command: str,
    items: list[BatchItem],
    *,
    json_mode: bool,
    out: IO[str] | None = None,
) -> int:
    """Emit a batch result. Returns the aggregate exit code."""
    stream = out if out is not None else sys.stdout
    envelope, exit_code = batch_envelope(command, items)
    if json_mode:
        _write_json(envelope, stream)
    else:
        for item in items:
            line = f"{item.status:>8}  {sanitize_terminal_text(item.target)}"
            if item.message:
                line += f"  — {sanitize_terminal_text(redact(item.message))}"
            stream.write(line + "\n")
        stream.flush()
    return exit_code


_SIZE_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([a-zA-Z]*)\s*$")
_SIZE_UNITS: dict[str, int] = {
    "": 1,
    "b": 1,
    "k": 1024,
    "ki": 1024,
    "kib": 1024,
    "kb": 1000,
    "m": 1024**2,
    "mi": 1024**2,
    "mib": 1024**2,
    "mb": 1000**2,
    "g": 1024**3,
    "gi": 1024**3,
    "gib": 1024**3,
    "gb": 1000**3,
    "t": 1024**4,
    "ti": 1024**4,
    "tib": 1024**4,
    "tb": 1000**4,
}


def parse_size(spec: str) -> int:
    """Parse a human byte-size spec (e.g. ``500K``, ``10M``, ``1.5GiB``, ``100MB``).

    Binary suffixes (``K``/``KiB``, ``M``/``MiB``, ``G``/``GiB``, ``T``/``TiB``)
    use powers of 1024; SI suffixes (``KB``, ``MB``, ``GB``, ``TB``) use powers
    of 1000. Raises :class:`UsageError` on invalid input.
    """
    m = _SIZE_RE.match(spec)
    if not m:
        raise UsageError(f"invalid size specification {spec!r} (examples: 500K, 10M, 2GiB, 1024)")
    value = float(m.group(1))
    unit = m.group(2).lower()
    factor = _SIZE_UNITS.get(unit)
    if factor is None:
        raise UsageError(
            f"unknown size unit {m.group(2)!r} in {spec!r} (use B, K/KB/KiB, M/MB/MiB, G/GB/GiB, T)"
        )
    return int(value * factor)


def matches_size(
    size: int | None,
    *,
    min_size: int | None = None,
    max_size: int | None = None,
) -> bool:
    """Return True if *size* satisfies optional inclusive ``[min_size, max_size]`` bounds."""
    if min_size is None and max_size is None:
        return True
    if size is None:
        return False
    if min_size is not None and size < min_size:
        return False
    return not (max_size is not None and size > max_size)


def format_bytes(num_bytes: int | None) -> str:
    """Format a byte count as a compact binary-unit string (e.g. ``1.5 MiB``)."""
    if num_bytes is None:
        return "-"
    if num_bytes < 0:
        return "unlimited"
    size = float(num_bytes)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if size < 1024.0 or unit == "TiB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{num_bytes} B"  # pragma: no cover


_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ANSI_OTHER_RE = re.compile(r"\x1b[@-Z\\-_]")
_BIDI_AND_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]")


def sanitize_terminal_text(text: str) -> str:
    """Strip ANSI/OSC escape sequences, C0/C1 control chars, and Unicode BiDi overrides."""
    cleaned = _ANSI_OSC_RE.sub("", text)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _ANSI_OTHER_RE.sub("", cleaned)
    return _BIDI_AND_CTRL_RE.sub("", cleaned)


def _format_table(
    headers: list[str], rows: list[list[str]], *, right_align: frozenset[int] = frozenset()
) -> str:
    safe_headers = [sanitize_terminal_text(h) for h in headers]
    safe_rows = [[sanitize_terminal_text(cell) for cell in row] for row in rows]
    widths = [len(h) for h in safe_headers]
    for row in safe_rows:
        for i, cell in enumerate(row):
            widths[i] = max(widths[i], len(cell))

    def _fmt(row: list[str]) -> str:
        parts = [
            cell.rjust(widths[i]) if i in right_align else cell.ljust(widths[i])
            for i, cell in enumerate(row)
        ]
        return "  ".join(parts).rstrip()

    lines = [_fmt(safe_headers), _fmt(["-" * w for w in widths])]
    lines.extend(_fmt(r) for r in safe_rows)
    return "\n".join(lines)


def _human_media_list(items: list[dict[str, Any]]) -> str:
    if not items:
        return "(empty)"
    rows: list[list[str]] = []
    for it in items:
        kind = str(it.get("mediatype") or "file")
        size = "-" if kind == "folder" else format_bytes(it.get("size"))
        label = str(it.get("path") or it.get("name") or it.get("id") or "")
        rows.append([kind, size, label])
    return _format_table(["TYPE", "SIZE", "NAME"], rows, right_align=frozenset({1}))


def _human_quota(data: dict[str, Any]) -> str:
    nolimit = bool(data.get("nolimit"))
    total = "unlimited" if nolimit else format_bytes(data.get("quota"))
    used = format_bytes(data.get("used"))
    free = "unlimited" if nolimit else format_bytes(data.get("free"))
    trash = format_bytes(data.get("softdeleted"))
    lines = [f"Used:  {used} / {total}", f"Free:  {free}", f"Trash: {trash}"]
    counts = data.get("counts")
    if isinstance(counts, dict):
        parts = [f"{k}={counts[k]}" for k in ("file", "picture", "video", "audio") if k in counts]
        total_cnt = counts.get("total")
        lines.append(f"Items: {total_cnt} ({', '.join(parts)})")
    return "\n".join(lines)


def _human_du(data: dict[str, Any]) -> str:
    path = sanitize_terminal_text(str(data.get("path", "/")))
    total = format_bytes(data.get("total_bytes"))
    files = data.get("files", 0)
    folders = data.get("folders", 0)
    lines = [f"{path}  {total}  ({files} files, {folders} folders)"]
    by_type = data.get("by_type")
    if isinstance(by_type, dict) and by_type:
        parts = [
            f"{k}: {v.get('count', 0)} ({format_bytes(v.get('bytes'))})"
            for k, v in by_type.items()
            if isinstance(v, dict)
        ]
        lines.append("By type: " + ", ".join(parts))
    children = data.get("children")
    if isinstance(children, list) and children:
        rows = [
            [format_bytes(c.get("bytes")), str(c.get("files", 0)), str(c.get("path", ""))]
            for c in children
            if isinstance(c, dict)
        ]
        if rows:
            lines.append("")
            lines.append(
                _format_table(["SIZE", "FILES", "PATH"], rows, right_align=frozenset({0, 1}))
            )
    return "\n".join(lines)


def _human_labels(items: list[dict[str, Any]]) -> str:
    if not items:
        return "(no labels)"
    rows = [
        [
            str(it.get("id", "")),
            str(it.get("count") if it.get("count") is not None else "-"),
            str(it.get("name") or it.get("id") or ""),
        ]
        for it in items
    ]
    return _format_table(["ID", "ITEMS", "NAME"], rows, right_align=frozenset({1}))


def _human_sync(data: dict[str, Any]) -> str:
    direction = data.get("direction", "two-way")
    dry_run = bool(data.get("dry_run"))
    header = f"sync ({direction}{' — dry-run' if dry_run else ''})"
    actions = data.get("actions")
    if not isinstance(actions, list) or not actions:
        return f"{header}: already in sync"
    rows = [
        [str(a.get("op", "")), str(a.get("path", "")), str(a.get("reason") or "")]
        for a in actions
        if isinstance(a, dict)
    ]
    lines = [header, _format_table(["ACTION", "PATH", "REASON"], rows)]
    conflicts = data.get("conflicts", 0)
    failures = data.get("failures", 0)
    if conflicts or failures:
        lines.append(f"Summary: {conflicts} conflict(s), {failures} failure(s)")
    return "\n".join(lines)


def _human_stat(data: dict[str, Any]) -> str:
    kind = sanitize_terminal_text(str(data.get("mediatype") or "file"))
    lines = [
        f"Name:   {sanitize_terminal_text(str(data.get('name') or data.get('id') or '-'))}",
        f"ID:     {sanitize_terminal_text(str(data.get('id') or '-'))}",
        f"Type:   {kind}",
    ]
    if kind != "folder":
        lines.append(f"Size:   {format_bytes(data.get('size'))}")
    if data.get("etag"):
        lines.append(f"ETag:   {sanitize_terminal_text(str(data['etag']))}")
    if data.get("folder_id"):
        lines.append(f"Parent: {sanitize_terminal_text(str(data['folder_id']))}")
    if data.get("date") is not None:
        lines.append(f"Date:   {sanitize_terminal_text(str(data['date']))}")
    return "\n".join(lines)


def _human_whoami(data: dict[str, Any]) -> str:
    fields = [
        ("Account ID", data.get("userid") or data.get("account_id")),
        ("Username", data.get("username")),
        ("Email", data.get("email")),
        ("MSISDN", data.get("msisdn")),
    ]
    lines = [f"{label}: {sanitize_terminal_text(str(val))}" for label, val in fields if val]
    return "\n".join(lines) if lines else json.dumps(data, ensure_ascii=False, indent=2)


def _human_account(data: dict[str, Any]) -> str:
    acct = data.get("account")
    lines: list[str] = []
    if isinstance(acct, dict):
        lines.append(_human_whoami(acct))
    plans = data.get("plans")
    if isinstance(plans, list) and plans:
        plan_strs = [
            f"{sanitize_terminal_text(str(p.get('name') or 'plan'))} "
            f"({sanitize_terminal_text(str(p.get('quota')))})"
            for p in plans
            if isinstance(p, dict)
        ]
        if plan_strs:
            lines.append("Plans: " + ", ".join(plan_strs))
    return "\n".join(lines) if lines else json.dumps(data, ensure_ascii=False, indent=2)


def _human_share(data: Any) -> str:
    if isinstance(data, list):
        items = [x for x in data if isinstance(x, dict)]
        if not items:
            return "(no share links)"
        rows = [
            [
                str(it.get("id", "")),
                str(it.get("kind", "media")),
                str(it.get("name") or it.get("item_id") or it.get("folder_id") or "-"),
                str(it.get("url") or "-"),
            ]
            for it in items
        ]
        return _format_table(["ID", "KIND", "TARGET", "URL"], rows)
    if isinstance(data, dict):
        url = data.get("url")
        sid = data.get("id")
        kind = sanitize_terminal_text(str(data.get("kind", "media")))
        if sid or url:
            safe_sid = sanitize_terminal_text(str(sid or "-"))
            safe_url = sanitize_terminal_text(str(url or "-"))
            return f"shared ({kind}) id={safe_sid}  url={safe_url}"
    return json.dumps(data, ensure_ascii=False, indent=2)


def _human_trash(items: list[dict[str, Any]]) -> str:
    if not items:
        return "(trash is empty)"
    rows = [
        [
            str(it.get("id", "")),
            str(it.get("mediatype") or it.get("kind") or "media"),
            str(it.get("name") or it.get("id") or ""),
        ]
        for it in items
    ]
    return _format_table(["ID", "TYPE", "NAME"], rows)


def _human_dedupe(data: dict[str, Any]) -> str:
    path = sanitize_terminal_text(str(data.get("path", "/")))
    by = data.get("by", "etag")
    groups = data.get("groups", [])
    dup_count = data.get("duplicate_files", 0)
    wasted = format_bytes(data.get("wasted_bytes", 0))
    lines = [
        f"dedupe {path} (by={by}, groups={len(groups)}, duplicates={dup_count}, "
        f"reclaimable={wasted})"
    ]
    if not groups:
        lines.append("No duplicates found.")
        return "\n".join(lines)
    rows: list[list[str]] = []
    for g in groups:
        if not isinstance(g, dict):
            continue
        keep = g.get("keep", {})
        dups = g.get("duplicates", [])
        keep_path = keep.get("path") or keep.get("name") or keep.get("id") or ""
        for d in dups:
            if not isinstance(d, dict):
                continue
            dup_path = d.get("path") or d.get("name") or d.get("id") or ""
            rows.append([format_bytes(d.get("size")), str(keep_path), str(dup_path)])
    if rows:
        lines.append("")
        lines.append(_format_table(["SIZE", "KEEP", "DUPLICATE"], rows, right_align=frozenset({0})))
    trashed = data.get("trashed", 0)
    if trashed:
        lines.append(f"Moved {trashed} duplicate(s) to trash.")
    return "\n".join(lines)


def _human_repr(data: Any, *, command: str | None = None) -> str:
    if isinstance(data, str):
        return data
    if command in ("ls", "tree", "search") and isinstance(data, list):
        return _human_media_list([x for x in data if isinstance(x, dict)])
    if command == "stat" and isinstance(data, dict):
        return _human_stat(data)
    if command == "whoami" and isinstance(data, dict):
        return _human_whoami(data)
    if command == "account" and isinstance(data, dict):
        return _human_account(data)
    if command == "quota" and isinstance(data, dict):
        return _human_quota(data)
    if command == "du" and isinstance(data, dict):
        return _human_du(data)
    if command == "dedupe" and isinstance(data, dict):
        return _human_dedupe(data)
    if command == "labels" and isinstance(data, list):
        return _human_labels([x for x in data if isinstance(x, dict)])
    if command == "share":
        return _human_share(data)
    if command == "trash" and isinstance(data, list):
        return _human_trash([x for x in data if isinstance(x, dict)])
    if command == "sync" and isinstance(data, dict):
        return _human_sync(data)
    return json.dumps(data, ensure_ascii=False, indent=2)


__all__ = [
    "BatchItem",
    "ItemStatus",
    "format_bytes",
    "parse_size",
    "matches_size",
    "sanitize_terminal_text",
    "success_envelope",
    "error_envelope",
    "batch_envelope",
    "aggregate_exit_code",
    "emit_success",
    "emit_error",
    "emit_batch",
]
