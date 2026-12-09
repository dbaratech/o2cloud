"""Interactive ``ncdu``-inspired Rich TUI for exploring O2 Cloud storage usage.

Architecture (pure MVC for 100% headless testability):

* :func:`build_tree_index` builds a hierarchical tree of :class:`TuiNode`s with
  rolled-up recursive sizes and file/folder counts from a flat ``MediaItem`` list
  (either live SAPI ``service.tree()`` or offline SQLite ``MetadataIndex``).
* :class:`TuiState` is a pure state machine handling keyboard navigation, sorting,
  filtering, inspector drawer, help overlay, confirmed soft-delete, background
  operation status, and ``item_id``-preserving selection.
* :func:`render_tui` builds an adaptive Rich renderable (:class:`rich.console.Group`)
  that scales cleanly down to 48 columns, while :func:`render_tui_plain` produces a
  linear screen-reader-friendly text snapshot without ANSI chrome.
* :func:`decode_posix_bytes` / :func:`read_key_posix` handle multibyte UTF-8,
  combining characters, ANSI CSI/SS3 sequences, F10, and bracketed paste on POSIX
  terminals; :func:`decode_windows_key` / :func:`read_key_windows` handle Windows
  ConPTY input via ``msvcrt`` with zero POSIX-only top-level imports.
* :func:`run_tui` binds raw terminal key reading to :class:`rich.live.Live` with a
  non-blocking background worker thread and guaranteed terminal restoration.
"""

from __future__ import annotations

import os
import queue
import select
import sys
import threading
import time
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .api.models import MediaItem
from .errors import AuthError, NetworkError, O2CloudError
from .output import format_bytes, sanitize_terminal_text
from .paths import normalize_remote, remote_basename, remote_join, remote_parent

SortField = Literal["size", "name", "date"]

_SORT_CYCLE: tuple[SortField, ...] = ("size", "name", "date")

_TYPE_BADGES: dict[str, str] = {
    "folder": "dir",
    "picture": "pic",
    "video": "vid",
    "audio": "aud",
    "file": "file",
}

_POSIX_ESC_MAP: dict[bytes, str] = {
    b"[A": "UP",
    b"[B": "DOWN",
    b"[C": "RIGHT",
    b"[D": "LEFT",
    b"OA": "UP",
    b"OB": "DOWN",
    b"OC": "RIGHT",
    b"OD": "LEFT",
    b"[H": "HOME",
    b"[F": "END",
    b"OH": "HOME",
    b"OF": "END",
    b"[1~": "HOME",
    b"[4~": "END",
    b"[7~": "HOME",
    b"[8~": "END",
    b"[5~": "PGUP",
    b"[6~": "PGDN",
    b"[21~": "F10",
}

_WIN_EXT_MAP: dict[str, str] = {
    "H": "UP",
    "P": "DOWN",
    "M": "RIGHT",
    "K": "LEFT",
    "G": "HOME",
    "O": "END",
    "I": "PGUP",
    "Q": "PGDN",
    "D": "F10",
}


def _norm_search(text: str) -> str:
    """Normalize text to NFC + casefold so accents match regardless of NFD/NFC input."""
    return unicodedata.normalize("NFC", text).casefold()


def _is_filter_char(key: str) -> bool:
    """Return True if *key* is a single Unicode character accepted in live filter mode."""
    if len(key) != 1:
        return False
    cat = unicodedata.category(key)
    if cat.startswith("M"):  # combining accent / diacritic mark
        return True
    return key.isprintable()


def format_tui_timestamp(raw_date: int | None) -> str:
    """Format a SAPI epoch timestamp (ms or s) as human-readable UTC text."""
    if raw_date is None or raw_date <= 0:
        return "-"
    # SAPI timestamps are typically epoch milliseconds (> 1e11); accept seconds too.
    seconds = raw_date / 1000.0 if raw_date >= 100_000_000_000 else float(raw_date)
    try:
        dt = datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return str(raw_date)
    return dt.strftime("%Y-%m-%d %H:%M UTC")


def _recovery_hint_for_error(exc: Exception) -> str:
    if isinstance(exc, AuthError):
        return "Session expired — run 'o2cloud login' and press R to retry."
    if isinstance(exc, NetworkError):
        return "Check your network connection and press R to retry."
    return "Inspect details or run 'o2cloud doctor' for diagnostics."


@dataclass
class TuiNode:
    """One folder or file node inside the TUI hierarchy."""

    path: str
    name: str
    is_dir: bool
    mediatype: str = "file"
    item_id: str = ""
    size: int = 0
    recursive_bytes: int = 0
    recursive_files: int = 0
    recursive_folders: int = 0
    etag: str | None = None
    date: int | None = None
    url: str | None = None
    children: dict[str, TuiNode] = field(default_factory=dict)


