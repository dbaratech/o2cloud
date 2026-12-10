"""On-disk **non-secret** session metadata (tokens/cookies stay in the keyring).

The state file records only what the CLI needs to decide session freshness
*without* reading a secret from disk: expiry timestamp, account id, base URL, and
the keyring lookup key. The actual token/cookie is fetched from
:class:`o2cloud.secrets.SecretStore` on demand.

State lives under the per-profile state directory
(``<state_dir>/<profile>/session.json``) so switching ``--profile`` cannot reuse
another account's session.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError

from ._fs_private import atomic_write_private_text
from .config import DEFAULT_PROFILE, state_dir
from .errors import AuthError


class SessionMetadata(BaseModel):
    """Non-secret session descriptor persisted to disk.

    Contains **no** secret material — only metadata. ``keyring_key`` names the
    keyring entry (``token`` by default) where the real secret is stored.
    """

    profile: str = DEFAULT_PROFILE
    base_url: str = ""
    account_id: str | None = None
    expires_at: datetime | None = None
    keyring_key: str = "token"
    source: Literal["keyring", "env"] = "keyring"
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    def is_expired(self, *, skew_seconds: int = 60) -> bool:
        """True if the session is past (or within ``skew_seconds`` of) expiry.

        A session with no ``expires_at`` is treated as non-expiring (unknown
        lifetime) — the token itself is validated on first use.
        """
        if self.expires_at is None:
            return False
        now = datetime.now(UTC)
        remaining = (self.expires_at - now).total_seconds()
        return remaining <= skew_seconds


def session_file(profile: str = DEFAULT_PROFILE) -> Path:
    return state_dir(profile) / "session.json"


def load_session(profile: str = DEFAULT_PROFILE) -> SessionMetadata | None:
    """Load session metadata for *profile*, or ``None`` if none is stored or readable."""
    path = session_file(profile)
    try:
        if not path.exists():
            return None
        raw: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return None
    try:
        return SessionMetadata.model_validate(raw)
    except ValidationError:
        # Well-formed JSON with the wrong shape is as unreadable as broken JSON: report "no
        # metadata" so a fresh ``login`` can repair the profile instead of crashing.
        return None


def save_session(meta: SessionMetadata) -> Path:
    """Persist non-secret session metadata with user-only permissions; returns the path written."""
    path = session_file(meta.profile)
    atomic_write_private_text(path, meta.model_dump_json(indent=2))
    return path


def verify_session_scope(
    meta: SessionMetadata | None,
    *,
    expected_base_url: str,
    expected_account_id: str | None = None,
) -> None:
    """Reject silent reuse of a stored session across different origins or verified accounts."""
    if meta is None:
        return
    if meta.base_url and expected_base_url:
        stored_origin = meta.base_url.rstrip("/").lower()
        want_origin = expected_base_url.rstrip("/").lower()
        if stored_origin != want_origin:
            raise AuthError(
                f"stored session for profile '{meta.profile}' belongs to origin {meta.base_url!r}, "
                f"not {expected_base_url!r} — use a separate --profile or re-login",
                detail={
                    "profile": meta.profile,
                    "stored_base_url": meta.base_url,
                    "expected_base_url": expected_base_url,
                },
            )
    if (
        meta.account_id
        and expected_account_id
        and meta.account_id.strip() != expected_account_id.strip()
    ):
        raise AuthError(
            f"stored session for profile '{meta.profile}' belongs to account "
            f"{meta.account_id!r}, not {expected_account_id!r} — use a separate --profile",
            detail={
                "profile": meta.profile,
                "stored_account_id": meta.account_id,
                "expected_account_id": expected_account_id,
            },
        )


def clear_session(profile: str = DEFAULT_PROFILE) -> bool:
    """Remove the session metadata file. Returns ``True`` if a file was removed."""
    path = session_file(profile)
    if path.exists():
        path.unlink()
        return True
    return False


__all__ = [
    "SessionMetadata",
    "session_file",
    "load_session",
    "save_session",
    "clear_session",
    "verify_session_scope",
]
