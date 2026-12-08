"""File & folder commands: ls/tree/stat/upload/download/mkdir/mv/cp/rm/search.

The endpoint-independent CLI logic (mutually-exclusive conflict flags and the
"``--to`` required when more than one source" rule) is validated before any
service call; the operations themselves run through :class:`O2CloudService`.
"""

from __future__ import annotations

import sys
from pathlib import Path

import typer

from ..errors import O2CloudError, UsageError
from ..output import BatchItem
from ..progress import make_transfer_progress
from ..service import ConflictPolicy, O2CloudService
from ..state import AppState, emit_fail
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service, run, run_batch

_FORCE = typer.Option(False, "--force", help="Overwrite an existing destination.")
_SKIP = typer.Option(False, "--skip", help="Intentionally skip an existing destination (skipped).")
_RENAME = typer.Option(False, "--rename", help="Auto-suffix to avoid an existing destination.")
_JOBS = typer.Option(1, "--jobs", "-j", help="Concurrent file transfers (1-8; default: 1).")


def _conflict_policy(
    state: AppState, command: str, *, force: bool, skip: bool, rename: bool
) -> ConflictPolicy:
    try:
        return ConflictPolicy.from_flags(force=force, skip=skip, rename=rename)
    except O2CloudError as exc:  # mutually-exclusive flag violation
        emit_fail(state, command, exc)  # raises typer.Exit
        raise  # pragma: no cover - emit_fail already exits


_DETAIL_OPT = typer.Option(
    True,
    "--detail/--no-detail",
    help="Resolve file names/sizes via a batch detail call (default); "
    "--no-detail is faster but lists files by id only.",
)


