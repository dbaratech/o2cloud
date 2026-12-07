"""Rich transfer progress bars rendered strictly to ``stderr``.

Honours the agent stream rule (``docs/agent-usage.md``):
* ``stdout`` is reserved exclusively for command output / JSON envelopes.
* Under ``--json`` or ``--quiet``, progress reporting is completely disabled (zero output).
* Under human mode, transient Rich progress bars render to ``stderr`` and clear cleanly
  before the command emits its final result.
"""

from __future__ import annotations

from collections.abc import Callable
from types import TracebackType

from rich.console import Console
from rich.progress import (
    BarColumn,
    DownloadColumn,
    Progress,
    TextColumn,
    TimeRemainingColumn,
    TransferSpeedColumn,
)

from .state import AppState

ProgressCallback = Callable[[int, int | None], None]
FileProgressFactory = Callable[[str, int | None], ProgressCallback]


def _noop_progress(_completed: int, _total: int | None) -> None:
    return None


class TransferProgress:
    """Context manager vending byte-level progress callbacks on ``stderr``."""

    def __init__(self, *, enabled: bool, console: Console | None = None) -> None:
        self.enabled = enabled
        self._console = console if console is not None else Console(stderr=True)
        self._progress: Progress | None = None

    def __enter__(self) -> TransferProgress:
        if self.enabled:
            self._progress = Progress(
                TextColumn("[progress.description]{task.description}"),
                BarColumn(),
                DownloadColumn(),
                TransferSpeedColumn(),
                TimeRemainingColumn(),
                console=self._console,
                transient=True,
            )
            self._progress.start()
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        if self._progress is not None:
            self._progress.stop()
            self._progress = None

    def track(self, label: str, total: int | None = None) -> ProgressCallback:
        """Create a progress task for *label* and return a ``(completed, total)`` updater."""
        if not self.enabled or self._progress is None:
            return _noop_progress
        progress = self._progress
        task_id = progress.add_task(label, total=total)

        def _update(completed: int, reported_total: int | None) -> None:
            if reported_total is not None:
                progress.update(task_id, completed=completed, total=reported_total)
            else:
                progress.update(task_id, completed=completed)

        return _update


def make_transfer_progress(state: AppState, *, console: Console | None = None) -> TransferProgress:
    """Build a :class:`TransferProgress` disabled whenever ``--json`` or ``--quiet`` is active."""
    return TransferProgress(enabled=not state.json and not state.quiet, console=console)


__all__ = [
    "ProgressCallback",
    "FileProgressFactory",
    "TransferProgress",
    "make_transfer_progress",
]
