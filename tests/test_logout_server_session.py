"""``o2cloud logout`` ends the session on O2's server, then removes local credentials.

Before this, ``logout`` only deleted the keyring entries and ``session.json``: the
``JSESSIONID`` stayed valid on O2's side for hours. ``POST /sapi/login?action=logout`` was
confirmed live on 2026-12-09 (the same session answers HTTP 401 afterwards).

What decides the reported outcome is never the answer to the logout request alone, but
whether O2 still accepts the session afterwards (``GET /sapi/profile``).
"""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.cli import app
from o2cloud.commands import auth_cmd
from o2cloud.secrets import SecretStore
from o2cloud.session import SessionMetadata, save_session, session_file

runner = CliRunner()

TOKEN = "0123456789abcdef0123456789abcdef"  # placeholder validationKey (not real)
JSESSION = "QASESSION0DEADBEEF0CAFEBABE0FEED"  # placeholder (not real)
COOKIE = f"JSESSIONID={JSESSION}; validationKey={TOKEN}"
ORIGIN = "https://cloud.o2online.es"
OTHER_ORIGIN = "https://other.example.test"
LOGIN = f"{ORIGIN}/sapi/login"
PROFILE = f"{ORIGIN}/sapi/profile"

GONE = httpx.Response(401)  # O2 no longer accepts the session
ACTIVE = httpx.Response(200, json={"data": {"user": {}}, "responsetime": 1})


def _ok() -> httpx.Response:
    return httpx.Response(200, json={"data": {}, "responsetime": 1})


def _stored_session() -> None:
    SecretStore("default", origin=ORIGIN).store_token(TOKEN, cookie=COOKIE)
    save_session(SessionMetadata(profile="default", base_url=ORIGIN))


def _no_secret(text: str) -> None:
    assert TOKEN not in text
    assert JSESSION not in text


def _logout(*extra: str) -> tuple[int, dict]:
    result = runner.invoke(app, ["logout", *extra, "--json"])
    _no_secret(result.stdout)
    return result.exit_code, json.loads(result.stdout)


def _assert_local_clean(mock_keyring: dict[tuple[str, str], str]) -> None:
    assert mock_keyring == {}
    assert not session_file("default").exists()


