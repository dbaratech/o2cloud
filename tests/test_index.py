"""Tests for P11.1: local SQLite WAL metadata index (o2cloud index + --cache)."""

from __future__ import annotations

import json

import httpx
import respx
from typer.testing import CliRunner

from o2cloud.cli import app
from o2cloud.index import MetadataIndex
from o2cloud.secrets import SecretStore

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


@respx.mock
def test_index_lifecycle_and_offline_queries() -> None:
    _auth()

    # Before refresh: status reports initialized=False and --cache returns exit 3.
    r0 = runner.invoke(app, ["index", "status", "--json"])
    assert r0.exit_code == 0
    assert json.loads(r0.stdout)["data"]["initialized"] is False

    r_miss = runner.invoke(app, ["search", "a", "--cache", "--json"])
    assert r_miss.exit_code == 3

    # Mock remote tree for index refresh.
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folders(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("parentid") == "1":
            return _ok(
                {
                    "folders": [
                        {"id": 10, "name": "Photos", "parentid": 1},
                        {"id": 20, "name": "Docs", "parentid": 1},
                    ]
                }
            )
        return _ok({"folders": []})

    def _media(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == "10":
            return _ok({"media": [{"id": "p1", "mediatype": "picture", "date": 100}]})
        if fid == "20":
            return _ok(
                {
                    "media": [
                        {"id": "f1", "mediatype": "file", "date": 100},
                        {"id": "f2", "mediatype": "file", "date": 200},
                    ]
                }
            )
        return _ok({"media": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folders)
    respx.get(f"{SAPI}/media").mock(side_effect=_media)
    respx.post(f"{SAPI}/media/picture").mock(
        return_value=_ok(
            {
                "pictures": [
                    {
                        "id": "p1",
                        "name": "beach.jpg",
                        "size": 2000,
                        "etag": "ep1",
                        "date": 100,
                        "mediatype": "picture",
                    }
                ]
            }
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "f1",
                        "name": "report.pdf",
                        "size": 500,
                        "etag": "dup-etag",
                        "date": 100,
                        "mediatype": "file",
                    },
                    {
                        "id": "f2",
                        "name": "report-copy.pdf",
                        "size": 500,
                        "etag": "dup-etag",
                        "date": 200,
                        "mediatype": "file",
                    },
                ]
            }
        )
    )

    r_ref = runner.invoke(app, ["index", "refresh", "/", "--json"])
    assert r_ref.exit_code == 0, r_ref.stdout
    ref_data = json.loads(r_ref.stdout)["data"]
    assert ref_data["files"] == 3
    assert ref_data["folders"] == 2
    assert ref_data["total_bytes"] == 3000

    # Clear ALL respx mocks: every query below MUST succeed 100% offline!
    respx.clear()

    r_st = runner.invoke(app, ["index", "status", "--json"])
    assert r_st.exit_code == 0
    st = json.loads(r_st.stdout)["data"]
    assert st["initialized"] is True and st["files"] == 3 and st["db_bytes"] > 0

    # Offline search via `index search` and `search --cache`.
    r_s1 = runner.invoke(app, ["index", "search", "*.pdf", "--in", "/Docs", "--glob", "--json"])
    assert r_s1.exit_code == 0, r_s1.stdout
    assert sorted(i["name"] for i in json.loads(r_s1.stdout)["data"]) == [
        "report-copy.pdf",
        "report.pdf",
    ]

    r_s2 = runner.invoke(app, ["search", "beach", "--type", "picture", "--cache", "--json"])
    assert r_s2.exit_code == 0
    assert [i["name"] for i in json.loads(r_s2.stdout)["data"]] == ["beach.jpg"]

    # Offline du via `index du` and `du --cache`.
    r_du = runner.invoke(app, ["du", "/", "--cache", "--json"])
    assert r_du.exit_code == 0
    du_data = json.loads(r_du.stdout)["data"]
    assert du_data["total_bytes"] == 3000
    assert du_data["children"][0] == {"path": "/Photos", "bytes": 2000, "files": 1}

    r_idu = runner.invoke(app, ["index", "du", "/Docs", "--json"])
    assert r_idu.exit_code == 0
    assert json.loads(r_idu.stdout)["data"]["total_bytes"] == 1000

    # Offline dedupe via `index dedupe` and `dedupe --cache`.
    r_dd = runner.invoke(app, ["dedupe", "/", "--cache", "--json"])
    assert r_dd.exit_code == 0
    dd = json.loads(r_dd.stdout)["data"]
    assert dd["duplicate_files"] == 1 and dd["wasted_bytes"] == 500

    # `--cache` + `--trash-duplicates` rejected cleanly.
    r_bad = runner.invoke(app, ["dedupe", "/", "--cache", "--trash-duplicates", "--yes", "--json"])
    assert r_bad.exit_code == 1

    # Direct MetadataIndex.list_dir sorting/filtering works offline.
    idx = MetadataIndex("default")
    root_dirs = idx.list_dir("/", sort="name")
    assert [d.name for d in root_dirs] == ["Docs", "Photos"]
    docs_files = idx.list_dir("/Docs", sort="name", reverse=True)
    assert [f.name for f in docs_files] == ["report.pdf", "report-copy.pdf"]
    assert len(idx.list_dir("/Docs", mediatype="file", min_size=100, max_size=1000)) == 2

    # Index NEVER persists signed URLs/tokens to SQLite.
    assert all(item.url is None for item in idx.list_entries("/", recursive=True))

    # Offline CLI `index dedupe` (JSON + human) & `index status` human output.
    r_idd = runner.invoke(app, ["index", "dedupe", "/", "--json"])
    assert r_idd.exit_code == 0 and json.loads(r_idd.stdout)["data"]["duplicate_files"] == 1
    r_st_h = runner.invoke(app, ["index", "status"])
    assert r_st_h.exit_code == 0 and "initialized" in r_st_h.stdout

    # Validation errors on index queries.
    assert (
        runner.invoke(app, ["index", "search", "x", "--min-size", "bogus", "--json"]).exit_code == 1
    )
    assert runner.invoke(app, ["index", "search", "x", "--type", "folder", "--json"]).exit_code == 1
    assert runner.invoke(app, ["index", "du", "/", "--max-depth", "0", "--json"]).exit_code == 1
    assert (
        runner.invoke(
            app, ["index", "dedupe", "/", "--min-size", "10M", "--max-size", "1K", "--json"]
        ).exit_code
        == 1
    )

    # Clear index removes DB cleanly and is idempotent.
    r_clr = runner.invoke(app, ["index", "clear", "--json"])
    assert r_clr.exit_code == 0
    assert json.loads(r_clr.stdout)["data"]["removed"] is True
    r_clr2 = runner.invoke(app, ["index", "clear", "--json"])
    assert json.loads(r_clr2.stdout)["data"]["removed"] is False

    # Missing index fails cleanly on `du --cache`, `dedupe --cache`, `index du`, `index dedupe`.
    assert runner.invoke(app, ["du", "/", "--cache", "--json"]).exit_code == 3
    assert runner.invoke(app, ["dedupe", "/", "--cache", "--json"]).exit_code == 3
    assert runner.invoke(app, ["index", "du", "/", "--json"]).exit_code == 3
    assert runner.invoke(app, ["index", "dedupe", "/", "--json"]).exit_code == 3


