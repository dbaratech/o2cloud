"""``trash ls/restore/empty`` — paginated trash listing, batch restore, and confirmed empty."""

from __future__ import annotations

import typer

from ..errors import UsageError
from ..service import O2CloudService
from ..state import emit_fail
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import run, run_batch

_VALID_TRASH_TYPES = frozenset({"folder", "file", "picture", "video", "audio"})

trash_app = typer.Typer(no_args_is_help=True, help="Manage the trash.")


@trash_app.command("ls")
def trash_ls(
    ctx: typer.Context,
    item_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Filter trashed entries by type: folder, file, picture, video, or audio.",
    ),
    limit: int | None = typer.Option(
        None, "--limit", help="Return one paginated page of N trashed entries with next_cursor."
    ),
    cursor: str | None = typer.Option(None, "--cursor", help="Opaque pagination cursor."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """List trashed (soft-deleted) items."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)

    if limit is not None or cursor is not None:
        run(
            state,
            "trash",
            lambda svc: svc.trash.list_page(
                item_type=item_type,
                limit=limit if limit is not None else 100,
                cursor=cursor,
            ).to_dict(item_serializer=lambda t: t.model_dump(mode="json")),
        )
        return

    def _op(svc: O2CloudService) -> list[dict[str, object]]:
        if item_type is not None and item_type not in _VALID_TRASH_TYPES:
            raise UsageError(
                f"invalid --type value {item_type!r} "
                "(choose from: folder, file, picture, video, audio)"
            )
        entries = svc.trash.list()
        if item_type is not None:
            entries = [t for t in entries if t.mediatype == item_type]
        return [t.model_dump(mode="json") for t in entries]

    run(state, "trash", _op)


@trash_app.command("restore")
def trash_restore(
    ctx: typer.Context,
    item_ids: list[str] = typer.Argument(..., help="One or more trashed item IDs to restore."),
    item_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Explicit type hint (folder, file, picture, video, audio) to disambiguate IDs.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Restore one or more trashed files or folders."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if item_type is not None and item_type not in _VALID_TRASH_TYPES:
        emit_fail(
            state,
            "trash",
            UsageError(
                f"invalid --type value {item_type!r} "
                "(choose from: folder, file, picture, video, audio)"
            ),
        )
        return

    if len(item_ids) == 1:
        item_id = item_ids[0]
        is_folder = (item_type == "folder") if item_type is not None else None
        mtype = None if (item_type is None or item_type == "folder") else item_type

        def _op(svc: O2CloudService) -> dict[str, object]:
            entry = svc.trash.restore(item_id, is_folder=is_folder, mediatype=mtype)
            out: dict[str, object] = {"restored": item_id}
            if entry is not None and entry.original_path:
                out["original_path"] = entry.original_path
            return out

        run(state, "trash", _op, human=f"restored {item_id}")
        return

    run_batch(state, "trash", lambda svc: svc.trash.restore_many(item_ids, item_type=item_type))


@trash_app.command("empty")
def trash_empty(
    ctx: typer.Context,
    yes: bool = typer.Option(False, "--yes", help="Confirm permanent deletion of all trash."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Permanently empty the trash."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if not yes:
        emit_fail(state, "trash", UsageError("refusing to empty trash without --yes"))
        return

    def _op(svc: O2CloudService) -> dict[str, object]:
        removed = svc.trash.empty()
        return {
            "emptied": True,
            "removed": removed,
            "profile": state.profile,
            "permanent": True,
        }

    run(state, "trash", _op, human=f"trash emptied (profile={state.profile})")


def register(app: typer.Typer) -> None:
    app.add_typer(trash_app, name="trash")


__all__ = ["trash_app", "register"]
