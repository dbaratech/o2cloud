"""``sync`` — directory sync with durable jobs, applicable plans, and bounded watch mode.

Mode flags (``--up``/``--down``/``--two-way``) and conflict-resolution flags
(``--prefer-local``/``--prefer-remote``) are validated here (mutually exclusive)
as endpoint-independent CLI logic; execution runs through the three-way
:class:`~o2cloud.sync.SyncEngine`.
"""

from __future__ import annotations

import json as json_mod
import sys
import time
from collections import deque
from collections.abc import Callable
from pathlib import Path
from typing import Any

import typer

from ..errors import (
    AuthError,
    ConflictError,
    NotFoundError,
    O2CloudError,
    PartialBatchError,
    UsageError,
)
from ..jobs import DEFAULT_PLAN_TTL_SECONDS, JobItem, JobStore, PlanStore
from ..output import parse_size
from ..progress import make_transfer_progress
from ..service import O2CloudService
from ..state import emit_fail, emit_ok
from ..sync import (
    DEFAULT_MAX_DELETES,
    ConflictResolution,
    SyncDirection,
    SyncEngine,
    load_ignore_patterns,
    reset_baseline,
    sync_status,
)
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service, run

_DIRECTIONS = {
    "up": SyncDirection.UP,
    "down": SyncDirection.DOWN,
    "two-way": SyncDirection.TWO_WAY,
}

# Module-level sleep hook so unit tests can run `--watch` without real delays.
_watch_sleep: Callable[[float], None] = time.sleep


def _record_sync_job(
    profile: str,
    *,
    local: Path,
    remote: str,
    base_url: str,
    result: dict[str, Any],
) -> str:
    """Persist a durable :class:`JobRecord` summarizing a non-dry-run sync execution."""
    store = JobStore(profile)
    items: list[JobItem] = []
    for act in result.get("actions") or []:
        if not isinstance(act, dict):
            continue
        op = str(act.get("op") or "sync")
        rel = str(act.get("path") or "")
        reason = act.get("reason")
        if op == "noop":
            continue
        if op == "conflict":
            items.append(
                JobItem(
                    item_key=f"conflict:{rel}",
                    action="conflict",
                    remote_path=rel,
                    status="conflict",
                    attempts=1,
                    error_code="conflict",
                    error_message=str(reason) if reason else None,
                    detail=act,
                )
            )
        elif op == "failed":
            items.append(
                JobItem(
                    item_key=f"failure:{rel}",
                    action="sync_action",
                    remote_path=rel,
                    status="failed",
                    attempts=1,
                    error_code="failed",
                    error_message=str(reason) if reason else None,
                    detail=act,
                )
            )
        else:
            items.append(
                JobItem(
                    item_key=f"{op}:{rel}",
                    action=op,
                    remote_path=rel,
                    status="ok",
                    attempts=1,
                )
            )
    job = store.create(
        kind="sync",
        items=items,
        local_root=str(local.resolve()),
        remote_root=remote,
        base_url=base_url,
        plan_id=str(result.get("plan_id") or "") or None,
    )
    job.recompute_state()
    store.save(job)
    store.append_event(
        job.job_id,
        "sync_completed",
        {"state": job.state, "progress": job.progress(), "generation": result.get("generation")},
    )
    return job.job_id