# --------------------------------------------------------------------------- success
def test_logout_ends_the_server_session_then_clears_local_credentials(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    _stored_session()
    with respx.mock(assert_all_called=True) as router:
        revoke = router.post(LOGIN).mock(return_value=_ok())
        confirm = router.get(PROFILE).mock(return_value=GONE)
        code, payload = _logout()
        assert revoke.call_count == 1
        assert confirm.call_count == 1
        request = revoke.calls.last.request
    assert code == 0, payload
    assert payload["data"] == {
        "profile": "default",
        "cleared": True,
        "session_removed": True,
        "server_session": "revoked",
    }
    # The request authenticates as the stored session and asks for logout.
    assert request.url.params["action"] == "logout"
    assert request.url.params["validationkey"] == TOKEN
    assert JSESSION in request.headers.get("cookie", "")
    _assert_local_clean(mock_keyring)


def test_logout_of_an_expired_session_still_succeeds(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    _stored_session()
    with respx.mock(assert_all_called=True) as router:
        router.post(LOGIN).mock(return_value=httpx.Response(401))
        router.get(PROFILE).mock(return_value=GONE)
        code, payload = _logout()
    assert code == 0, payload
    assert payload["data"]["server_session"] == "already_invalid"
    _assert_local_clean(mock_keyring)


def test_logout_that_timed_out_but_did_end_the_session_is_not_a_failure(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    """A lost answer can hide a logout that happened: the follow-up check decides."""
    _stored_session()
    with respx.mock(assert_all_called=True) as router:
        router.post(LOGIN).mock(side_effect=httpx.ReadTimeout("slow"))
        router.get(PROFILE).mock(return_value=GONE)
        code, payload = _logout()
    assert code == 0, payload
    assert payload["data"]["server_session"] == "already_invalid"
    _assert_local_clean(mock_keyring)


def test_logout_human_output_says_what_happened_on_the_server() -> None:
    _stored_session()
    with respx.mock(assert_all_called=True) as router:
        router.post(LOGIN).mock(return_value=_ok())
        router.get(PROFILE).mock(return_value=GONE)
        result = runner.invoke(app, ["logout"])
    assert result.exit_code == 0
    assert "O2's server" in result.stdout
    _no_secret(result.output)


# --------------------------------------------------------------------------- failures
def test_logout_reports_the_failure_but_always_clears_local_credentials(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    """O2 unreachable: nothing stays on this machine, and the exit status says so (5)."""
    _stored_session()
    with respx.mock(assert_all_called=True) as router:
        router.post(LOGIN).mock(side_effect=httpx.ConnectError("no route"))
        router.get(PROFILE).mock(side_effect=httpx.ConnectError("no route"))
        code, payload = _logout()
    assert code == 5, payload
    assert payload["ok"] is False
    assert payload["error"]["code"] == "network"
    assert payload["error"]["detail"]["local_cleared"] is True
    assert payload["error"]["detail"]["server_session"] == "not_revoked"
    _assert_local_clean(mock_keyring)


@pytest.mark.parametrize(
    ("logout_answer", "exit_code"),
    [
        (httpx.Response(500), 5),
        (httpx.Response(403), 2),  # a gateway refused the logout itself
        (httpx.Response(401), 2),  # ...or answered 401 on behalf of O2
        (httpx.Response(404, json={"message": "nope"}), 1),  # not an error envelope
        (_ok(), 1),  # accepted, yet the session keeps working
    ],
    ids=["http-500", "http-403", "http-401", "gateway-404-json", "accepted-but-active"],
)
def test_logout_is_not_reported_as_done_while_o2_still_accepts_the_session(
    mock_keyring: dict[tuple[str, str], str], logout_answer: httpx.Response, exit_code: int
) -> None:
    _stored_session()
    with respx.mock(assert_all_called=True) as router:
        router.post(LOGIN).mock(return_value=logout_answer)
        router.get(PROFILE).mock(return_value=ACTIVE)
        code, payload = _logout()
    assert code == exit_code, payload
    assert payload["ok"] is False
    assert payload["error"]["detail"]["server_session"] == "not_revoked"
    assert payload["error"]["detail"]["local_cleared"] is True
    _assert_local_clean(mock_keyring)


def test_logout_says_unconfirmed_when_the_check_cannot_be_completed(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    _stored_session()
    with respx.mock(assert_all_called=True) as router:
        router.post(LOGIN).mock(return_value=_ok())
        router.get(PROFILE).mock(side_effect=httpx.ConnectError("no route"))
        code, payload = _logout()
    assert code == 5, payload
    assert payload["error"]["code"] == "network"
    assert payload["error"]["detail"]["server_session"] == "unconfirmed"
    _assert_local_clean(mock_keyring)


def test_logout_cleans_up_and_reports_when_the_http_layer_raises_unexpectedly(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    """A non-transport httpx error (bad content encoding) must not skip local cleanup."""
    _stored_session()
    with respx.mock(assert_all_called=True) as router:
        router.post(LOGIN).mock(side_effect=httpx.DecodingError("bad gzip"))
        router.get(PROFILE).mock(return_value=ACTIVE)
        code, payload = _logout()
    assert code != 0, payload
    assert payload["ok"] is False
    assert payload["error"]["detail"]["server_session"] == "not_revoked"
    _assert_local_clean(mock_keyring)


def test_logout_fails_loudly_when_the_client_cannot_even_be_built(
    monkeypatch: pytest.MonkeyPatch, mock_keyring: dict[tuple[str, str], str]
) -> None:
    """E.g. a broken TLS setup: not a silent, successful skip."""
    _stored_session()

    def _boom(*_args: object, **_kwargs: object) -> None:
        raise OSError("cannot load CA bundle")

    monkeypatch.setattr(auth_cmd, "O2CloudService", _boom)
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=_ok())
        code, payload = _logout()
        assert len(router.calls) == 0
    assert code != 0, payload
    assert payload["error"]["detail"]["server_session"] == "not_revoked"
    _assert_local_clean(mock_keyring)


# --------------------------------------------------------------------------- nothing is sent
def test_logout_local_only_never_contacts_the_server(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    _stored_session()
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=_ok())
        code, payload = _logout("--local-only")
        assert len(router.calls) == 0
    assert code == 0, payload
    assert payload["data"]["server_session"] == "not_attempted"
    assert payload["data"]["reason"] == "local_only"
    _assert_local_clean(mock_keyring)


def test_logout_without_a_stored_session_makes_no_request() -> None:
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=_ok())
        code, payload = _logout()
        assert len(router.calls) == 0
    assert code == 0, payload
    assert payload["data"]["server_session"] == "none"
    assert payload["data"]["session_removed"] is False


@pytest.mark.parametrize("creds_for_configured_origin", [False, True])
def test_logout_never_sends_a_session_to_a_different_origin(
    monkeypatch: pytest.MonkeyPatch,
    mock_keyring: dict[tuple[str, str], str],
    creds_for_configured_origin: bool,
) -> None:
    """Credentials bound to one origin are removed locally, not sent to another (SEC-03)."""
    _stored_session()
    SecretStore("default").store_token(TOKEN, cookie=COOKIE)  # legacy, unscoped entry
    if creds_for_configured_origin:
        SecretStore("default", origin=OTHER_ORIGIN).store_token(TOKEN, cookie=COOKIE)
    monkeypatch.setenv("O2CLOUD_BASE_URL", OTHER_ORIGIN)
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=_ok())
        code, payload = _logout()
        assert len(router.calls) == 0
    assert code == 0, payload
    assert payload["data"]["server_session"] == "not_attempted"
    assert payload["data"]["reason"] == "origin_mismatch"
    assert mock_keyring == {}


@pytest.mark.parametrize(
    ("token", "cookie"),
    [
        (None, f"JSESSIONID={JSESSION}"),  # cookie without its validationKey
        (TOKEN, None),  # `login --import-token`: key without the session cookie
        (TOKEN, f"validationKey={TOKEN}"),
    ],
    ids=["cookie-only", "token-only", "cookie-without-jsessionid"],
)
def test_logout_with_incomplete_credentials_sends_nothing(
    mock_keyring: dict[tuple[str, str], str], token: str | None, cookie: str | None
) -> None:
    """O2 answers 401 to half a credential, which would say nothing about the real session."""
    store = SecretStore("default", origin=ORIGIN)
    if token:
        store.set("token", token)
    if cookie:
        store.set("cookie", cookie)
    save_session(SessionMetadata(profile="default", base_url=ORIGIN))
    with respx.mock(assert_all_called=False) as router:
        router.route().mock(return_value=_ok())
        code, payload = _logout()
        assert len(router.calls) == 0
    assert code == 0, payload
    assert payload["data"]["server_session"] == "not_attempted"
    assert payload["data"]["reason"] == "incomplete_credentials"
    _assert_local_clean(mock_keyring)


# --------------------------------------------------------------------------- session identity
def test_logout_retries_never_pick_up_a_session_stored_by_a_concurrent_login() -> None:
    """The session to end is snapshotted: a retry must not end a newly stored one."""
    _stored_session()
    other = "f" * 32
    seen: list[str] = []

    def _first_fails_and_a_login_happens(request: httpx.Request) -> httpx.Response:
        seen.append(request.url.params["validationkey"])
        if len(seen) == 1:
            SecretStore("default", origin=ORIGIN).store_token(
                other, cookie=f"JSESSIONID=NEWSESSION; validationKey={other}"
            )
            raise httpx.ConnectError("transient")
        return _ok()

    with respx.mock(assert_all_called=True) as router:
        router.post(LOGIN).mock(side_effect=_first_fails_and_a_login_happens)
        confirm = router.get(PROFILE).mock(return_value=GONE)
        code, payload = _logout()
        assert confirm.calls.last.request.url.params["validationkey"] == TOKEN
    assert code == 0, payload
    assert len(seen) >= 2
    assert set(seen) == {TOKEN}


def test_logout_confirmation_presents_only_the_original_session() -> None:
    """A cookie set by the logout answer must not travel in the confirmation request."""
    _stored_session()
    with respx.mock(assert_all_called=True) as router:
        router.post(LOGIN).mock(
            return_value=httpx.Response(
                200,
                json={"data": {}, "responsetime": 1},
                headers={"Set-Cookie": "JSESSIONID=FRESHANONYMOUS; Path=/sapi"},
            )
        )
        confirm = router.get(PROFILE).mock(return_value=GONE)
        code, payload = _logout()
        sent = confirm.calls.last.request.headers.get("cookie", "")
    assert code == 0, payload
    assert JSESSION in sent
    assert "FRESHANONYMOUS" not in sent