def ls(
    ctx: typer.Context,
    remote: str = typer.Argument("/", help="Remote folder to list."),
    detail: bool = _DETAIL_OPT,
    sort: str | None = typer.Option(None, "--sort", help="Sort entries by: name, size, or date."),
    reverse: bool = typer.Option(False, "--reverse", help="Reverse listing sort order."),
    item_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Filter by entry type: folder, file, picture, video, or audio.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """List a remote folder."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    run(
        state,
        "ls",
        lambda svc: [
            i.model_dump(mode="json")
            for i in svc.list_dir(
                remote,
                detail=detail,
                sort=sort,
                reverse=reverse,
                mediatype=item_type,
            )
        ],
    )


def tree(
    ctx: typer.Context,
    remote: str = typer.Argument("/", help="Remote folder to list recursively."),
    detail: bool = _DETAIL_OPT,
    max_depth: int | None = typer.Option(
        None,
        "--max-depth",
        "-L",
        help="Maximum directory depth to recurse (1 = immediate children only).",
    ),
    item_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Filter entries by type: folder, file, picture, video, or audio.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Recursively list a remote folder."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    run(
        state,
        "tree",
        lambda svc: [
            i.model_dump(mode="json")
            for i in svc.tree(remote, detail=detail, max_depth=max_depth, mediatype=item_type)
        ],
    )


def stat(
    ctx: typer.Context,
    remote: str = typer.Argument(..., help="Remote file or folder."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Show metadata for a remote file or folder."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    run(state, "stat", lambda svc: svc.stat(remote).model_dump(mode="json"))


def upload(
    ctx: typer.Context,
    sources: list[Path] = typer.Argument(..., help="Local file(s)/dir(s) to upload."),
    to: str | None = typer.Option(
        None, "--to", help="Remote destination. Optional for a single source; required when >1."
    ),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Recurse into directories."),
    jobs: int = _JOBS,
    force: bool = _FORCE,
    skip: bool = _SKIP,
    rename: bool = _RENAME,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Upload files/dirs to a remote folder. '--to' is required with 2+ sources."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    policy = _conflict_policy(state, "upload", force=force, skip=skip, rename=rename)
    if len(sources) > 1 and to is None:
        emit_fail(
            state, "upload", UsageError("--to is required when more than one source is given")
        )
    dest = to if to is not None else state.config.default_remote_root

    def _op(svc: O2CloudService) -> list[BatchItem]:
        with make_transfer_progress(state) as progress:
            return svc.upload(
                sources,
                dest,
                policy=policy,
                recursive=recursive,
                jobs=jobs,
                on_file_progress=progress.track,
            )

    run_batch(state, "upload", _op)


def download(
    ctx: typer.Context,
    remotes: list[str] = typer.Argument(..., help="Remote file(s)/dir(s) to download."),
    to: str | None = typer.Option(
        None, "--to", help="Local destination. Optional for a single source; required when >1."
    ),
    recursive: bool = typer.Option(
        False, "--recursive", "-r", help="Recurse into remote directories."
    ),
    resume: bool = typer.Option(
        False,
        "--resume",
        help="Resume an interrupted download from its .part file using HTTP Range.",
    ),
    jobs: int = _JOBS,
    force: bool = _FORCE,
    skip: bool = _SKIP,
    rename: bool = _RENAME,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Download remote files/dirs to a local path. '--to' is required with 2+ sources."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    policy = _conflict_policy(state, "download", force=force, skip=skip, rename=rename)
    if len(remotes) > 1 and to is None:
        emit_fail(
            state, "download", UsageError("--to is required when more than one source is given")
        )
    local_dest = (
        Path(to)
        if to is not None
        else (
            Path(state.config.default_download_dir)
            if state.config.default_download_dir
            else Path.cwd()
        )
    )

    def _op(svc: O2CloudService) -> list[BatchItem]:
        with make_transfer_progress(state) as progress:
            return svc.download(
                remotes,
                local_dest,
                policy=policy,
                recursive=recursive,
                resume=resume,
                jobs=jobs,
                on_file_progress=progress.track,
            )

    run_batch(state, "download", _op)


def mkdir(
    ctx: typer.Context,
    remote: str = typer.Argument(..., help="Remote folder to create."),
    parents: bool = typer.Option(
        False, "--parents", "-p", help="Create missing parent directories as needed."
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Create a remote folder."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)

    def _op(svc: O2CloudService) -> dict[str, object]:
        svc.mkdir(remote, parents=parents)
        return {"created": remote}

    run(state, "mkdir", _op, human=f"created {remote}")


def mv(
    ctx: typer.Context,
    src: str = typer.Argument(..., help="Source remote path."),
    dst: str = typer.Argument(..., help="Destination remote path."),
    force: bool = _FORCE,
    skip: bool = _SKIP,
    rename: bool = _RENAME,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Move/rename a remote item."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    policy = _conflict_policy(state, "mv", force=force, skip=skip, rename=rename)

    def _op(svc: O2CloudService) -> dict[str, object]:
        status = svc.move(src, dst, policy=policy)
        return {"moved": src, "to": dst, "status": status}

    run(
        state,
        "mv",
        _op,
        human=lambda d: (
            f"skipped {src} → {dst} (--skip)"
            if d.get("status") == "skipped"
            else f"moved {src} → {dst}"
        ),
    )


def cp(
    ctx: typer.Context,
    src: str = typer.Argument(..., help="Source remote path."),
    dst: str = typer.Argument(..., help="Destination remote path."),
    recursive: bool = typer.Option(
        False, "--recursive", "-r", help="Recursively copy a remote folder."
    ),
    force: bool = _FORCE,
    skip: bool = _SKIP,
    rename: bool = _RENAME,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Copy a remote file or folder (server-side)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    policy = _conflict_policy(state, "cp", force=force, skip=skip, rename=rename)

    def _op(svc: O2CloudService) -> dict[str, object]:
        status = svc.copy(src, dst, policy=policy, recursive=recursive)
        return {"copied": src, "to": dst, "status": status}

    run(
        state,
        "cp",
        _op,
        human=lambda d: (
            f"skipped {src} → {dst} (--skip)"
            if d.get("status") == "skipped"
            else f"copied {src} → {dst}"
        ),
    )


def cat(
    ctx: typer.Context,
    remote: str = typer.Argument(..., help="Remote file to stream to stdout."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Stream raw bytes of a remote file to stdout (for shell pipelines)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if state.json:
        emit_fail(
            state,
            "cat",
            UsageError("cat streams raw file bytes and cannot be combined with --json"),
        )
    svc = build_service(state)
    try:
        svc.cat(remote, sys.stdout.buffer)
    except O2CloudError as exc:
        emit_fail(state, "cat", exc)
    finally:
        svc.close()


def rm(
    ctx: typer.Context,
    remote: str = typer.Argument(..., help="Remote path to delete."),
    permanent: bool = typer.Option(
        False, "--permanent", help="Delete permanently instead of moving to trash."
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Delete a remote item (to trash by default)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)

    def _op(svc: O2CloudService) -> dict[str, object]:
        svc.remove(remote, permanent=permanent)
        return {"removed": remote, "permanent": permanent}

    run(state, "rm", _op, human=f"removed {remote}")


def search(
    ctx: typer.Context,
    query: str = typer.Argument(..., help="Search query (substring, or glob with --glob)."),
    in_folder: str | None = typer.Option(
        None, "--in", help="Restrict search to a single remote folder."
    ),
    item_type: str | None = typer.Option(
        None,
        "--type",
        "-t",
        help="Filter by media type: file, picture, video, or audio.",
    ),
    use_glob: bool = typer.Option(
        False,
        "--glob",
        "-g",
        help="Match query as a case-insensitive glob pattern (e.g. '*.pdf').",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Search remote items (client-side filter fallback)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    run(
        state,
        "search",
        lambda svc: [
            i.model_dump(mode="json")
            for i in svc.search(
                query,
                folder=in_folder,
                mediatype=item_type,
                use_glob=use_glob,
            )
        ],
    )


def du(
    ctx: typer.Context,
    remote: str = typer.Argument("/", help="Remote folder to summarize."),
    max_depth: int | None = typer.Option(
        None,
        "--max-depth",
        "-L",
        help="Subfolder depth to include in breakdown (default: 1 = direct subfolders).",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Summarize recursive storage usage for a remote folder."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    run(state, "du", lambda svc: svc.du(remote, max_depth=max_depth).model_dump(mode="json"))


def register(app: typer.Typer) -> None:
    app.command("ls")(ls)
    app.command("tree")(tree)
    app.command("stat")(stat)
    app.command("du")(du)
    app.command("cat")(cat)
    app.command("upload")(upload)
    app.command("download")(download)
    app.command("mkdir")(mkdir)
    app.command("mv")(mv)
    app.command("cp")(cp)
    app.command("rm")(rm)
    app.command("search")(search)


__all__ = [
    "register",
    "ls",
    "tree",
    "stat",
    "du",
    "cat",
    "upload",
    "download",
    "mkdir",
    "mv",
    "cp",
    "rm",
    "search",
]
