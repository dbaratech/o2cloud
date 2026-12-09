"""``serve webdav`` — local RFC 4918 WebDAV bridge for Finder, NAS, and rclone."""

from __future__ import annotations

import os
import ssl
import sys
from pathlib import Path

import typer

from ..errors import O2CloudError, UsageError
from ..i18n import resolve_lang
from ..output import parse_size
from ..state import emit_fail
from ..web_api import LocalWebApp, create_web_server
from ..webdav import (
    DEFAULT_MAX_BODY_BYTES,
    DEFAULT_MAX_CONCURRENT_TRANSFERS,
    WebDavApp,
    create_webdav_server,
)
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service

serve_app = typer.Typer(
    no_args_is_help=True,
    help="Serve O2 Cloud over local standard protocols (WebDAV) or the local Web Console.",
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
        help="Optional process-wide transfer bandwidth limit per second (e.g. 10M).",
    ),
    max_body_size: str | None = typer.Option(
        None,
        "--max-body-size",
        help="Maximum PUT upload body size (default: 256MiB, e.g. 512M, 2GiB).",
    ),
    max_concurrent: int = typer.Option(
        DEFAULT_MAX_CONCURRENT_TRANSFERS,
        "--max-concurrent",
        min=1,
        max=64,
        help="Maximum concurrent streaming transfers (default: 8).",
    ),
    allow_remote: bool = typer.Option(
        False,
        "--allow-remote",
        help=(
            "Explicitly allow non-loopback bind (requires --auth-user and O2CLOUD_WEBDAV_PASSWORD)."
        ),
    ),
    tls_cert: Path | None = typer.Option(
        None,
        "--tls-cert",
        help="PEM TLS certificate file for HTTPS WebDAV (requires --tls-key).",
    ),
    tls_key: Path | None = typer.Option(
        None,
        "--tls-key",
        help="PEM TLS private key file for HTTPS WebDAV (requires --tls-cert).",
    ),
    allow_insecure_http: bool = typer.Option(
        False,
        "--allow-insecure-http",
        help=(
            "Explicitly permit plaintext HTTP when using --allow-remote "
            "without --tls-cert/--tls-key."
        ),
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

    if auth_password is not None:
        sys.stderr.write(
            "warning: passing --auth-password on argv exposes secrets in process lists "
            "and shell history; prefer setting O2CLOUD_WEBDAV_PASSWORD.\n"
        )
    resolved_password = (
        auth_password if auth_password is not None else os.environ.get("O2CLOUD_WEBDAV_PASSWORD")
    )
    if (auth_user and not resolved_password) or (resolved_password and not auth_user):
        emit_fail(
            state,
            "serve webdav",
            UsageError(
                "both --auth-user and O2CLOUD_WEBDAV_PASSWORD (or --auth-password) "
                "are required together"
            ),
        )

    if (tls_cert is None) != (tls_key is None):
        emit_fail(
            state,
            "serve webdav",
            UsageError("--tls-cert and --tls-key must be provided together"),
        )
        return

    use_tls = tls_cert is not None and tls_key is not None
    is_loopback = host in ("127.0.0.1", "localhost", "::1")
    if not is_loopback and (not allow_remote or not auth_user or not resolved_password):
        emit_fail(
            state,
            "serve webdav",
            UsageError(
                f"refusing to bind WebDAV to non-loopback host {host!r} without --allow-remote "
                "AND --auth-user/O2CLOUD_WEBDAV_PASSWORD (use --tls-cert/--tls-key or a TLS proxy)",
                detail={
                    "host": host,
                    "requires": ["--allow-remote", "--auth-user", "O2CLOUD_WEBDAV_PASSWORD"],
                },
            ),
        )
        return

    if not is_loopback and not use_tls and not allow_insecure_http:
        emit_fail(
            state,
            "serve webdav",
            UsageError(
                f"refusing plaintext HTTP WebDAV on non-loopback host {host!r}; "
                "pass --tls-cert/--tls-key (recommended) or explicitly pass --allow-insecure-http",
                detail={
                    "host": host,
                    "requires": ["--tls-cert", "--tls-key"],
                },
            ),
        )
        return

    max_body_bytes = DEFAULT_MAX_BODY_BYTES
    if max_body_size is not None:
        try:
            max_body_bytes = parse_size(max_body_size)
            if max_body_bytes <= 0:
                raise UsageError("--max-body-size must be > 0")
        except O2CloudError as exc:
            emit_fail(state, "serve webdav", exc)
            return

    dav_app = WebDavApp(
        lambda: build_service(state),
        read_only=read_only,
        auth_user=auth_user,
        auth_password=resolved_password,
        cache_ttl_s=cache_ttl,
        bwlimit_bytes_per_sec=bw_bytes,
        max_body_bytes=max_body_bytes,
        max_concurrent_transfers=max_concurrent,
        allow_remote=allow_remote,
    )
    server = create_webdav_server(dav_app, host=host, port=port)
    if use_tls and tls_cert is not None and tls_key is not None:
        try:
            tls_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            tls_ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            tls_ctx.load_cert_chain(certfile=str(tls_cert), keyfile=str(tls_key))
            server.socket = tls_ctx.wrap_socket(server.socket, server_side=True)
        except OSError as exc:
            server.server_close()
            emit_fail(state, "serve webdav", UsageError(f"failed to load TLS cert/key: {exc}"))
            return
    scheme = "https" if use_tls else "http"
    mode = dav_app.capability_profile
    sys.stderr.write(
        f"o2cloud WebDAV listening on {scheme}://{host}:{port}/ "
        f"(profile={state.profile}, mode={mode}, cache_ttl={cache_ttl}s)\n"
        f"rclone hint: rclone lsd :webdav: --webdav-url {scheme}://{host}:{port}/ "
        "--webdav-vendor other\n"
    )
    sys.stderr.flush()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


@serve_app.command("web")
def serve_web(
    ctx: typer.Context,
    host: str = typer.Option(
        "127.0.0.1",
        "--host",
        help="Loopback bind interface (127.0.0.1, localhost, or ::1 only).",
    ),
    port: int = typer.Option(8765, "--port", help="TCP port to listen on (1-65535)."),
    read_only: bool = typer.Option(
        False,
        "--read-only",
        help="Run the local Web Console & Product API in read-only mode.",
    ),
    lang: str | None = typer.Option(
        None,
        "--lang",
        help="UI language: es or en (defaults to O2CLOUD_LANG / locale).",
    ),
    open_browser: bool = typer.Option(
        False,
        "--open",
        help="Open the local Web Console in your default browser on startup.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Start the local loopback-only Web Console and Product HTTP API v1."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if port < 1 or port > 65535:
        emit_fail(state, "serve web", UsageError(f"invalid port {port} (must be 1-65535)"))
    if host not in ("127.0.0.1", "localhost", "::1"):
        emit_fail(
            state,
            "serve web",
            UsageError(
                f"o2cloud serve web is strictly loopback-only (got {host!r}); "
                "use 127.0.0.1, localhost, or ::1"
            ),
        )
    eff_lang = resolve_lang(lang)
    web_app = LocalWebApp(
        lambda: build_service(state),
        profile=state.profile,
        config=state.config,
        read_only=read_only,
        lang=eff_lang,
    )
    server = create_web_server(web_app, host=host, port=port)
    url = f"http://{host}:{port}/"
    sys.stderr.write(
        f"o2cloud Web Console listening on {url} "
        f"(profile={state.profile}, mode={'read-only' if read_only else 'read-write'}, "
        f"lang={eff_lang})\n"
        f"OpenAPI v1: {url}api/v1/openapi.json\n"
    )
    sys.stderr.flush()
    if open_browser:
        import webbrowser

        webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def register(app: typer.Typer) -> None:
    app.add_typer(serve_app, name="serve")


__all__ = ["serve_app", "register"]
