"""Tests for ``o2cloud doctor`` diagnostics (no secret leaks, offline/online)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.auth import browser
from o2cloud.cli import app
from o2cloud.commands import doctor_cmd
from o2cloud.config import config_file, set_value
from o2cloud.secrets import SecretStore
from o2cloud.session import SessionMetadata, save_session

TOKEN = "0123456789abcdef0123456789abcdef"
SECRET_JSESSION = "SUPER_SECRET_JSESSIONID_VALUE_9999"
SAPI = "https://cloud.o2online.es/sapi"

runner = CliRunner()


@respx.mock
def test_doctor_healthy_online_never_leaks_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    # A healthy machine for the browser check, whatever runs the test: Playwright importable,
    # Chromium downloaded and (on Linux) a display. CI runners have none of the last two.
    monkeypatch.setattr(browser, "is_available", lambda: True)
    monkeypatch.setattr(doctor_cmd, "_chromium_binary_exists", lambda: True)
    monkeypatch.setenv("DISPLAY", ":0")
    store = SecretStore("default")
    store.store_token(TOKEN, cookie=f"JSESSIONID={SECRET_JSESSION}; validationKey={TOKEN}")
    save_session(SessionMetadata(profile="default", base_url="https://cloud.o2online.es"))

    respx.get(f"{SAPI}/profile").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {"userid": "u1", "username": "alice@example.com"},
                "responsetime": 1,
            },
        )
    )

    res = runner.invoke(app, ["doctor", "--json"])
    assert res.exit_code == 0, res.stdout
    assert TOKEN not in res.stdout
    assert SECRET_JSESSION not in res.stdout

    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "doctor"
    by_target = {item["target"]: item for item in payload["data"]}
    assert by_target["config"]["status"] == "ok"
    assert by_target["credentials"]["status"] == "ok"
    assert by_target["credentials"]["detail"]["has_jsessionid"] is True
    assert by_target["session_meta"]["status"] == "ok"
    assert by_target["browser"]["status"] == "ok"
    assert by_target["session"]["status"] == "ok"


def test_doctor_offline_detects_missing_credentials_and_optional_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser, "is_available", lambda: False)
    res = runner.invoke(app, ["doctor", "--offline", "--json"])
    assert res.exit_code == 2  # auth-only failure exits 2 (F-011 / agent-usage contract)
    payload = json.loads(res.stdout)
    assert payload["ok"] is False
    by_target = {item["target"]: item for item in payload["data"]}
    assert by_target["credentials"]["status"] == "failed"
    assert by_target["credentials"]["code"] == "auth"
    assert by_target["browser"]["status"] == "skipped"
    assert by_target["session"]["status"] == "skipped"


def test_doctor_flags_token_only_missing_jsessionid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(browser, "is_available", lambda: False)
    SecretStore("default").set("token", TOKEN)
    res = runner.invoke(app, ["doctor", "--offline", "--json"])
    assert res.exit_code == 2
    payload = json.loads(res.stdout)
    by_target = {item["target"]: item for item in payload["data"]}
    assert by_target["credentials"]["status"] == "failed"
    assert by_target["credentials"]["code"] == "auth"
    assert "JSESSIONID" in by_target["credentials"]["message"]
    assert TOKEN not in res.stdout


@respx.mock
def test_doctor_flags_expired_meta_and_invalid_toml_and_401_session(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser, "is_available", lambda: False)
    set_value("default", "request_rate_per_sec", "2.0")
    SecretStore("default").store_token(TOKEN, cookie=f"JSESSIONID={SECRET_JSESSION}")
    save_session(
        SessionMetadata(
            profile="default",
            base_url="https://cloud.o2online.es",
            expires_at=datetime.now(UTC) - timedelta(hours=1),
        )
    )
    respx.get(f"{SAPI}/profile").mock(return_value=httpx.Response(401, json={}))

    res = runner.invoke(app, ["doctor", "--json"])
    assert res.exit_code == 2
    by_target = {item["target"]: item for item in json.loads(res.stdout)["data"]}
    assert by_target["session_meta"]["status"] == "failed"
    assert by_target["session_meta"]["code"] == "auth"
    assert by_target["session"]["status"] == "failed"
    assert by_target["session"]["code"] == "auth"

    # Corrupt config.toml is reported cleanly as a config failure without traceback.
    config_file().write_text("[profiles.default\nbroken = !!!", encoding="utf-8")
    res_bad = runner.invoke(app, ["doctor", "--offline", "--json"])
    assert res_bad.exit_code == 8  # config (usage) + session_meta (auth) -> mixed partial failure
    bad_targets = {item["target"]: item for item in json.loads(res_bad.stdout)["data"]}
    assert bad_targets["config"]["status"] == "failed"
    assert bad_targets["config"]["code"] == "usage"


def test_doctor_reports_an_invalid_setting_as_a_config_failure_not_as_auth() -> None:
    """Well-formed TOML with a value the app rejects must not send callers to re-login.

    Without credentials every other failure is ``auth``; if the configuration problem were
    dropped, doctor would exit 2 and the documented reaction to 2 is ``o2cloud login``.
    """
    path = config_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('[profiles.default]\nrequest_rate_per_sec = "fast"\n', encoding="utf-8")

    res = runner.invoke(app, ["doctor", "--offline", "--json"])
    payload = json.loads(res.stdout)
    by_target = {item["target"]: item for item in payload["data"]}
    assert by_target["config"]["status"] == "failed"
    assert by_target["config"]["code"] == "usage"
    assert res.exit_code != 2, res.stdout
    assert payload["error"]["code"] != "auth"
