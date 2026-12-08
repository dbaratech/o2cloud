"""Tests for P7: transfer dry-run/exclude, parse_size + size filters, share/trash flags."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.cli import app
from o2cloud.errors import UsageError
from o2cloud.output import matches_size, parse_size
from o2cloud.secrets import SecretStore
from o2cloud.sync import Manifest, ManifestWriter, manifest_path

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"
ROOT_ID = 1

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _auth() -> SecretStore:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return store


def test_parse_size_and_matches_size() -> None:
    assert parse_size("0") == 0
    assert parse_size("512") == 512
    assert parse_size("512B") == 512
    assert parse_size("2K") == 2048
    assert parse_size("2KiB") == 2048
    assert parse_size("2KB") == 2000
    assert parse_size("1.5M") == int(1.5 * 1024 * 1024)
    assert parse_size("1MB") == 1_000_000
    assert parse_size("1G") == 1024**3
    assert parse_size("1GB") == 10**9
    assert parse_size("1T") == 1024**4
    assert parse_size("1TB") == 10**12

    for bad in ("", "abc", "-5M", "10XB", "1.2.3M"):
        with pytest.raises(UsageError):
            parse_size(bad)

    assert matches_size(None) is True
    assert matches_size(None, min_size=1) is False
    assert matches_size(100, min_size=100, max_size=200) is True
    assert matches_size(99, min_size=100) is False
    assert matches_size(201, max_size=200) is False


@respx.mock
def test_upload_dry_run_and_exclude_makes_zero_mutations(tmp_path: Path) -> None:
    _auth()
    src = tmp_path / "proj"
    (src / ".git").mkdir(parents=True)
    (src / "keep.txt").write_bytes(b"hello")
    (src / "skip.tmp").write_bytes(b"temp")
    (src / ".git" / "HEAD").write_bytes(b"ref")
    (src / ".keep.txt.o2cloud.part").write_bytes(b"partial")

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    folder_post = respx.post(f"{SAPI}/media/folder").mock(return_value=_ok({"folder": {"id": 9}}))
    upload_post = respx.post(UPLOAD).mock(return_value=_ok({"success": True, "id": "u1"}))

    res = runner.invoke(
        app,
        [
            "upload",
            str(src),
            "--to",
            "/",
            "-r",
            "--dry-run",
            "-x",
            "*.tmp",
            "-x",
            ".git",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.stdout
    data = json.loads(res.stdout)["data"]
    assert len(data) == 1
    assert data[0]["status"] == "ok"
    assert data[0]["detail"]["dry_run"] is True
    assert "would upload" in data[0]["message"]
    assert folder_post.call_count == 0
    assert upload_post.call_count == 0


@respx.mock
def test_download_dry_run_and_exclude_writes_nothing(tmp_path: Path) -> None:
    _auth()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folders(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("parentid") == "1":
            return _ok({"folders": [{"id": 10, "name": "Docs", "parentid": 1}]})
        return _ok({"folders": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folders)
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "1", "mediatype": "file"},
                    {"id": "2", "mediatype": "file"},
                ]
            }
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "1",
                        "name": "keep.pdf",
                        "size": 100,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=1",
                    },
                    {
                        "id": "2",
                        "name": "junk.tmp",
                        "size": 50,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=2",
                    },
                ]
            }
        )
    )
    dl_route = respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=1").mock(
        return_value=httpx.Response(200, content=b"PDF")
    )

    target_dir = tmp_path / "out_dry"
    res = runner.invoke(
        app,
        [
            "download",
            "/Docs",
            "--to",
            str(target_dir),
            "-r",
            "--dry-run",
            "-x",
            "*.tmp",
            "--json",
        ],
    )
    assert res.exit_code == 0, res.stdout
    data = json.loads(res.stdout)["data"]
    assert len(data) == 1
    assert data[0]["target"] == "/Docs/keep.pdf"
    assert data[0]["detail"]["dry_run"] is True
    assert not target_dir.exists()
    assert dl_route.call_count == 0


@respx.mock
def test_size_filters_on_ls_search_and_sync(tmp_path: Path) -> None:
    _auth()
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
                    {"id": "3", "mediatype": "file"},
                ]
            }
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {"id": "1", "name": "tiny.txt", "size": 100, "mediatype": "file"},
                    {"id": "2", "name": "mid.txt", "size": 2048, "mediatype": "file"},
                    {"id": "3", "name": "huge.bin", "size": 10 * 1024 * 1024, "mediatype": "file"},
                ]
            }
        )
    )

    # ls --min-size 1K --max-size 1M returns only mid.txt.
    r_ls = runner.invoke(app, ["ls", "/", "--min-size", "1K", "--max-size", "1M", "--json"])
    assert r_ls.exit_code == 0, r_ls.stdout
    assert [e["name"] for e in json.loads(r_ls.stdout)["data"]] == ["mid.txt"]

    # search "" --min-size 1M returns only huge.bin.
    r_search = runner.invoke(app, ["search", "", "--min-size", "1M", "--json"])
    assert r_search.exit_code == 0, r_search.stdout
    assert [e["name"] for e in json.loads(r_search.stdout)["data"]] == ["huge.bin"]

    # Invalid bounds (--min-size > --max-size) -> exit 1.
    r_bad = runner.invoke(app, ["ls", "/", "--min-size", "10M", "--max-size", "1M", "--json"])
    assert r_bad.exit_code == 1

    # sync --max-size 4K skips huge files AND does not delete previously baselined huge file.
    local = tmp_path / "sync_sz"
    local.mkdir()
    (local / "small_local.txt").write_bytes(b"x" * 500)
    (local / "huge.bin").write_bytes(b"y" * 10_000)

    mpath = manifest_path(local, "/", profile="default")
    ManifestWriter(mpath, Manifest()).commit(
        "huge.bin", local_sig="10000:1", remote_sig="size:10485760", remote_id="3"
    )

    r_sync = runner.invoke(
        app,
        [
            "sync",
            str(local),
            "/",
            "--two-way",
            "--delete",
            "--dry-run",
            "--max-size",
            "4K",
            "--json",
        ],
    )
    assert r_sync.exit_code == 0, r_sync.stdout
    actions = {a["path"]: a["op"] for a in json.loads(r_sync.stdout)["data"]["actions"]}
    assert "huge.bin" not in actions  # skipped cleanly, NOT deleted!
    assert actions["small_local.txt"] == "upload"
    assert actions["tiny.txt"] == "download"
    assert actions["mid.txt"] == "download"


@respx.mock
def test_share_description_type_and_trash_type_filters() -> None:
    _auth()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "42", "name": "doc.pdf", "mediatype": "file"}]})
    )
    media_set_post = respx.post(f"{SAPI}/media/set").mock(
        return_value=_ok({"id": "s1", "url": "https://cloud.o2online.es/s/1"})
    )
    media_set_get = respx.get(f"{SAPI}/media/set").mock(
        return_value=_ok({"links": [{"id": "s1", "url": "https://cloud.o2online.es/s/1"}]})
    )
    folder_link_post = respx.post(f"{SAPI}/link").mock(
        return_value=_ok(
            {"links": [{"id": "f1", "folderid": 10, "url": "https://cloud.o2online.es/l/1"}]}
        )
    )

    # share create --description sends description in payload.
    r_create = runner.invoke(app, ["share", "create", "/doc.pdf", "-d", "For client", "--json"])
    assert r_create.exit_code == 0, r_create.stdout
    body = json.loads(media_set_post.calls.last.request.content)
    assert body["data"]["set"]["description"] == "For client"

    # share list --type media skips /link; --type folder skips /media/set.
    r_media = runner.invoke(app, ["share", "list", "--type", "media", "--json"])
    assert r_media.exit_code == 0
    assert [x["id"] for x in json.loads(r_media.stdout)["data"]] == ["s1"]
    assert folder_link_post.call_count == 0

    calls_before = media_set_get.call_count
    r_folder = runner.invoke(app, ["share", "list", "--type", "folder", "--json"])
    assert r_folder.exit_code == 0
    assert [x["id"] for x in json.loads(r_folder.stdout)["data"]] == ["f1"]
    assert media_set_get.call_count == calls_before

    r_bad_share = runner.invoke(app, ["share", "list", "--type", "bogus", "--json"])
    assert r_bad_share.exit_code == 1

    # trash ls --type filters by mediatype.
    respx.post(f"{SAPI}/media/trash").mock(
        return_value=_ok(
            {
                "entries": [
                    {"id": "1", "type": "media", "mediatype": "file", "name": "a.txt"},
                    {"id": "2", "type": "folder", "name": "OldDir"},
                ]
            }
        )
    )
    r_tr = runner.invoke(app, ["trash", "ls", "--type", "folder", "--json"])
    assert r_tr.exit_code == 0, r_tr.stdout
    assert [e["id"] for e in json.loads(r_tr.stdout)["data"]] == ["2"]

    r_tr_bad = runner.invoke(app, ["trash", "ls", "--type", "invalid", "--json"])
    assert r_tr_bad.exit_code == 1
