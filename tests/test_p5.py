"""Tests for P5 features: cp -r, tree --type, cat, config profiles/unset, sync status/reset."""

from __future__ import annotations

import io
import json

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import ConflictError, UsageError
from o2cloud.secrets import SecretStore
from o2cloud.service import ConflictPolicy, O2CloudService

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
def test_cp_recursive_folder_and_guards() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    children: dict[str, list[dict]] = {
        str(ROOT_ID): [{"id": 10, "name": "Src", "parentid": ROOT_ID}],
        "10": [{"id": 11, "name": "Sub", "parentid": 10}],
    }
    next_id = [20]

    def _folder_list(request: httpx.Request) -> httpx.Response:
        pid = request.url.params.get("parentid", str(ROOT_ID))
        return _ok({"folders": children.get(pid, [])})

    def _folder_save(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)["data"]
        fid = next_id[0]
        next_id[0] += 1
        entry = {"id": fid, "name": body["name"], "parentid": body["parentid"]}
        children.setdefault(str(body["parentid"]), []).append(entry)
        return _ok({"folder": entry})

    def _media_list(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == "10":
            return _ok({"media": [{"id": "m1", "name": "a.txt", "mediatype": "file"}]})
        if fid == "11":
            return _ok({"media": [{"id": "m2", "name": "b.txt", "mediatype": "file"}]})
        return _ok({"media": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folder_list)
    respx.post(f"{SAPI}/media/folder").mock(side_effect=_folder_save)
    respx.get(f"{SAPI}/media").mock(side_effect=_media_list)
    copy_route = respx.post(f"{SAPI}/media/file").mock(return_value=_ok({"files": [{"id": "c1"}]}))

    svc = _service()
    # Root copy and folder copy without -r fail cleanly.
    with pytest.raises(UsageError):
        svc.copy("/", "/Dest", policy=ConflictPolicy.FAIL, recursive=True)
    with pytest.raises(UsageError):
        svc.copy("/Src", "/Dest", policy=ConflictPolicy.FAIL, recursive=False)
    # Copy into self fails cleanly.
    with pytest.raises(UsageError):
        svc.copy("/Src", "/Src/Nested", policy=ConflictPolicy.FAIL, recursive=True)

    # Recursive copy creates /Dest and /Dest/Sub and copies both files.
    assert svc.copy("/Src", "/Dest", policy=ConflictPolicy.FAIL, recursive=True) == "ok"
    copied_payloads = [
        json.loads(c.request.content)["data"]
        for c in copy_route.calls
        if c.request.url.params.get("action") == "copy"
    ]
    assert [p["id"] for p in copied_payloads] == ["m2", "m1"]
    assert [p["name"] for p in copied_payloads] == ["b.txt", "a.txt"]

    # Existing destination folder honours conflict policies.
    with pytest.raises(ConflictError):
        svc.copy("/Src", "/Dest", policy=ConflictPolicy.FAIL, recursive=True)
    assert svc.copy("/Src", "/Dest", policy=ConflictPolicy.SKIP, recursive=True) == "skipped"
    assert svc.copy("/Src", "/Dest", policy=ConflictPolicy.RENAME, recursive=True) == "ok"
    assert any(f["name"] == "Dest (1)" for f in children[str(ROOT_ID)])
    svc.close()


@respx.mock
def test_tree_type_filter_skips_media_for_folders() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folders(request: httpx.Request) -> httpx.Response:
        pid = request.url.params.get("parentid")
        if pid == str(ROOT_ID):
            return _ok({"folders": [{"id": 10, "name": "Photos", "parentid": ROOT_ID}]})
        return _ok({"folders": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folders)
    media_route = respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "f1", "name": "a.txt", "mediatype": "file"},
                    {"id": "p1", "name": "b.jpg", "mediatype": "picture"},
                ]
            }
        )
    )

    svc = _service()
    only_folders = svc.tree("/", detail=False, mediatype="folder")
    assert [e.path for e in only_folders] == ["/Photos"]
    assert media_route.call_count == 0

    only_pics = svc.tree("/", detail=False, mediatype="picture")
    assert [e.path for e in only_pics] == ["/Photos/b.jpg", "/b.jpg"]

    with pytest.raises(UsageError):
        svc.tree("/", mediatype="invalid")
    svc.close()


