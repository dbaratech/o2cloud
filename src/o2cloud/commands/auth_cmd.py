"""``login`` / ``logout`` / ``whoami`` — authentication commands.

``login`` opens a real browser via Playwright (default, optional ``browser`` extra) so the
user completes Mi O2 OIDC + SMS OTP and the CLI harvests the session cookies (including the
httpOnly ``JSESSIONID``). Manual fallback: ``--import-cookie`` (full browser ``Cookie``
header) or ``--import-token`` (kept for testing/compatibility). See :mod:`o2cloud.auth.oidc`.
"""

from __future__ import annotations

import sys

import typer

from ..auth import browser, oidc
from ..config import AppConfig
from ..errors import O2CloudError, UsageError
from ..i18n import t
from ..secrets import SecretStore, clear_all_profile_secrets
from ..service import O2CloudService
from ..session import clear_session, save_session
from ..state import emit_fail, emit_ok
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service, run


class _CandidateSecretStore(SecretStore):
    """In-memory secret store used to verify candidate credentials before persisting (P1-06)."""

    def __init__(self, profile: str) -> None:
        super().__init__(profile)
        self._data: dict[str, str] = {}

    def get(self, key: str) -> str | None:
        return self._data.get(key)

    def set(self, key: str, value: str) -> None:
        self._data[key] = value

    def delete(self, key: str) -> bool:
        return self._data.pop(key, None) is not None


def _read_stdin_secret(label: str) -> str:
    raw = sys.stdin.read().strip()
    if not raw:
        raise UsageError(f"stdin was empty; pipe a {label} when passing '-'")
    return raw