def build_tree_index(root_path: str, entries: Sequence[MediaItem]) -> TuiNode:
    """Build a rolled-up :class:`TuiNode` hierarchy rooted at *root_path*."""
    norm_root = normalize_remote(root_path)
    root_name = "/" if norm_root == "/" else remote_basename(norm_root)
    root = TuiNode(path=norm_root, name=root_name, is_dir=True, mediatype="folder")
    prefix = norm_root.rstrip("/")

    def _ensure_dir_node(rel_parts: list[str]) -> TuiNode:
        cur = root
        cur_path = norm_root
        for part in rel_parts:
            cur_path = remote_join(cur_path, part)
            child = cur.children.get(part)
            if child is None:
                child = TuiNode(path=cur_path, name=part, is_dir=True, mediatype="folder")
                cur.children[part] = child
            cur = child
        return cur

    for entry in entries:
        full = normalize_remote(entry.path or remote_join(norm_root, entry.name or entry.id))
        if prefix:
            if not full.startswith(prefix + "/"):
                continue
            rel = full[len(prefix) + 1 :]
        else:
            rel = full.lstrip("/")
        parts = [p for p in rel.split("/") if p]
        if not parts:
            continue

        if entry.mediatype == "folder":
            folder_node = _ensure_dir_node(parts)
            folder_node.item_id = entry.id
            folder_node.date = entry.date
        else:
            parent_node = _ensure_dir_node(parts[:-1])
            leaf_name = entry.name or parts[-1]
            # Disambiguate rare duplicate display names inside the same folder.
            child_key = (
                leaf_name if leaf_name not in parent_node.children else f"{leaf_name}#{entry.id}"
            )
            parent_node.children[child_key] = TuiNode(
                path=full,
                name=leaf_name,
                is_dir=False,
                mediatype=entry.mediatype or "file",
                item_id=entry.id,
                size=entry.size or 0,
                recursive_bytes=entry.size or 0,
                recursive_files=1,
                recursive_folders=0,
                etag=entry.etag,
                date=entry.date,
                url=entry.url,
            )

    _recompute_totals(root)
    return root


def _recompute_totals(node: TuiNode) -> tuple[int, int, int]:
    if not node.is_dir:
        node.recursive_bytes = node.size
        node.recursive_files = 1
        node.recursive_folders = 0
        return node.size, 1, 0
    total_bytes = 0
    total_files = 0
    total_folders = 0
    for child in node.children.values():
        b, f, d = _recompute_totals(child)
        total_bytes += b
        total_files += f
        total_folders += d + (1 if child.is_dir else 0)
    node.recursive_bytes = total_bytes
    node.recursive_files = total_files
    node.recursive_folders = total_folders
    return total_bytes, total_files, total_folders


def _usage_bar(fraction: float, width: int = 12) -> str:
    clamped = max(0.0, min(1.0, fraction))
    filled = int(round(clamped * width))
    return "█" * filled + "░" * (width - filled)


def _node_identity(node: TuiNode) -> str:
    """Stable focus identity preferring remote ``item_id`` over path/name."""
    return f"id:{node.item_id}" if node.item_id else f"path:{node.path}"