@respx.mock
def test_cat_streams_bytes_and_rejects_json_and_folders() -> None:
    _auth_store()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folders": [{"id": 10, "name": "Docs", "parentid": ROOT_ID}]})
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "f1", "name": "hello.txt", "mediatype": "file"}]})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "f1",
                        "name": "hello.txt",
                        "size": 11,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=cat1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=cat1").mock(
        return_value=httpx.Response(200, content=b"hello world")
    )

    # Service-level stream test.
    svc = _service()
    buf = io.BytesIO()
    n = svc.cat("/hello.txt", buf)
    assert n == 11
    assert buf.getvalue() == b"hello world"
    with pytest.raises(UsageError):
        svc.cat("/Docs", io.BytesIO())
    with pytest.raises(UsageError):
        svc.cat("/", io.BytesIO())
    svc.close()

    # CLI cat works without --json and refuses --json with exit 1.
    r_ok = runner.invoke(app, ["cat", "/hello.txt"])
    assert r_ok.exit_code == 0, r_ok.stdout
    assert r_ok.stdout == "hello world"

    r_json = runner.invoke(app, ["cat", "/hello.txt", "--json"])
    assert r_json.exit_code == 1
    assert json.loads(r_json.stdout)["error"]["code"] == "usage"


def test_config_unset_and_profiles_cli() -> None:
    # Set values on two profiles and verify listing + unset reversion.
    r1 = runner.invoke(app, ["config", "set", "request_rate_per_sec", "9.5", "--json"])
    assert r1.exit_code == 0
    r2 = runner.invoke(
        app, ["config", "set", "default_remote_root", "/Work", "--profile", "work", "--json"]
    )
    assert r2.exit_code == 0

    r_prof = runner.invoke(app, ["config", "profiles", "--profile", "work", "--json"])
    assert r_prof.exit_code == 0
    pdata = json.loads(r_prof.stdout)["data"]
    assert pdata["profiles"] == ["default", "work"]
    assert pdata["active"] == "work"

    r_unset = runner.invoke(app, ["config", "unset", "request_rate_per_sec", "--json"])
    assert r_unset.exit_code == 0
    assert json.loads(r_unset.stdout)["data"]["removed"] is True

    # Unsetting again reports removed=False cleanly.
    r_unset2 = runner.invoke(app, ["config", "unset", "request_rate_per_sec", "--json"])
    assert r_unset2.exit_code == 0
    assert json.loads(r_unset2.stdout)["data"]["removed"] is False

    # Unknown key -> UsageError (exit 1).
    r_bad = runner.invoke(app, ["config", "unset", "no_such_key", "--json"])
    assert r_bad.exit_code == 1

    # Reverted value is back to default 4.0.
    r_get = runner.invoke(app, ["config", "get", "request_rate_per_sec", "--json"])
    assert json.loads(r_get.stdout)["data"]["request_rate_per_sec"] == 4.0


def test_sync_status_and_reset_baseline_offline(tmp_path) -> None:
    from o2cloud.sync import Manifest, ManifestWriter, SyncLock, manifest_path

    local = tmp_path / "syncdir"
    local.mkdir()
    (local / "keep.txt").write_text("do not touch")

    # Fresh pair: not initialized (works with no credentials!).
    r0 = runner.invoke(app, ["sync", str(local), "/Backup", "--status", "--json"])
    assert r0.exit_code == 0, r0.stdout
    d0 = json.loads(r0.stdout)["data"]
    assert d0["initialized"] is False
    assert d0["entries"] == 0
    assert d0["locked"] is False

    # Populate a manifest and verify --status sees entries + tombstones.
    mpath = manifest_path(local, "/Backup", profile="default")
    writer = ManifestWriter(mpath, Manifest())
    writer.commit("a.txt", local_sig="1:1", remote_sig="etag:a", remote_id="1")
    writer.commit("gone.txt", local_sig=None, remote_sig=None)

    r1 = runner.invoke(app, ["sync", str(local), "/Backup", "--status", "--json"])
    assert r1.exit_code == 0
    d1 = json.loads(r1.stdout)["data"]
    assert d1["initialized"] is True
    assert d1["entries"] == 1
    assert d1["tombstones"] == 1

    # Mutually exclusive flags rejected.
    r_mut = runner.invoke(
        app, ["sync", str(local), "/Backup", "--status", "--reset-baseline", "--json"]
    )
    assert r_mut.exit_code == 1

    # Active lock blocks --reset-baseline cleanly.
    with SyncLock(mpath):
        r_locked = runner.invoke(app, ["sync", str(local), "/Backup", "--reset-baseline", "--json"])
        assert r_locked.exit_code == 1
        assert mpath.exists()

    # Reset removes manifest only; local file remains intact.
    r_reset = runner.invoke(app, ["sync", str(local), "/Backup", "--reset-baseline", "--json"])
    assert r_reset.exit_code == 0
    assert json.loads(r_reset.stdout)["data"]["removed"] is True
    assert not mpath.exists()
    assert (local / "keep.txt").read_text() == "do not touch"

    # Second reset is idempotent (removed=False).
    r_reset2 = runner.invoke(app, ["sync", str(local), "/Backup", "--reset-baseline", "--json"])
    assert r_reset2.exit_code == 0
    assert json.loads(r_reset2.stdout)["data"]["removed"] is False


