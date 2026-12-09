"""Tests for P10: native zero-dependency JSON-RPC 2.0 MCP server over stdio."""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import respx
from typer.testing import CliRunner

from o2cloud.cli import app
from o2cloud.config import AppConfig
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


def test_mcp_protocol_handshake_and_permission_tiers() -> None:
    srv_ro = McpServer(_factory)
    init = srv_ro.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2025-03-26"},
        }
    )
    assert init is not None
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["serverInfo"]["name"] == "o2cloud"

    # Notification yields no response.
    assert srv_ro.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None

    # Ping succeeds.
    assert srv_ro.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"}) == {
        "jsonrpc": "2.0",
        "id": 2,
        "result": {},
    }

    # Unknown method -> -32601.
    unk = srv_ro.handle_message({"jsonrpc": "2.0", "id": 3, "method": "nope/method"})
    assert unk is not None and unk["error"]["code"] == -32601

    # Read-only default hides and blocks write & delete tools.
    ro_names = {t["name"] for t in srv_ro.enabled_tools()}
    assert "o2cloud_ls" in ro_names and "o2cloud_du" in ro_names
    assert "o2cloud_mkdir" not in ro_names
    assert "o2cloud_rm" not in ro_names

    denied_w = srv_ro.call_tool("o2cloud_mkdir", {"remote": "/New"})
    assert denied_w["isError"] is True
    assert "permission_denied" in denied_w["content"][0]["text"]

    denied_d = srv_ro.call_tool("o2cloud_rm", {"remote": "/x.txt"})
    assert denied_d["isError"] is True
    assert "--allow-delete" in denied_d["content"][0]["text"]

    # allow_write exposes write tools but still blocks delete tools.
    srv_w = McpServer(_factory, allow_write=True)
    w_names = {t["name"] for t in srv_w.enabled_tools()}
    assert "o2cloud_mkdir" in w_names and "o2cloud_rm" not in w_names
    assert srv_w.call_tool("o2cloud_rm", {"remote": "/x.txt"})["isError"] is True

    # allow_delete unlocks delete tools.
    srv_d = McpServer(_factory, allow_write=True, allow_delete=True)
    d_names = {t["name"] for t in srv_d.enabled_tools()}
    assert "o2cloud_rm" in d_names and "o2cloud_trash_empty" in d_names


@respx.mock
def test_mcp_stdio_tools_and_resources_roundtrip(tmp_path: Path) -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        side_effect=lambda req: (
            _ok({"quota": 1000, "free": 700, "used": 300, "nolimit": False})
            if req.url.params.get("action") == "get-storage-space"
            else _ok({"media": [{"id": "1", "name": "a.txt", "size": 5, "mediatype": "file"}]})
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok({"files": [{"id": "1", "name": "a.txt", "size": 5, "mediatype": "file"}]})
    )
    respx.post(f"{SAPI}/label").mock(
        return_value=_ok({"labels": [{"id": "l1", "name": "Albums"}], "more": False})
    )
    respx.post(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folder": {"id": 9, "name": "NewDir", "parentid": 1}})
    )

    srv = McpServer(
        _factory,
        allow_write=True,
        allow_delete=True,
        allow_share=True,
        allow_signed_urls=True,
        allowed_local_roots=[tmp_path],
    )
    requests = [
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/list"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "o2cloud_quota", "arguments": {}},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "o2cloud_mkdir", "arguments": {"remote": "/NewDir"}},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "o2cloud_trash_empty", "arguments": {"confirm": False}},
            }
        ),
        json.dumps({"jsonrpc": "2.0", "id": 5, "method": "resources/list"}),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "resources/read",
                "params": {"uri": "o2cloud://quota"},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 7,
                "method": "resources/read",
                "params": {"uri": "o2cloud://labels"},
            }
        ),
        json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 8,
                "method": "resources/read",
                "params": {"uri": "o2cloud://unknown"},
            }
        ),
        "{broken json line",
        "[1, 2, 3]",
    ]
    inp = io.StringIO("\n".join(requests) + "\n")
    out = io.StringIO()
    srv.serve_stdio(inp, out)

    responses = [json.loads(line) for line in out.getvalue().strip().splitlines()]
    assert len(responses) == 10
    assert len(responses[0]["result"]["tools"]) > 15

    # quota call succeeded
    q_res = responses[1]["result"]
    assert q_res["isError"] is False
    assert json.loads(q_res["content"][0]["text"])["used"] == 300

    # mkdir call succeeded
    mk_res = responses[2]["result"]
    assert mk_res["isError"] is False
    assert json.loads(mk_res["content"][0]["text"])["created"] == "/NewDir"

    # trash_empty without confirm=true fails cleanly
    tr_res = responses[3]["result"]
    assert tr_res["isError"] is True
    assert "confirm=true" in tr_res["content"][0]["text"]

    # resources/list + read
    assert len(responses[4]["result"]["resources"]) == 3
    assert json.loads(responses[5]["result"]["contents"][0]["text"])["free"] == 700
    assert json.loads(responses[6]["result"]["contents"][0]["text"])[0]["name"] == "Albums"
    assert responses[7]["error"]["code"] == -32002

    # malformed JSON + non-object JSON
    assert responses[8]["error"]["code"] == -32700
    assert responses[9]["error"]["code"] == -32600


