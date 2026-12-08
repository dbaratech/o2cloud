"""``jobs`` — inspect, pause, cancel, retry, resolve conflicts, and simulate restores (P1-02)."""

from __future__ import annotations

from pathlib import Path
from typing import cast

import typer

from ..errors import O2CloudError, UsageError
from ..fs_mapping import FsProfileName
from ..jobs import VALID_CONFLICT_CHOICES, ConflictChoice, JobStore, build_restore_dry_run
from ..state import emit_fail, emit_ok
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state

jobs_app = typer.Typer(
    no_args_is_help=True,
    help="Inspect and manage durable background/sync/transfer jobs and restore dry-runs.",
)


@jobs_app.command("list")
def jobs_list(
    ctx: typer.Context,
    state_filter: str | None = typer.Option(
        None,
        "--state",
        help=(
            "Filter by job state: queued, active, paused, needs_session, conflict, "
            "partial, failed, completed, cancelled."
        ),
    ),
    limit: int = typer.Option(50, "--limit", min=1, max=1000, help="Page size."),
    cursor: str | None = typer.Option(None, "--cursor", help="Opaque pagination cursor."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """List durable jobs recorded for the selected profile."""
    app_state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    try:
        page = JobStore(app_state.profile).list(state=state_filter, limit=limit, cursor=cursor)
    except O2CloudError as exc:
        emit_fail(app_state, "jobs list", exc)
        return
    data = page.to_dict(item_serializer=lambda j: j.to_dict(include_items=False))
    lines = [
        f"{j.job_id}  [{j.state}]  {j.kind}  {j.progress()['done']}/{j.progress()['total']} ok"
        for j in page.items
    ]
    emit_ok(app_state, "jobs list", data, human="\n".join(lines) or "(no jobs)")


@jobs_app.command("show")
def jobs_show(
    ctx: typer.Context,
    job_id: str = typer.Argument(..., help="Job ID."),
    events: bool = typer.Option(False, "--events", help="Include recent job event log entries."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Show full per-item status and optional event history for one job."""
    app_state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    store = JobStore(app_state.profile)
    try:
        job = store.get(job_id)
    except O2CloudError as exc:
        emit_fail(app_state, "jobs show", exc)
        return
    data = job.to_dict(include_items=True)
    if events:
        data["events"] = store.read_events(job_id)
    prog = job.progress()
    human = (
        f"job: {job.job_id} ({job.kind}) · state={job.state}\n"
        f"progress: {prog['done']}/{prog['total']} ok, {prog['failed']} failed, "
        f"{prog['conflicts']} conflicts, {prog['pending']} pending"
    )
    if job.next_action:
        human += f"\nnext: {job.next_action}"
    emit_ok(app_state, "jobs show", data, human=human)


@jobs_app.command("pause")
def jobs_pause(
    ctx: typer.Context,
    job_id: str = typer.Argument(..., help="Job ID to pause."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Pause an unfinished durable job so it can be resumed later."""
    app_state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    try:
        job = JobStore(app_state.profile).pause(job_id)
    except O2CloudError as exc:
        emit_fail(app_state, "jobs pause", exc)
        return
    emit_ok(
        app_state,
        "jobs pause",
        job.to_dict(include_items=False),
        human=f"paused job {job.job_id}",
    )


@jobs_app.command("cancel")
def jobs_cancel(
    ctx: typer.Context,
    job_id: str = typer.Argument(..., help="Job ID to cancel."),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Cancel an unfinished durable job (already-completed items are preserved)."""
    app_state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    try:
        job = JobStore(app_state.profile).cancel(job_id)
    except O2CloudError as exc:
        emit_fail(app_state, "jobs cancel", exc)
        return
    emit_ok(
        app_state,
        "jobs cancel",
        job.to_dict(include_items=False),
        human=f"cancelled job {job.job_id}",
    )


@jobs_app.command("retry")
def jobs_retry(
    ctx: typer.Context,
    job_id: str = typer.Argument(..., help="Job ID to re-queue unfinished items."),
    ignore_expiry: bool = typer.Option(
        False, "--ignore-expiry", help="Bypass plan TTL expiry check when preparing retry."
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Prepare only pending/failed/needs_session items of a job for retry without duplicates."""
    app_state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    try:
        job, retryable = JobStore(app_state.profile).prepare_retry(
            job_id, check_expiry=not ignore_expiry
        )
    except O2CloudError as exc:
        emit_fail(app_state, "jobs retry", exc)
        return
    data = job.to_dict(include_items=True)
    data["retryable_count"] = len(retryable)
    emit_ok(
        app_state,
        "jobs retry",
        data,
        human=(
            f"prepared {len(retryable)} item(s) for retry on job {job.job_id} (state={job.state})"
        ),
    )


@jobs_app.command("resolve")
def jobs_resolve(
    ctx: typer.Context,
    job_id: str = typer.Argument(..., help="Job ID containing the conflict."),
    item_key: str = typer.Argument(..., help="Item key to resolve."),
    choose: str = typer.Option(
        ...,
        "--choose",
        help="Resolution policy: keep-local, keep-remote, keep-both, or skip.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Record a conflict resolution decision for one item in a durable job."""
    app_state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    normalized = choose.strip().lower().replace("-", "_")
    if normalized not in VALID_CONFLICT_CHOICES:
        emit_fail(
            app_state,
            "jobs resolve",
            UsageError(
                f"invalid --choose value {choose!r} "
                "(choose from: keep-local, keep-remote, keep-both, skip)"
            ),
        )
        return
    try:
        job = JobStore(app_state.profile).resolve_conflict(
            job_id, item_key, cast(ConflictChoice, normalized)
        )
    except O2CloudError as exc:
        emit_fail(app_state, "jobs resolve", exc)
        return
    emit_ok(
        app_state,
        "jobs resolve",
        job.to_dict(include_items=True),
        human=f"resolved {item_key} in {job.job_id} with '{normalized}' (state={job.state})",
    )


@jobs_app.command("restore-dry-run")
def jobs_restore_dry_run(
    ctx: typer.Context,
    inventory: Path = typer.Argument(
        ..., help="Inventory JSON exported by 'o2cloud index export'."
    ),
    target: Path = typer.Argument(
        ..., help="Empty destination directory to simulate restore into."
    ),
    fs_profile: str = typer.Option(
        "auto",
        "--fs-profile",
        help="Target filesystem profile: auto, posix, macos_apfs, windows_ntfs, exfat.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Simulate restoring an exported inventory to a destination and report attribute contract."""
    app_state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if fs_profile not in ("auto", "posix", "macos_apfs", "windows_ntfs", "exfat"):
        emit_fail(
            app_state,
            "jobs restore-dry-run",
            UsageError(f"invalid --fs-profile {fs_profile!r}"),
        )
        return
    try:
        report = build_restore_dry_run(
            inventory, target, fs_profile=cast(FsProfileName, fs_profile)
        )
    except O2CloudError as exc:
        emit_fail(app_state, "jobs restore-dry-run", exc)
        return
    human = (
        f"restore dry-run → {report['target_dir']}: {report['files']} files, "
        f"{report['folders']} folders ({report['total_bytes']} B) · "
        f"safe={report['safe_to_restore']} · collisions={len(report['collisions'])}"
    )
    emit_ok(app_state, "jobs restore-dry-run", report, human=human)


def register(app: typer.Typer) -> None:
    app.add_typer(jobs_app, name="jobs")


__all__ = ["jobs_app", "register"]
