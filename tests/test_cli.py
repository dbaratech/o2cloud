"""End-to-end CLI tests via Typer's CliRunner: help, version, JSON error paths."""

from __future__ import annotations

import json

import httpx
import respx
from typer.testing import CliRunner

from o2cloud import __version__
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.secrets import SecretStore, build_secret_store

runner = CliRunner()

TOKEN = "0123456789abcdef0123456789abcdef"  # placeholder validationKey (not real)
SAPI = "https://cloud.o2online.es/sapi"


def _json(stdout: str) -> dict:
    return json.loads(stdout)


def test_help_exits_zero_and_lists_commands() -> None:
    result = runner.invoke(app, ["--help"])
    assert result.exit_code == 0
    assert "config" in result.stdout
    assert "upload" in result.stdout


def test_version_prints_version() -> None:
    result = runner.invoke(app, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.stdout


def test_ls_json_auth_error_when_no_token() -> None:
    # Wired command: with no stored validationKey the transport raises AuthError,
    # so ls returns the auth envelope + exit code 2 (not a stub error).
    result = runner.invoke(app, ["ls", "--json"])
    assert result.exit_code == 2
    payload = _json(result.stdout)
    assert payload["ok"] is False
    assert payload["command"] == "ls"
    assert payload["error"]["code"] == "auth"


def test_json_flag_works_before_command_too() -> None:
    result = runner.invoke(app, ["--json", "whoami"])
    assert result.exit_code == 2
    payload = _json(result.stdout)
    assert payload["command"] == "whoami"
    assert payload["error"]["code"] == "auth"


def test_config_set_and_get_via_cli_json() -> None:
    set_res = runner.invoke(app, ["config", "set", "base_url", "https://cli.test", "--json"])
    assert set_res.exit_code == 0
    assert _json(set_res.stdout)["data"]["value"] == "https://cli.test"

    get_res = runner.invoke(app, ["config", "get", "base_url", "--json"])
    assert get_res.exit_code == 0
    assert _json(get_res.stdout)["data"] == {"base_url": "https://cli.test"}


def test_config_get_all_via_cli_json() -> None:
    result = runner.invoke(app, ["config", "get", "--json"])
    assert result.exit_code == 0
    data = _json(result.stdout)["data"]
    assert data["oidc_client_name"] == "O2CLOUD_WEB"
    assert "settable_keys" not in data


def test_upload_requires_to_with_multiple_sources() -> None:
    result = runner.invoke(app, ["upload", "a.txt", "b.txt", "--json"])
    assert result.exit_code == 1
    err = _json(result.stdout)["error"]
    assert err["code"] == "usage"
    assert "--to is required" in err["message"]


def test_upload_single_source_allows_missing_to() -> None:
    # Single source without --to is valid usage (not exit 1); it proceeds to the
    # service and fails on the missing local file (not_found), proving the usage
    # gate passed rather than a stub.
    result = runner.invoke(app, ["upload", "a.txt", "--json"])
    assert result.exit_code == 3
    payload = _json(result.stdout)
    assert payload["error"]["code"] == "not_found"
    assert payload["data"][0]["status"] == "failed"


def test_conflict_flags_are_mutually_exclusive() -> None:
    result = runner.invoke(app, ["mv", "a", "b", "--force", "--skip", "--json"])
    assert result.exit_code == 1
    assert _json(result.stdout)["error"]["code"] == "usage"


def test_sync_modes_are_mutually_exclusive() -> None:
    result = runner.invoke(app, ["sync", "local", "remote", "--up", "--down", "--json"])
    assert result.exit_code == 1
    assert _json(result.stdout)["error"]["code"] == "usage"


def test_share_and_trash_subcommands_need_auth() -> None:
    share = runner.invoke(app, ["share", "list", "--json"])
    assert share.exit_code == 2
    assert _json(share.stdout)["error"]["code"] == "auth"

    trash = runner.invoke(app, ["trash", "ls", "--json"])
    assert trash.exit_code == 2
    assert _json(trash.stdout)["error"]["code"] == "auth"


def test_human_error_output_non_json() -> None:
    result = runner.invoke(app, ["ls"])
    assert result.exit_code == 2
    assert result.stdout == ""
    assert "not authenticated" in result.stderr


# --- authed command paths (mocked SAPI) -------------------------------------
@respx.mock
def test_quota_json_returns_data_when_authenticated() -> None:
    SecretStore("default").set("token", TOKEN)
    respx.get(f"{SAPI}/media").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {"quota": 100, "free": 90, "used": 10, "nolimit": False},
                "responsetime": 1,
            },
        )
    )
    result = runner.invoke(app, ["quota", "--json"])
    assert result.exit_code == 0
    payload = _json(result.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "quota"
    assert payload["data"]["used"] == 10


def test_login_import_token_persists_and_reports_ok() -> None:
    result = runner.invoke(app, ["login", "--import-token", TOKEN, "--json"])
    assert result.exit_code == 0
    payload = _json(result.stdout)
    assert payload["ok"] is True
    assert payload["data"]["mode"] == "import-token"
    assert build_secret_store("default", AppConfig()).token == TOKEN


def test_login_browser_mode_is_auth_error_without_playwright(monkeypatch) -> None:
    from o2cloud.auth import browser

    monkeypatch.setattr(browser, "is_available", lambda: False)
    result = runner.invoke(app, ["login", "--json"])
    assert result.exit_code == 2
    assert _json(result.stdout)["error"]["code"] == "auth"


def test_logout_clears_session() -> None:
    SecretStore("default").store_token(
        TOKEN, cookie=f"JSESSIONID=PLACEHOLDER; validationKey={TOKEN}"
    )
    with respx.mock:
        revoke = respx.post(f"{SAPI}/login").mock(
            return_value=httpx.Response(200, json={"data": {}, "responsetime": 1})
        )
        respx.get(f"{SAPI}/profile").mock(return_value=httpx.Response(401))
        result = runner.invoke(app, ["logout", "--json"])
    assert result.exit_code == 0
    assert revoke.called
    assert _json(result.stdout)["data"]["server_session"] == "revoked"
    assert SecretStore("default").token is None


def test_sync_dry_run_reports_plan_when_authenticated() -> None:
    with respx.mock:
        SecretStore("default").set("token", TOKEN)
        respx.get(f"{SAPI}/media/folder/root").mock(
            return_value=httpx.Response(
                200, json={"data": {"folders": [{"id": 1, "name": "/"}]}, "responsetime": 1}
            )
        )
        respx.get(f"{SAPI}/media/folder").mock(
            return_value=httpx.Response(200, json={"data": {"folders": []}, "responsetime": 1})
        )
        respx.get(f"{SAPI}/media").mock(
            return_value=httpx.Response(
                200, json={"data": {"media": [], "more": False}, "responsetime": 1}
            )
        )
        result = runner.invoke(app, ["sync", ".", "/", "--dry-run", "--up", "--json"])
    assert result.exit_code == 0
    payload = _json(result.stdout)
    assert payload["data"]["dry_run"] is True
    assert payload["data"]["direction"] == "up"


def test_sync_cli_exits_4_on_conflict_and_8_on_failure(tmp_path) -> None:
    local = tmp_path / "local"
    local.mkdir()
    (local / "a.txt").write_text("local-123")

    # 1) Conflict: remote has differing size -> exit 4.
    with respx.mock:
        SecretStore("default").set("token", TOKEN)
        respx.get(f"{SAPI}/media/folder/root").mock(
            return_value=httpx.Response(
                200, json={"data": {"folders": [{"id": 1, "name": "/"}]}, "responsetime": 1}
            )
        )
        respx.get(f"{SAPI}/media/folder").mock(
            return_value=httpx.Response(200, json={"data": {"folders": []}, "responsetime": 1})
        )
        respx.get(f"{SAPI}/media").mock(
            return_value=httpx.Response(
                200,
                json={"data": {"media": [{"id": "r1", "mediatype": "file"}], "more": False}},
            )
        )
        respx.post(f"{SAPI}/media/file").mock(
            return_value=httpx.Response(
                200,
                json={
                    "data": {
                        "files": [{"id": "r1", "name": "a.txt", "size": 999, "mediatype": "file"}]
                    }
                },
            )
        )
        result = runner.invoke(app, ["sync", str(local), "/", "--two-way", "--json"])
    assert result.exit_code == 4
    payload = _json(result.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "conflict"
    assert payload["error"]["detail"]["conflicts"] == 1

    # 2) Failure: upload returns 500 -> exit 8.
    with respx.mock:
        SecretStore("default").set("token", TOKEN)
        respx.get(f"{SAPI}/media/folder/root").mock(
            return_value=httpx.Response(
                200, json={"data": {"folders": [{"id": 1, "name": "/"}]}, "responsetime": 1}
            )
        )
        respx.get(f"{SAPI}/media/folder").mock(
            return_value=httpx.Response(200, json={"data": {"folders": []}, "responsetime": 1})
        )
        respx.get(f"{SAPI}/media").mock(
            return_value=httpx.Response(
                200, json={"data": {"media": [], "more": False}, "responsetime": 1}
            )
        )
        respx.post("https://upload.cloud.o2online.es/sapi/upload").mock(
            return_value=httpx.Response(500, text="boom")
        )
        result2 = runner.invoke(app, ["sync", str(local), "/", "--up", "--json"])
    assert result2.exit_code == 8
    payload2 = _json(result2.stdout)
    assert payload2["ok"] is False
    assert payload2["error"]["code"] == "partial_failure"
    assert payload2["error"]["detail"]["failures"] == 1


@respx.mock
def test_account_and_whoami_cli_json() -> None:
    SecretStore("default").set("token", TOKEN)
    respx.get(f"{SAPI}/profile").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"userid": "u1", "username": "alice"}, "responsetime": 1},
        )
    )
    respx.get(f"{SAPI}/subscription/plan").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"plans": [{"name": "10TB", "quota": 10}]}, "responsetime": 1},
        )
    )
    acct = runner.invoke(app, ["account", "--json"])
    assert acct.exit_code == 0
    assert _json(acct.stdout)["data"]["account"]["userid"] == "u1"
    assert _json(acct.stdout)["data"]["plans"][0]["name"] == "10TB"

    who = runner.invoke(app, ["whoami", "--json"])
    assert who.exit_code == 0
    assert _json(who.stdout)["data"]["username"] == "alice"