def sync(
    ctx: typer.Context,
    local: Path = typer.Argument(..., help="Local directory."),
    remote: str = typer.Argument(..., help="Remote directory."),
    up: bool = typer.Option(False, "--up", help="One-way: local → remote."),
    down: bool = typer.Option(False, "--down", help="One-way: remote → local."),
    two_way: bool = typer.Option(False, "--two-way", help="Bidirectional sync."),
    delete: bool = typer.Option(False, "--delete", help="Propagate deletions (confirmed)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the action plan; do not mutate."),
    save_plan: bool = typer.Option(
        False,
        "--save-plan",
        help="Persist the dry-run plan with TTL and baseline preconditions for --apply-plan.",
    ),
    plan_ttl: int = typer.Option(
        DEFAULT_PLAN_TTL_SECONDS,
        "--plan-ttl",
        min=1,
        help="Validity window in seconds for --save-plan (default: 1800).",
    ),
    apply_plan: str | None = typer.Option(
        None,
        "--apply-plan",
        help="Validate and execute a previously saved plan by plan_id.",
    ),
    prefer_local: bool = typer.Option(False, "--prefer-local", help="Resolve conflicts to local."),
    prefer_remote: bool = typer.Option(
        False, "--prefer-remote", help="Resolve conflicts to remote."
    ),
    exclude: list[str] | None = typer.Option(
        None,
        "--exclude",
        "-x",
        help="Exclude matching relative paths or names (glob; repeatable).",
    ),
    ignore_file: Path | None = typer.Option(
        None,
        "--ignore-file",
        help="Read additional exclude patterns from a file (defaults to <local>/.o2cloudignore).",
    ),
    no_ignore_file: bool = typer.Option(
        False,
        "--no-ignore-file",
        help="Do not auto-load <local>/.o2cloudignore.",
    ),
    min_size: str | None = typer.Option(
        None, "--min-size", help="Skip files smaller than this size (e.g. 1K, 10M)."
    ),
    max_size: str | None = typer.Option(
        None, "--max-size", help="Skip files larger than this size (e.g. 100M, 2GiB)."
    ),
    bwlimit: str | None = typer.Option(
        None, "--bwlimit", help="Limit transfer bandwidth per second (e.g. 5M, 500K)."
    ),
    jobs: int = typer.Option(1, "--jobs", "-j", help="Concurrent sync actions (1-8; default: 1)."),
    watch: bool = typer.Option(
        False,
        "--watch",
        help="Continuously poll and sync at --interval seconds (stops cleanly on auth expiry).",
    ),
    interval: float = typer.Option(
        60.0,
        "--interval",
        help="Seconds between sync cycles when --watch is enabled.",
    ),
    max_runs: int | None = typer.Option(
        None,
        "--max-runs",
        help="Stop --watch after N sync cycles (omit to run until Ctrl-C or auth expiry).",
    ),
    max_history: int = typer.Option(
        50,
        "--max-history",
        min=1,
        max=1000,
        help="Maximum recent cycle summaries retained in RAM during --watch (default: 50).",
    ),
    events: bool = typer.Option(
        False,
        "--events",
        help="Stream one NDJSON event line per cycle during --watch.",
    ),
    status: bool = typer.Option(
        False,
        "--status",
        help="Show local sync baseline status without contacting the server.",
    ),
    reset_baseline_flag: bool = typer.Option(
        False,
        "--reset-baseline",
        help="Clear the local sync baseline manifest without deleting any files.",
    ),
    verify_content: bool = typer.Option(
        False,
        "--verify-content",
        help="Compare SHA-256 content on first sync when local/remote sizes match.",
    ),
    create_local: bool = typer.Option(
        False,
        "--create-local",
        help="Allow bootstrapping a new non-existent local destination when no baseline exists.",
    ),
    allow_volume_change: bool = typer.Option(
        False,
        "--allow-volume-change",
        help="Acknowledge a changed local volume/device id (disable unmounted-drive halt).",
    ),
    max_deletes: int = typer.Option(
        DEFAULT_MAX_DELETES,
        "--max-deletes",
        help="Maximum deletions allowed without --confirm-deletes (0 disables threshold).",
    ),
    confirm_deletes: str | None = typer.Option(
        None,
        "--confirm-deletes",
        help="Confirm a destructive batch exceeding --max-deletes using its plan_id.",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Sync a local directory with a remote directory."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if status and reset_baseline_flag:
        emit_fail(
            state,
            "sync",
            UsageError("--status and --reset-baseline are mutually exclusive"),
        )
    if watch and (status or reset_baseline_flag):
        emit_fail(
            state,
            "sync",
            UsageError("--watch cannot be combined with --status or --reset-baseline"),
        )
    if save_plan and apply_plan is not None:
        emit_fail(
            state,
            "sync",
            UsageError("--save-plan and --apply-plan are mutually exclusive"),
        )
    if interval <= 0:
        emit_fail(state, "sync", UsageError("--interval must be > 0"))
    if max_runs is not None and max_runs < 1:
        emit_fail(state, "sync", UsageError("--max-runs must be >= 1"))
    if status:
        info = sync_status(local, remote, profile=state.profile)
        human = (
            f"manifest: {info['manifest']} "
            f"({'initialized' if info['initialized'] else 'not initialized'})\n"
            f"entries: {info['entries']} · tombstones: {info['tombstones']} · "
            f"locked: {info['locked']}"
        )
        emit_ok(state, "sync", info, human=human)
        return
    if reset_baseline_flag:
        try:
            res = reset_baseline(local, remote, profile=state.profile)
        except O2CloudError as exc:
            emit_fail(state, "sync", exc)
            return
        msg = (
            f"reset sync baseline ({res['manifest']})"
            if res["removed"]
            else f"no baseline manifest to reset ({res['manifest']})"
        )
        emit_ok(state, "sync", res, human=msg)
        return
    modes = [name for name, on in (("up", up), ("down", down), ("two-way", two_way)) if on]
    if len(modes) > 1:
        emit_fail(state, "sync", UsageError(f"--{' and --'.join(modes)} are mutually exclusive"))
    if prefer_local and prefer_remote:
        emit_fail(
            state,
            "sync",
            UsageError("--prefer-local and --prefer-remote are mutually exclusive"),
        )
    if ignore_file is not None and no_ignore_file:
        emit_fail(
            state,
            "sync",
            UsageError("--ignore-file and --no-ignore-file are mutually exclusive"),
        )

    try:
        min_bytes = parse_size(min_size) if min_size is not None else None
        max_bytes = parse_size(max_size) if max_size is not None else None
        bw_bytes = parse_size(bwlimit) if bwlimit is not None else None
        if bw_bytes is not None and bw_bytes <= 0:
            raise UsageError("--bwlimit must be > 0")
    except O2CloudError as exc:
        emit_fail(state, "sync", exc)
        return

    patterns: list[str] = []
    if ignore_file is not None:
        if not ignore_file.is_file():
            emit_fail(state, "sync", NotFoundError(f"ignore file not found: {ignore_file}"))
        patterns.extend(load_ignore_patterns(ignore_file))
    elif not no_ignore_file:
        default_ignore = local / ".o2cloudignore"
        if default_ignore.is_file():
            patterns.extend(load_ignore_patterns(default_ignore))
    if exclude:
        patterns.extend(exclude)

    direction = _DIRECTIONS[modes[0]] if modes else SyncDirection.TWO_WAY
    eff_dry_run = dry_run or save_plan
    eff_delete = delete
    eff_confirm_deletes = confirm_deletes

    # Validate --apply-plan before touching the network.
    if apply_plan is not None:
        try:
            cur_status = sync_status(local, remote, profile=state.profile)
            raw_gen = cur_status.get("generation", 0)
            cur_gen = int(raw_gen) if isinstance(raw_gen, (int, str)) else 0
            saved = PlanStore(state.profile).load_and_validate(
                apply_plan,
                expected_local_root=str(local.resolve()),
                expected_remote_root=remote,
                current_generation=cur_gen,
            )
            direction = _DIRECTIONS.get(saved.direction, direction)
            eff_delete = saved.delete
            if eff_delete and eff_confirm_deletes is None:
                eff_confirm_deletes = saved.plan_id
        except O2CloudError as exc:
            emit_fail(state, "sync", exc)
            return

    if prefer_local:
        resolution = ConflictResolution.PREFER_LOCAL
    elif prefer_remote:
        resolution = ConflictResolution.PREFER_REMOTE
    else:
        resolution = ConflictResolution.NONE

    def _run_once(svc: O2CloudService) -> dict[str, object]:
        svc.set_bandwidth_limit(bw_bytes)
        engine = SyncEngine(svc, profile=state.profile)
        with make_transfer_progress(state) as progress:
            plan = engine.run(
                local,
                remote,
                direction=direction,
                delete=eff_delete,
                dry_run=eff_dry_run,
                resolution=resolution,
                exclude=patterns,
                min_size=min_bytes,
                max_size=max_bytes,
                jobs=jobs,
                on_file_progress=progress.track,
                verify_content=verify_content,
                bootstrap_local=create_local,
                allow_volume_change=allow_volume_change,
                max_deletes=max_deletes,
                confirm_deletes=eff_confirm_deletes,
            )
        result: dict[str, Any] = plan.to_dict()
        result["dry_run"] = eff_dry_run
        result["direction"] = direction.value
        if save_plan and plan.plan_id:
            saved_rec = PlanStore(state.profile).save_plan(
                plan_id=plan.plan_id,
                direction=direction.value,
                local_root=str(local.resolve()),
                remote_root=remote,
                generation=plan.generation if plan.generation is not None else 0,
                delete=eff_delete,
                preconditions={"base_url": svc.config.base_url, "generation": plan.generation},
                plan_payload=result,
                ttl_seconds=plan_ttl,
            )
            result["plan_saved"] = True
            result["plan_expires_at"] = saved_rec.expires_at
        if not eff_dry_run:
            job_id = _record_sync_job(
                state.profile,
                local=local,
                remote=remote,
                base_url=svc.config.base_url,
                result=result,
            )
            result["job_id"] = job_id
            if plan.failures:
                raise PartialBatchError(
                    f"sync completed with {len(plan.failures)} failed action(s)",
                    detail=result,
                )
            if plan.conflicts:
                raise ConflictError(
                    f"sync completed with {len(plan.conflicts)} unresolved conflict(s) "
                    "(use --prefer-local or --prefer-remote)",
                    detail=result,
                )
        return result

    if not watch:
        run(state, "sync", _run_once)
        return

    # Watch loop: bounded in-memory ring buffer, live progress/events, accurate exit codes.
    runs: deque[dict[str, object]] = deque(maxlen=max_history)
    cycle = 0
    failed_cycles = 0
    conflict_cycles = 0
    try:
        while max_runs is None or cycle < max_runs:
            cycle += 1
            svc = build_service(state)
            try:
                res = _run_once(svc)
                res["cycle"] = cycle
                runs.append(res)
                if events:
                    sys.stdout.write(
                        json_mod.dumps({"event": "cycle_ok", "cycle": cycle, "data": res}) + "\n"
                    )
                    sys.stdout.flush()
                elif not state.json and not state.quiet:
                    sys.stderr.write(
                        f"[watch cycle {cycle}] ok: "
                        f"up={len(res.get('uploads') or [])} "  # type: ignore[arg-type]
                        f"down={len(res.get('downloads') or [])}\n"  # type: ignore[arg-type]
                    )
            except AuthError as exc:
                # Persist recoverable job state so user can resume after re-login.
                store = JobStore(state.profile)
                j = store.create(
                    kind="sync",
                    local_root=str(local.resolve()),
                    remote_root=remote,
                    state="needs_session",
                )
                store.mark_needs_session(j.job_id, detail=exc.message)
                if events:
                    sys.stdout.write(
                        json_mod.dumps(
                            {
                                "event": "needs_session",
                                "cycle": cycle,
                                "job_id": j.job_id,
                                "error": exc.to_error_dict(),
                            }
                        )
                        + "\n"
                    )
                    sys.stdout.flush()
                emit_fail(state, "sync", exc)
                return
            except ConflictError as exc:
                conflict_cycles += 1
                entry: dict[str, object] = {"cycle": cycle, "error": exc.to_error_dict()}
                runs.append(entry)
                if events:
                    sys.stdout.write(
                        json_mod.dumps({"event": "cycle_conflict", "cycle": cycle, "data": entry})
                        + "\n"
                    )
                    sys.stdout.flush()
                elif not state.json and not state.quiet:
                    sys.stderr.write(f"[watch cycle {cycle}] conflict: {exc.message}\n")
            except O2CloudError as exc:
                failed_cycles += 1
                entry = {"cycle": cycle, "error": exc.to_error_dict()}
                runs.append(entry)
                if events:
                    sys.stdout.write(
                        json_mod.dumps({"event": "cycle_error", "cycle": cycle, "data": entry})
                        + "\n"
                    )
                    sys.stdout.flush()
                elif not state.json and not state.quiet:
                    sys.stderr.write(f"[watch cycle {cycle}] error: {exc.message}\n")
            finally:
                svc.close()
            if max_runs is not None and cycle >= max_runs:
                break
            _watch_sleep(interval)
    except KeyboardInterrupt:
        pass

    summary: dict[str, object] = {
        "watch": True,
        "cycles": cycle,
        "retained_runs": len(runs),
        "max_history": max_history,
        "failed_cycles": failed_cycles,
        "conflict_cycles": conflict_cycles,
        "interval": interval,
        "direction": direction.value,
        "runs": list(runs),
    }
    if failed_cycles > 0:
        emit_fail(
            state,
            "sync",
            PartialBatchError(
                f"sync --watch finished with {failed_cycles} failed cycle(s) out of {cycle}",
                detail=summary,
            ),
        )
        return
    if conflict_cycles > 0:
        emit_fail(
            state,
            "sync",
            ConflictError(
                f"sync --watch finished with {conflict_cycles} conflict cycle(s) out of {cycle}",
                detail=summary,
            ),
        )
        return
    emit_ok(
        state,
        "sync",
        summary,
        human=f"sync --watch finished after {cycle} cycle(s) (interval={interval}s)",
    )


def register(app: typer.Typer) -> None:
    app.command("sync")(sync)


__all__ = ["register", "sync"]
