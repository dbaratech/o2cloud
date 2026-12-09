"""``index`` — local SQLite WAL metadata index commands (refresh/status/clear/search/du/dedupe)."""

from __future__ import annotations

from pathlib import Path

import typer

from ..errors import O2CloudError
from ..index import MetadataIndex, build_metadata_index
from ..output import format_bytes, parse_size
from ..state import AppState, emit_fail, emit_ok
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import run

index_app = typer.Typer(
    no_args_is_help=True,
    help="Manage and query the local SQLite WAL metadata cache (fast offline search/du/dedupe).",
)


def _size_opt(state: AppState, command: str, raw: str | None) -> int | None:
    if raw is None:
        return None
    try:
        return parse_size(raw)
    except O2CloudError as exc:
        emit_fail(state, command, exc)
        raise  # pragma: no cover


@index_app.command("refresh")
def index_refresh(
    ctx: typer.Context,
    remote: str = typer.Argument("/", help="Remote root folder to crawl into the local index."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Crawl O2 Cloud metadata and persist it to the local SQLite WAL index."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    idx = build_metadata_index(state.profile, state.config)
    run(
        state,
        "index refresh",
        lambda svc: idx.refresh(svc, remote),
        human=lambda d: (
            f"indexed {d['remote']}: {d['files']} files, {d['folders']} folders "
            f"({format_bytes(d['total_bytes'])}) → {d['db_path']}"
        ),
    )


@index_app.command("status")
def index_status(
    ctx: typer.Context,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Show local SQLite index status without contacting the server."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    try:
        info = build_metadata_index(state.profile, state.config).status()
    except O2CloudError as exc:
        emit_fail(state, "index status", exc)
        return
    status_label = "initialized" if info["initialized"] else "not initialized"
    human = (
        f"index: {info['db_path']} ({status_label})\n"
        f"entries: {info['files']} files, {info['folders']} folders "
        f"({format_bytes(info['total_bytes'])})\n"
        f"db size: {format_bytes(info['db_bytes'])} · refreshed: {info['refreshed_at'] or '-'}"
    )
    emit_ok(state, "index status", info, human=human)


@index_app.command("clear")
def index_clear(
    ctx: typer.Context,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Delete the local SQLite metadata index (never modifies remote files)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    res = MetadataIndex(state.profile).clear()
    msg = (
        f"cleared local index ({res['db_path']})"
        if res["removed"]
        else f"no local index to clear ({res['db_path']})"
    )
    emit_ok(state, "index clear", res, human=msg)


@index_app.command("search")
def index_search(
    ctx: typer.Context,
    query: str = typer.Argument(..., help="Search query (substring or glob with --glob)."),
    in_folder: str | None = typer.Option(None, "--in", help="Restrict search to a remote folder."),
    item_type: str | None = typer.Option(
        None, "--type", "-t", help="Filter by media type: file, picture, video, or audio."
    ),
    use_glob: bool = typer.Option(False, "--glob", "-g", help="Match query as glob pattern."),
    min_size: str | None = typer.Option(None, "--min-size", help="Minimum file size."),
    max_size: str | None = typer.Option(None, "--max-size", help="Maximum file size."),
    limit: int | None = typer.Option(
        None, "--limit", help="Return one paginated page of N items with opaque next_cursor."
    ),
    cursor: str | None = typer.Option(None, "--cursor", help="Opaque pagination cursor."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Search the local SQLite index offline."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    min_b = _size_opt(state, "search", min_size)
    max_b = _size_opt(state, "search", max_size)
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
        items = idx.search(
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
    emit_ok(state, "search", [i.to_public_dict() for i in items])


@index_app.command("du")
def index_du(
    ctx: typer.Context,
    remote: str = typer.Argument("/", help="Remote folder to summarize."),
    max_depth: int | None = typer.Option(
        None, "--max-depth", "-L", help="Subfolder depth to include (default: 1)."
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Summarize storage usage from the local SQLite index offline."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    try:
        usage = build_metadata_index(state.profile, state.config).du(remote, max_depth=max_depth)
    except O2CloudError as exc:
        emit_fail(state, "du", exc)
        return
    emit_ok(state, "du", usage.model_dump(mode="json"))


@index_app.command("dedupe")
def index_dedupe(
    ctx: typer.Context,
    remote: str = typer.Argument("/", help="Remote folder to scan in the local index."),
    by: str = typer.Option("etag", "--by", help="Grouping key: etag, name-size, name, or size."),
    keep: str = typer.Option(
        "oldest", "--keep", help="Copy to keep: oldest, newest, shortest, first."
    ),
    min_size: str | None = typer.Option(None, "--min-size", help="Minimum file size."),
    max_size: str | None = typer.Option(None, "--max-size", help="Maximum file size."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Run an offline duplicate-file audit against the local SQLite index."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    min_b = _size_opt(state, "dedupe", min_size)
    max_b = _size_opt(state, "dedupe", max_size)
    try:
        report = build_metadata_index(state.profile, state.config).dedupe(
            remote, by=by, keep=keep, min_size=min_b, max_size=max_b
        )
    except O2CloudError as exc:
        emit_fail(state, "dedupe", exc)
        return
    emit_ok(state, "dedupe", report)


@index_app.command("export")
def index_export(
    ctx: typer.Context,
    output: Path = typer.Argument(..., help="Output path for portable non-secret inventory JSON."),
    remote: str = typer.Option("/", "--remote", help="Remote subtree to export."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Export a portable non-secret inventory snapshot from the local index."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    try:
        res = build_metadata_index(state.profile, state.config).export_inventory(
            output, remote=remote
        )
    except O2CloudError as exc:
        emit_fail(state, "index export", exc)
        return
    emit_ok(
        state,
        "index export",
        res,
        human=(
            f"exported {res['files']} files, {res['folders']} folders "
            f"({format_bytes(res['total_bytes'])}) → {res['output']}"
        ),
    )


def register(app: typer.Typer) -> None:
    app.add_typer(index_app, name="index")


__all__ = ["index_app", "register"]
