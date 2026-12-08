"""Shared CLI application state + emit helpers (kept separate to avoid import cycles).

``AppState`` is stashed on the Typer ``Context.obj`` by the root callback and read
by every command. The ``emit_*`` helpers honour the stream rule (JSON/result on
stdout, logs on stderr) and raise ``typer.Exit`` with the correct code.
"""

from __future__ import annotations

import sqlite3
import sys
from dataclasses import dataclass, field
from typing import Any

import typer
from pydantic import ValidationError

from .config import DEFAULT_PROFILE, AppConfig, load_config
from .errors import O2CloudError, UsageError
from .output import BatchItem, emit_batch, emit_error, emit_success
from .secrets import normalize_profile


@dataclass
class AppState:
    """Resolved global options for a single CLI invocation."""

    json: bool = False
    verbose: bool = False
    quiet: bool = False
    profile: str = DEFAULT_PROFILE
    _config: AppConfig | None = field(default=None, repr=False)

    @property
    def config(self) -> AppConfig:
        if self._config is None:
            try:
                norm_profile = normalize_profile(self.profile)
                self._config = load_config(norm_profile)
            except O2CloudError:
                raise
            except (ValidationError, ValueError, OSError, sqlite3.Error) as exc:
                raise UsageError(
                    f"invalid configuration for profile '{self.profile}': {exc}"
                ) from exc
        return self._config


def emit_ok(state: AppState, command: str, data: Any, *, human: str | None = None) -> None:
    """Emit a success envelope to stdout and exit 0."""
    code = emit_success(command, data, json_mode=state.json, out=sys.stdout, human=human)
    raise typer.Exit(code)


def emit_fail(state: AppState, command: str, error: O2CloudError) -> None:
    """Emit an error (stdout for ``--json`` contract, stderr for human mode) and exit."""
    stream = sys.stdout if state.json else sys.stderr
    code = emit_error(command, error, json_mode=state.json, out=stream)
    raise typer.Exit(code)


def emit_items(state: AppState, command: str, items: list[BatchItem]) -> None:
    """Emit a batch envelope to stdout and exit with the aggregate code."""
    code = emit_batch(command, items, json_mode=state.json, out=sys.stdout)
    raise typer.Exit(code)


__all__ = ["AppState", "emit_ok", "emit_fail", "emit_items"]