def test_cli_mcp_list_tools_json() -> None:
    r_ro = runner.invoke(app, ["mcp", "--list-tools", "--json"])
    assert r_ro.exit_code == 0, r_ro.stdout
    d_ro = json.loads(r_ro.stdout)["data"]
    assert d_ro["allow_write"] is False and d_ro["allow_delete"] is False
    ro_names = {t["name"] for t in d_ro["tools"]}
    assert "o2cloud_du" in ro_names and "o2cloud_index_status" in ro_names
    assert "o2cloud_rm" not in ro_names

    r_human = runner.invoke(app, ["mcp", "--list-tools"])
    assert r_human.exit_code == 0
    assert "o2cloud_whoami" in r_human.stdout and "o2cloud_index_status" in r_human.stdout

    r_all = runner.invoke(app, ["mcp", "--allow-write", "--allow-delete", "--list-tools", "--json"])
    assert r_all.exit_code == 0
    all_names = {t["name"] for t in json.loads(r_all.stdout)["data"]["tools"]}
    assert "o2cloud_mkdir" in all_names and "o2cloud_rm" in all_names


@respx.mock
def test_mcp_all_read_write_delete_and_offline_index_tools(tmp_path: Path) -> None:
    respx.get(f"{SAPI}/profile").mock(
        return_value=_ok({"userid": "u1", "username": "alice", "email": "alice@example.com"})
    )
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        side_effect=lambda req: (
            _ok({"folders": [{"id": 10, "name": "Docs", "parentid": 1}]})
            if req.url.params.get("parentid") == "1"
            else _ok({"folders": []})
        )
    )

    def _media_get(req: httpx.Request) -> httpx.Response:
        act = req.url.params.get("action")
        if act == "get-storage-space":
            return _ok({"quota": 1000, "free": 700, "used": 300, "nolimit": False})
        if act == "get-media-counts":
            return _ok({"picture": 1, "file": 2})
        if req.url.params.get("folderid") == "10":
            return _ok(
                {
                    "media": [
                        {"id": "1", "mediatype": "file", "date": 100},
                        {"id": "2", "mediatype": "file", "date": 200},
                    ]
                }
            )
        return _ok({"media": [{"id": "1", "mediatype": "file", "date": 100}]})

    respx.get(f"{SAPI}/media").mock(side_effect=_media_get)
    for res_kind in ("picture", "video", "audio", "file"):
        respx.get(f"{SAPI}/media/{res_kind}").mock(return_value=_ok({"count": 2}))
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "1",
                        "name": "a.txt",
                        "size": 5,
                        "etag": "dup1",
                        "date": 100,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=mcp1",
                    },
                    {
                        "id": "2",
                        "name": "a-copy.txt",
                        "size": 5,
                        "etag": "dup1",
                        "date": 200,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=mcp2",
                    },
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=mcp1").mock(
        return_value=httpx.Response(200, content=b"hello")
    )
    respx.post(f"{SAPI}/label").mock(
        return_value=_ok({"labels": [{"id": "l1", "name": "Albums"}], "more": False})
    )
    respx.post("https://upload.cloud.o2online.es/sapi/upload").mock(
        return_value=_ok({"success": True, "id": "99", "etag": "e99"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": []}))
    respx.post(f"{SAPI}/upload/file").mock(return_value=_ok({"success": True}))
    respx.get(f"{SAPI}/media/set").mock(
        return_value=_ok({"links": [{"id": "s1", "url": "https://s/1"}]})
    )
    respx.post(f"{SAPI}/media/set").mock(return_value=_ok({"id": "s2", "url": "https://s/2"}))
    respx.post(f"{SAPI}/link").mock(return_value=_ok({"links": []}))
    respx.post(f"{SAPI}/link/folder").mock(return_value=_ok({"id": "sf1", "url": "https://s/f1"}))
    respx.post(f"{SAPI}/media/trash").mock(return_value=_ok({"entries": []}))

    srv = McpServer(
        _factory,
        allow_write=True,
        allow_delete=True,
        allow_share=True,
        allow_signed_urls=True,
        allowed_local_roots=[tmp_path],
    )

    # Read tools
    assert srv.call_tool("o2cloud_whoami", {})["isError"] is False
    q_cnt = srv.call_tool("o2cloud_quota", {"counts": True})
    assert q_cnt["isError"] is False and "counts" in json.loads(q_cnt["content"][0]["text"])
    assert srv.call_tool("o2cloud_ls", {"remote": "/", "min_size": "1B"})["isError"] is False
    assert srv.call_tool("o2cloud_tree", {"remote": "/", "max_depth": 2})["isError"] is False
    assert srv.call_tool("o2cloud_stat", {"remote": "/a.txt"})["isError"] is False
    assert srv.call_tool("o2cloud_du", {"remote": "/"})["isError"] is False
    assert srv.call_tool("o2cloud_search", {"query": "a.txt"})["isError"] is False
    assert srv.call_tool("o2cloud_dedupe", {"remote": "/Docs"})["isError"] is False
    assert srv.call_tool("o2cloud_labels", {})["isError"] is False
    assert srv.call_tool("o2cloud_url", {"remote": "/a.txt"})["isError"] is False

    local_file = tmp_path / "a.txt"
    local_file.write_bytes(b"hello")
    assert (
        srv.call_tool("o2cloud_verify", {"local": str(local_file), "remote": "/a.txt"})["isError"]
        is False
    )
    assert srv.call_tool("o2cloud_share_list", {})["isError"] is False
    assert srv.call_tool("o2cloud_trash_ls", {})["isError"] is False
    assert srv.call_tool("o2cloud_doctor", {"online": False})["isError"] is False

    # Write & delete tools
    assert (
        srv.call_tool(
            "o2cloud_upload",
            {"sources": [str(local_file)], "to": "/", "dry_run": True, "policy": "force"},
        )["isError"]
        is False
    )
    dl_dir = tmp_path / "dl"
    dl_dir.mkdir()
    assert (
        srv.call_tool("o2cloud_download", {"remotes": ["/a.txt"], "to": str(dl_dir)})["isError"]
        is False
    )
    assert (dl_dir / "a.txt").read_bytes() == b"hello"
    assert srv.call_tool("o2cloud_mv", {"src": "/a.txt", "dst": "/b.txt"})["isError"] is False
    assert srv.call_tool("o2cloud_cp", {"src": "/a.txt", "dst": "/c.txt"})["isError"] is False
    assert srv.call_tool("o2cloud_share_create", {"remote": "/a.txt"})["isError"] is False
    assert srv.call_tool("o2cloud_share_create", {"remote": "/Docs"})["isError"] is False
    assert srv.call_tool("o2cloud_trash_restore", {"item_id": "1"})["isError"] is False
    assert srv.call_tool("o2cloud_rm", {"remote": "/a.txt"})["isError"] is False
    assert srv.call_tool("o2cloud_share_revoke", {"share_id": "s1"})["isError"] is False
    assert srv.call_tool("o2cloud_trash_empty", {"confirm": True})["isError"] is False

    # Resource o2cloud://root + error paths
    root_res = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "resources/read",
            "params": {"uri": "o2cloud://root"},
        }
    )
    assert root_res is not None and "contents" in root_res["result"]
    assert srv.handle_message({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {}})
    bad_args = srv.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {"name": "o2cloud_ls", "arguments": "not-a-dict"},
        }
    )
    assert bad_args is not None and bad_args["error"]["code"] == -32602
    assert (
        srv.handle_message({"jsonrpc": "2.0", "id": 13, "method": "resources/read", "params": {}})[
            "error"
        ]["code"]
        == -32602
    )
    assert srv.call_tool("no_such_tool", {})["isError"] is True
    assert (
        srv.call_tool("o2cloud_mv", {"src": "/a.txt", "dst": "/b.txt", "policy": "bogus"})[
            "isError"
        ]
        is True
    )
    assert srv.call_tool("o2cloud_stat", {})["isError"] is True  # missing required 'remote'

    # Populate SQLite index then exercise 100% offline MCP tools with respx cleared!
    assert runner.invoke(app, ["index", "refresh", "/", "--json"]).exit_code == 0
    respx.clear()

    idx_st = srv.call_tool("o2cloud_index_status", {})
    assert idx_st["isError"] is False
    assert json.loads(idx_st["content"][0]["text"])["initialized"] is True

    du_c = srv.call_tool("o2cloud_du", {"remote": "/", "cache": True})
    assert du_c["isError"] is False
    assert json.loads(du_c["content"][0]["text"])["total_bytes"] > 0

    srch_c = srv.call_tool("o2cloud_search", {"query": "a.txt", "cache": True})
    assert srch_c["isError"] is False
    assert len(json.loads(srch_c["content"][0]["text"])) >= 1

    dd_c = srv.call_tool("o2cloud_dedupe", {"remote": "/Docs", "cache": True})
    assert dd_c["isError"] is False
    assert json.loads(dd_c["content"][0]["text"])["duplicate_files"] == 1

    # serve_stdio skips blank lines and handles notifications cleanly
    out = io.StringIO()
    srv.serve_stdio(
        io.StringIO(
            '\n{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
            '{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"o2cloud_index_status"}}\n'
        ),
        out,
    )
    lines = [json.loads(line) for line in out.getvalue().strip().splitlines()]
    assert len(lines) == 1 and lines[0]["result"]["isError"] is False
