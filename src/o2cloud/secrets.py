"""Secret store: OS keyring primary, ``O2CLOUD_*`` env fallback for headless use.

Secret residency rule: credentials, tokens, and cookies live **only** in the OS
keyring **or** the process environment — never in
ordinary files. This module is the sole gateway to those secrets.

Keyring layout
--------------
Service name is namespaced per profile: ``o2cloud:<profile>``. Within it:

======================  ============================  =========================
 logical secret          keyring key                   env fallback
======================  ============================  =========================
 username (DNI)          ``username``                  ``O2CLOUD_USERNAME``
 password                ``password``                  ``O2CLOUD_PASSWORD``
 SAPI session token      ``token``                     ``O2CLOUD_TOKEN``
 session cookie          ``cookie``                    ``O2CLOUD_COOKIE``
======================  ============================  =========================

Env values take precedence over the keyring so an agent can inject a token
without touching the user's keychain.
"""

from __future__ import annotations

import hashlib
import os
import re
from typing import TYPE_CHECKING

import keyring
from keyring.errors import PasswordDeleteError

from .errors import UsageError

if TYPE_CHECKING:
    from .config import AppConfig

_SERVICE_PREFIX = "o2cloud"
_DEFAULT_LEGACY_ORIGIN = "https://cloud.o2online.es"
_PROFILE_RE = re.compile(r"^[A-Za-z0-9._-]+$")


def normalize_profile(profile: str) -> str:
    """Validate and normalize a profile name (prevents traversal or cross-dir keys)."""
    cleaned = profile.strip()
    if not cleaned or cleaned in (".", "..") or not _PROFILE_RE.match(cleaned):
        raise UsageError(
            f"invalid profile name {profile!r} (use letters, digits, '.', '_' or '-')",
            detail={"profile": profile},
        )
    return cleaned


def service_name(
    profile: str,
    *,
    origin: str | None = None,
    account_id: str | None = None,
) -> str:
    """Keyring service string for *profile*, optionally scoped by *origin* and *account_id*."""
    norm = normalize_profile(profile)
    if origin or account_id:
        scope = f"{(origin or '').rstrip('/').lower()}\x00{(account_id or '').strip()}"
        tag = hashlib.sha256(scope.encode("utf-8")).hexdigest()[:12]
        return f"{_SERVICE_PREFIX}:{norm}:{tag}"
    return f"{_SERVICE_PREFIX}:{norm}"