class TuiState:
    """Pure interactive state machine for ``o2cloud tui``."""

    def __init__(
        self,
        root_node: TuiNode,
        *,
        read_only: bool = False,
        source_label: str = "live",
        sort_by: SortField = "size",
        reverse: bool = True,
        viewport_rows: int = 18,
        profile: str = "default",
        cache_status: str | None = None,
        loading: bool = False,
    ) -> None:
        self.root_node = root_node
        self.root_path = root_node.path
        self.current_path = root_node.path
        self.read_only = read_only
        self.source_label = source_label
        self.sort_by: SortField = sort_by
        self.reverse = reverse
        self.viewport_rows = max(5, viewport_rows)
        self.profile = profile
        self.cache_status = cache_status
        self.loading = loading
        self.busy_action: str | None = None
        self.last_error: str | None = None
        self.recovery_hint: str | None = None
        self.selected_index = 0
        self.scroll_offset = 0
        self.filter_text = ""
        self.filter_mode = False
        self.show_inspector = False
        self.show_help = False
        self.confirm_delete = False
        self.status_message = (
            "Loading directory tree..."
            if loading
            else "Ready — press ? for help, q or F10 to quit."
        )
        self.quit_requested = False
        self._cursor_memory: dict[str, str] = {}

    @property
    def current_node(self) -> TuiNode:
        node = self._find_node(self.current_path)
        return node if node is not None else self.root_node

    def _find_node(self, target_path: str) -> TuiNode | None:
        norm = normalize_remote(target_path)
        if norm == self.root_path:
            return self.root_node
        prefix = self.root_path.rstrip("/")
        rel = (
            norm[len(prefix) + 1 :]
            if prefix and norm.startswith(prefix + "/")
            else norm.lstrip("/")
        )
        cur = self.root_node
        for seg in (p for p in rel.split("/") if p):
            nxt = cur.children.get(seg)
            if nxt is None:
                for cand in cur.children.values():
                    if cand.name == seg and cand.is_dir:
                        nxt = cand
                        break
            if nxt is None:
                return None
            cur = nxt
        return cur

    def visible_children(self) -> list[TuiNode]:
        """Return the filtered and sorted children of :attr:`current_node`."""
        nodes = list(self.current_node.children.values())
        if self.filter_text:
            needle = _norm_search(self.filter_text)
            nodes = [n for n in nodes if needle in _norm_search(n.name)]

        if self.sort_by == "name":
            nodes.sort(key=lambda n: (not n.is_dir, _norm_search(n.name)), reverse=self.reverse)
        elif self.sort_by == "date":
            nodes.sort(
                key=lambda n: (n.date if n.date is not None else -1, _norm_search(n.name)),
                reverse=self.reverse,
            )
        else:  # size
            nodes.sort(
                key=lambda n: (n.recursive_bytes, _norm_search(n.name)),
                reverse=self.reverse,
            )
        return nodes

    def selected_node(self) -> TuiNode | None:
        items = self.visible_children()
        if not items:
            return None
        self._clamp_selection(len(items))
        return items[self.selected_index]

    def _select_by_identity(self, identity: str | None) -> None:
        items = self.visible_children()
        if identity:
            for idx, item in enumerate(items):
                if _node_identity(item) == identity:
                    self.selected_index = idx
                    self._clamp_selection(len(items))
                    return
        self._clamp_selection(len(items))

    def _clamp_selection(self, total: int) -> None:
        if total <= 0:
            self.selected_index = 0
            self.scroll_offset = 0
            return
        self.selected_index = max(0, min(self.selected_index, total - 1))
        if self.selected_index < self.scroll_offset:
            self.scroll_offset = self.selected_index
        elif self.selected_index >= self.scroll_offset + self.viewport_rows:
            self.scroll_offset = self.selected_index - self.viewport_rows + 1

    def remove_node_from_tree(self, target: TuiNode) -> None:
        """Remove *target* from the in-memory tree and recompute rolled-up totals."""
        parent = self._find_node(remote_parent(target.path)) or self.current_node
        for key, child in list(parent.children.items()):
            if child is target or (target.item_id and child.item_id == target.item_id):
                del parent.children[key]
                break
        _recompute_totals(self.root_node)
        self._clamp_selection(len(self.visible_children()))

    def replace_tree(self, new_root: TuiNode) -> None:
        """Reload tree data while preserving current directory and selected item by ID."""
        prev_sel = self.selected_node()
        prev_id = _node_identity(prev_sel) if prev_sel is not None else None
        self.root_node = new_root
        self.root_path = new_root.path
        self.loading = False
        if self._find_node(self.current_path) is None:
            self.current_path = self.root_path
        self._select_by_identity(prev_id)

    def record_error(self, prefix: str, exc: Exception) -> None:
        """Record an error cleanly while preserving cursor focus and recovery guidance."""
        from .logging import redact

        msg = redact(exc.message if isinstance(exc, O2CloudError) else str(exc))
        self.last_error = msg
        self.recovery_hint = _recovery_hint_for_error(exc)
        self.status_message = f"{prefix}: {msg}"

    def clear_error(self) -> None:
        self.last_error = None
        self.recovery_hint = None

    def handle_key(
        self,
        key: str,
        *,
        on_download: Callable[[TuiNode], str] | None = None,
        on_trash: Callable[[TuiNode], str] | None = None,
        on_url: Callable[[TuiNode], str] | None = None,
        on_refresh: Callable[[], TuiNode] | None = None,
        dispatch_async: Callable[[str, Callable[[], Any]], None] | None = None,
    ) -> None:
        """Process one normalized key token and update state.

        When *dispatch_async* is provided (used by :func:`run_tui`), long-running
        I/O callbacks run in a background worker thread so navigation remains
        responsive while transfers or refreshes execute.
        """
        if key == "CTRL_C":
            self.quit_requested = True
            return

        # 1. Confirm-delete modal takes precedence.
        if self.confirm_delete:
            self.confirm_delete = False
            target = self.selected_node()
            if key in ("y", "Y") and target is not None:
                if on_trash is None:
                    self.status_message = "Trash action unavailable in this mode."
                elif dispatch_async is not None:
                    self.busy_action = f"Moving '{target.name}' to trash..."
                    self.status_message = self.busy_action
                    dispatch_async(
                        f"trash:{_node_identity(target)}", lambda: (target, on_trash(target))
                    )
                else:
                    try:
                        msg = on_trash(target)
                        self.remove_node_from_tree(target)
                        self.clear_error()
                        self.status_message = msg
                    except Exception as exc:
                        self.record_error("Error", exc)
            else:
                self.status_message = "Cancelled move to trash."
            return

        # 2. Live filter typing mode.
        if self.filter_mode:
            if key == "ESC":
                self.filter_text = ""
                self.filter_mode = False
                self._clamp_selection(len(self.visible_children()))
                self.status_message = "Filter cleared."
            elif key == "ENTER":
                self.filter_mode = False
                self.status_message = (
                    f"Filter active: '{self.filter_text}' (Esc to clear)"
                    if self.filter_text
                    else "Filter cleared."
                )
            elif key == "BACKSPACE":
                self.filter_text = self.filter_text[:-1]
                self._clamp_selection(len(self.visible_children()))
            elif _is_filter_char(key):
                self.filter_text = unicodedata.normalize("NFC", self.filter_text + key)
                self._clamp_selection(len(self.visible_children()))
            return

        # 3. Normal mode keys.
        items = self.visible_children()
        total = len(items)

        if key in ("q", "F10"):
            self.quit_requested = True
            return
        if key == "?":
            self.show_help = not self.show_help
            return
        if key == "ESC":
            if self.show_help:
                self.show_help = False
            elif self.filter_text:
                self.filter_text = ""
                self._clamp_selection(len(self.visible_children()))
                self.status_message = "Filter cleared."
            elif self.show_inspector:
                self.show_inspector = False
            elif self.last_error:
                self.clear_error()
                self.status_message = "Ready."
            return
        if key in ("UP", "k"):
            self.selected_index -= 1
            self._clamp_selection(total)
            return
        if key in ("DOWN", "j"):
            self.selected_index += 1
            self._clamp_selection(total)
            return
        if key in ("HOME", "g"):
            self.selected_index = 0
            self._clamp_selection(total)
            return
        if key in ("END", "G"):
            self.selected_index = max(0, total - 1)
            self._clamp_selection(total)
            return
        if key == "PGUP":
            self.selected_index -= self.viewport_rows
            self._clamp_selection(total)
            return
        if key == "PGDN":
            self.selected_index += self.viewport_rows
            self._clamp_selection(total)
            return
        if key in ("ENTER", "RIGHT", "l"):
            sel = self.selected_node()
            if sel is None:
                return
            if sel.is_dir:
                self._cursor_memory[self.current_path] = _node_identity(sel)
                self.current_path = sel.path
                self.filter_text = ""
                self.selected_index = 0
                self.scroll_offset = 0
                self._restore_cursor()
                self.status_message = f"Entered {sel.path}"
            else:
                self.show_inspector = not self.show_inspector
            return
        if key in ("BACKSPACE", "LEFT", "h"):
            if self.current_path == self.root_path:
                self.status_message = f"Already at root ({self.root_path})."
                return
            parent = remote_parent(self.current_path)
            if self.root_path != "/" and not parent.startswith(self.root_path):
                parent = self.root_path
            self.current_path = parent
            self.filter_text = ""
            self.selected_index = 0
            self.scroll_offset = 0
            self._restore_cursor()
            self.status_message = f"Up to {self.current_path}"
            return
        if key == "s":
            prev_sel = self.selected_node()
            prev_id = _node_identity(prev_sel) if prev_sel is not None else None
            idx = (_SORT_CYCLE.index(self.sort_by) + 1) % len(_SORT_CYCLE)
            self.sort_by = _SORT_CYCLE[idx]
            self.reverse = self.sort_by in ("size", "date")
            self._select_by_identity(prev_id)
            self.status_message = f"Sorted by {self.sort_by} ({'desc' if self.reverse else 'asc'})"
            return
        if key == "r":
            prev_sel = self.selected_node()
            prev_id = _node_identity(prev_sel) if prev_sel is not None else None
            self.reverse = not self.reverse
            self._select_by_identity(prev_id)
            self.status_message = f"Sorted by {self.sort_by} ({'desc' if self.reverse else 'asc'})"
            return
        if key == "/":
            self.filter_mode = True
            self.status_message = "Type to filter by name (Enter to keep, Esc to clear)..."
            return
        if key == "i":
            self.show_inspector = not self.show_inspector
            return
        if key == "d":
            sel = self.selected_node()
            if sel is None:
                return
            if on_download is None:
                self.status_message = "Download unavailable in this mode."
                return
            if dispatch_async is not None:
                dl_target = sel
                self.busy_action = f"Downloading '{dl_target.name}'..."
                self.status_message = self.busy_action
                dispatch_async("download", lambda: on_download(dl_target))
                return
            try:
                self.status_message = on_download(sel)
                self.clear_error()
            except Exception as exc:
                self.record_error("Download failed", exc)
            return
        if key == "u":
            sel = self.selected_node()
            if sel is None or sel.is_dir:
                self.status_message = "Select a file to resolve its signed download URL."
                return
            if on_url is None:
                self.status_message = "URL lookup unavailable in this mode."
                return
            if dispatch_async is not None:
                url_target = sel
                self.busy_action = f"Resolving URL for '{url_target.name}'..."
                self.status_message = self.busy_action
                dispatch_async("url", lambda: on_url(url_target))
                return
            try:
                self.status_message = on_url(sel)
                self.clear_error()
            except Exception as exc:
                self.record_error("URL error", exc)
            return
        if key in ("D", "x"):
            sel = self.selected_node()
            if sel is None:
                return
            if self.read_only:
                self.status_message = "Blocked: TUI is running in --read-only mode."
                return
            impact = (
                f"{sel.recursive_files} files, {format_bytes(sel.recursive_bytes)}"
                if sel.is_dir
                else format_bytes(sel.size)
            )
            self.confirm_delete = True
            self.status_message = (
                f"Move '{sel.name}' to O2 Cloud trash "
                f"({impact}, profile: {self.profile})? Press [y] to confirm, any other key cancels."
            )
            return
        if key == "R":
            if on_refresh is None:
                self.status_message = "Refresh unavailable in this mode."
                return
            if dispatch_async is not None:
                self.busy_action = f"Refreshing {self.root_path}..."
                self.status_message = self.busy_action
                dispatch_async("refresh", on_refresh)
                return
            try:
                new_root = on_refresh()
                self.replace_tree(new_root)
                self.clear_error()
                self.status_message = f"Refreshed {self.root_path} ({self.source_label})."
            except Exception as exc:
                self.record_error("Refresh failed", exc)
            return

    def _restore_cursor(self) -> None:
        remembered = self._cursor_memory.get(self.current_path)
        items = self.visible_children()
        if remembered:
            for idx, item in enumerate(items):
                if _node_identity(item) == remembered or item.name == remembered:
                    self.selected_index = idx
                    break
        self._clamp_selection(len(items))


