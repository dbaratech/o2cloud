"""``labels`` — list remote albums / labels."""

from __future__ import annotations

import typer

from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import run


def labels(
    ctx: typer.Context,
    shared: bool = typer.Option(
        True,
        "--shared/--no-shared",
        help="Include shared items/albums (default: --shared).",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """List remote albums and labels."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    run(
        state,
        "labels",
        lambda svc: [lbl.model_dump(mode="json") for lbl in svc.list_labels(shared_items=shared)],
    )


def register(app: typer.Typer) -> None:
    app.command("labels")(labels)


__all__ = ["register", "labels"]
