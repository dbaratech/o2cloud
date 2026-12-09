"""Non-secret configuration: ``pydantic-settings`` model + per-profile TOML store.

Precedence (highest wins): **process env (``O2CLOUD_*``) → profile TOML file →
built-in defaults**. Secrets never live here — see :mod:`o2cloud.secrets`.

Every account-sensitive artifact is namespaced by ``(profile, base_url)`` under the
profile-scoping rule; this module owns the *config* half of that scoping (the
on-disk TOML is keyed by profile, and ``base_url`` is a first-class field).

Paths honour ``O2CLOUD_CONFIG_DIR`` / ``O2CLOUD_STATE_DIR`` overrides (used by the
test suite and by users who want a non-default location); otherwise they fall back
to ``platformdirs`` locations.
"""

from __future__ import annotations

import math
import os
import tomllib
from pathlib import Path
from typing import Any

from platformdirs import user_config_dir, user_state_dir
from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from . import __version__
from ._fs_private import atomic_write_private_text
from .secrets import normalize_profile

APP_NAME = "o2cloud"
DEFAULT_PROFILE = "default"


def validate_https_url(url: str, *, field_name: str = "url") -> str:
    """Validate that *url* uses ``https://`` with a valid host and no control chars."""
    from urllib.parse import urlsplit

    from .errors import UsageError

    cleaned = url.strip()
    if not cleaned or any(ch in cleaned for ch in ("\r", "\n", "\x00")):
        raise UsageError(f"invalid {field_name}: must be a clean https:// URL")
    parsed = urlsplit(cleaned)
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise UsageError(
            f"{field_name} must use https:// scheme (got {url!r})",
            detail={"field": field_name},
        )
    if parsed.username is not None or parsed.password is not None:
        raise UsageError(
            f"{field_name} must not contain embedded credentials",
            detail={"field": field_name},
        )
    return cleaned


# Observed OIDC parameters (docs/api-reference.md). Non-secret; safe defaults.
DEFAULT_OIDC_AUTHORIZE_BASE = "https://t3.o2online.es/acceso/"
DEFAULT_OIDC_CLIENT_NAME = "O2CLOUD_WEB"
DEFAULT_OIDC_CLIENT_ID = "7f8afae4-30e7-4591-b4a8-4fc08d545d1d"
DEFAULT_OIDC_SCOPE = "openid"
DEFAULT_OIDC_ACR_VALUES = "2"
DEFAULT_OIDC_REDIRECT_URI = "https://cloud.o2online.es/sapi/login/oauth"


def config_dir() -> Path:
    """Directory holding the non-secret ``config.toml``."""
    override = os.environ.get("O2CLOUD_CONFIG_DIR")
    base = Path(override) if override else Path(user_config_dir(APP_NAME))
    return base


def state_root() -> Path:
    """Base directory holding all per-profile state directories."""
    override = os.environ.get("O2CLOUD_STATE_DIR")
    return Path(override) if override else Path(user_state_dir(APP_NAME))


def state_dir(profile: str = DEFAULT_PROFILE) -> Path:
    """Per-profile state directory (non-secret metadata, caches, sync manifests)."""
    return state_root() / normalize_profile(profile)


def config_file() -> Path:
    return config_dir() / "config.toml"


