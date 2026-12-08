"""``share create/list/revoke`` — share-link management (media sets & shared folders)."""

from __future__ import annotations

import typer

from ..errors import NotFoundError, O2CloudError, PartialBatchError, UsageError
from ..paths import normalize_remote
from ..service import O2CloudService
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import run

share_app = typer.Typer(no_args_is_help=True, help="Manage share links for files and folders.")


@share_app.command("create")
def share_create(
    ctx: typer.Context,
    remotes: list[str] = typer.Argument(
        ..., help="One remote folder, or one or more remote files to share as a media set."
    ),
    expires: str | None = typer.Option(None, "--expires", help="Expiry (ISO-8601), if supported."),
    description: str = typer.Option(
        "", "--description", "-d", help="Optional description for a media-set share."
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Create a share link for a folder or one/more media files with verified expiry."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)

    def _op(svc: O2CloudService) -> dict[str, object]:
        if len(remotes) == 1:
            remote = remotes[0]
            norm = normalize_remote(remote)
            if norm != "/":
                try:
                    folder_id = svc.resolver.resolve_folder(norm)
                except NotFoundError:
                    folder_id = None
                if folder_id is not None:
                    link = svc.share.create(
                        folder_id, expires_at=expires, description=description, is_folder=True
                    )
                    return link.model_dump(mode="json")
            item = svc.resolver.resolve_item(remote)
            link = svc.share.create(
                item.id, expires_at=expires, description=description, is_folder=False
            )
        else:
            item_ids: list[str] = []
            for r in remotes:
                norm = normalize_remote(r)
                if norm != "/" and svc._safe_folder_exists(norm):
                    raise UsageError(
                        f"multi-item share supports media files only (got folder {r!r})"
                    )
                item_ids.append(svc.resolver.resolve_item(r).id)
            link = svc.share.create_media_set(item_ids, expires_at=expires, description=description)

        payload = link.model_dump(mode="json")
        if link.expiry_status == "update_failed":
            payload["revoke_hint"] = f"o2cloud share revoke {link.id}"
            raise PartialBatchError(
                f"share link {link.id} was created, but applying --expires failed: "
                f"{link.expiry_error or 'unknown error'} "
                f"(revoke with 'o2cloud share revoke {link.id}')",
                detail=payload,
            )
        return payload

    def _human(d: dict[str, object]) -> str:
        url = d.get("url") or d.get("id")
        exp = d.get("expires_at")
        if d.get("expiry_confirmed") and exp:
            return f"{url} (expires: {exp})"
        if expires is not None and not d.get("expiry_confirmed"):
            return f"{url} (expiry requested but not confirmed by server)"
        return str(url)

    run(state, "share", _op, human=_human)


@share_app.command("list")
def share_list(
    ctx: typer.Context,
    item_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Filter by share kind: media or folder.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """List active share links (media sets and shared folders)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    run(
        state,
        "share",
        lambda svc: [s.model_dump(mode="json") for s in svc.share.list(kind=item_type)],
    )


@share_app.command("revoke")
def share_revoke(
    ctx: typer.Context,
    share_id: str = typer.Argument(..., help="Share-link id to revoke."),
    folder: bool = typer.Option(
        False, "--folder", help="Revoke a shared-folder link (auto-detected if omitted)."
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Revoke a share link."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)

    def _op(svc: O2CloudService) -> dict[str, object]:
        is_folder = folder
        if not is_folder:
            try:
                for link in svc.share.list():
                    if link.id == share_id:
                        is_folder = link.kind == "folder"
                        break
            except O2CloudError:
                pass
        svc.share.revoke(share_id, is_folder=is_folder)
        return {"revoked": share_id, "kind": "folder" if is_folder else "media"}

    run(state, "share", _op, human=f"revoked {share_id}")


def register(app: typer.Typer) -> None:
    app.add_typer(share_app, name="share")


__all__ = ["share_app", "register"]
