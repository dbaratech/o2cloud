"""``login`` / ``logout`` / ``whoami`` — authentication commands.

``login`` opens a real browser via Playwright (default, optional ``browser`` extra) so the
user completes Mi O2 OIDC + SMS OTP and the CLI harvests the session cookies (including the
httpOnly ``JSESSIONID``). Manual fallback: ``--import-cookie`` (full browser ``Cookie``
header) or ``--import-token`` (kept for testing/compatibility). See :mod:`o2cloud.auth.oidc`.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from typing import TypeVar

import typer
from keyring.errors import KeyringError

from ..auth import browser, oidc
from ..config import AppConfig
from ..errors import O2CloudError, ServerError, UsageError
from ..i18n import t
from ..secrets import SecretStore, build_secret_store, clear_all_profile_secrets
from ..service import O2CloudService
from ..session import clear_session, load_session, save_session
from ..state import AppState, emit_fail, emit_ok
from ._options import JSON_OPT, PROFILE_OPT, QUIET_OPT, VERBOSE_OPT, resolve_state
from ._run import build_service, run

_T = TypeVar("_T")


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
        previous = load_session(state.profile)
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

        # The new session is stored: retire every other entry of this profile and origin
        # (legacy, origin-only, or scoped to the previously verified account). Otherwise a
        # superseded session could be picked up again if ``session.json`` were lost.
        clear_all_profile_secrets(
            state.profile,
            origin=state.config.base_url,
            account_id=previous.account_id if previous is not None else None,
            keep_service=secrets.service,
        )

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


def _has_session_cookie(cookie: str | None) -> bool:
    """True when the stored Cookie header carries a non-empty ``JSESSIONID``."""
    for part in (cookie or "").split(";"):
        name, sep, value = part.strip().partition("=")
        if sep and name.strip() == "JSESSIONID" and value.strip():
            return True
    return False


def _with_session(
    cfg: AppConfig, snapshot: SecretStore, op: Callable[[O2CloudService], _T], doing: str
) -> tuple[_T | None, O2CloudError | None]:
    """Run *op* on a brand-new client for the snapshotted session; never raises.

    A new client per step means a new cookie jar: a ``Set-Cookie`` in the logout answer cannot
    leak into the confirmation request, which must present only the original session.
    """
    try:
        service = O2CloudService(cfg, snapshot)
        try:
            return op(service), None
        finally:
            service.close()
    except O2CloudError as exc:
        return None, exc
    except Exception as exc:  # noqa: BLE001 - local cleanup must still run
        # e.g. an HTTP decoding error, or a client that cannot even be built (bad TLS setup).
        return None, ServerError(f"unexpected {type(exc).__name__} while {doing}")


def _end_server_session(state: AppState) -> tuple[str, str | None, O2CloudError | None]:
    """Ask O2 to end the active session and confirm it. Returns ``(status, reason, failure)``.

    Success statuses: ``revoked`` (the logout was accepted and O2 now rejects the session),
    ``already_invalid`` (O2 rejects it, but not because of an accepted logout: it had expired),
    ``none`` (nothing stored) and ``not_attempted`` (credentials exist but must not or cannot
    be sent; *reason* says why). Failure statuses, with *failure* set: ``not_revoked`` and
    ``unconfirmed`` (the logout was answered but the check could not be completed).

    The answer to the logout request is never trusted on its own (a gateway can answer for
    O2, and a timeout can hide a logout that did happen): what decides is whether O2 still
    accepts the session afterwards.

    Credentials are resolved exactly like every other command and are never sent to an origin
    other than the one they were stored for. They are snapshotted in memory, so a retry cannot
    pick up (and end) a session stored by a concurrent ``login``.
    """
    try:
        cfg = state.config
        store = build_secret_store(state.profile, cfg)
        token, cookie = store.token, store.cookie
        meta = None if store.is_env_injected else load_session(state.profile)
    except O2CloudError as exc:
        return "not_attempted", exc.code, None
    except (KeyringError, ValueError, OSError):
        return "not_attempted", "local_store", None
    if (
        meta is not None
        and meta.base_url
        and meta.base_url.rstrip("/").lower() != cfg.base_url.rstrip("/").lower()
    ):
        # The stored session belongs to another origin. Its credentials are neither sent to
        # the configured origin nor to the URL recorded in ``session.json``.
        return "not_attempted", "origin_mismatch", None
    if not (token or cookie):
        return "none", None, None
    if not token or not _has_session_cookie(cookie):
        # O2 needs both the validationKey and the JSESSIONID cookie. With only one of them
        # every request is answered 401, which would say nothing about the real session.
        return "not_attempted", "incomplete_credentials", None
    snapshot = _CandidateSecretStore(state.profile)
    snapshot.set("token", token)
    snapshot.set("cookie", cookie or "")

    _, logout_error = _with_session(
        cfg, snapshot, lambda svc: svc.end_session(), "ending the session"
    )
    still_active, check_error = _with_session(
        cfg, snapshot, lambda svc: svc.session_is_active(), "confirming the logout"
    )
    if check_error is not None:
        if logout_error is not None:
            return "not_revoked", None, logout_error
        return "unconfirmed", None, check_error
    if still_active:
        return (
            "not_revoked",
            None,
            logout_error
            or ServerError("O2 answered the logout request but still accepts the session"),
        )
    return ("revoked" if logout_error is None else "already_invalid"), None, None


_LOGOUT_FAILURE = {
    "not_revoked": (
        "local credentials were removed, but the session could not be ended on O2's server "
        "({cause}); it stays valid there until it expires"
    ),
    "unconfirmed": (
        "local credentials were removed and O2 answered the logout request, but it could not "
        "be confirmed that the session ended ({cause})"
    ),
}


def logout(
    ctx: typer.Context,
    local_only: bool = typer.Option(
        False,
        "--local-only",
        help="Only remove the credentials stored on this machine; do not contact O2 "
        "(the session stays valid on the server until it expires).",
    ),
    json: bool = JSON_OPT,
    verbose: bool = VERBOSE_OPT,
    quiet: bool = QUIET_OPT,
    profile: str = PROFILE_OPT,
) -> None:
    """End the session on O2's server and remove the stored credentials for the profile.

    Local credentials are always removed, even when O2 cannot be reached; in that case the
    command reports the failure (the remote session stays valid until it expires).
    """
    state = resolve_state(ctx, json=json, verbose=verbose, quiet=quiet, profile=profile)
    try:
        cfg = state.config
    except O2CloudError:
        cfg = AppConfig()
    server_session = "not_attempted"
    reason: str | None = "local_only"
    failure: O2CloudError | None = None
    try:
        if not local_only:
            server_session, reason, failure = _end_server_session(state)
    finally:
        # Whatever happened above (including an interrupt), nothing stays on this machine.
        clear_all_profile_secrets(state.profile, origin=cfg.base_url)
        removed = clear_session(state.profile)
    if failure is not None:
        emit_fail(
            state,
            "logout",
            type(failure)(
                _LOGOUT_FAILURE[server_session].format(cause=failure.message),
                detail={
                    **failure.detail,
                    "local_cleared": True,
                    "session_removed": removed,
                    "server_session": server_session,
                },
            ),
        )
        return
    data: dict[str, object] = {
        "profile": state.profile,
        "cleared": True,
        "session_removed": removed,
        "server_session": server_session,
    }
    if reason is not None:
        data["reason"] = reason
    human = t("logged_out", profile=state.profile)
    note = t(f"logout_server_{server_session}", reason=reason or "")
    emit_ok(state, "logout", data, human=f"{human} — {note}")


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
