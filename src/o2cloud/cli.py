"""o2cloud CLI entry point — Typer app with global options and command wiring.

Global options (``--json``, ``--verbose``, ``--quiet``, ``--profile``, ``--version``)
are available on the root callback and, via ``_options``, on every command so they
work in either position. All commands are wired to the real O2 Cloud SAPI endpoints
documented in ``docs/api-reference.md``.
"""

from __future__ import annotations

import contextlib
import sys

import typer

from . import __version__
from .commands import (
    account_cmd,
    auth_cmd,
    config_cmd,
    daemon_cmd,
    desktop_cmd,
    doctor_cmd,
    files_cmd,
    index_cmd,
    jobs_cmd,
    labels_cmd,
    mcp_cmd,
    serve_cmd,
    share_cmd,
    sync_cmd,
    trash_cmd,
    tui_cmd,
)
from .commands._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT
from .errors import O2CloudError, UsageError
from .logging import setup_logging
from .output import emit_error
from .state import AppState

app = typer.Typer(
    name="o2cloud",
    no_args_is_help=True,
    add_completion=True,  # exposes --install-completion / --show-completion
    rich_markup_mode="rich",
    help=(
        "Scriptable, agent-friendly CLI for [bold]O2 Cloud[/bold] "
        "(Telefónica España — Funambol OneMediaHub / SAPI).\n\n"
        "Manage your personal-cloud storage from the terminal: browse, upload, "
        "download, move, copy, delete and sync files. Every command supports "
        "[cyan]--json[/cyan] for machine-readable output, so agents and scripts can "
        "drive it with stable exit codes.\n\n"
        "[bold]Auth:[/bold] login is federated (Mi O2 OIDC + SMS). Run "
        "[cyan]o2cloud login[/cyan] to authenticate in a browser window (requires the "
        "[cyan]browser[/cyan] extra), or import a browser session via stdin with "
        "[cyan]o2cloud login --import-cookie - --verify[/cyan]; credentials are "
        "stored only in the OS keyring."
    ),
    epilog=(
        "[bold]Quickstart (POSIX / PowerShell)[/bold]\n"
        "  o2cloud login                                      # browser SMS OTP\n"
        "  pbpaste | o2cloud login --import-cookie - --verify # macOS clipboard\n"
        "  Get-Clipboard | o2cloud login --import-cookie - --verify  # PowerShell\n"
        "  o2cloud doctor                                     # check config & session\n\n"
        "[bold]Browse & verify[/bold]\n"
        "  o2cloud quota --counts --json\n"
        "  o2cloud ls / --sort size\n"
        "  o2cloud du / --max-depth 1\n"
        "  o2cloud verify ./backup /backup --verify-content\n"
        "  o2cloud dedupe / --by etag\n\n"
        "[bold]Transfers & sync[/bold]\n"
        "  o2cloud upload ./photos --to / -r --bwlimit 10M --dry-run\n"
        "  o2cloud download /photos --to ./ -r --resume\n"
        "  o2cloud sync ./backup /backup --two-way --dry-run\n\n"
        "[bold]Offline index, TUI, WebDAV & MCP[/bold]\n"
        "  o2cloud index refresh / && o2cloud tui / --cache\n"
        "  o2cloud serve webdav --read-only                   # 127.0.0.1:8080\n"
        "  o2cloud mcp                                        # stdio JSON-RPC (read-only)\n\n"
        "[bold]Exit codes[/bold]  0 ok · 1 usage · 2 auth · 3 not-found · 4 conflict · "
        "5 network · 6 rate-limited · 7 quota · 8 partial-batch\n\n"
        "Note: cat (raw bytes), tui, mcp, and serve webdav are interactive/streaming "
        "and do not emit --json envelopes.\n"
        "Discover more: [cyan]o2cloud <command> --help[/cyan] · "
        "shell completion: [cyan]o2cloud --install-completion[/cyan]"
    ),
)


def _version_callback(value: bool) -> None:
    if value:
        typer.echo(f"o2cloud {__version__}")
        raise typer.Exit(0)


@app.callback()
def main(
    ctx: typer.Context,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
    version: bool = typer.Option(  # noqa: ARG001 - consumed by the eager callback
        False,
        "--version",
        callback=_version_callback,
        is_eager=True,
        help="Show the o2cloud version and exit.",
    ),
) -> None:
    """Root callback: capture global options into the shared :class:`AppState`."""
    ctx.obj = AppState(json=json, verbose=verbose, quiet=quiet, profile=profile)
    setup_logging(verbose=verbose, quiet=quiet)


# Wire command groups.
auth_cmd.register(app)
account_cmd.register(app)
files_cmd.register(app)
sync_cmd.register(app)
share_cmd.register(app)
trash_cmd.register(app)
labels_cmd.register(app)
config_cmd.register(app)
daemon_cmd.register(app)
desktop_cmd.register(app)
doctor_cmd.register(app)
index_cmd.register(app)
jobs_cmd.register(app)
mcp_cmd.register(app)
serve_cmd.register(app)
tui_cmd.register(app)


def _ensure_utf8_streams() -> None:
    """Configure UTF-8 stdio so non-ASCII filenames never fail on Windows pipes (P1-03)."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            with contextlib.suppress(OSError, ValueError):
                reconf(encoding="utf-8", errors="replace")


def _infer_command_name(argv: list[str]) -> str:
    for arg in argv:
        if not arg.startswith("-"):
            return arg
    return "o2cloud"


def entrypoint(argv: list[str] | None = None) -> None:
    """Console entry point normalizing Typer/Click parser errors to exit 1 + JSON (P1-03).

    Click defaults to exit code 2 for CLI parse errors, which collides with our
    frozen exit code 2 (Authentication failure). This wrapper guarantees exit 1
    for all parser/usage errors and emits a valid JSON error envelope on stdout
    whenever ``--json`` is present in *argv*.
    """
    _ensure_utf8_streams()
    args = list(sys.argv[1:] if argv is None else argv)
    wants_json = "--json" in args
    cmd_name = _infer_command_name(args)
    result: object = None
    try:
        # With ``standalone_mode=False`` Typer/Click does not raise on ``typer.Exit``: it
        # *returns* the exit code. Dropping it would turn every domain error (auth, not
        # found, conflict, ...) into process exit status 0.
        result = app(args=args, standalone_mode=False)
    except typer.Exit as exc:
        raise SystemExit(exc.exit_code) from None
    except typer.Abort:
        raise SystemExit(1) from None
    except O2CloudError as exc:
        stream = sys.stdout if wants_json else sys.stderr
        code = emit_error(cmd_name, exc, json_mode=wants_json, out=stream)
        raise SystemExit(code) from None
    except Exception as exc:
        # Handle Click / Typer parser exceptions (ClickException / UsageError / NoSuchOption)
        # across both click-backed and vendored typer._click without importing click directly.
        fmt = getattr(exc, "format_message", None)
        if callable(fmt) and hasattr(exc, "exit_code"):
            raw_exit = getattr(exc, "exit_code", 1)
            if raw_exit == 0:
                raise SystemExit(0) from None
            err = UsageError(str(fmt()))
            stream = sys.stdout if wants_json else sys.stderr
            code = emit_error(cmd_name, err, json_mode=wants_json, out=stream)
            raise SystemExit(code) from None
        raise
    if isinstance(result, int) and not isinstance(result, bool) and result != 0:
        raise SystemExit(result)


if __name__ == "__main__":  # pragma: no cover
    entrypoint()


__all__ = ["app", "entrypoint"]
