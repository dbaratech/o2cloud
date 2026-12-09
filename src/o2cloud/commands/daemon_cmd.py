"""``daemon`` — per-user background sync/job coordinator with local IPC and opt-in autostart."""

from __future__ import annotations

import logging
import sys
import time
from pathlib import Path

import typer

from ..daemon import (
    SyncPairConfig,
    UserDaemon,
    daemon_socket_path,
    read_daemon_state,
    send_daemon_ipc,
    set_autostart_enabled,
)
from ..errors import NotFoundError, O2CloudError
from ..state import emit_fail, emit_ok
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service

daemon_app = typer.Typer(
    no_args_is_help=True,
    help="Manage the per-user o2cloud session daemon, local IPC, and opt-in autostart.",
)


@daemon_app.command("start")
def daemon_start(
    ctx: typer.Context,
    local: Path | None = typer.Option(None, "--local", help="Optional local folder to watch/sync."),
    remote: str = typer.Option("/", "--remote", help="Remote folder paired with --local."),
    once: bool = typer.Option(
        False, "--once", help="Start, verify single-instance lock & IPC, then exit cleanly."
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Start the per-user session daemon for the active profile."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    pairs = [SyncPairConfig(local_root=str(local.resolve()), remote_root=remote)] if local else []
    daemon = UserDaemon(
        profile=state.profile,
        service_factory=lambda: build_service(state),
        config=state.config,
        pairs=pairs,
    )
    try:
        daemon.start(bind_ipc=True)
    except O2CloudError as exc:
        emit_fail(state, "daemon start", exc)
        return
    try:
        if once:
            emit_ok(state, "daemon start", daemon.status_dict(), human="daemon check OK")
            return
        sys.stderr.write(
            f"o2cloud daemon running (profile={state.profile}, "
            f"socket={daemon_socket_path(state.profile)})\n"
        )
        sys.stderr.flush()
        while not daemon._stop_event.is_set():
            time.sleep(0.25)
    except KeyboardInterrupt:
        pass
    finally:
        daemon.stop()


@daemon_app.command("status")
def daemon_status(
    ctx: typer.Context,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Inspect whether the per-user daemon is running and query its live IPC status."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    st = read_daemon_state(state.profile)
    if st is None:
        info = {
            "running": False,
            "profile": state.profile,
            "socket_path": str(daemon_socket_path(state.profile)),
        }
        emit_ok(state, "daemon status", info, human=f"daemon not running (profile={state.profile})")
        return
    sock = Path(str(st.get("ipc_endpoint") or daemon_socket_path(state.profile)))
    tok = str(st.get("ipc_token") or "")
    try:
        resp = send_daemon_ipc(sock, token=tok, method="status")
        if resp.get("ok"):
            data = resp["data"]
            emit_ok(
                state,
                "daemon status",
                data,
                human=(
                    f"daemon running (profile={state.profile}, pid={data['pid']}, "
                    f"status={data['last_status']}, paused={data['paused']})"
                ),
            )
            return
    except Exception as exc:
        logging.getLogger(__name__).debug("daemon status IPC probe failed: %s", exc)
    # Redact ipc_token if returning fallback snapshot!
    safe = {k: v for k, v in st.items() if k != "ipc_token"}
    safe["running"] = False
    emit_ok(state, "daemon status", safe, human=f"daemon stopped (stale state for {state.profile})")


def _ipc_action(
    ctx: typer.Context,
    command: str,
    method: str,
    *,
    json: bool,
    verbose: bool,
    quiet: bool,
    profile: str,
) -> None:
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    st = read_daemon_state(state.profile)
    if st is None:
        emit_fail(
            state, command, NotFoundError(f"daemon is not running for profile '{state.profile}'")
        )
        return
    sock = Path(str(st.get("ipc_endpoint") or daemon_socket_path(state.profile)))
    tok = str(st.get("ipc_token") or "")
    try:
        resp = send_daemon_ipc(sock, token=tok, method=method)
    except Exception as exc:
        emit_fail(state, command, NotFoundError(f"failed to contact daemon IPC: {exc}"))
        return
    if not resp.get("ok"):
        emit_fail(
            state, command, O2CloudError(str(resp.get("error", {}).get("message", "IPC error")))
        )
        return
    emit_ok(state, command, resp["data"], human=f"{command}: ok")


@daemon_app.command("pause")
def daemon_pause(
    ctx: typer.Context,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Pause background sync cycles on the running user daemon."""
    _ipc_action(
        ctx, "daemon pause", "pause", json=json, verbose=verbose, quiet=quiet, profile=profile
    )


@daemon_app.command("resume")
def daemon_resume(
    ctx: typer.Context,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Resume background sync cycles on the running user daemon."""
    _ipc_action(
        ctx, "daemon resume", "resume", json=json, verbose=verbose, quiet=quiet, profile=profile
    )


@daemon_app.command("stop")
def daemon_stop(
    ctx: typer.Context,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Gracefully stop the running user daemon."""
    _ipc_action(
        ctx, "daemon stop", "shutdown", json=json, verbose=verbose, quiet=quiet, profile=profile
    )


@daemon_app.command("autostart")
def daemon_autostart(
    ctx: typer.Context,
    enable: bool = typer.Option(False, "--enable", help="Install OS-native user autostart file."),
    disable: bool = typer.Option(False, "--disable", help="Remove OS-native user autostart file."),
    target_dir: Path | None = typer.Option(
        None, "--dir", help="Override destination directory for the autostart descriptor."
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Enable or disable opt-in user-level OS autostart (LaunchAgent / systemd / Startup)."""
    from ..errors import UsageError

    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if enable == disable:
        emit_fail(
            state, "daemon autostart", UsageError("pass exactly one of --enable or --disable")
        )
        return
    try:
        res = set_autostart_enabled(state.profile, enabled=enable, target_dir=target_dir)
    except O2CloudError as exc:
        emit_fail(state, "daemon autostart", exc)
        return
    human = (
        f"autostart enabled ({res['platform']}): {res['path']}"
        if res["enabled"]
        else f"autostart disabled ({res['platform']}): {res['path']}"
    )
    emit_ok(state, "daemon autostart", res, human=human)


def register(app: typer.Typer) -> None:
    app.add_typer(daemon_app, name="daemon")


__all__ = ["daemon_app", "register"]
