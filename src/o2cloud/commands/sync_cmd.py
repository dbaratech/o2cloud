"""``sync`` — directory sync.

Mode flags (``--up``/``--down``/``--two-way``) and conflict-resolution flags
(``--prefer-local``/``--prefer-remote``) are validated here (mutually exclusive)
as endpoint-independent CLI logic; execution runs through the three-way
:class:`~o2cloud.sync.SyncEngine`.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path

import typer

from ..errors import (
    AuthError,
    ConflictError,
    NotFoundError,
    O2CloudError,
    PartialBatchError,
    UsageError,
)
from ..output import parse_size
from ..progress import make_transfer_progress
from ..service import O2CloudService
from ..state import emit_fail, emit_ok
from ..sync import (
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


def sync(
    ctx: typer.Context,
    local: Path = typer.Argument(..., help="Local directory."),
    remote: str = typer.Argument(..., help="Remote directory."),
    up: bool = typer.Option(False, "--up", help="One-way: local → remote."),
    down: bool = typer.Option(False, "--down", help="One-way: remote → local."),
    two_way: bool = typer.Option(False, "--two-way", help="Bidirectional sync."),
    delete: bool = typer.Option(False, "--delete", help="Propagate deletions (confirmed)."),
    dry_run: bool = typer.Option(False, "--dry-run", help="Print the action plan; do not mutate."),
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
                delete=delete,
                dry_run=dry_run,
                resolution=resolution,
                exclude=patterns,
                min_size=min_bytes,
                max_size=max_bytes,
                jobs=jobs,
                on_file_progress=progress.track,
            )
        result = plan.to_dict()
        result["dry_run"] = dry_run
        result["direction"] = direction.value
        if not dry_run:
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

    # Watch loop: keep polling until max_runs, Ctrl-C, or AuthError (exit 2).
    runs: list[dict[str, object]] = []
    cycle = 0
    try:
        while max_runs is None or cycle < max_runs:
            cycle += 1
            svc = build_service(state)
            try:
                res = _run_once(svc)
                res["cycle"] = cycle
                runs.append(res)
            except AuthError as exc:
                emit_fail(state, "sync", exc)
                return
            except O2CloudError as exc:
                runs.append({"cycle": cycle, "error": exc.to_error_dict()})
            finally:
                svc.close()
            if max_runs is not None and cycle >= max_runs:
                break
            _watch_sleep(interval)
    except KeyboardInterrupt:
        pass

    summary: dict[str, object] = {
        "watch": True,
        "cycles": len(runs),
        "interval": interval,
        "direction": direction.value,
        "runs": runs,
    }
    emit_ok(
        state,
        "sync",
        summary,
        human=f"sync --watch finished after {len(runs)} cycle(s) (interval={interval}s)",
    )


def register(app: typer.Typer) -> None:
    app.command("sync")(sync)


__all__ = ["register", "sync"]