def _empty_state_message(state: TuiState) -> str:
    if state.loading:
        return "(loading directory tree...)"
    if state.filter_text:
        return f"(no items match filter '/{state.filter_text}' — press Esc to clear)"
    return "(empty directory)"


def _footer_hints(state: TuiState, *, compact: bool) -> str:
    if compact:
        parts = ["j/k:nav", "Ent:open", "Bksp:up", "/:flt", "d:dl"]
        if not state.read_only:
            parts.append("D:del")
        parts.extend(["?:hlp", "q:quit"])
        return " ".join(parts)
    parts = [
        "↑↓/jk:nav",
        "Enter:open",
        "Bksp:up",
        "s:sort",
        "r:rev",
        "/:filter",
        "i:info",
        "d:download",
        "u:url",
    ]
    if not state.read_only:
        parts.append("D:trash")
    parts.extend(["R:refresh", "?:help", "q/F10:quit"])
    return "  ".join(parts)


def render_tui(state: TuiState, *, width: int = 100) -> RenderableType:
    """Render the current :class:`TuiState` into an adaptive Rich renderable tree."""
    effective_width = max(40, width)
    compact = effective_width < 60
    medium = 60 <= effective_width < 80

    cur = state.current_node
    items = state.visible_children()
    state._clamp_selection(len(items))

    # --- Header -----------------------------------------------------------
    badges = [f"[{state.source_label}]"]
    if state.cache_status:
        badges.append(f"[{state.cache_status}]")
    if state.read_only:
        badges.append("[read-only]")
    if state.busy_action:
        badges.append("[busy]")
    order = f"{state.sort_by} {'↓' if state.reverse else '↑'}"
    header = Text()
    header.append("o2cloud TUI ", style="bold cyan")
    header.append(f"{' '.join(badges)} ", style="dim")
    safe_cur_path = sanitize_terminal_text(cur.path)
    header.append(f"{safe_cur_path} ", style="bold white")
    if compact:
        header.append(f"({format_bytes(cur.recursive_bytes)} · {order})", style="green")
    else:
        header.append(
            f"({format_bytes(cur.recursive_bytes)} · "
            f"{cur.recursive_files} files · {cur.recursive_folders} dirs · sort: {order})",
            style="green",
        )
    if state.filter_mode or state.filter_text:
        cursor = "▌" if state.filter_mode else ""
        header.append(
            f"  filter: /{sanitize_terminal_text(state.filter_text)}{cursor}",
            style="bold yellow",
        )

    # --- Main ncdu table (responsive down to 48 cols) ---------------------
    table = Table(expand=True, box=None, pad_edge=False)
    table.add_column("", width=2, no_wrap=True)
    if not compact and not medium:
        table.add_column("USAGE", width=19, no_wrap=True)
        table.add_column("SIZE", justify="right", width=10, no_wrap=True)
        table.add_column("TYPE", width=5, no_wrap=True)
        table.add_column("NAME", overflow="ellipsis")
    elif medium:
        table.add_column("PCT", justify="right", width=6, no_wrap=True)
        table.add_column("SIZE", justify="right", width=9, no_wrap=True)
        table.add_column("NAME", overflow="ellipsis")
    else:
        table.add_column("SIZE", justify="right", width=9, no_wrap=True)
        table.add_column("NAME", overflow="ellipsis")

    parent_bytes = cur.recursive_bytes
    if not items:
        empty_text = Text(_empty_state_message(state), style="dim")
        if not compact and not medium:
            table.add_row("", "", "", "", empty_text)
        elif medium:
            table.add_row("", "", "", empty_text)
        else:
            table.add_row("", "", empty_text)
    else:
        end = min(len(items), state.scroll_offset + state.viewport_rows)
        for idx in range(state.scroll_offset, end):
            node = items[idx]
            is_sel = idx == state.selected_index
            frac = (node.recursive_bytes / parent_bytes) if parent_bytes > 0 else 0.0
            bar = _usage_bar(frac, width=10)
            pct = f"{frac * 100:5.1f}%"
            badge = _TYPE_BADGES.get(node.mediatype, "file")
            safe_name = sanitize_terminal_text(node.name)
            label = Text(f"{safe_name}/" if node.is_dir else safe_name)
            row_style = "bold reverse cyan" if is_sel else ("bold blue" if node.is_dir else "")
            marker = "▸" if is_sel else " "
            if not compact and not medium:
                table.add_row(
                    marker,
                    f"{bar} {pct}",
                    format_bytes(node.recursive_bytes),
                    badge,
                    label,
                    style=row_style,
                )
            elif medium:
                table.add_row(
                    marker,
                    pct,
                    format_bytes(node.recursive_bytes),
                    label,
                    style=row_style,
                )
            else:
                table.add_row(
                    marker,
                    format_bytes(node.recursive_bytes),
                    label,
                    style=row_style,
                )

    visible_end = min(len(items), state.scroll_offset + state.viewport_rows)
    subtitle = (
        f"rows {state.scroll_offset + 1}-{visible_end} of {len(items)}" if items else "0 items"
    )
    parts: list[RenderableType] = [
        Panel(header, border_style="cyan", padding=(0, 1)),
        Panel(
            table,
            title=Text(f"{safe_cur_path} ({len(items)} items)"),
            subtitle=subtitle,
            border_style="blue",
            padding=(0, 1),
        ),
    ]

    # --- Optional inspector panel ----------------------------------------
    if state.show_inspector:
        sel = state.selected_node()
        if sel is not None:
            info = Text()
            info.append(f"Name: {sanitize_terminal_text(sel.name)}\n", style="bold")
            info.append(f"Path: {sanitize_terminal_text(sel.path)}\n")
            info.append(
                f"ID: {sanitize_terminal_text(sel.item_id or '-')}   "
                f"Type: {sanitize_terminal_text(sel.mediatype)}   "
                f"Size: {format_bytes(sel.recursive_bytes)}"
            )
            if sel.is_dir:
                info.append(
                    f"   Contents: {sel.recursive_files} files, {sel.recursive_folders} folders"
                )
            else:
                info.append(f"   ETag: {sanitize_terminal_text(sel.etag or '-')}")
            if sel.date is not None:
                info.append(f"   Modified: {format_tui_timestamp(sel.date)}")
            parts.append(Panel(info, title="Inspector", border_style="magenta", padding=(0, 1)))

    # --- Optional help overlay -------------------------------------------
    if state.show_help:
        actions_line = (
            "Actions:    d download · u signed URL · ? help · q/F10 quit (read-only)"
            if state.read_only
            else (
                "Actions:    d download · u signed URL · D/x trash (confirmed) · "
                "? help · q/F10 quit"
            )
        )
        cache_note = (
            "\nSource:     offline SQLite cache (d/u/D actions require live session)"
            if state.source_label == "cache"
            else ""
        )
        help_txt = (
            "Navigation: ↑/↓ or j/k move · Enter/→/l open dir · Backspace/←/h up · g/G ends\n"
            "View:       s sort (size/name/date) · r reverse · / filter (UTF-8) · "
            "i info · R refresh\n"
            f"{actions_line}{cache_note}"
        )
        parts.append(Panel(help_txt, title="Keybindings", border_style="yellow", padding=(0, 1)))

    # --- Footer status bar -----------------------------------------------
    footer_style = (
        "bold red"
        if (state.confirm_delete or state.last_error)
        else ("bold yellow" if state.busy_action else "dim")
    )
    footer_text = Text()
    footer_text.append(sanitize_terminal_text(state.status_message) + "\n", style=footer_style)
    if state.recovery_hint:
        footer_text.append(f"Next: {sanitize_terminal_text(state.recovery_hint)}\n", style="yellow")
    footer_text.append(_footer_hints(state, compact=compact), style="dim")
    parts.append(Panel(footer_text, border_style="dim", padding=(0, 1)))
    return Group(*parts)


