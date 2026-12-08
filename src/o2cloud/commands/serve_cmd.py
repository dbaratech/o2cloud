"""``serve webdav`` — local RFC 4918 WebDAV bridge for Finder, NAS, and rclone."""

from __future__ import annotations

import os
import sys

import typer

from ..errors import O2CloudError, UsageError
from ..output import parse_size
from ..state import emit_fail
from ..webdav import WebDavApp, create_webdav_server
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service

serve_app = typer.Typer(
    no_args_is_help=True,
    help="Serve O2 Cloud over local standard protocols (WebDAV).",
)


@serve_app.command("webdav")
def serve_webdav(
    ctx: typer.Context,
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Bind interface (default: 127.0.0.1 loopback only).",
    ),
    port: int = typer.Option(8080, "--port", help="TCP port to listen on (1-65535)."),
    read_only: bool = typer.Option(
        False,
        "--read-only",
        help="Disallow all WebDAV write/delete operations (PUT/MKCOL/DELETE/MOVE/COPY).",
    ),
    auth_user: str | None = typer.Option(
        None,
        "--auth-user",
        help="Optional HTTP Basic Auth username.",
    ),
    auth_password: str | None = typer.Option(
        None,
        "--auth-password",
        help="Optional HTTP Basic Auth password (or set O2CLOUD_WEBDAV_PASSWORD).",
    ),
    cache_ttl: float = typer.Option(
        30.0,
        "--cache-ttl",
        help="Seconds to cache directory PROPFIND listings in memory (0 disables).",
    ),
    bwlimit: str | None = typer.Option(
        None,
        "--bwlimit",
        help="Optional transfer bandwidth limit per second (e.g. 10M).",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Start a local RFC 4918 WebDAV server bridging O2 Cloud to Finder, NAS, or rclone."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if port < 1 or port > 65535:
        emit_fail(state, "serve webdav", UsageError(f"invalid port {port} (must be 1-65535)"))
    if cache_ttl < 0:
        emit_fail(state, "serve webdav", UsageError("--cache-ttl must be >= 0"))

    bw_bytes: int | None = None
    if bwlimit is not None:
        try:
            bw_bytes = parse_size(bwlimit)
            if bw_bytes <= 0:
                raise UsageError("--bwlimit must be > 0")
        except O2CloudError as exc:
            emit_fail(state, "serve webdav", exc)
            return

    resolved_password = (
        auth_password if auth_password is not None else os.environ.get("O2CLOUD_WEBDAV_PASSWORD")
    )
    if (auth_user and not resolved_password) or (resolved_password and not auth_user):
        emit_fail(
            state,
            "serve webdav",
            UsageError(
                "both --auth-user and --auth-password (or O2CLOUD_WEBDAV_PASSWORD) "
                "are required together"
            ),
        )

    dav_app = WebDavApp(
        lambda: build_service(state),
        read_only=read_only,
        auth_user=auth_user,
        auth_password=resolved_password,
        cache_ttl_s=cache_ttl,
        bwlimit_bytes_per_sec=bw_bytes,
    )
    server = create_webdav_server(dav_app, host=host, port=port)
    mode = "read-only" if read_only else "read-write"
    if host not in ("127.0.0.1", "localhost", "::1") and not auth_user:
        sys.stderr.write(
            f"warning: binding WebDAV to {host} without --auth-user/--auth-password!\n"
        )
    sys.stderr.write(
        f"o2cloud WebDAV listening on http://{host}:{port}/ "
        f"(profile={state.profile}, mode={mode}, cache_ttl={cache_ttl}s)\n"
        f"rclone hint: rclone lsd :webdav: --webdav-url http://{host}:{port}/ "
        "--webdav-vendor other\n"
    )
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def register(app: typer.Typer) -> None:
    app.add_typer(serve_app, name="serve")


__all__ = ["serve_app", "register"]
