"""``doctor`` — read-only environment, credential, and session diagnostics.

Never prints or logs secret values: only reports credential presence, source
(``env`` vs ``keyring``), and whether the required cookie keys (``JSESSIONID``
and ``validationKey``) are present.
"""

from __future__ import annotations

import os
import tomllib
from pathlib import Path

import typer

from ..auth import browser
from ..config import AppConfig, config_file
from ..errors import AuthError, O2CloudError, UsageError
from ..output import BatchItem
from ..secrets import SecretStore
from ..service import O2CloudService
from ..session import load_session
from ..state import emit_items
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state


def _chromium_binary_exists() -> bool:
    """Return True if Playwright's managed Chromium binary exists on disk (no launch)."""
    cache_candidates: list[Path] = []
    if env_dir := os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        cache_candidates.append(Path(env_dir))
    home = Path.home()
    cache_candidates.extend(
        [
            home / "Library" / "Caches" / "ms-playwright",
            home / ".cache" / "ms-playwright",
            home / "AppData" / "Local" / "ms-playwright",
        ]
    )
    for base in cache_candidates:
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            if entry.is_dir() and entry.name.startswith("chromium"):
                return True
    return False


def _cookie_names(raw_cookie: str | None) -> set[str]:
    if not raw_cookie:
        return set()
    names: set[str] = set()
    for part in raw_cookie.split(";"):
        part = part.strip()
        if "=" in part:
            name, _ = part.split("=", 1)
            if name.strip():
                names.add(name.strip())
    return names


def _secret_source(key: str, store: SecretStore) -> tuple[str | None, str]:
    """Return ``(value, source)`` where *source* is ``env`` | ``keyring`` | ``missing``."""
    env_name = store._ENV_MAP.get(key)
    if env_name and os.environ.get(env_name):
        return os.environ[env_name], "env"
    val = store.get(key)
    if val:
        return val, "keyring"
    return None, "missing"


def run_doctor(
    profile: str,
    config: AppConfig,
    secrets: SecretStore,
    *,
    online: bool = True,
    service: O2CloudService | None = None,
) -> list[BatchItem]:
    """Run all read-only diagnostic checks and return a list of :class:`BatchItem`."""
    items: list[BatchItem] = []

    # 1. Config file check.
    cfg_path = config_file()
    try:
        cfg_exists = cfg_path.exists()
    except OSError as exc:
        cfg_exists = False
        items.append(
            BatchItem.failed(
                "config",
                UsageError(f"cannot access config path {cfg_path}: {exc}"),
                config_file=str(cfg_path),
            )
        )
    else:
        if cfg_exists:
            try:
                with cfg_path.open("rb") as fh:
                    tomllib.load(fh)
            except (tomllib.TOMLDecodeError, OSError) as exc:
                items.append(
                    BatchItem.failed(
                        "config",
                        UsageError(f"invalid config file {cfg_path}: {exc}"),
                        config_file=str(cfg_path),
                    )
                )
            else:
                items.append(
                    BatchItem.ok(
                        "config",
                        message=f"profile={profile} ({cfg_path})",
                        profile=profile,
                        config_file=str(cfg_path),
                        base_url=config.base_url,
                        request_rate_per_sec=config.request_rate_per_sec,
                    )
                )
        else:
            items.append(
                BatchItem.ok(
                    "config",
                    message=f"profile={profile} (defaults; no config.toml yet)",
                    profile=profile,
                    config_file=str(cfg_path),
                    base_url=config.base_url,
                    request_rate_per_sec=config.request_rate_per_sec,
                )
            )

    # 2. Credentials check (presence + required cookie keys; never reveals values).
    token: str | None = None
    cookie: str | None = None
    token_src = "missing"  # noqa: S105 - status label, not a secret
    cookie_src = "missing"
    cred_error: AuthError | None = None
    try:
        token, token_src = _secret_source("token", secrets)
        cookie, cookie_src = _secret_source("cookie", secrets)
    except Exception as exc:  # pragma: no cover - OS keyring backend failure
        cred_error = AuthError(f"keyring backend error: {exc}")

    names = _cookie_names(cookie)
    has_jsessionid = "JSESSIONID" in names
    has_validation_key = bool(token) or ("validationKey" in names)

    if cred_error is not None:
        items.append(BatchItem.failed("credentials", cred_error))
    elif not token and not cookie:
        items.append(
            BatchItem.failed(
                "credentials",
                AuthError(
                    "no stored credentials — run 'o2cloud login' or set "
                    "O2CLOUD_COOKIE / O2CLOUD_TOKEN"
                ),
                has_jsessionid=False,
                has_validation_key=False,
            )
        )
    elif not has_jsessionid:
        items.append(
            BatchItem.failed(
                "credentials",
                AuthError(
                    "JSESSIONID cookie missing (O2 Cloud rejects token-only sessions — "
                    "run 'o2cloud login' or set O2CLOUD_COOKIE)"
                ),
                token_source=token_src,
                cookie_source=cookie_src,
                has_jsessionid=False,
                has_validation_key=has_validation_key,
            )
        )
    elif not has_validation_key:
        items.append(
            BatchItem.failed(
                "credentials",
                AuthError("validationKey missing — re-run 'o2cloud login' or set O2CLOUD_TOKEN"),
                token_source=token_src,
                cookie_source=cookie_src,
                has_jsessionid=True,
                has_validation_key=False,
            )
        )
    else:
        items.append(
            BatchItem.ok(
                "credentials",
                message=(
                    f"JSESSIONID + validationKey present "
                    f"(cookie_source={cookie_src}, token_source={token_src})"
                ),
                token_source=token_src,
                cookie_source=cookie_src,
                has_jsessionid=True,
                has_validation_key=True,
            )
        )

    # 3. Non-secret session metadata check.
    meta = load_session(profile)
    if meta is None:
        items.append(
            BatchItem.skipped(
                "session_meta",
                message="no local session.json (env-only or fresh profile)",
            )
        )
    elif meta.base_url and meta.base_url.rstrip("/") != config.base_url.rstrip("/"):
        items.append(
            BatchItem.failed(
                "session_meta",
                AuthError(
                    f"stored session base_url ({meta.base_url}) differs from active config "
                    f"({config.base_url}) — re-run 'o2cloud login'"
                ),
            )
        )
    elif meta.is_expired():
        items.append(
            BatchItem.failed(
                "session_meta",
                AuthError("session metadata indicates an expired session — re-run 'o2cloud login'"),
            )
        )
    else:
        items.append(
            BatchItem.ok(
                "session_meta",
                message=f"valid metadata (created {meta.created_at.isoformat()})",
                account_id=meta.account_id,
                expires_at=meta.expires_at.isoformat() if meta.expires_at else None,
            )
        )

    # 4. Optional browser extra + Chromium executable + display check (P1-06).
    if browser.is_available():
        chromium_ok = _chromium_binary_exists()
        import sys as _sys

        headless_linux = _sys.platform.startswith("linux") and not (
            os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
        )
        if not chromium_ok:
            items.append(
                BatchItem.skipped(
                    "browser",
                    message=(
                        "playwright installed, but Chromium binary is missing — "
                        "run 'playwright install chromium' or use 'o2cloud login --import-cookie -'"
                    ),
                    playwright_installed=True,
                    chromium_installed=False,
                    next_action="playwright install chromium",
                )
            )
        elif headless_linux:
            items.append(
                BatchItem.skipped(
                    "browser",
                    message=(
                        "playwright + Chromium found, but no DISPLAY/WAYLAND_DISPLAY detected — "
                        "use 'o2cloud login --import-cookie - --verify' on headless Linux"
                    ),
                    playwright_installed=True,
                    chromium_installed=True,
                    display_available=False,
                    next_action="o2cloud login --import-cookie - --verify",
                )
            )
        else:
            items.append(
                BatchItem.ok(
                    "browser",
                    message="playwright + Chromium ready (browser-assisted login available)",
                    playwright_installed=True,
                    chromium_installed=True,
                )
            )
    else:
        items.append(
            BatchItem.skipped(
                "browser",
                message=(
                    "playwright not installed (optional; install o2cloud[browser] "
                    "or use --import-cookie)"
                ),
                playwright_installed=False,
                chromium_installed=False,
                next_action="o2cloud login --import-cookie - --verify",
            )
        )

    # 5. Live read-only session check (GET /sapi/profile?action=get).
    if not online:
        items.append(BatchItem.skipped("session", message="skipped (--offline)"))
    elif not token and not cookie:
        items.append(BatchItem.skipped("session", message="skipped (no credentials)"))
    else:
        own_svc = service is None
        svc = service if service is not None else O2CloudService(config, secrets)
        try:
            acct = svc.whoami()
        except O2CloudError as exc:
            items.append(BatchItem.failed("session", exc))
        else:
            label = acct.username or acct.email or acct.account_id or "authenticated"
            items.append(
                BatchItem.ok(
                    "session",
                    message=f"SAPI session active ({label})",
                    account_id=acct.account_id,
                )
            )
        finally:
            if own_svc:
                svc.close()

    return items