@respx.mock
def test_index_subtree_refresh_and_like_wildcard_isolation() -> None:
    _auth()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folders(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("parentid") == "1":
            return _ok(
                {
                    "folders": [
                        {"id": 10, "name": "A_1", "parentid": 1},
                        {"id": 20, "name": "AX1", "parentid": 1},
                    ]
                }
            )
        return _ok({"folders": []})

    def _media(req: httpx.Request) -> httpx.Response:
        fid = req.url.params.get("folderid")
        if fid == "10":
            return _ok({"media": [{"id": "m1", "mediatype": "file"}]})
        if fid == "20":
            return _ok({"media": [{"id": "m2", "mediatype": "file"}]})
        return _ok({"media": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folders)
    respx.get(f"{SAPI}/media").mock(side_effect=_media)
    respx.post(f"{SAPI}/media/file").mock(
        side_effect=lambda req: _ok(
            {
                "files": [
                    {
                        "id": "m1",
                        "name": "under.txt",
                        "size": 10,
                        "mediatype": "file",
                        "url": "/sapi/download/file?token=SECRET_SHOULD_NOT_BE_SAVED",
                    }
                    if "m1" in req.content.decode()
                    else {"id": "m2", "name": "cross.txt", "size": 20, "mediatype": "file"}
                ]
            }
        )
    )

    assert runner.invoke(app, ["index", "refresh", "/", "--json"]).exit_code == 0
    # Subtree refresh on /A_1 must NOT match /AX1 (SQL '_' wildcard must be escaped)!
    assert runner.invoke(app, ["index", "refresh", "/A_1", "--json"]).exit_code == 0

    idx = MetadataIndex("default")
    assert [i.name for i in idx.list_entries("/A_1", recursive=True)] == ["under.txt"]
    assert [i.name for i in idx.list_entries("/AX1", recursive=True)] == ["cross.txt"]
    # Verify secret URL token never appears anywhere inside index.db bytes!
    assert b"SECRET_SHOULD_NOT_BE_SAVED" not in idx.path.read_bytes()

    # Direct validation errors on list_dir & search
    import pytest

    from o2cloud.errors import UsageError

    with pytest.raises(UsageError):
        idx.list_dir("/", sort="bogus")
    with pytest.raises(UsageError):
        idx.list_dir("/", mediatype="bogus")
    with pytest.raises(UsageError):
        idx.list_dir("/", min_size=100, max_size=10)
    with pytest.raises(UsageError):
        idx.search("x", min_size=100, max_size=10)
