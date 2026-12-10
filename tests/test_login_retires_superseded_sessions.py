"""A successful ``login`` leaves exactly one stored session for the profile and origin.

Since the live profile payload yields an ``account_id`` (F-032), ``login --verify`` stores the
session under an account-scoped keyring service. Entries written earlier (origin-only, legacy
or scoped to another account) must be retired: if ``session.json`` were lost, the secret
store would otherwise fall back to a superseded session, possibly of a different account.
"""

from __future__ import annotations

import json

import httpx
import respx
from typer.testing import CliRunner

from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.secrets import SecretStore, build_secret_store
from o2cloud.session import SessionMetadata, save_session, session_file

runner = CliRunner()

ORIGIN = "https://cloud.o2online.es"
OLD = "a" * 32
NEW = "b" * 32
OLD_COOKIE = f"JSESSIONID=OLDSESSION; validationKey={OLD}"
NEW_COOKIE = f"JSESSIONID=NEWSESSION; validationKey={NEW}"


def _profile(userid: str) -> httpx.Response:
    return httpx.Response(
        200,
        json={
            "data": {"user": {"generic": {"userid": userid, "active": True}, "phones": []}},
            "responsetime": 1,
        },
    )


def _login_verified(userid: str) -> dict:
    with respx.mock(assert_all_called=True) as router:
        router.get(f"{ORIGIN}/sapi/profile").mock(return_value=_profile(userid))
        result = runner.invoke(
            app, ["login", "--import-cookie", "-", "--verify", "--json"], input=NEW_COOKIE
        )
    assert result.exit_code == 0, result.stdout
    return json.loads(result.stdout)["data"]


def _stored_values(keyring: dict[tuple[str, str], str]) -> str:
    return " ".join(keyring.values())


def test_verified_login_retires_origin_only_and_legacy_sessions(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    SecretStore("default", origin=ORIGIN).store_token(OLD, cookie=OLD_COOKIE)
    SecretStore("default").store_token(OLD, cookie=OLD_COOKIE)  # legacy, unscoped
    save_session(SessionMetadata(profile="default", base_url=ORIGIN))

    data = _login_verified("acct-new")
    assert data["account_id"] == "acct-new"

    assert OLD not in _stored_values(mock_keyring)
    assert "OLDSESSION" not in _stored_values(mock_keyring)
    assert {service for service, _ in mock_keyring} == {
        SecretStore("default", origin=ORIGIN, account_id="acct-new").service
    }
    # Even without session.json, nothing but the new session can be resolved.
    session_file("default").unlink()
    assert build_secret_store("default", AppConfig()).token in (None, NEW)


def test_verified_login_retires_the_session_of_the_previous_account(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    SecretStore("default", origin=ORIGIN, account_id="acct-old").store_token(OLD, cookie=OLD_COOKIE)
    save_session(SessionMetadata(profile="default", base_url=ORIGIN, account_id="acct-old"))

    _login_verified("acct-new")

    assert OLD not in _stored_values(mock_keyring)
    assert {service for service, _ in mock_keyring} == {
        SecretStore("default", origin=ORIGIN, account_id="acct-new").service
    }


def test_unverified_login_retires_a_previously_verified_session(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    SecretStore("default", origin=ORIGIN, account_id="acct-old").store_token(OLD, cookie=OLD_COOKIE)
    save_session(SessionMetadata(profile="default", base_url=ORIGIN, account_id="acct-old"))

    result = runner.invoke(app, ["login", "--import-cookie", "-", "--json"], input=NEW_COOKIE)
    assert result.exit_code == 0, result.stdout

    assert OLD not in _stored_values(mock_keyring)
    assert build_secret_store("default", AppConfig()).token == NEW


def test_failed_verification_keeps_the_existing_session(
    mock_keyring: dict[tuple[str, str], str],
) -> None:
    """Verify-before-overwrite still holds: a rejected candidate retires nothing."""
    SecretStore("default", origin=ORIGIN).store_token(OLD, cookie=OLD_COOKIE)
    save_session(SessionMetadata(profile="default", base_url=ORIGIN))
    before = dict(mock_keyring)
    with respx.mock(assert_all_called=True) as router:
        router.get(f"{ORIGIN}/sapi/profile").mock(return_value=httpx.Response(401))
        result = runner.invoke(
            app, ["login", "--import-cookie", "-", "--verify", "--json"], input=NEW_COOKIE
        )
    assert result.exit_code == 2, result.stdout
    assert mock_keyring == before