def doctor(
    ctx: typer.Context,
    online: bool = typer.Option(
        True,
        "--online/--offline",
        help=(
            "Verify the live SAPI session via read-only whoami "
            "(use --offline for local checks only)."
        ),
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Check local config, credentials, browser extra, and SAPI session health."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    config_error: Exception | None = None
    try:
        cfg = state.config
    except (O2CloudError, tomllib.TOMLDecodeError, OSError) as exc:
        cfg = AppConfig()
        config_error = exc
    from ..secrets import build_secret_store

    items = run_doctor(state.profile, cfg, build_secret_store(state.profile, cfg), online=online)
    if config_error is not None:
        # The file can be well-formed TOML and still hold a value the app rejects (e.g. a
        # non-numeric rate). The checks above then ran on defaults: say so in ``config``.
        reason = getattr(config_error, "message", None) or str(config_error)
        for index, item in enumerate(items):
            if item.target == "config" and item.status != "failed":
                items[index] = BatchItem.failed(
                    "config",
                    UsageError(f"invalid configuration: {reason}"),
                    config_file=str(config_file()),
                )
    failed = [it for it in items if it.status == "failed"]
    # When every failing check is an auth problem (missing/expired/rejected session),
    # exit with EXIT_AUTH (2) per docs/agent-usage.md instead of partial_failure (8) (F-011).
    if failed and all(it.code == "auth" for it in failed):
        import sys

        from ..errors import EXIT_AUTH
        from ..logging import redact
        from ..output import _write_json, batch_envelope, sanitize_terminal_text

        envelope, _ = batch_envelope("doctor", items)
        envelope["error"]["code"] = "auth"
        envelope["error"]["message"] = redact(failed[-1].message or "authentication required")
        if state.json:
            _write_json(envelope, sys.stdout)
        else:
            for it in items:
                line = f"{it.status:>8}  {sanitize_terminal_text(it.target)}"
                if it.message:
                    line += f"  — {sanitize_terminal_text(redact(it.message))}"
                sys.stdout.write(line + "\n")
            sys.stdout.flush()
        raise typer.Exit(EXIT_AUTH)
    emit_items(state, "doctor", items)


def register(app: typer.Typer) -> None:
    app.command("doctor")(doctor)


__all__ = ["register", "doctor", "run_doctor"]
