"""Interactive ``ncdu``-inspired Rich TUI for exploring O2 Cloud storage usage.

Architecture (pure MVC for 100% headless testability):

* :func:`build_tree_index` builds a hierarchical tree of :class:`TuiNode`s with
  rolled-up recursive sizes and file/folder counts from a flat ``MediaItem`` list
  (either live SAPI ``service.tree()`` or offline SQLite ``MetadataIndex``).
* :class:`TuiState` is a pure state machine handling keyboard navigation, sorting,
  filtering, inspector drawer, help overlay, and confirmed soft-delete.
* :func:`render_tui` builds a Rich renderable (:class:`rich.console.Group`) with
  proportional disk-usage bars and clean keybinding chrome.
* :func:`run_tui` binds raw terminal key reading (POSIX ``termios``/``tty``) to
  :class:`rich.live.Live` with guaranteed terminal restoration.
"""

from __future__ import annotations

import os
import select
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import Literal

from rich.console import Console, Group, RenderableType
from rich.live import Live
from rich.panel import Panel
from rich.table import Table
from rich.text import Text

from .api.models import MediaItem
from .errors import O2CloudError
from .output import format_bytes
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
    ) -> None:
        self.root_node = root_node
        self.root_path = root_node.path
        self.current_path = root_node.path
        self.read_only = read_only
        self.source_label = source_label
        self.sort_by: SortField = sort_by
        self.reverse = reverse
        self.viewport_rows = max(5, viewport_rows)
        self.selected_index = 0
        self.scroll_offset = 0
        self.filter_text = ""
        self.filter_mode = False
        self.show_inspector = False
        self.show_help = False
        self.confirm_delete = False
        self.status_message = "Ready — press ? for help, q to quit."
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
            needle = self.filter_text.casefold()
            nodes = [n for n in nodes if needle in n.name.casefold()]

        if self.sort_by == "name":
            nodes.sort(key=lambda n: (not n.is_dir, n.name.casefold()), reverse=self.reverse)
        elif self.sort_by == "date":
            nodes.sort(
                key=lambda n: (n.date if n.date is not None else -1, n.name.casefold()),
                reverse=self.reverse,
            )
        else:  # size
            nodes.sort(
                key=lambda n: (n.recursive_bytes, n.name.casefold()),
                reverse=self.reverse,
            )
        return nodes

    def selected_node(self) -> TuiNode | None:
        items = self.visible_children()
        if not items:
            return None
        self._clamp_selection(len(items))
        return items[self.selected_index]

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
        parent = self.current_node
        for key, child in list(parent.children.items()):
            if child is target:
                del parent.children[key]
                break
        _recompute_totals(self.root_node)
        self._clamp_selection(len(self.visible_children()))

    def replace_tree(self, new_root: TuiNode) -> None:
        """Reload tree data while keeping current directory if it still exists."""
        self.root_node = new_root
        self.root_path = new_root.path
        if self._find_node(self.current_path) is None:
            self.current_path = self.root_path
        self._clamp_selection(len(self.visible_children()))

    def handle_key(
        self,
        key: str,
        *,
        on_download: Callable[[TuiNode], str] | None = None,
        on_trash: Callable[[TuiNode], str] | None = None,
        on_url: Callable[[TuiNode], str] | None = None,
        on_refresh: Callable[[], TuiNode] | None = None,
    ) -> None:
        """Process one normalized key token and update state."""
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
                else:
                    try:
                        msg = on_trash(target)
                        self.remove_node_from_tree(target)
                        self.status_message = msg
                    except O2CloudError as exc:
                        self.status_message = f"Error: {exc.message}"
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
            elif len(key) == 1 and key.isprintable():
                self.filter_text += key
                self._clamp_selection(len(self.visible_children()))
            return

        # 3. Normal mode keys.
        items = self.visible_children()
        total = len(items)

        if key == "q":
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
                self._cursor_memory[self.current_path] = sel.name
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
            idx = (_SORT_CYCLE.index(self.sort_by) + 1) % len(_SORT_CYCLE)
            self.sort_by = _SORT_CYCLE[idx]
            self.reverse = self.sort_by in ("size", "date")
            self._clamp_selection(len(self.visible_children()))
            self.status_message = f"Sorted by {self.sort_by} ({'desc' if self.reverse else 'asc'})"
            return
        if key == "r":
            self.reverse = not self.reverse
            self._clamp_selection(len(self.visible_children()))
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
            try:
                self.status_message = on_download(sel)
            except O2CloudError as exc:
                self.status_message = f"Download failed: {exc.message}"
            return
        if key == "u":
            sel = self.selected_node()
            if sel is None or sel.is_dir:
                self.status_message = "Select a file to resolve its signed download URL."
                return
            if on_url is None:
                self.status_message = "URL lookup unavailable in this mode."
                return
            try:
                self.status_message = on_url(sel)
            except O2CloudError as exc:
                self.status_message = f"URL error: {exc.message}"
            return
        if key in ("D", "x"):
            sel = self.selected_node()
            if sel is None:
                return
            if self.read_only:
                self.status_message = "Blocked: TUI is running in --read-only mode."
                return
            self.confirm_delete = True
            self.status_message = (
                f"Move '{sel.name}' to O2 Cloud trash? Press [y] to confirm, any other key cancels."
            )
            return
        if key == "R":
            if on_refresh is None:
                self.status_message = "Refresh unavailable in this mode."
                return
            try:
                new_root = on_refresh()
                self.replace_tree(new_root)
                self.status_message = f"Refreshed {self.root_path} ({self.source_label})."
            except O2CloudError as exc:
                self.status_message = f"Refresh failed: {exc.message}"
            return

    def _restore_cursor(self) -> None:
        remembered = self._cursor_memory.get(self.current_path)
        items = self.visible_children()
        if remembered:
            for idx, item in enumerate(items):
                if item.name == remembered:
                    self.selected_index = idx
                    break
        self._clamp_selection(len(items))


