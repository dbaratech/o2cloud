"""``tui`` — interactive Rich ``ncdu``-style disk-usage & file explorer."""

from __future__ import annotations

import shutil
import sys
from collections.abc import Callable
from pathlib import Path

import typer
from rich.console import Console

from ..errors import O2CloudError, UsageError
from ..index import build_metadata_index
from ..service import ConflictPolicy, O2CloudService
from ..state import emit_fail
from ..tui import (
    SortField,
    TuiNode,
    TuiState,
    build_tree_index,
    render_tui,
    render_tui_plain,
    run_tui,
)
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service

_SORT_MAP: dict[str, SortField] = {"size": "size", "name": "name", "date": "date"}


def _is_interactive_tty() -> bool:
    return bool(sys.stdin.isatty() and sys.stdout.isatty())


def tui(
    ctx: typer.Context,
    remote: str = typer.Argument("/", help="Remote folder to explore interactively."),
    cache: bool = typer.Option(
        False,
        "--cache",
        help="Load tree instantaneously from the local SQLite index ('o2cloud index refresh').",
    ),
    read_only: bool = typer.Option(
        False,
        "--read-only",
        help="Disable destructive actions (move to trash) inside the TUI.",
    ),
    sort: str = typer.Option("size", "--sort", help="Initial sort: size, name, or date."),
    download_dir: Path | None = typer.Option(
        None,
        "--download-dir",
        help="Destination folder for the 'd' download action (defaults to configured dir or cwd).",
    ),
    snapshot: bool = typer.Option(
        False,
        "--snapshot",
        help="Render one non-interactive frame and exit (useful for previews/scripts).",
    ),
    plain: bool = typer.Option(
        False,
        "--plain",
        help="Render a linear, screen-reader-friendly plain-text snapshot without ANSI chrome.",
    ),
    width: int | None = typer.Option(
        None,
        "--width",
        min=40,
        help="Override snapshot render width in columns (auto-detected or 100 by default).",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Launch an interactive Rich TUI explorer and disk-usage analyzer (ncdu-style)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if state.json:
        emit_fail(
            state,
            "tui",
            UsageError("tui is interactive and cannot be combined with --json (use 'du --json')"),
        )
    sort_field = _SORT_MAP.get(sort)
    if sort_field is None:
        emit_fail(
            state,
            "tui",
            UsageError(f"invalid --sort value {sort!r} (choose from: size, name, date)"),
        )
        return

    dest_dir = (
        download_dir
        if download_dir is not None
        else (
            Path(state.config.default_download_dir)
            if state.config.default_download_dir
            else Path.cwd()
        )
    )

    cache_status: str | None = None

    def _load_tree() -> TuiNode:
        nonlocal cache_status
        if cache:
            idx = build_metadata_index(state.profile, state.config)
            cov = idx.coverage(remote)
            cache_status = str(cov.get("state") or "") or None
            entries = idx.list_entries(remote, recursive=True)
            return build_tree_index(remote, entries)
        svc = build_service(state)
        try:
            entries = svc.tree(remote, detail=True)
        finally:
            svc.close()
        return build_tree_index(remote, entries)

    try:
        root_node = _load_tree()
    except O2CloudError as exc:
        emit_fail(state, "tui", exc)
        return

    tui_state = TuiState(
        root_node,
        read_only=read_only,
        source_label="cache" if cache else "live",
        sort_by=sort_field,
        reverse=sort_field in ("size", "date"),
        profile=state.profile,
        cache_status=cache_status,
    )

    if plain:
        sys.stdout.write(render_tui_plain(tui_state) + "\n")
        return

    if snapshot or not _is_interactive_tty():
        render_width = (
            width
            if width is not None
            else (shutil.get_terminal_size((100, 24)).columns if sys.stdout.isatty() else 100)
        )
        Console(force_terminal=False, width=render_width).print(
            render_tui(tui_state, width=render_width)
        )
        return

    def _with_svc(fn: Callable[[O2CloudService], str]) -> str:
        svc = build_service(state)
        try:
            return fn(svc)
        finally:
            svc.close()

    def _do_download(node: TuiNode) -> str:
        def _op(svc: O2CloudService) -> str:
            res = svc.download(
                [node.path],
                dest_dir,
                policy=ConflictPolicy.RENAME,
                recursive=node.is_dir,
                resume=True,
            )
            ok = sum(1 for r in res if r.status == "ok")
            return f"Downloaded {node.name} → {dest_dir} ({ok}/{len(res)} ok)"

        return str(_with_svc(_op))

    def _do_trash(node: TuiNode) -> str:
        def _op(svc: O2CloudService) -> str:
            svc.remove(node.path, permanent=False)
            return f"Moved '{node.name}' to O2 Cloud trash."

        return str(_with_svc(_op))

    def _do_url(node: TuiNode) -> str:
        def _op(svc: O2CloudService) -> str:
            info = svc.download_url(node.path)
            return f"URL: {info['url']}"

        return str(_with_svc(_op))

    run_tui(
        tui_state,
        on_download=_do_download,
        on_trash=_do_trash,
        on_url=_do_url,
        on_refresh=_load_tree,
    )


def register(app: typer.Typer) -> None:
    app.command("tui")(tui)


__all__ = ["register", "tui"]