def login(
    ctx: typer.Context,
    import_token: str | None = typer.Option(
        None,
        "--import-token",
        help="Import a bare validationKey (32 hex), or '-' to read from stdin. "
        "NOTE: O2 also needs JSESSIONID; prefer --import-cookie.",
    ),
    import_cookie: str | None = typer.Option(
        None,
        "--import-cookie",
        help="Import the full browser Cookie header (JSESSIONID + validationKey + …), "
        "or '-' to read from stdin without exposing it in shell history.",
    ),
    verify: bool = typer.Option(
        False,
        "--verify",
        help="Immediately verify the session with a read-only whoami call.",
    ),
    timeout: int = typer.Option(
        300, "--timeout", help="Seconds to wait for you to finish the browser login."
    ),
    headless: bool = typer.Option(
        False, "--headless/--no-headless", help="Run the login browser headless (cannot pass SMS)."
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Log in: open a browser and capture the session (default), or import a cookie/token."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    if import_token is not None and import_cookie is not None:
        emit_fail(
            state,
            "login",
            UsageError("--import-token and --import-cookie are mutually exclusive"),
        )
    try:
        verified_account_id: str | None = None
        if import_token is not None:
            if import_token != "-":  # noqa: S105 - stdin sentinel, not a credential
                sys.stderr.write(
                    "warning: passing --import-token on argv exposes secrets in process lists "
                    "and shell history; prefer '--import-token -' or O2CLOUD_TOKEN.\n"
                )
            raw_token = (
                _read_stdin_secret("token")
                if import_token == "-"  # noqa: S105 - stdin sentinel
                else import_token
            )
            mode = "import-token"
            if verify:
                # Validate candidate in memory BEFORE overwriting existing keyring session (P1-06).
                cand = _CandidateSecretStore(state.profile)
                cand_token = oidc.extract_validation_key(raw_token)
                cand.store_token(cand_token)
                svc = O2CloudService(state.config, cand)
                try:
                    acct = svc.whoami()
                finally:
                    svc.close()
                verified_account_id = acct.account_id
            secrets = SecretStore(
                state.profile, origin=state.config.base_url, account_id=verified_account_id
            )
            meta = oidc.import_token(state.config, secrets, raw_token, profile=state.profile)
            if verified_account_id:
                meta.account_id = verified_account_id
                save_session(meta)
        elif import_cookie is not None:
            if import_cookie != "-":
                sys.stderr.write(
                    "warning: passing --import-cookie on argv exposes secrets in process lists "
                    "and shell history; prefer '--import-cookie -' or O2CLOUD_COOKIE.\n"
                )
            raw_cookie = (
                _read_stdin_secret("cookie header") if import_cookie == "-" else import_cookie
            )
            mode = "import-cookie"
            if verify:
                cand = _CandidateSecretStore(state.profile)
                parsed_cookie = oidc.extract_cookie_header(raw_cookie)
                parsed_tok = oidc.extract_validation_key(parsed_cookie)
                cand.store_token(parsed_tok, cookie=parsed_cookie)
                svc = O2CloudService(state.config, cand)
                try:
                    acct = svc.whoami()
                finally:
                    svc.close()
                verified_account_id = acct.account_id
            secrets = SecretStore(
                state.profile, origin=state.config.base_url, account_id=verified_account_id
            )
            meta = oidc.import_cookie(state.config, secrets, raw_cookie, profile=state.profile)
            if verified_account_id:
                meta.account_id = verified_account_id
                save_session(meta)
        else:
            mode = "browser"
            if verify and browser.is_available():
                # Validate browser-harvested cookies in memory BEFORE overwriting stored session!
                raw_cookie = browser.browser_login(
                    state.config, timeout_s=float(timeout), headless=headless
                )
                cand = _CandidateSecretStore(state.profile)
                parsed_cookie = oidc.extract_cookie_header(raw_cookie)
                parsed_tok = oidc.extract_validation_key(parsed_cookie)
                cand.store_token(parsed_tok, cookie=parsed_cookie)
                svc = O2CloudService(state.config, cand)
                try:
                    acct = svc.whoami()
                finally:
                    svc.close()
                verified_account_id = acct.account_id
                secrets = SecretStore(
                    state.profile, origin=state.config.base_url, account_id=verified_account_id
                )
                meta = oidc.import_cookie(state.config, secrets, raw_cookie, profile=state.profile)
                if verified_account_id:
                    meta.account_id = verified_account_id
                    save_session(meta)
            else:
                secrets = SecretStore(state.profile, origin=state.config.base_url)
                meta = oidc.login(
                    state.config,
                    secrets,
                    profile=state.profile,
                    timeout_s=float(timeout),
                    headless=headless,
                )
                if verify:
                    svc = build_service(state)
                    try:
                        acct = svc.whoami()
                    finally:
                        svc.close()
                    verified_account_id = acct.account_id
                    if verified_account_id:
                        meta.account_id = verified_account_id
                        save_session(meta)

        payload: dict[str, object] = {
            "profile": meta.profile,
            "base_url": meta.base_url,
            "mode": mode,
        }
        if verify:
            payload["verified"] = True
            if verified_account_id:
                payload["account_id"] = verified_account_id
    except O2CloudError as exc:
        emit_fail(state, "login", exc)
        return
    suffix = " [verified]" if verify else ""
    emit_ok(
        state,
        "login",
        payload,
        human=t("logged_in", profile=meta.profile, mode=mode, suffix=suffix),
    )


def logout(
    ctx: typer.Context,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Clear the stored session for the active profile."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    try:
        cfg = state.config
    except O2CloudError:
        cfg = AppConfig()
    clear_all_profile_secrets(state.profile, origin=cfg.base_url)
    removed = clear_session(state.profile)
    emit_ok(
        state,
        "logout",
        {"profile": state.profile, "cleared": True, "session_removed": removed},
        human=t("logged_out", profile=state.profile),
    )


def whoami(
    ctx: typer.Context,
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """Show the identity of the current session (validates the stored token)."""
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)

    def _op(svc: O2CloudService) -> dict[str, object]:
        return svc.whoami().to_public_dict()

    run(state, "whoami", _op)


def register(app: typer.Typer) -> None:
    app.command("login")(login)
    app.command("logout")(logout)
    app.command("whoami")(whoami)


__all__ = ["register", "login", "logout", "whoami"]