def render_tui_plain(state: TuiState) -> str:
    """Render a linear, screen-reader-friendly plain-text snapshot with no ANSI codes."""
    cur = state.current_node
    items = state.visible_children()
    state._clamp_selection(len(items))

    source = (
        f"{state.source_label}:{state.cache_status}" if state.cache_status else state.source_label
    )
    lines: list[str] = [
        f"o2cloud TUI snapshot | profile={sanitize_terminal_text(state.profile)} | "
        f"source={source} | mode={'read-only' if state.read_only else 'read-write'}",
        f"Path: {sanitize_terminal_text(cur.path)} | Total: {format_bytes(cur.recursive_bytes)} | "
        f"Files: {cur.recursive_files} | Folders: {cur.recursive_folders} | "
        f"Sort: {state.sort_by} {'desc' if state.reverse else 'asc'}",
    ]
    if state.filter_text:
        lines.append(f"Filter: /{sanitize_terminal_text(state.filter_text)}")
    lines.append("")

    if not items:
        lines.append(_empty_state_message(state))
    else:
        parent_bytes = cur.recursive_bytes
        for idx, node in enumerate(items):
            marker = "*" if idx == state.selected_index else " "
            pct = (node.recursive_bytes / parent_bytes * 100.0) if parent_bytes > 0 else 0.0
            kind = sanitize_terminal_text("dir" if node.is_dir else (node.mediatype or "file"))
            safe_name = sanitize_terminal_text(node.name)
            label = f"{safe_name}/" if node.is_dir else safe_name
            modified = format_tui_timestamp(node.date) if node.date is not None else "-"
            lines.append(
                f"{marker} {idx + 1}. {label} | {kind} | "
                f"{format_bytes(node.recursive_bytes)} ({pct:.1f}%) | "
                f"modified={modified} | id={sanitize_terminal_text(node.item_id or '-')}"
            )
    lines.append("")
    lines.append(f"Status: {sanitize_terminal_text(state.status_message)}")
    if state.recovery_hint:
        lines.append(f"Next: {sanitize_terminal_text(state.recovery_hint)}")
    lines.append(
        "Note: --snapshot --plain renders a single non-interactive frame without raw terminal mode."
    )
    return "\n".join(lines)


