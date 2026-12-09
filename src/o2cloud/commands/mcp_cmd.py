"""``mcp`` — native Model Context Protocol (MCP) server over ``stdio``."""

from __future__ import annotations

from pathlib import Path

import typer

from ..errors import UsageError
from ..mcp_server import McpServer
from ..state import emit_fail, emit_ok
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service


def mcp(
    ctx: typer.Context,
    allow_write: bool = typer.Option(
        False,
        "--allow-write",
        help="Enable write tools (mkdir, index_refresh, upload, download, mv, cp, trash_restore).",
    ),
    allow_delete: bool = typer.Option(
        False,
        "--allow-delete",
        help="Enable destructive tools (rm, share revoke, trash empty).",
    ),
    allow_share: bool = typer.Option(
        False,
        "--allow-share",
        help="Enable public share link creation (o2cloud_share_create).",
    ),
    allow_signed_urls: bool = typer.Option(
        False,
        "--allow-signed-urls",
        help="Enable signed bearer download URL generation (o2cloud_url).",
    ),
    allow_local_read: bool | None = typer.Option(
        None,
        "--allow-local-read/--no-allow-local-read",
        help=(
            "Enable local filesystem read tools (verify, sync_status, sync_plan, upload); "
            "requires --allow-local-root."
        ),
    ),
    allow_local_write: bool | None = typer.Option(
        None,
        "--allow-local-write/--no-allow-local-write",
        help=(
            "Enable local filesystem write tools (download); "
            "requires --allow-local-root and --allow-write."
        ),
    ),
    allow_local_root: list[Path] | None = typer.Option(
        None,
        "--allow-local-root",
        help=(
            "Enable and confine local file tools (upload/download/verify/sync_*) "
            "to these dirs (repeatable)."
        ),
    ),
    list_tools: bool = typer.Option(
        False,
        "--list-tools",
        help="Print the enabled MCP tool definitions and exit without starting stdio.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Run an MCP (Model Context Protocol) JSON-RPC 2.0 server over stdio (read-only by default)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    has_roots = bool(allow_local_root)
    if not has_roots and (allow_local_read is True or allow_local_write is True):
        emit_fail(
            state,
            "mcp",
            UsageError(
                "--allow-local-read and --allow-local-write require at least one --allow-local-root"
            ),
        )
        return
    eff_local_read = has_roots if allow_local_read is None else (allow_local_read and has_roots)
    eff_local_write = (
        (allow_write and has_roots)
        if allow_local_write is None
        else (allow_local_write and has_roots)
    )
    server = McpServer(
        lambda: build_service(state),
        profile=state.profile,
        allow_write=allow_write,
        allow_delete=allow_delete,
        allow_share=allow_share,
        allow_signed_urls=allow_signed_urls,
        allowed_local_roots=allow_local_root,
        allow_local_read=eff_local_read,
        allow_local_write=eff_local_write,
    )
    if list_tools:
        tools = server.enabled_tools()
        names = [t["name"] for t in tools]
        emit_ok(
            state,
            "mcp",
            {
                "profile": state.profile,
                "allow_write": allow_write,
                "allow_delete": allow_delete,
                "allow_share": allow_share,
                "allow_signed_urls": allow_signed_urls,
                "allow_local_read": eff_local_read,
                "allow_local_write": eff_local_write,
                "tools": tools,
            },
            human="\n".join(names),
        )
        return
    server.serve_stdio()


def register(app: typer.Typer) -> None:
    app.command("mcp")(mcp)


__all__ = ["register", "mcp"]