@respx.mock
def test_stat_subfolder_enriches_date_and_parent_and_bare_id_lookup() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True, "date": 10}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok(
            {"folders": [{"id": 42, "name": "Photos", "parentid": ROOT_ID, "date": 1700000000000}]}
        )
    )
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    respx.post(f"{SAPI}/media/file").mock(return_value=_ok({"files": []}))
    respx.post(f"{SAPI}/media/picture").mock(
        return_value=_ok(
            {"pictures": [{"id": "999", "name": "nested.jpg", "size": 77, "mediatype": "picture"}]}
        )
    )

    svc = _service()
    folder_stat = svc.stat("/Photos")
    assert folder_stat.id == "42"
    assert folder_stat.mediatype == "folder"
    assert folder_stat.folder_id == str(ROOT_ID)
    assert folder_stat.date == 1700000000000

    # Bare numeric id fallback resolves nested picture across media types.
    nested = svc.stat("999")
    assert nested.id == "999"
    assert nested.name == "nested.jpg"
    assert nested.size == 77
    svc.close()


def test_human_formatters_for_stat_whoami_account_share_trash() -> None:
    from o2cloud import output

    buf = io.StringIO()
    output.emit_success(
        "stat",
        {
            "id": "5",
            "name": "report.pdf",
            "mediatype": "file",
            "size": 4096,
            "etag": "e5",
            "folder_id": "1",
            "date": 12345,
        },
        json_mode=False,
        out=buf,
    )
    s = buf.getvalue()
    assert "report.pdf" in s and "4.0 KiB" in s and "ETag:   e5" in s

    buf_w = io.StringIO()
    output.emit_success(
        "whoami",
        {"userid": "u1", "username": "alice", "email": "a@b.c"},
        json_mode=False,
        out=buf_w,
    )
    assert "alice" in buf_w.getvalue() and "a@b.c" in buf_w.getvalue()

    buf_a = io.StringIO()
    output.emit_success(
        "account",
        {
            "account": {"userid": "u1", "username": "alice"},
            "plans": [{"name": "O2", "quota": "10T"}],
        },
        json_mode=False,
        out=buf_a,
    )
    assert "O2 (10T)" in buf_a.getvalue()

    buf_sh_empty = io.StringIO()
    output.emit_success("share", [], json_mode=False, out=buf_sh_empty)
    assert buf_sh_empty.getvalue().strip() == "(no share links)"

    buf_sh = io.StringIO()
    output.emit_success(
        "share",
        [{"id": "s1", "kind": "folder", "name": "Photos", "url": "https://x/s1"}],
        json_mode=False,
        out=buf_sh,
    )
    assert "https://x/s1" in buf_sh.getvalue()

    buf_sh_one = io.StringIO()
    output.emit_success(
        "share",
        {"id": "s2", "kind": "media", "url": "https://x/s2"},
        json_mode=False,
        out=buf_sh_one,
    )
    assert "shared (media) id=s2" in buf_sh_one.getvalue()

    buf_tr_empty = io.StringIO()
    output.emit_success("trash", [], json_mode=False, out=buf_tr_empty)
    assert buf_tr_empty.getvalue().strip() == "(trash is empty)"

    buf_tr = io.StringIO()
    output.emit_success(
        "trash", [{"id": "t1", "mediatype": "file", "name": "old.txt"}], json_mode=False, out=buf_tr
    )
    assert "old.txt" in buf_tr.getvalue()