def _utf8_seq_len(first_byte: int) -> int:
    if first_byte < 0x80:
        return 1
    if (first_byte & 0xE0) == 0xC0:
        return 2
    if (first_byte & 0xF0) == 0xE0:
        return 3
    if (first_byte & 0xF8) == 0xF0:
        return 4
    return 1


def decode_posix_bytes(data: bytes, *, final_esc: bool = False) -> tuple[list[str], bytes]:
    """Decode raw POSIX terminal bytes into normalized key tokens plus leftover bytes.

    Handles full multibyte UTF-8 characters (accents, combining marks, CJK, emoji),
    CSI/SS3 escape sequences, F10, and bracketed paste wrappers without dropping
    incomplete trailing UTF-8 sequences.
    """
    tokens: list[str] = []
    i = 0
    n = len(data)
    while i < n:
        b = data[i]
        if b == 0x03:
            tokens.append("CTRL_C")
            i += 1
        elif b in (0x0D, 0x0A):
            tokens.append("ENTER")
            i += 1
        elif b in (0x7F, 0x08):
            tokens.append("BACKSPACE")
            i += 1
        elif b == 0x1B:
            # Escape sequence parsing.
            rem = data[i + 1 :]
            if not rem:
                if final_esc:
                    tokens.append("ESC")
                    i += 1
                    continue
                return tokens, data[i:]
            # Bracketed paste start/end markers: skip markers, keep pasted payload.
            if rem.startswith(b"[200~") or rem.startswith(b"[201~"):
                i += 6
                continue
            if (
                not final_esc
                and rem.startswith((b"[200", b"[201", b"[20", b"[2", b"[21"))
                and len(rem) < 5
            ):
                return tokens, data[i:]
            # Check exact known CSI / SS3 sequences.
            matched_len = 0
            matched_tok: str | None = None
            for seq, tok in _POSIX_ESC_MAP.items():
                if rem.startswith(seq):
                    matched_len = len(seq)
                    matched_tok = tok
                    break
            if matched_tok is not None:
                tokens.append(matched_tok)
                i += 1 + matched_len
                continue
            # Potential prefix of a longer CSI/SS3 sequence? Wait for more bytes unless final_esc.
            if not final_esc and any(seq.startswith(rem) for seq in _POSIX_ESC_MAP):
                return tokens, data[i:]
            # Unknown CSI sequence ending in 0x40..0x7E: consume cleanly as no-op or ESC.
            if rem.startswith(b"["):
                j = 1
                while j < len(rem) and not (0x40 <= rem[j] <= 0x7E):
                    j += 1
                if j < len(rem):
                    i += 1 + j + 1
                    continue
                if not final_esc:
                    return tokens, data[i:]
            tokens.append("ESC")
            i += 1
        elif b >= 0x80:
            needed = _utf8_seq_len(b)
            if i + needed > n:
                return tokens, data[i:]
            chunk = data[i : i + needed]
            try:
                ch = chunk.decode("utf-8")
                tokens.append(ch)
            except UnicodeDecodeError:
                pass
            i += needed
        else:
            ch = bytes([b]).decode("utf-8", errors="ignore")
            if ch:
                tokens.append(ch)
            i += 1
    return tokens, b""