def render_tui(state: TuiState) -> RenderableType:
    """Render the current :class:`TuiState` into a Rich renderable tree."""
    cur = state.current_node
    items = state.visible_children()
    state._clamp_selection(len(items))

    # --- Header -----------------------------------------------------------
    badges = [f"[{state.source_label}]"]
    if state.read_only:
        badges.append("[read-only]")
    order = f"{state.sort_by} {'↓' if state.reverse else '↑'}"
    header = Text()
    header.append("o2cloud TUI ", style="bold cyan")
    header.append(f"{' '.join(badges)}  ", style="dim")
    header.append(f"{cur.path}  ", style="bold white")
    header.append(
        f"({format_bytes(cur.recursive_bytes)} · "
        f"{cur.recursive_files} files · {cur.recursive_folders} dirs · sort: {order})",
        style="green",
    )
    if state.filter_mode or state.filter_text:
        cursor = "▌" if state.filter_mode else ""
        header.append(f"  filter: /{state.filter_text}{cursor}", style="bold yellow")

    # --- Main ncdu table --------------------------------------------------
    table = Table(expand=True, box=None, pad_edge=False)
    table.add_column("", width=2, no_wrap=True)
    table.add_column("USAGE", width=19, no_wrap=True)
    table.add_column("SIZE", justify="right", width=10, no_wrap=True)
    table.add_column("TYPE", width=5, no_wrap=True)
    table.add_column("NAME", overflow="ellipsis")

    parent_bytes = cur.recursive_bytes
    if not items:
        table.add_row("", "", "", "", Text("(empty directory or no filter matches)", style="dim"))
    else:
        end = min(len(items), state.scroll_offset + state.viewport_rows)
        for idx in range(state.scroll_offset, end):
            node = items[idx]
            is_sel = idx == state.selected_index
            frac = (node.recursive_bytes / parent_bytes) if parent_bytes > 0 else 0.0
            bar = _usage_bar(frac, width=10)
            pct = f"{frac * 100:5.1f}%"
            badge = _TYPE_BADGES.get(node.mediatype, "file")
            label = f"{node.name}/" if node.is_dir else node.name
            row_style = "bold reverse cyan" if is_sel else ("bold blue" if node.is_dir else "")
            marker = "▸" if is_sel else " "
            table.add_row(
                marker,
                f"{bar} {pct}",
                format_bytes(node.recursive_bytes),
                badge,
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
            title=f"{cur.path} ({len(items)} items)",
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
            info.append(f"Path: {sel.path}\n", style="bold")
            info.append(
                f"ID: {sel.item_id or '-'}   Type: {sel.mediatype}   "
                f"Size: {format_bytes(sel.recursive_bytes)}"
            )
            if sel.is_dir:
                info.append(
                    f"   Contents: {sel.recursive_files} files, {sel.recursive_folders} folders"
                )
            else:
                info.append(f"   ETag: {sel.etag or '-'}")
            if sel.date is not None:
                info.append(f"   Date(ms): {sel.date}")
            parts.append(Panel(info, title="Inspector", border_style="magenta", padding=(0, 1)))

    # --- Optional help overlay -------------------------------------------
    if state.show_help:
        help_txt = (
            "Navigation: ↑/↓ or j/k move · Enter/→/l open dir · Backspace/←/h up · g/G ends\n"
            "View:       s sort (size/name/date) · r reverse · / filter · i info · R refresh\n"
            "Actions:    d download · u signed URL · D/x trash (confirmed) · ? help · q quit"
        )
        parts.append(Panel(help_txt, title="Keybindings", border_style="yellow", padding=(0, 1)))

    # --- Footer status bar -----------------------------------------------
    footer_style = "bold red" if state.confirm_delete else "dim"
    footer_text = Text()
    footer_text.append(state.status_message + "\n", style=footer_style)
    footer_text.append(
        "↑↓/jk:nav  Enter:open  Bksp:up  s:sort  r:rev  /:filter  i:info  d:download  "
        "u:url  D:trash  R:refresh  ?:help  q:quit",
        style="dim",
    )
    parts.append(Panel(footer_text, border_style="dim", padding=(0, 1)))
    return Group(*parts)


def read_key(fd: int, *, timeout: float = 0.25) -> str | None:  # pragma: no cover - raw TTY I/O
    """Read one keypress or ANSI escape sequence from raw terminal fd."""
    ready, _, _ = select.select([fd], [], [], timeout)
    if not ready:
        return None
    raw = os.read(fd, 1)
    if not raw:
        return "q"
    if raw == b"\x03":
        return "CTRL_C"
    if raw in (b"\r", b"\n"):
        return "ENTER"
    if raw in (b"\x7f", b"\x08"):
        return "BACKSPACE"
    if raw == b"\x1b":
        # Check for ANSI escape sequence bytes immediately following ESC.
        seq = b""
        while select.select([fd], [], [], 0.02)[0] and len(seq) < 5:
            seq += os.read(fd, 1)
        mapping = {
            b"[A": "UP",
            b"[B": "DOWN",
            b"[C": "RIGHT",
            b"[D": "LEFT",
            b"[H": "HOME",
            b"[F": "END",
            b"[5~": "PGUP",
            b"[6~": "PGDN",
        }
        return mapping.get(seq, "ESC")
    return raw.decode("utf-8", errors="ignore")


def run_tui(  # pragma: no cover - interactive TTY event loop
    state: TuiState,
    *,
    on_download: Callable[[TuiNode], str] | None = None,
    on_trash: Callable[[TuiNode], str] | None = None,
    on_url: Callable[[TuiNode], str] | None = None,
    on_refresh: Callable[[], TuiNode] | None = None,
    console: Console | None = None,
) -> None:
    """Run the interactive full-screen Rich Live TUI loop until the user quits."""
    import termios
    import tty

    con = console if console is not None else Console()
    fd = sys.stdin.fileno()
    old_settings = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        with Live(render_tui(state), console=con, screen=True, auto_refresh=False) as live:
            while not state.quit_requested:
                # Adapt viewport to terminal height dynamically.
                state.viewport_rows = max(5, con.size.height - 12)
                key = read_key(fd)
                if key is None:
                    continue
                state.handle_key(
                    key,
                    on_download=on_download,
                    on_trash=on_trash,
                    on_url=on_url,
                    on_refresh=on_refresh,
                )
                live.update(render_tui(state), refresh=True)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old_settings)


__all__ = ["TuiNode", "TuiState", "SortField", "build_tree_index", "render_tui", "run_tui"]
