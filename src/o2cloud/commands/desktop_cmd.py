"""``desktop`` — desktop window & menu-bar/tray controller launcher (P2-03)."""

from __future__ import annotations

import typer

from ..desktop import DesktopController, launch_desktop_window
from ..errors import O2CloudError
from ..state import emit_fail, emit_ok
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service


def desktop(
    ctx: typer.Context,
    status_only: bool = typer.Option(
        False,
        "--status",
        help="Print the synchronized tray/menu-bar model without opening a GUI window.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Launch the o2cloud desktop window or inspect the synchronized menu-bar/tray model."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    controller = DesktopController(
        profile=state.profile,
        service_factory=lambda: build_service(state),
        config=state.config,
    )
    if status_only or state.json:
        model = controller.tray_model()
        human = (
            f"[{model.status_icon}] {model.status_text}\n"
            f"Account: {model.account_label} · Last sync: {model.last_sync_text}\n"
            f"Primary action: {model.primary_action_label}"
        )
        emit_ok(state, "desktop", model.to_dict(), human=human)
        return
    try:
        launch_desktop_window(controller)
    except O2CloudError as exc:
        emit_fail(state, "desktop", exc)


def register(app: typer.Typer) -> None:
    app.command("desktop")(desktop)


__all__ = ["desktop", "register"]