def decode_windows_key(ch: str, ext: str | None = None) -> str | None:
    """Decode one ``msvcrt.getwch()`` key (plus optional extended scan char) into a token."""
    if ch in ("\x00", "\xe0"):
        return _WIN_EXT_MAP.get(ext or "")
    if ch == "\x03":
        return "CTRL_C"
    if ch in ("\r", "\n"):
        return "ENTER"
    if ch in ("\x08", "\x7f"):
        return "BACKSPACE"
    if ch == "\x1b":
        return "ESC"
    return ch if ch else None


class _PosixKeyReader:
    """Stateful buffered multibyte UTF-8 & ANSI escape reader for POSIX TTY fds."""

    def __init__(self, fd: int) -> None:
        self.fd = fd
        self._buf = b""
        self._pending: list[str] = []

    def read_key(self, *, timeout: float = 0.08) -> str | None:
        if self._pending:
            return self._pending.pop(0)
        ready, _, _ = select.select([self.fd], [], [], timeout)
        if not ready:
            if self._buf:
                toks, self._buf = decode_posix_bytes(self._buf, final_esc=True)
                self._pending.extend(toks)
                if self._pending:
                    return self._pending.pop(0)
            return None
        raw = os.read(self.fd, 64)
        if not raw:
            return "q"
        self._buf += raw
        toks, self._buf = decode_posix_bytes(self._buf, final_esc=False)
        # If leftover starts with ESC, wait briefly for trailing CSI/SS3 bytes.
        if not toks and self._buf.startswith(b"\x1b"):
            deadline = time.monotonic() + 0.03
            while time.monotonic() < deadline and self._buf.startswith(b"\x1b"):
                r2, _, _ = select.select([self.fd], [], [], 0.01)
                if not r2:
                    break
                more = os.read(self.fd, 32)
                if not more:
                    break
                self._buf += more
                toks, self._buf = decode_posix_bytes(self._buf, final_esc=False)
                if toks:
                    break
            if not toks and self._buf:
                toks, self._buf = decode_posix_bytes(self._buf, final_esc=True)
        # If leftover is an incomplete UTF-8 lead byte, wait briefly for continuation bytes.
        if not toks and self._buf and self._buf[0] >= 0x80:
            r3, _, _ = select.select([self.fd], [], [], 0.05)
            if r3:
                more = os.read(self.fd, 16)
                if more:
                    self._buf += more
                    toks, self._buf = decode_posix_bytes(self._buf, final_esc=False)
        self._pending.extend(toks)
        return self._pending.pop(0) if self._pending else None


def read_key_posix(fd: int, *, timeout: float = 0.25) -> str | None:
    """Read one keypress, multibyte UTF-8 char, or ANSI escape sequence from *fd*."""
    return _PosixKeyReader(fd).read_key(timeout=timeout)


