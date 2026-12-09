"""Helpers that build the service, run an operation, and emit the result.

Centralises the build→run→emit→close lifecycle so each command stays a thin
signature. All :class:`~o2cloud.errors.O2CloudError`s (including the transport's
auth error when no token is stored) are turned into the proper JSON error
envelope + exit code.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import Any

from keyring.errors import KeyringError

from ..errors import O2CloudError, UsageError
from ..output import BatchItem
from ..secrets import build_secret_store
from ..service import O2CloudService
from ..session import load_session, verify_session_scope
from ..state import AppState, emit_fail, emit_items, emit_ok


def build_service(state: AppState) -> O2CloudService:
    """Construct a service for the active profile (no network at construction)."""
    try:
        cfg = state.config
        store = build_secret_store(state.profile, cfg)
        if not store.is_env_injected:
            verify_session_scope(load_session(state.profile), expected_base_url=cfg.base_url)
        return O2CloudService(cfg, store)
    except O2CloudError:
        raise
    except (KeyringError, sqlite3.Error, ValueError, OSError) as exc:
        raise UsageError(f"failed to initialize o2cloud service: {exc}") from exc


def run(
    state: AppState,
    command: str,
    fn: Callable[[O2CloudService], Any],
    *,
    human: str | Callable[[Any], str] | None = None,
) -> None:
    """Run ``fn(service)`` and emit a single success/error envelope."""
    try:
        service = build_service(state)
    except O2CloudError as exc:
        emit_fail(state, command, exc)
        return
    try:
        data = fn(service)
    except O2CloudError as exc:
        emit_fail(state, command, exc)  # raises typer.Exit
        return
    except (KeyringError, sqlite3.Error) as exc:
        emit_fail(state, command, UsageError(f"local store error: {exc}"))
        return
    finally:
        service.close()
    rendered = human(data) if callable(human) else human
    emit_ok(state, command, data, human=rendered)


def run_batch(
    state: AppState,
    command: str,
    fn: Callable[[O2CloudService], list[BatchItem]],
) -> None:
    """Run ``fn(service)`` returning batch items and emit the batch envelope."""
    try:
        service = build_service(state)
    except O2CloudError as exc:
        emit_fail(state, command, exc)
        return
    try:
        items = fn(service)
    except O2CloudError as exc:
        emit_fail(state, command, exc)  # raises typer.Exit
        return
    except (KeyringError, sqlite3.Error) as exc:
        emit_fail(state, command, UsageError(f"local store error: {exc}"))
        return
    finally:
        service.close()
    emit_items(state, command, items)


__all__ = ["build_service", "run", "run_batch"]