class AppConfig(BaseSettings):
    """Non-secret runtime configuration for a single profile.

    Field values are resolved with ``O2CLOUD_*`` env precedence by
    ``pydantic-settings``; :func:`load_config` layers the profile TOML *underneath*
    the env so env always wins.
    """

    model_config = SettingsConfigDict(
        env_prefix="O2CLOUD_",
        extra="ignore",
        case_sensitive=False,
    )

    base_url: str = "https://cloud.o2online.es"
    upload_base_url: str = Field(
        default="https://upload.cloud.o2online.es",
        description="Dedicated upload host. The upload action lives at "
        "``<upload_base_url>/sapi/upload?action=save``.",
    )
    user_agent: str = Field(
        default=f"o2cloud/{__version__}",
        description="App-mimicking User-Agent. TODO(live-capture): replace with the "
        "captured web/app User-Agent from docs/api-reference.md.",
    )
    device_id: str = ""
    request_rate_per_sec: float = 4.0
    default_remote_root: str = "/"
    default_download_dir: str = ""

    # OIDC (non-secret) — see docs/api-reference.md.
    oidc_authorize_base: str = DEFAULT_OIDC_AUTHORIZE_BASE
    oidc_client_name: str = DEFAULT_OIDC_CLIENT_NAME
    oidc_client_id: str = DEFAULT_OIDC_CLIENT_ID
    oidc_scope: str = DEFAULT_OIDC_SCOPE
    oidc_acr_values: str = DEFAULT_OIDC_ACR_VALUES
    oidc_redirect_uri: str = DEFAULT_OIDC_REDIRECT_URI

    @field_validator("base_url", "upload_base_url", "oidc_authorize_base", "oidc_redirect_uri")
    @classmethod
    def _validate_urls(cls, value: str, info: Any) -> str:
        return validate_https_url(value, field_name=str(getattr(info, "field_name", "url")))


# Keys a user may read/write via `o2cloud config get/set` (module constant, not a
# pydantic field, so it never leaks into AppConfig.model_fields).
SETTABLE_KEYS: tuple[str, ...] = (
    "base_url",
    "upload_base_url",
    "user_agent",
    "device_id",
    "request_rate_per_sec",
    "default_remote_root",
    "default_download_dir",
    "oidc_authorize_base",
    "oidc_client_name",
    "oidc_client_id",
    "oidc_scope",
    "oidc_acr_values",
    "oidc_redirect_uri",
)


def _read_toml() -> dict[str, Any]:
    path = config_file()
    if not path.exists():
        return {}
    with path.open("rb") as fh:
        return tomllib.load(fh)


def _read_profile_values(profile: str) -> dict[str, Any]:
    data = _read_toml()
    profiles = data.get("profiles", {})
    if not isinstance(profiles, dict):
        return {}
    section = profiles.get(profile, {})
    return dict(section) if isinstance(section, dict) else {}


def load_config(profile: str = DEFAULT_PROFILE) -> AppConfig:
    """Resolve effective config for *profile* (env > TOML > defaults)."""
    norm_profile = normalize_profile(profile)
    toml_values = _read_profile_values(norm_profile)
    # Env-aware base (defaults + O2CLOUD_* env applied by pydantic-settings).
    env_config = AppConfig()

    # Only apply TOML for fields the env did NOT set, so env keeps priority.
    field_names = set(AppConfig.model_fields)
    overrides: dict[str, Any] = {}
    for key, value in toml_values.items():
        if key not in field_names:
            continue
        env_name = f"O2CLOUD_{key.upper()}"
        if os.environ.get(env_name) is not None:
            continue  # env wins
        overrides[key] = value

    if not overrides:
        return env_config
    merged = {**env_config.model_dump(), **overrides}
    return AppConfig.model_validate(merged)


