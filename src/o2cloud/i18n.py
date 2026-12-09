"""Lightweight bilingual (English / Spanish) human message catalog (P1-06).

Machine-readable ``--json`` keys, error codes, and exit codes remain invariant
across locales; only human-readable CLI/UI strings localize when ``--lang es``
or ``O2CLOUD_LANG=es`` is requested.
"""

from __future__ import annotations

import os
from typing import Literal

Lang = Literal["en", "es"]

_CATALOG: dict[str, dict[Lang, str]] = {
    "logged_in": {
        "en": "logged in (profile: {profile}, via {mode}){suffix}",
        "es": "sesión iniciada (perfil: {profile}, vía {mode}){suffix}",
    },
    "logged_out": {
        "en": "logged out (profile: {profile})",
        "es": "sesión cerrada (perfil: {profile})",
    },
    "logout_server_revoked": {
        "en": "session ended on O2's server",
        "es": "sesión cerrada también en el servidor de O2",
    },
    "logout_server_already_invalid": {
        "en": "the session had already expired on O2's server",
        "es": "la sesión ya había caducado en el servidor de O2",
    },
    "logout_server_none": {
        "en": "there was no stored session",
        "es": "no había ninguna sesión guardada",
    },
    "logout_server_not_attempted": {
        "en": "local credentials removed only; the session was NOT ended on O2's server ({reason})",
        "es": (
            "solo se han borrado las credenciales locales; la sesión NO se ha cerrado "
            "en el servidor de O2 ({reason})"
        ),
    },
    "session_expired_hint": {
        "en": (
            "Session expired — run 'o2cloud login' (or 'o2cloud login --import-cookie - --verify')."
        ),
        "es": (
            "Sesión caducada — ejecuta 'o2cloud login' "
            "(o 'o2cloud login --import-cookie - --verify')."
        ),
    },
    "install_browser_hint": {
        "en": (
            "Run 'playwright install chromium' or use 'o2cloud login --import-cookie - --verify'."
        ),
        "es": (
            "Ejecuta 'playwright install chromium' o usa "
            "'o2cloud login --import-cookie - --verify'."
        ),
    },
}


def resolve_lang(explicit: str | None = None) -> Lang:
    """Resolve active UI language (``en`` default; ``es`` when requested)."""
    raw = (explicit or os.environ.get("O2CLOUD_LANG") or "en").strip().lower()
    if raw.startswith("es"):
        return "es"
    return "en"


def t(key: str, *, lang: Lang | None = None, **kwargs: object) -> str:
    """Format a localized human message while falling back gracefully to English."""
    eff = lang or resolve_lang()
    entry = _CATALOG.get(key)
    if entry is None:
        return key
    template = entry.get(eff, entry["en"])
    return template.format(**kwargs) if kwargs else template


__all__ = ["Lang", "resolve_lang", "t"]