class SecretStore:
    """Per-profile secret accessor over keyring with env fallback.

    Reads resolve env first (``O2CLOUD_<KEY>``) then the keyring. Writes and
    deletes only ever touch the keyring — the environment is read-only from this
    process's point of view.
    """

    _ENV_MAP = {
        "username": "O2CLOUD_USERNAME",
        "password": "O2CLOUD_PASSWORD",
        "token": "O2CLOUD_TOKEN",
        "cookie": "O2CLOUD_COOKIE",
    }

    def __init__(
        self,
        profile: str,
        *,
        origin: str | None = None,
        account_id: str | None = None,
    ) -> None:
        self.profile = normalize_profile(profile)
        self.origin = origin.rstrip("/").lower() if origin else None
        self.account_id = account_id.strip() if account_id else None
        self.service = service_name(self.profile, origin=self.origin, account_id=self.account_id)

    @property
    def is_env_injected(self) -> bool:
        """True when active credentials come from process environment variables."""
        return bool(os.environ.get("O2CLOUD_TOKEN") or os.environ.get("O2CLOUD_COOKIE"))

    # --- generic access ---------------------------------------------------
    def get(self, key: str) -> str | None:
        env_name = self._ENV_MAP.get(key)
        if env_name is not None:
            env_val = os.environ.get(env_name)
            if env_val:
                return env_val
        val = keyring.get_password(self.service, key)
        if val is not None:
            return val
        # Non-destructive read fallback from origin-only or legacy service ONLY when
        # session metadata confirms (or does not contradict) the requested origin/account.
        if self.origin or self.account_id:
            from .session import load_session

            meta = load_session(self.profile)
            if meta is not None:
                if (
                    self.origin
                    and meta.base_url
                    and meta.base_url.rstrip("/").lower() != self.origin
                ):
                    return None
                if (
                    self.account_id
                    and meta.account_id
                    and meta.account_id.strip() != self.account_id
                ):
                    return None
            if self.origin and self.account_id:
                origin_val = keyring.get_password(
                    service_name(self.profile, origin=self.origin), key
                )
                if origin_val is not None:
                    return origin_val
            # Legacy unscoped keyring entry (`o2cloud:<profile>`) has no embedded origin:
            # only allow fallback if session metadata explicitly proves the same origin,
            # or (when no session.json exists) strictly for the original default O2 origin (F-009).
            if meta is not None and meta.base_url:
                if self.origin and meta.base_url.rstrip("/").lower() != self.origin:
                    return None
            elif self.origin and self.origin != _DEFAULT_LEGACY_ORIGIN:
                return None
            return keyring.get_password(service_name(self.profile), key)
        return None

    def set(self, key: str, value: str) -> None:
        keyring.set_password(self.service, key, value)

    def delete(self, key: str) -> bool:
        """Delete a keyring secret. Returns ``True`` if something was removed."""
        try:
            keyring.delete_password(self.service, key)
            return True
        except PasswordDeleteError:
            return False

    # --- typed convenience ------------------------------------------------
    @property
    def username(self) -> str | None:
        return self.get("username")

    @property
    def password(self) -> str | None:
        return self.get("password")

    @property
    def token(self) -> str | None:
        return self.get("token")

    @property
    def cookie(self) -> str | None:
        return self.get("cookie")

    def store_token(self, token: str, *, cookie: str | None = None) -> None:
        """Persist a SAPI session token (and optional cookie) to the keyring."""
        self.set("token", token)
        if cookie is not None:
            self.set("cookie", cookie)

    def clear(self) -> None:
        """Remove every keyring secret for this profile (env is untouched)."""
        for key in self._ENV_MAP:
            self.delete(key)


def build_secret_store(
    profile: str,
    config: AppConfig,
    *,
    account_id: str | None = None,
) -> SecretStore:
    """Build an origin/account-scoped :class:`SecretStore` for *profile* and *config*."""
    from .session import load_session

    norm = normalize_profile(profile)
    eff_origin = config.base_url.rstrip("/").lower()
    eff_acct = account_id.strip() if account_id else None
    if eff_acct is None:
        meta = load_session(norm)
        if (
            meta is not None
            and meta.account_id
            and (not meta.base_url or meta.base_url.rstrip("/").lower() == eff_origin)
        ):
            eff_acct = meta.account_id.strip() or None
    return SecretStore(norm, origin=config.base_url, account_id=eff_acct)


def clear_all_profile_secrets(
    profile: str,
    *,
    origin: str | None = None,
    account_id: str | None = None,
    keep_service: str | None = None,
) -> None:
    """Remove both origin/account-scoped and legacy keyring secrets for *profile*.

    *keep_service* spares one keyring service: ``login`` uses it to retire every superseded
    entry while keeping the session it has just stored.
    """
    from .session import load_session

    norm = normalize_profile(profile)
    meta = load_session(norm)
    scopes: list[tuple[str | None, str | None]] = [(None, None)]
    if origin:
        scopes.append((origin, None))
        if account_id:
            scopes.append((origin, account_id))
    if meta is not None:
        if meta.base_url:
            scopes.append((meta.base_url, None))
            if meta.account_id:
                scopes.append((meta.base_url, meta.account_id))
        if origin and meta.account_id:
            scopes.append((origin, meta.account_id))
    seen: set[str] = set()
    for orig, acct in scopes:
        store = SecretStore(norm, origin=orig, account_id=acct)
        if store.service not in seen:
            seen.add(store.service)
            if store.service != keep_service:
                store.clear()


__all__ = [
    "SecretStore",
    "build_secret_store",
    "clear_all_profile_secrets",
    "normalize_profile",
    "service_name",
]