def _toml_scalar(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            from .errors import UsageError

            raise UsageError(f"non-finite float cannot be persisted to TOML: {value!r}")
        return repr(value)
    # TOML basic string: escape backslash, double quote, and all control chars (< 0x20, 0x7F).
    out: list[str] = ['"']
    ctrl_map = {"\b": "\\b", "\t": "\\t", "\n": "\\n", "\f": "\\f", "\r": "\\r"}
    for ch in str(value):
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch in ctrl_map:
            out.append(ctrl_map[ch])
        elif ord(ch) < 0x20 or ord(ch) == 0x7F:
            out.append(f"\\u{ord(ch):04x}")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _dump_toml(data: dict[str, dict[str, Any]]) -> str:
    """Minimal TOML emitter for the ``[profiles.<name>]`` scalar-only structure."""
    lines: list[str] = [
        "# o2cloud non-secret configuration.",
        "# Secrets (username/password/token/cookies) NEVER live here — they are",
        "# stored in the OS keyring or supplied via O2CLOUD_* environment variables.",
        "",
    ]
    for profile, values in data.items():
        norm_profile = normalize_profile(profile)
        lines.append(f"[profiles.{norm_profile}]")
        for key in sorted(values):
            lines.append(f"{key} = {_toml_scalar(values[key])}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def get_value(profile: str, key: str) -> Any:
    """Return the effective value of *key* for *profile*."""
    norm_profile = normalize_profile(profile)
    if key not in AppConfig.model_fields:
        from .errors import UsageError

        raise UsageError(f"unknown config key: {key!r}")
    return getattr(load_config(norm_profile), key)


def get_all(profile: str) -> dict[str, Any]:
    """Return every effective config field for *profile* as a plain dict."""
    cfg = load_config(normalize_profile(profile))
    return {name: getattr(cfg, name) for name in AppConfig.model_fields}


def set_value(profile: str, key: str, raw_value: str) -> Any:
    """Persist ``key = value`` for *profile* in the TOML store; returns coerced value.

    The value is validated/coerced through :class:`AppConfig` so a bad type (e.g.
    a non-numeric ``request_rate_per_sec``) is rejected before it is written.
    """
    from .errors import UsageError

    norm_profile = normalize_profile(profile)
    if key not in SETTABLE_KEYS:
        raise UsageError(
            f"unknown or read-only config key: {key!r} (settable: {', '.join(SETTABLE_KEYS)})"
        )

    # Coerce/validate through the model so the persisted value has the right type.
    try:
        coerced = getattr(AppConfig.model_validate({key: raw_value}), key)
    except Exception as exc:  # pragma: no cover - defensive
        raise UsageError(f"invalid value for {key!r}: {exc}") from exc

    data = _read_toml()
    profiles = data.get("profiles")
    if not isinstance(profiles, dict):
        profiles = {}
    section = profiles.get(norm_profile)
    if not isinstance(section, dict):
        section = {}
    section[key] = coerced
    profiles[norm_profile] = section

    path = config_file()
    atomic_write_private_text(path, _dump_toml(profiles))
    return coerced


def unset_value(profile: str, key: str) -> bool:
    """Remove *key* from *profile*'s persisted TOML overrides. Returns True if removed."""
    from .errors import UsageError

    norm_profile = normalize_profile(profile)
    if key not in SETTABLE_KEYS:
        raise UsageError(
            f"unknown or read-only config key: {key!r} (settable: {', '.join(SETTABLE_KEYS)})"
        )

    data = _read_toml()
    profiles = data.get("profiles")
    if not isinstance(profiles, dict):
        return False
    section = profiles.get(norm_profile)
    if not isinstance(section, dict) or key not in section:
        return False

    del section[key]
    if not section:
        del profiles[norm_profile]
    else:
        profiles[norm_profile] = section

    path = config_file()
    atomic_write_private_text(path, _dump_toml(profiles))
    return True


def list_profiles() -> list[str]:
    """Return sorted profile names found in ``config.toml`` and the state directory."""
    found: set[str] = {DEFAULT_PROFILE}
    data = _read_toml()
    profiles = data.get("profiles")
    if isinstance(profiles, dict):
        for name in profiles:
            if isinstance(name, str) and name.strip():
                found.add(name.strip())
    root = state_root()
    if root.is_dir():
        for child in root.iterdir():
            if child.is_dir() and not child.name.startswith("."):
                found.add(child.name)
    return sorted(found, key=lambda n: (n != DEFAULT_PROFILE, n))


__all__ = [
    "APP_NAME",
    "DEFAULT_PROFILE",
    "SETTABLE_KEYS",
    "AppConfig",
    "validate_https_url",
    "config_dir",
    "state_root",
    "state_dir",
    "config_file",
    "load_config",
    "get_value",
    "get_all",
    "set_value",
    "unset_value",
    "list_profiles",
]