@respx.mock
def test_sync_delete_propagation_tombstones_and_download_traversal(tmp_path) -> None:
    from o2cloud.api.models import SyncAction
    from o2cloud.sync import (
        Manifest,
        ManifestWriter,
        SyncDirection,
        SyncEngine,
        load_manifest,
        local_signature,
        manifest_path,
    )

    local = tmp_path / "sync"
    local.mkdir()
    gone_remote = local / "gone_remote.txt"
    gone_remote.write_text("bye local")

    mpath = manifest_path(local, "/", profile="default")
    writer = ManifestWriter(mpath, Manifest())
    writer.commit(
        "gone_remote.txt",
        local_sig=local_signature(gone_remote),
        remote_sig="etag:r1",
        remote_id="r1",
    )
    writer.commit("gone_local.txt", local_sig="3:1", remote_sig="etag:r2", remote_id="r2")
    writer.commit("gone_both.txt", local_sig="3:1", remote_sig="etag:r3", remote_id="r3")

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {"media": [{"id": "r2", "name": "gone_local.txt", "etag": "r2", "mediatype": "file"}]}
        )
    )
    respx.post(f"{SAPI}/media/file").mock(return_value=_ok({"files": []}))

    svc = _service()
    engine = SyncEngine(svc, profile="default")
    plan = engine.run(local, "/", direction=SyncDirection.TWO_WAY, delete=True)

    ops = {a.path: a.op for a in plan.actions}
    assert ops == {
        "gone_both.txt": "noop",
        "gone_local.txt": "delete_remote",
        "gone_remote.txt": "delete_local",
    }
    assert not gone_remote.exists()
    m = load_manifest(mpath)
    assert m.entries == {}
    assert {"gone_both.txt", "gone_local.txt", "gone_remote.txt"} <= m.tombstones

    # Download traversal guard in SyncEngine._apply refuses escaping local_root.
    bad = engine._apply(
        SyncAction(op="download", path="../escape.txt", reason="new remote"),
        local,
        "/",
        {},
        {},
        {},
        writer,
    )
    assert bad.op == "failed" and "outside" in (bad.reason or "")
    svc.close()


@respx.mock
def test_concurrent_recursive_upload_and_download(tmp_path) -> None:
    src = tmp_path / "tree_up"
    (src / "sub").mkdir(parents=True)
    (src / "a.txt").write_text("A")
    (src / "sub" / "b.txt").write_text("B")

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    children: dict[str, list[dict]] = {str(ROOT_ID): []}
    next_id = [30]

    def _flist(request: httpx.Request) -> httpx.Response:
        return _ok({"folders": children.get(request.url.params.get("parentid", "1"), [])})

    def _fsave(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)["data"]
        fid = next_id[0]
        next_id[0] += 1
        entry = {"id": fid, "name": body["name"], "parentid": body["parentid"]}
        children.setdefault(str(body["parentid"]), []).append(entry)
        return _ok({"folder": entry})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_flist)
    respx.post(f"{SAPI}/media/folder").mock(side_effect=_fsave)
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    respx.post("https://upload.cloud.o2online.es/sapi/upload").mock(
        return_value=_ok({"success": True, "id": "u1", "etag": "e1"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": []}))

    svc = _service()
    up = svc.upload([src], "/", policy=ConflictPolicy.FAIL, recursive=True, jobs=2)
    assert [it.status for it in up] == ["ok", "ok"]

    # Concurrent recursive download of two files in /tree_up.
    root_child_id = str(children[str(ROOT_ID)][0]["id"])
    sub_child_id = str(children[root_child_id][0]["id"])

    def _mlist(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == root_child_id:
            return _ok({"media": [{"id": "m1", "mediatype": "file"}]})
        if fid == sub_child_id:
            return _ok({"media": [{"id": "m2", "mediatype": "file"}]})
        return _ok({"media": []})

    def _mdetail(request: httpx.Request) -> httpx.Response:
        ids = json.loads(request.content)["data"]["ids"]
        cat = {
            "m1": {
                "id": "m1",
                "name": "a.txt",
                "size": 1,
                "mediatype": "file",
                "url": "/sapi/download/file?action=get&k=a",
            },
            "m2": {
                "id": "m2",
                "name": "b.txt",
                "size": 1,
                "mediatype": "file",
                "url": "/sapi/download/file?action=get&k=b",
            },
        }
        return _ok({"files": [cat[i] for i in ids if i in cat]})

    respx.get(f"{SAPI}/media").mock(side_effect=_mlist)
    respx.post(f"{SAPI}/media/file").mock(side_effect=_mdetail)
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=a").mock(
        return_value=httpx.Response(200, content=b"A")
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=b").mock(
        return_value=httpx.Response(200, content=b"B")
    )

    dl_out = tmp_path / "tree_dl"
    dl = svc.download(["/tree_up"], dl_out, policy=ConflictPolicy.FAIL, recursive=True, jobs=2)
    svc.close()
    assert [it.status for it in dl] == ["ok", "ok"]
    assert (dl_out / "a.txt").read_bytes() == b"A"
    assert (dl_out / "sub" / "b.txt").read_bytes() == b"B"
