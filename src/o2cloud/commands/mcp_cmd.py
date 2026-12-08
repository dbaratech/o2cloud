"""``mcp`` — native Model Context Protocol (MCP) server over ``stdio``."""

from __future__ import annotations

from pathlib import Path

import typer

from ..mcp_server import McpServer
from ..state import emit_ok
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service


def mcp(
    ctx: typer.Context,
    allow_write: bool = typer.Option(
        False,
        "--allow-write",
        help="Enable write tools (mkdir, upload, download, mv, cp, share create, trash restore).",
    ),
    allow_delete: bool = typer.Option(
        False,
        "--allow-delete",
        help="Enable destructive tools (rm, share revoke, trash empty).",
    ),
    allow_local_root: list[Path] | None = typer.Option(
        None,
        "--allow-local-root",
        help="Restrict local file tools (upload/download/verify) to these dirs (repeatable).",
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
    server = McpServer(
        lambda: build_service(state),
        profile=state.profile,
        allow_write=allow_write,
        allow_delete=allow_delete,
        allowed_local_roots=allow_local_root,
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
                "tools": tools,
            },
            human="\n".join(names),
        )
        return
    server.serve_stdio()


def register(app: typer.Typer) -> None:
    app.command("mcp")(mcp)


__all__ = ["register", "mcp"]