@respx.mock
def test_login_import_cookie_cli_json() -> None:
    cookie = f"JSESSIONID=S1.node1; validationKey={TOKEN}"
    res = runner.invoke(app, ["login", "--import-cookie", cookie, "--json"])
    assert res.exit_code == 0
    assert _json(res.stdout)["data"]["mode"] == "import-cookie"
    assert build_secret_store("default", AppConfig()).cookie == cookie


@respx.mock
def test_trash_empty_requires_yes_and_runs_with_yes() -> None:
    SecretStore("default").set("token", TOKEN)
    no_yes = runner.invoke(app, ["trash", "empty", "--json"])
    assert no_yes.exit_code == 1
    assert _json(no_yes.stdout)["error"]["code"] == "usage"

    def _trash_handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("action") == "empty":
            return httpx.Response(200, json={"data": {"success": True}, "responsetime": 1})
        return httpx.Response(
            200,
            json={
                "data": {
                    "entries": [
                        {"id": "t1", "name": "pic.jpg", "type": "media", "mediatype": "picture"}
                    ]
                },
                "responsetime": 1,
            },
        )

    trash_route = respx.post(f"{SAPI}/media/trash").mock(side_effect=_trash_handler)
    yes = runner.invoke(app, ["trash", "empty", "--yes", "--json"])
    assert yes.exit_code == 0
    data = _json(yes.stdout)["data"]
    assert data["emptied"] is True and data["removed"] == 1
    assert data["permanent"] is True and data["profile"] == "default"
    assert trash_route.calls.last.request.url.params["action"] == "empty"


@respx.mock
def test_mv_and_cp_skip_cli_json() -> None:
    SecretStore("default").set("token", TOKEN)
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=httpx.Response(
            200, json={"data": {"folders": [{"id": 1, "name": "/"}]}, "responsetime": 1}
        )
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {"folders": [{"id": 7, "name": "Dest", "parentid": 1}]},
                "responsetime": 1,
            },
        )
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "media": [
                        {"id": "m1", "name": "a.txt", "mediatype": "file"},
                        {"id": "m2", "name": "dup.txt", "mediatype": "file"},
                    ],
                    "more": False,
                },
                "responsetime": 1,
            },
        )
    )
    mv_res = runner.invoke(app, ["mv", "/a.txt", "/Dest/dup.txt", "--skip", "--json"])
    assert mv_res.exit_code == 0
    assert _json(mv_res.stdout)["data"]["status"] == "skipped"

    cp_res = runner.invoke(app, ["cp", "/a.txt", "/Dest/dup.txt", "--skip", "--json"])
    assert cp_res.exit_code == 0
    assert _json(cp_res.stdout)["data"]["status"] == "skipped"
