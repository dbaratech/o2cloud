"""Tests for P4.4 (labels, quota --counts, du) and P4.1/P4.3 CLI wiring."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.api.client import SapiClient
from o2cloud.api.labels import LabelsApi
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import UsageError
from o2cloud.secrets import SecretStore
from o2cloud.service import O2CloudService

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
ROOT_ID = 1

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _auth_store() -> SecretStore:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return store


def _service() -> O2CloudService:
    return O2CloudService(AppConfig(), _auth_store())


@respx.mock
def test_labels_api_paginates_and_guards_repeats() -> None:
    calls: list[dict[str, str]] = []

    def _post(request: httpx.Request) -> httpx.Response:
        calls.append(dict(request.url.params))
        offset = int(request.url.params.get("offset", "0"))
        if offset == 0:
            return _ok(
                {
                    "labels": [
                        {"id": 10, "name": "Summer", "count": 12},
                        {"id": 11, "name": "Family", "count": 5},
                    ],
                    "more": True,
                }
            )
        if offset == 2:
            # Repeat already-seen ids to exercise loop protection.
            return _ok(
                {
                    "labels": [
                        {"id": 12, "name": "Work", "count": 3},
                    ],
                    "more": True,
                }
            )
        return _ok({"labels": [{"id": 12, "name": "Work", "count": 3}], "more": True})

    respx.post(f"{SAPI}/label").mock(side_effect=_post)

    with SapiClient(AppConfig(), _auth_store()) as client:
        labels = LabelsApi(client).list(limit=2, shared_items=False)

    assert [lbl.id for lbl in labels] == ["10", "11", "12"]
    assert [lbl.name for lbl in labels] == ["Summer", "Family", "Work"]
    assert calls[0]["shared_items"] == "false"
    assert calls[1]["offset"] == "2"
    assert len(calls) == 3  # stopped cleanly when page 3 repeated id "12"


@respx.mock
def test_cli_labels_json() -> None:
    _auth_store()
    respx.post(f"{SAPI}/label").mock(
        return_value=_ok({"labels": [{"id": 7, "name": "Trips", "count": 9}], "more": False})
    )
    res = runner.invoke(app, ["labels", "--json"])
    assert res.exit_code == 0, res.stdout
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "labels"
    assert payload["data"][0]["id"] == "7"
    assert payload["data"][0]["name"] == "Trips"


@respx.mock
def test_cli_quota_counts_flag() -> None:
    _auth_store()
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"quota": 1000, "free": 600, "used": 400, "nolimit": False})
    )
    respx.get(f"{SAPI}/media/file").mock(return_value=_ok({"count": 10}))
    respx.get(f"{SAPI}/media/picture").mock(return_value=_ok({"count": 25}))
    respx.get(f"{SAPI}/media/video").mock(return_value=_ok({"count": 4}))
    respx.get(f"{SAPI}/media/audio").mock(return_value=_ok({"count": 1}))

    default_res = runner.invoke(app, ["quota", "--json"])
    assert default_res.exit_code == 0
    default_data = json.loads(default_res.stdout)["data"]
    assert "counts" not in default_data

    counts_res = runner.invoke(app, ["quota", "--counts", "--json"])
    assert counts_res.exit_code == 0, counts_res.stdout
    counts_data = json.loads(counts_res.stdout)["data"]
    assert counts_data["used"] == 400
    assert counts_data["counts"] == {
        "file": 10,
        "picture": 25,
        "video": 4,
        "audio": 1,
        "total": 40,
    }


@respx.mock
def test_du_service_and_cli_breakdown() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folders(request: httpx.Request) -> httpx.Response:
        pid = request.url.params.get("parentid")
        if pid == str(ROOT_ID):
            return _ok(
                {
                    "folders": [
                        {"id": 10, "name": "Photos", "parentid": ROOT_ID},
                        {"id": 20, "name": "Empty", "parentid": ROOT_ID},
                    ]
                }
            )
        if pid == "10":
            return _ok({"folders": [{"id": 11, "name": "2026", "parentid": 10}]})
        return _ok({"folders": []})

    def _media(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == str(ROOT_ID):
            return _ok({"media": [{"id": "f1", "mediatype": "file"}], "more": False})
        if fid == "10":
            return _ok({"media": [{"id": "p1", "mediatype": "picture"}], "more": False})
        if fid == "11":
            return _ok({"media": [{"id": "p2", "mediatype": "picture"}], "more": False})
        return _ok({"media": [], "more": False})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folders)
    respx.get(f"{SAPI}/media").mock(side_effect=_media)
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {"files": [{"id": "f1", "name": "root.txt", "size": 50, "mediatype": "file"}]}
        )
    )

    def _pics(request: httpx.Request) -> httpx.Response:
        ids = json.loads(request.content)["data"]["ids"]
        catalog = {
            "p1": {"id": "p1", "name": "a.jpg", "size": 200, "mediatype": "picture"},
            "p2": {"id": "p2", "name": "b.jpg", "size": 800, "mediatype": "picture"},
        }
        return _ok({"pictures": [catalog[i] for i in ids if i in catalog]})

    respx.post(f"{SAPI}/media/picture").mock(side_effect=_pics)

    svc = _service()
    with pytest.raises(UsageError):
        svc.du("/", max_depth=0)

    d1 = svc.du("/")
    assert d1.total_bytes == 1050
    assert d1.files == 3
    assert d1.folders == 3
    assert d1.by_type == {
        "file": {"count": 1, "bytes": 50},
        "picture": {"count": 2, "bytes": 1000},
    }
    assert d1.children == [
        {"path": "/Photos", "bytes": 1000, "files": 2},
        {"path": "/Empty", "bytes": 0, "files": 0},
    ]

    d2 = svc.du("/", max_depth=2)
    assert d2.children == [
        {"path": "/Photos", "bytes": 1000, "files": 2},
        {"path": "/Photos/2026", "bytes": 800, "files": 1},
        {"path": "/Empty", "bytes": 0, "files": 0},
    ]
    svc.close()

    res = runner.invoke(app, ["du", "/", "--max-depth", "2", "--json"])
    assert res.exit_code == 0, res.stdout
    payload = json.loads(res.stdout)
    assert payload["ok"] is True
    assert payload["command"] == "du"
    assert payload["data"]["total_bytes"] == 1050
    assert len(payload["data"]["children"]) == 3


@respx.mock
def test_cli_p4_flags_download_recursive_ls_tree_mkdir_search(tmp_path: Path) -> None:
    _auth_store()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folders": [{"id": 10, "name": "Docs", "parentid": ROOT_ID}]})
    )
    respx.post(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folder": {"id": 11, "name": "Sub", "parentid": 10}})
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "f1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "f1",
                        "name": "guide.pdf",
                        "size": 4,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=g1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=g1").mock(
        return_value=httpx.Response(200, content=b"DATA")
    )

    r_mkdir = runner.invoke(app, ["mkdir", "/Docs/Sub", "-p", "--json"])
    assert r_mkdir.exit_code == 0, r_mkdir.stdout

    r_ls = runner.invoke(
        app, ["ls", "/", "--sort", "name", "--reverse", "--type", "file", "--json"]
    )
    assert r_ls.exit_code == 0, r_ls.stdout
    assert [e["name"] for e in json.loads(r_ls.stdout)["data"]] == ["guide.pdf"]

    r_tree = runner.invoke(app, ["tree", "/", "-L", "1", "--json"])
    assert r_tree.exit_code == 0, r_tree.stdout

    r_search = runner.invoke(
        app, ["search", "*.pdf", "--in", "/Docs", "--type", "file", "--glob", "--json"]
    )
    assert r_search.exit_code == 0, r_search.stdout
    assert [e["name"] for e in json.loads(r_search.stdout)["data"]] == ["guide.pdf"]

    dl_dir = tmp_path / "out"
    dl_dir.mkdir()
    r_dl = runner.invoke(app, ["download", "/Docs", "--to", str(dl_dir), "-r", "--json"])
    assert r_dl.exit_code == 0, r_dl.stdout
    assert (dl_dir / "Docs" / "guide.pdf").read_bytes() == b"DATA"


@respx.mock
def test_concurrent_jobs_upload_download_and_sync(tmp_path: Path) -> None:
    from o2cloud.service import ConflictPolicy
    from o2cloud.sync import SyncDirection, SyncEngine, load_manifest, manifest_path

    # Build 3 local files to upload concurrently.
    src_dir = tmp_path / "up"
    src_dir.mkdir()
    files = []
    for idx in range(3):
        p = src_dir / f"f{idx}.txt"
        p.write_text(f"body-{idx}", encoding="utf-8")
        files.append(p)

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    counter = [0]

    def _upload(_request: httpx.Request) -> httpx.Response:
        counter[0] += 1
        return _ok({"success": True, "id": f"id-{counter[0]}", "etag": f"e-{counter[0]}"})

    respx.post("https://upload.cloud.o2online.es/sapi/upload").mock(side_effect=_upload)
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": []}))

    svc = _service()
    with pytest.raises(UsageError):
        svc.upload(files, "/", policy=ConflictPolicy.FAIL, jobs=0)
    with pytest.raises(UsageError):
        svc.upload(files, "/", policy=ConflictPolicy.FAIL, jobs=9)

    up_items = svc.upload(files, "/", policy=ConflictPolicy.FAIL, jobs=3)
    assert [it.status for it in up_items] == ["ok", "ok", "ok"]
    assert [Path(it.target).name for it in up_items] == ["f0.txt", "f1.txt", "f2.txt"]

    # Concurrent sync --up --jobs 3 preserves action order and commits all 3 to manifest.
    sync_dir = tmp_path / "sync_local"
    sync_dir.mkdir()
    for name in ("a.txt", "b.txt", "c.txt"):
        (sync_dir / name).write_text(name, encoding="utf-8")

    engine = SyncEngine(svc, profile="default")
    with pytest.raises(UsageError):
        engine.run(sync_dir, "/", direction=SyncDirection.UP, jobs=0)
    plan = engine.run(sync_dir, "/", direction=SyncDirection.UP, jobs=3)
    assert [a.path for a in plan.actions] == ["a.txt", "b.txt", "c.txt"]
    assert all(a.op == "upload" for a in plan.actions)
    manifest = load_manifest(manifest_path(sync_dir, "/", profile="default"))
    assert set(manifest.entries) == {"a.txt", "b.txt", "c.txt"}

    # Concurrent download --jobs 3 preserves order and writes all 3 files.
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "d0", "name": "d0.txt", "mediatype": "file"},
                    {"id": "d1", "name": "d1.txt", "mediatype": "file"},
                    {"id": "d2", "name": "d2.txt", "mediatype": "file"},
                ],
                "more": False,
            }
        )
    )

    def _detail(request: httpx.Request) -> httpx.Response:
        ids = json.loads(request.content)["data"]["ids"]
        return _ok(
            {
                "files": [
                    {
                        "id": i,
                        "name": f"{i}.txt",
                        "size": 2,
                        "mediatype": "file",
                        "url": f"/sapi/download/file?action=get&k={i}",
                    }
                    for i in ids
                ]
            }
        )

    respx.post(f"{SAPI}/media/file").mock(side_effect=_detail)
    for idx in range(3):
        respx.get(f"https://cloud.o2online.es/sapi/download/file?action=get&k=d{idx}").mock(
            return_value=httpx.Response(200, content=f"v{idx}".encode())
        )

    dl_out = tmp_path / "dl"
    dl_out.mkdir()
    dl_items = svc.download(
        ["/d0.txt", "/d1.txt", "/d2.txt"],
        dl_out,
        policy=ConflictPolicy.FAIL,
        jobs=3,
    )
    svc.close()
    assert [it.status for it in dl_items] == ["ok", "ok", "ok"]
    assert (dl_out / "d0.txt").read_bytes() == b"v0"
    assert (dl_out / "d1.txt").read_bytes() == b"v1"
    assert (dl_out / "d2.txt").read_bytes() == b"v2"
