"""Tests for P1-03 & P1-06: public Python SDK, subprocess CLI/JSON/exit-code normalization,
MCP schema validation + batch isError + parity tools, validate-before-persist login,
enhanced doctor diagnostics, and bilingual i18n."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud import O2CloudClient, UsageError
from o2cloud.cli import app
from o2cloud.commands import doctor_cmd
from o2cloud.config import AppConfig
from o2cloud.i18n import resolve_lang, t
from o2cloud.mcp_server import McpServer
from o2cloud.secrets import SecretStore
from o2cloud.service import O2CloudService

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
ROOT_ID = 1

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _auth() -> SecretStore:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return store


def _factory() -> O2CloudService:
    return O2CloudService(AppConfig(), _auth())


# --- P1-03: Real subprocess CLI parser & UTF-8 MCP pipe tests ---------------
def test_p1_03_subprocess_cli_parser_error_is_exit_1_with_json_and_human_uses_stderr(
    tmp_path: Path,
) -> None:
    env = {
        **os.environ,
        "O2CLOUD_CONFIG_DIR": str(tmp_path / "cfg"),
        "O2CLOUD_STATE_DIR": str(tmp_path / "state"),
    }
    # Invalid flag + --json MUST exit 1 (NOT 2, which is reserved for AuthError!)
    # and emit a valid JSON error envelope on stdout.
    p_json = subprocess.run(
        [
            sys.executable,
            "-c",
            "from o2cloud.cli import entrypoint; entrypoint(['ls', '--bogus-opt', '--json'])",
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert p_json.returncode == 1
    payload = json.loads(p_json.stdout)
    assert payload["ok"] is False
    assert payload["error"]["code"] == "usage"
    assert p_json.stderr == ""

    # Human parser error goes to stderr (stdout stays clean).
    p_human = subprocess.run(
        [
            sys.executable,
            "-c",
            "from o2cloud.cli import entrypoint; entrypoint(['ls', '--bogus-opt'])",
        ],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert p_human.returncode == 1
    assert p_human.stdout == ""
    assert "usage:" in p_human.stderr.lower() or "no such option" in p_human.stderr.lower()


def test_p1_03_subprocess_mcp_stdio_utf8_and_protocol_negotiation(tmp_path: Path) -> None:
    env = {
        **os.environ,
        "O2CLOUD_CONFIG_DIR": str(tmp_path / "cfg"),
        "O2CLOUD_STATE_DIR": str(tmp_path / "state"),
    }
    msgs = (
        "\n".join(
            [
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26"},
                    }
                ),
                json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
                json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": 3,
                        "method": "tools/call",
                        "params": {
                            "name": "o2cloud_index_status",
                            "arguments": {"remote": "/informe á ñ"},
                        },
                    }
                ),
            ]
        )
        + "\n"
    )
    proc = subprocess.run(
        [sys.executable, "-c", "from o2cloud.cli import entrypoint; entrypoint(['mcp'])"],
        input=msgs,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert proc.returncode == 0, proc.stderr
    lines = [json.loads(line) for line in proc.stdout.strip().splitlines()]
    assert len(lines) == 3
    assert lines[0]["result"]["protocolVersion"] == "2025-03-26"
    tools = lines[1]["result"]["tools"]
    assert all("annotations" in tool for tool in tools)
    idx_res = lines[2]["result"]
    assert idx_res["isError"] is False
    assert idx_res["structuredContent"]["coverage"]["remote"] == "/informe á ñ"


# --- P1-03: MCP schema validation, batch isError propagation & parity tools ---
@respx.mock
def test_p1_03_mcp_schema_validation_batch_iserror_and_parity_tools(tmp_path: Path) -> None:
    respx.get(f"{SAPI}/profile").mock(
        return_value=_ok({"userid": "u1", "username": "alice", "email": "alice@example.com"})
    )
    respx.get(f"{SAPI}/subscription/plan").mock(
        return_value=_ok({"plans": [{"name": "10TB", "quota": 10**12}]})
    )
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "1", "mediatype": "file"},
                    {"id": "2", "mediatype": "file"},
                ],
                "more": False,
            }
        )
    )
    catalog = {
        "1": {
            "id": "1",
            "name": "notes.txt",
            "size": 12,
            "mediatype": "file",
            "url": "/sapi/download/file?action=get&k=t1",
        },
        "2": {
            "id": "2",
            "name": "bin.dat",
            "size": 4,
            "mediatype": "file",
            "url": "/sapi/download/file?action=get&k=b1",
        },
    }
    respx.post(f"{SAPI}/media/file").mock(
        side_effect=lambda req: _ok(
            {"files": [catalog[i] for i in json.loads(req.content)["data"]["ids"] if i in catalog]}
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=t1").mock(
        return_value=httpx.Response(200, content="hola español".encode())
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=b1").mock(
        return_value=httpx.Response(200, content=b"\x89PNG\x00\x01")
    )

    srv = McpServer(_factory, allow_write=True, allowed_local_roots=[tmp_path])

    # Strict schema validation BEFORE hitting disk or SAPI!
    assert srv.call_tool("o2cloud_ls", {"unknown_extra": 1})["isError"] is True
    assert srv.call_tool("o2cloud_tree", {"max_depth": True})["isError"] is True
    assert srv.call_tool("o2cloud_tree", {"max_depth": "2"})["isError"] is True
    assert srv.call_tool("o2cloud_ls", {"sort": "invalid"})["isError"] is True
    assert srv.call_tool("o2cloud_upload", {"sources": [123]})["isError"] is True
    assert srv.call_tool("o2cloud_upload", {"sources": ["a"], "jobs": 99})["isError"] is True

    # Failed download MUST return isError=True while preserving per-item result array!
    bad_dl = srv.call_tool("o2cloud_download", {"remotes": ["/missing.txt"], "to": str(tmp_path)})
    assert bad_dl["isError"] is True
    items = json.loads(bad_dl["content"][0]["text"])
    assert items[0]["status"] == "failed" and items[0]["code"] == "not_found"

    # Parity tools: account, read_text (UTF-8 + binary guard), index_refresh, sync_status/plan.
    acct_res = srv.call_tool("o2cloud_account", {})
    assert acct_res["isError"] is False
    assert acct_res["structuredContent"]["plans"][0]["name"] == "10TB"

    txt_res = srv.call_tool("o2cloud_read_text", {"remote": "/notes.txt", "max_bytes": 6})
    assert txt_res["isError"] is False
    assert txt_res["structuredContent"]["truncated"] is True
    assert txt_res["structuredContent"]["text"] == "hola e"

    bin_res = srv.call_tool("o2cloud_read_text", {"remote": "/bin.dat"})
    assert bin_res["isError"] is True
    assert "binary" in bin_res["content"][0]["text"]

    ref_res = srv.call_tool("o2cloud_index_refresh", {"remote": "/"})
    assert ref_res["isError"] is False and ref_res["structuredContent"]["files"] == 2

    sync_dir = tmp_path / "sync_mcp"
    sync_dir.mkdir()
    assert (
        srv.call_tool("o2cloud_sync_status", {"local": str(sync_dir), "remote": "/"})["isError"]
        is False
    )
    plan_res = srv.call_tool("o2cloud_sync_plan", {"local": str(sync_dir), "remote": "/"})
    assert plan_res["isError"] is False
    assert len(plan_res["structuredContent"]["actions"]) == 2


# --- P1-03: Public Python SDK parity ----------------------------------------
@respx.mock
def test_p1_03_public_python_sdk_client_parity(tmp_path: Path) -> None:
    _auth()
    respx.get(f"{SAPI}/profile").mock(return_value=_ok({"userid": "u1", "username": "alice"}))
    respx.get(f"{SAPI}/subscription/plan").mock(return_value=_ok({"plans": []}))
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "1",
                        "name": "a.txt",
                        "size": 4,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=sdk1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=sdk1").mock(
        return_value=httpx.Response(200, content=b"hola")
    )

    with O2CloudClient(profile="default") as client:
        assert client.account()["account"]["username"] == "alice"
        ls_items = client.ls("/")
        assert len(ls_items) == 1 and "url" not in ls_items[0]
        assert client.read_text("/a.txt")["text"] == "hola"
        assert client.index_refresh("/")["files"] == 1
        assert client.index_coverage("/")["state"] == "complete"
        with pytest.raises(UsageError):
            client.mv("/a.txt", "/b.txt", policy="bogus")


# --- P1-06: Validate-before-persist login, enhanced doctor, bilingual i18n ---
@respx.mock
def test_p1_06_login_verify_preserves_existing_session_on_failure() -> None:
    store = SecretStore("default")
    old_token = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    old_cookie = f"JSESSIONID=OLD_VALID; validationKey={old_token}"
    store.store_token(old_token, cookie=old_cookie)

    bad_token = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
    bad_cookie = f"JSESSIONID=BAD; validationKey={bad_token}"
    respx.get(f"{SAPI}/profile").mock(return_value=httpx.Response(401, json={}))

    res = runner.invoke(
        app,
        ["login", "--import-cookie", bad_cookie, "--verify", "--json"],
    )
    assert res.exit_code == 2
    # Existing valid credentials in keyring MUST be completely preserved!
    assert store.token == old_token
    assert store.cookie == old_cookie


def test_p1_06_doctor_distinguishes_missing_chromium_and_i18n_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(doctor_cmd.browser, "is_available", lambda: True)
    monkeypatch.setattr(doctor_cmd, "_chromium_binary_exists", lambda: False)
    items = doctor_cmd.run_doctor("default", AppConfig(), SecretStore("default"), online=False)
    browser_item = next(i for i in items if i.target == "browser")
    assert browser_item.status == "skipped"
    assert browser_item.detail is not None
    assert browser_item.detail["playwright_installed"] is True
    assert browser_item.detail["chromium_installed"] is False
    assert "playwright install chromium" in browser_item.detail["next_action"]

    # Bilingual catalog keeps Spanish & English clear.
    assert resolve_lang("es-ES") == "es"
    assert resolve_lang("en") == "en"
    assert "sesión iniciada" in t("logged_in", lang="es", profile="p", mode="browser", suffix="")
    assert "logged in" in t("logged_in", lang="en", profile="p", mode="browser", suffix="")
