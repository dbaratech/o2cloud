"""File & folder commands: ls/tree/stat/upload/download/mkdir/mv/cp/rm/search.

The endpoint-independent CLI logic (mutually-exclusive conflict flags and the
"``--to`` required when more than one source" rule) is validated before any
service call; the operations themselves run through :class:`O2CloudService`.
"""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import typer

from ..errors import ConflictError, O2CloudError, PartialBatchError, UsageError
from ..index import build_metadata_index
from ..output import BatchItem, format_bytes, parse_size
from ..progress import make_transfer_progress
from ..service import ConflictPolicy, O2CloudService
from ..state import AppState, emit_fail, emit_ok
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service, run, run_batch

_FORCE = typer.Option(False, "--force", help="Overwrite an existing destination.")
_SKIP = typer.Option(False, "--skip", help="Intentionally skip an existing destination (skipped).")
_RENAME = typer.Option(False, "--rename", help="Auto-suffix to avoid an existing destination.")
_JOBS = typer.Option(1, "--jobs", "-j", help="Concurrent file transfers (1-8; default: 1).")
_BWLIMIT = typer.Option(
    None,
    "--bwlimit",
    help="Limit transfer bandwidth per second (e.g. 5M, 500K, 10MB).",
)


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


def _parse_size_opt(state: AppState, command: str, raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        return parse_size(raw)
    except O2CloudError as exc:
        emit_fail(state, command, exc)
        raise  # pragma: no cover - emit_fail exits


def _parse_bwlimit_opt(state: AppState, command: str, raw: str | None) -> int | None:
    val = _parse_size_opt(state, command, raw)
    if val is not None and val <= 0:
        emit_fail(state, command, UsageError("--bwlimit must be > 0"))
    return val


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
    min_size: str | None = typer.Option(
        None, "--min-size", help="Minimum file size (e.g. 100K, 10M, 1GiB)."
    ),
    max_size: str | None = typer.Option(
        None, "--max-size", help="Maximum file size (e.g. 50M, 2GiB)."
    ),
    cache: bool = typer.Option(
        False,
        "--cache",
        help="Read directory listing offline from the local SQLite index.",
    ),
    limit: int | None = typer.Option(
        None, "--limit", help="Return one paginated page of N items with opaque next_cursor."
    ),
    cursor: str | None = typer.Option(None, "--cursor", help="Opaque pagination cursor."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """List a remote folder."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    min_b = _parse_size_opt(state, "ls", min_size)
    max_b = _parse_size_opt(state, "ls", max_size)
    if cache:
        try:
            idx = build_metadata_index(state.profile, state.config)
            if limit is not None or cursor is not None:
                page = idx.list_dir_page(
                    remote,
                    limit=limit if limit is not None else 100,
                    cursor=cursor,
                    sort=sort,
                    reverse=reverse,
                    mediatype=item_type,
                    min_size=min_b,
                    max_size=max_b,
                )
                emit_ok(state, "ls", page.to_dict(item_serializer=lambda i: i.to_public_dict()))
                return
            entries = idx.list_dir(
                remote,
                sort=sort,
                reverse=reverse,
                mediatype=item_type,
                min_size=min_b,
                max_size=max_b,
            )
        except O2CloudError as exc:
            emit_fail(state, "ls", exc)
            return
        emit_ok(state, "ls", [i.to_public_dict() for i in entries])
        return
    if limit is not None or cursor is not None:
        run(
            state,
            "ls",
            lambda svc: svc.list_dir_page(
                remote,
                limit=limit if limit is not None else 100,
                cursor=cursor,
                detail=detail,
                sort=sort,
                reverse=reverse,
                mediatype=item_type,
                min_size=min_b,
                max_size=max_b,
            ).to_dict(item_serializer=lambda i: i.to_public_dict()),
        )
        return
    run(
        state,
        "ls",
        lambda svc: [
            i.to_public_dict()
            for i in svc.list_dir(
                remote,
                detail=detail,
                sort=sort,
                reverse=reverse,
                mediatype=item_type,
                min_size=min_b,
                max_size=max_b,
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
            i.to_public_dict()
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
    run(state, "stat", lambda svc: svc.stat(remote).to_public_dict())


def upload(
    ctx: typer.Context,
    sources: list[Path] = typer.Argument(..., help="Local file(s)/dir(s) to upload."),
    to: str | None = typer.Option(
        None, "--to", help="Remote destination. Optional for a single source; required when >1."
    ),
    recursive: bool = typer.Option(False, "--recursive", "-r", help="Recurse into directories."),
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview uploads without mutating remote files or folders."
    ),
    exclude: list[str] | None = typer.Option(
        None,
        "--exclude",
        "-x",
        help="Exclude matching relative paths or names during recursive upload (glob; repeatable).",
    ),
    jobs: int = _JOBS,
    bwlimit: str | None = _BWLIMIT,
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
    bw_bytes = _parse_bwlimit_opt(state, "upload", bwlimit)
    if len(sources) > 1 and to is None:
        emit_fail(
            state, "upload", UsageError("--to is required when more than one source is given")
        )
    dest = to if to is not None else state.config.default_remote_root

    def _op(svc: O2CloudService) -> list[BatchItem]:
        svc.set_bandwidth_limit(bw_bytes)
        with make_transfer_progress(state) as progress:
            return svc.upload(
                sources,
                dest,
                policy=policy,
                recursive=recursive,
                dry_run=dry_run,
                exclude=exclude or (),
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
    dry_run: bool = typer.Option(
        False, "--dry-run", help="Preview downloads without writing local files or folders."
    ),
    exclude: list[str] | None = typer.Option(
        None,
        "--exclude",
        "-x",
        help=(
            "Exclude matching relative paths or names during recursive download (glob; repeatable)."
        ),
    ),
    jobs: int = _JOBS,
    bwlimit: str | None = _BWLIMIT,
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
    bw_bytes = _parse_bwlimit_opt(state, "download", bwlimit)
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
        svc.set_bandwidth_limit(bw_bytes)
        with make_transfer_progress(state) as progress:
            return svc.download(
                remotes,
                local_dest,
                policy=policy,
                recursive=recursive,
                resume=resume,
                dry_run=dry_run,
                exclude=exclude or (),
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
    copy_and_trash: bool = typer.Option(
        False,
        "--copy-and-trash",
        help=(
            "For cross-parent folder moves (not natively confirmed on SAPI), run the safe "
            "recoverable copy → verify → trash-source workflow."
        ),
    ),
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
        if copy_and_trash:
            return svc.move_folder_safe(src, dst, policy=policy, confirm_trash_source=True)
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


def url(
    ctx: typer.Context,
    remote: str = typer.Argument(..., help="Remote file to resolve a download URL for."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Print the direct signed download URL for a remote file."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    run(state, "url", lambda svc: svc.download_url(remote), human=lambda d: str(d["url"]))


def _format_verify_human(report: dict[str, Any]) -> str:
    status = "OK" if report.get("verified") else "DIFF"
    lines = [
        f"verify [{status}] {report.get('local')} ↔ {report.get('remote')} "
        f"(matched: {report.get('matched', 0)})"
    ]
    mismatches = report.get("size_mismatch")
    if isinstance(mismatches, list):
        for m in mismatches:
            lines.append(
                f"  size_mismatch   {m['path']}  "
                f"(local={format_bytes(m['local_size'])}, remote={format_bytes(m['remote_size'])})"
            )
    for label, key in (
        ("missing_remote", "missing_remote"),
        ("missing_local", "missing_local"),
        ("unknown_size", "unknown_size"),
    ):
        entries = report.get(key)
        if isinstance(entries, list):
            for p in entries:
                lines.append(f"  {label:<14}  {p}")
    return "\n".join(lines)


def verify(
    ctx: typer.Context,
    local: Path = typer.Argument(..., help="Local file or directory to verify."),
    remote: str = typer.Argument(..., help="Remote file or directory to compare against."),
    exclude: list[str] | None = typer.Option(
        None,
        "--exclude",
        "-x",
        help="Exclude matching relative paths or names (glob; repeatable).",
    ),
    verify_content: bool = typer.Option(
        False,
        "--verify-content",
        help="Stream remote bytes and compare SHA-256 hashes (instead of metadata-only size).",
    ),
    max_content_bytes: str | None = typer.Option(
        None,
        "--max-content-bytes",
        help="Skip content hashing for files larger than this size (e.g. 100M).",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Verify local file/directory against remote (metadata-only or --verify-content SHA-256)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    max_cb = _parse_size_opt(state, "verify", max_content_bytes)
    svc = build_service(state)
    try:
        report = svc.verify(
            local,
            remote,
            exclude=exclude or (),
            verify_content=verify_content,
            max_content_bytes=max_cb,
        )
    except O2CloudError as exc:
        emit_fail(state, "verify", exc)
        return
    finally:
        svc.close()

    if report["verified"]:
        emit_ok(state, "verify", report, human=_format_verify_human(report))
        return

    if state.json:
        emit_fail(
            state,
            "verify",
            ConflictError(
                "local and remote differ",
                detail=report,
            ),
        )
        return
    typer.echo(_format_verify_human(report))
    raise typer.Exit(ConflictError.exit_code)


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
        False,
        "--permanent",
        help="Delete permanently instead of moving to trash (requires --yes).",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        "-y",
        help="Explicit confirmation required when --permanent is set.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Delete a remote item (to trash by default; --permanent requires --yes)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if permanent and not yes:
        emit_fail(
            state,
            "rm",
            UsageError(
                f"permanent deletion of '{remote}' (profile={state.profile}) is irreversible — "
                "pass --yes to confirm or omit --permanent to move to trash",
                detail={"remote": remote, "profile": state.profile, "permanent": True},
            ),
        )

    def _op(svc: O2CloudService) -> dict[str, object]:
        svc.remove(remote, permanent=permanent)
        return {
            "removed": remote,
            "permanent": permanent,
            "profile": state.profile,
            "recoverable": not permanent,
        }

    label = (
        f"permanently removed {remote} (profile={state.profile})"
        if permanent
        else f"moved {remote} to trash (profile={state.profile})"
    )
    run(state, "rm", _op, human=label)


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
    min_size: str | None = typer.Option(
        None, "--min-size", help="Minimum file size (e.g. 100K, 10M, 1GiB)."
    ),
    max_size: str | None = typer.Option(
        None, "--max-size", help="Maximum file size (e.g. 50M, 2GiB)."
    ),
    cache: bool = typer.Option(
        False,
        "--cache",
        help="Query the local SQLite index offline (populate with 'o2cloud index refresh').",
    ),
    limit: int | None = typer.Option(
        None, "--limit", help="Return one paginated page of N items with opaque next_cursor."
    ),
    cursor: str | None = typer.Option(None, "--cursor", help="Opaque pagination cursor."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Search remote items (client-side filter fallback, or offline via --cache)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    min_b = _parse_size_opt(state, "search", min_size)
    max_b = _parse_size_opt(state, "search", max_size)
    if cache:
        try:
            idx = build_metadata_index(state.profile, state.config)
            if limit is not None or cursor is not None:
                page = idx.search_page(
                    query,
                    folder=in_folder,
                    mediatype=item_type,
                    use_glob=use_glob,
                    min_size=min_b,
                    max_size=max_b,
                    limit=limit if limit is not None else 100,
                    cursor=cursor,
                )
                emit_ok(state, "search", page.to_dict(item_serializer=lambda i: i.to_public_dict()))
                return
            hits = idx.search(
                query,
                folder=in_folder,
                mediatype=item_type,
                use_glob=use_glob,
                min_size=min_b,
                max_size=max_b,
            )
        except O2CloudError as exc:
            emit_fail(state, "search", exc)
            return
        emit_ok(state, "search", [i.to_public_dict() for i in hits])
        return
    if limit is not None or cursor is not None:
        run(
            state,
            "search",
            lambda svc: svc.search_page(
                query,
                folder=in_folder,
                mediatype=item_type,
                use_glob=use_glob,
                min_size=min_b,
                max_size=max_b,
                limit=limit if limit is not None else 100,
                cursor=cursor,
            ).to_dict(item_serializer=lambda i: i.to_public_dict()),
        )
        return
    run(
        state,
        "search",
        lambda svc: [
            i.to_public_dict()
            for i in svc.search(
                query,
                folder=in_folder,
                mediatype=item_type,
                use_glob=use_glob,
                min_size=min_b,
                max_size=max_b,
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
    cache: bool = typer.Option(
        False,
        "--cache",
        help="Read from the local SQLite index offline (populate with 'o2cloud index refresh').",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Summarize recursive storage usage for a remote folder."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if cache:
        try:
            usage = build_metadata_index(state.profile, state.config).du(
                remote, max_depth=max_depth
            )
        except O2CloudError as exc:
            emit_fail(state, "du", exc)
            return
        emit_ok(state, "du", usage.model_dump(mode="json"))
        return
    run(state, "du", lambda svc: svc.du(remote, max_depth=max_depth).model_dump(mode="json"))


def dedupe(
    ctx: typer.Context,
    remote: str = typer.Argument("/", help="Remote folder to scan for duplicate files."),
    by: str = typer.Option(
        "etag",
        "--by",
        help="Duplicate grouping key: etag, name-size, name, or size.",
    ),
    keep: str = typer.Option(
        "oldest",
        "--keep",
        help="Which copy to keep in each group: oldest, newest, shortest, or first.",
    ),
    trash_duplicates: bool = typer.Option(
        False,
        "--trash-duplicates",
        help="Move redundant copies to trash (requires --yes unless --dry-run).",
    ),
    yes: bool = typer.Option(
        False,
        "--yes",
        help="Confirm moving duplicates to trash when --trash-duplicates is set.",
    ),
    dry_run: bool = typer.Option(
        False,
        "--dry-run",
        help="Preview which duplicates would be trashed without mutating anything.",
    ),
    min_size: str | None = typer.Option(
        None, "--min-size", help="Ignore files smaller than this size (e.g. 1K, 10M)."
    ),
    max_size: str | None = typer.Option(
        None, "--max-size", help="Ignore files larger than this size (e.g. 100M, 2GiB)."
    ),
    cache: bool = typer.Option(
        False,
        "--cache",
        help="Run read-only audit against the local SQLite index offline.",
    ),
    plan_id: str | None = typer.Option(
        None,
        "--plan-id",
        help="Require the dedupe audit plan_id to match before trashing confirmed duplicates.",
    ),
    max_content_bytes: str | None = typer.Option(
        None,
        "--max-content-bytes",
        help="Skip SHA-256 content verification for candidates larger than this size.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Detect duplicate remote files (candidate audit by default; SHA-256 proof to trash)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    min_b = _parse_size_opt(state, "dedupe", min_size)
    max_b = _parse_size_opt(state, "dedupe", max_size)
    max_cb = _parse_size_opt(state, "dedupe", max_content_bytes)
    if trash_duplicates and cache:
        emit_fail(
            state,
            "dedupe",
            UsageError("--cache is read-only and cannot be combined with --trash-duplicates"),
        )
    if trash_duplicates and not yes and not dry_run:
        emit_fail(
            state,
            "dedupe",
            UsageError("refusing to trash duplicates without --yes (or preview with --dry-run)"),
        )
    if cache:
        try:
            report = build_metadata_index(state.profile, state.config).dedupe(
                remote, by=by, keep=keep, min_size=min_b, max_size=max_b
            )
        except O2CloudError as exc:
            emit_fail(state, "dedupe", exc)
            return
        emit_ok(state, "dedupe", report)
        return

    def _op(svc: O2CloudService) -> dict[str, Any]:
        rep = svc.dedupe(
            remote,
            by=by,
            keep=keep,
            trash_duplicates=trash_duplicates,
            dry_run=dry_run,
            min_size=min_b,
            max_size=max_b,
            expected_plan_id=plan_id,
            max_content_bytes=max_cb,
        )
        if rep.get("failed"):
            raise PartialBatchError(
                f"dedupe completed with {len(rep['failed'])} failed trash operation(s)",
                detail=rep,
            )
        if rep.get("blocked"):
            raise ConflictError(
                f"dedupe blocked {len(rep['blocked'])} candidate(s) (content mismatch or changed)",
                detail=rep,
            )
        return rep

    run(state, "dedupe", _op)


def register(app: typer.Typer) -> None:
    app.command("ls")(ls)
    app.command("tree")(tree)
    app.command("stat")(stat)
    app.command("du")(du)
    app.command("dedupe")(dedupe)
    app.command("cat")(cat)
    app.command("url")(url)
    app.command("verify")(verify)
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
    "dedupe",
    "cat",
    "url",
    "verify",
    "upload",
    "download",
    "mkdir",
    "mv",
    "cp",
    "rm",
    "search",
]