def read_key(fd: int, *, timeout: float = 0.25) -> str | None:
    """Backward-compatible alias for :func:`read_key_posix`."""
    return read_key_posix(fd, timeout=timeout)


def read_key_windows(*, timeout: float = 0.08) -> str | None:  # pragma: no cover - Windows ConPTY
    """Read one keypress from Windows ConPTY using ``msvcrt.getwch``."""
    if sys.platform != "win32":
        return None
    import msvcrt

    deadline = time.monotonic() + timeout
    while not msvcrt.kbhit():
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.01)
    ch = msvcrt.getwch()
    if ch in ("\x00", "\xe0"):
        ext = msvcrt.getwch()
        return decode_windows_key(ch, ext)
    return decode_windows_key(ch)


def run_tui(
    state: TuiState,
    *,
    on_download: Callable[[TuiNode], str] | None = None,
    on_trash: Callable[[TuiNode], str] | None = None,
    on_url: Callable[[TuiNode], str] | None = None,
    on_refresh: Callable[[], TuiNode] | None = None,
    on_initial_load: Callable[[], TuiNode] | None = None,
    console: Console | None = None,
    key_source: Callable[[float], str | None] | None = None,
    screen: bool = True,
) -> None:
    """Run the interactive full-screen Rich Live TUI loop until the user quits.

    Supports both POSIX (``termios``/``tty``) and Windows ConPTY (``msvcrt``),
    multibyte UTF-8 input, dynamic resize, non-blocking background actions,
    and guaranteed terminal restoration on normal exit or exception.
    """
    con = console if console is not None else Console()
    events: queue.Queue[tuple[str, Any, Exception | None]] = queue.Queue()
    cancel_event = threading.Event()
    refresh_gen = 0

    def _dispatch_async(kind: str, fn: Callable[[], Any]) -> None:
        nonlocal refresh_gen
        gen = refresh_gen
        if kind in ("refresh", "initial_load"):
            refresh_gen += 1
            gen = refresh_gen

        def _worker() -> None:
            try:
                res = fn()
                if not cancel_event.is_set():
                    events.put((kind, (gen, res), None))
            except Exception as exc:
                if not cancel_event.is_set():
                    events.put((kind, (gen, None), exc))

        t = threading.Thread(target=_worker, daemon=True, name=f"o2cloud-tui-{kind}")
        t.start()

    def _drain_events() -> bool:
        changed = False
        while True:
            try:
                kind, payload, exc = events.get_nowait()
            except queue.Empty:
                break
            changed = True
            gen, result = payload
            state.busy_action = None
            if exc is not None:
                prefix = {
                    "download": "Download failed",
                    "url": "URL error",
                    "refresh": "Refresh failed",
                    "initial_load": "Load failed",
                }.get(kind, "Error")
                state.loading = False
                state.record_error(prefix, exc)
                continue
            state.clear_error()
            if kind in ("refresh", "initial_load"):
                if gen < refresh_gen:
                    continue  # stale refresh superseded by newer refresh
                state.replace_tree(result)
                state.status_message = (
                    f"Loaded {state.root_path} ({state.source_label})."
                    if kind == "initial_load"
                    else f"Refreshed {state.root_path} ({state.source_label})."
                )
            elif kind.startswith("trash:"):
                target, msg = result
                state.remove_node_from_tree(target)
                state.status_message = str(msg)
            else:
                state.status_message = str(result)
        return changed

    if on_initial_load is not None:
        state.loading = True
        state.busy_action = f"Loading {state.root_path}..."
        _dispatch_async("initial_load", on_initial_load)

    def _loop(read_next: Callable[[float], str | None]) -> None:
        last_size = (con.size.width, con.size.height)
        state.viewport_rows = max(5, last_size[1] - 12)
        with Live(
            render_tui(state, width=last_size[0]),
            console=con,
            screen=screen,
            auto_refresh=False,
        ) as live:
            while not state.quit_requested:
                cur_size = (con.size.width, con.size.height)
                resized = cur_size != last_size
                if resized:
                    last_size = cur_size
                    state.viewport_rows = max(5, cur_size[1] - 12)

                updated = _drain_events()
                key = read_next(0.05)
                if key is not None:
                    state.handle_key(
                        key,
                        on_download=on_download,
                        on_trash=on_trash,
                        on_url=on_url,
                        on_refresh=on_refresh,
                        dispatch_async=_dispatch_async,
                    )
                    updated = True
                if updated or resized:
                    live.update(render_tui(state, width=last_size[0]), refresh=True)

    try:
        if key_source is not None:
            _loop(key_source)
            return

        if sys.platform == "win32":  # pragma: no cover - Windows ConPTY
            _loop(lambda t: read_key_windows(timeout=t))
            return

        import termios
        import tty

        fd = sys.stdin.fileno()
        old_settings = termios.tcgetattr(fd)
        reader = _PosixKeyReader(fd)
        try:
            tty.setraw(fd)
            _loop(lambda t: reader.read_key(timeout=t))
        finally:
            termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)
    finally:
        cancel_event.set()


__all__ = [
    "SortField",
    "TuiNode",
    "TuiState",
    "build_tree_index",
    "decode_posix_bytes",
    "decode_windows_key",
    "format_tui_timestamp",
    "read_key",
    "read_key_posix",
    "read_key_windows",
    "render_tui",
    "render_tui_plain",
    "run_tui",
]
