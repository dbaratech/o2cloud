"""Edge-case & coverage-hardening tests across API, service, sync, doctor, and output."""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud import output
from o2cloud.api.client import SapiClient
from o2cloud.api.folders import FoldersApi
from o2cloud.auth import browser
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import NetworkError, NotFoundError, O2CloudError, ServerError, UsageError
from o2cloud.secrets import SecretStore
from o2cloud.service import ConflictPolicy, O2CloudService
from o2cloud.session import SessionMetadata, save_session
from o2cloud.sync import (
    SyncDirection,
    SyncEngine,
    SyncLock,
    load_manifest,
    manifest_path,
)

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


def _service() -> O2CloudService:
    return O2CloudService(AppConfig(), _auth())


@respx.mock
def test_folders_api_flat_list_and_missing_root_error() -> None:
    respx.post(f"{SAPI}/media/folder").mock(
        return_value=_ok(
            {
                "folders": [
                    {"id": 1, "name": "/", "magic": True},
                    {"id": 2, "name": "Photos", "parentid": 1},
                ]
            }
        )
    )
    respx.get(f"{SAPI}/media/folder/root").mock(return_value=_ok({"folders": []}))

    with SapiClient(AppConfig(), _auth()) as client:
        api = FoldersApi(client)
        flat = api.list_all_flat()
        assert [f.name for f in flat] == ["/", "Photos"]
        with pytest.raises(ServerError):
            api.root()


def test_sync_lock_recovers_orphan_and_manifest_corrupt_json_quarantines(tmp_path: Path) -> None:
    mpath = manifest_path(tmp_path / "l", "/", profile="default")
    mpath.parent.mkdir(parents=True, exist_ok=True)
    mpath.write_text("{not valid json", encoding="utf-8")
    # P0-01: Corrupt manifest MUST NOT silently fall back to empty baseline.
    with pytest.raises(O2CloudError, match="corrupt or unreadable sync manifest") as exc_info:
        load_manifest(mpath)
    backup_path = exc_info.value.detail.get("backup")
    assert backup_path is not None and Path(str(backup_path)).exists()

    # Orphan unheld lockfile with non-numeric contents is recovered cleanly via kernel lock.
    lock = SyncLock(mpath)
    lock.lockfile.write_text("not-a-pid", encoding="utf-8")
    with lock:
        assert lock.lockfile.exists()
    assert not lock.lockfile.exists()


@respx.mock
def test_upload_releases_reserved_name_on_failure_and_empty_dir_dry_run(tmp_path: Path) -> None:
    f1 = tmp_path / "retry.txt"
    f1.write_text("abc")
    empty = tmp_path / "empty_dir"
    empty.mkdir()

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    calls = [0]

    def _upload_side_effect(_request: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] == 1:
            return httpx.Response(500, json={})
        return _ok({"success": True, "id": "u2", "etag": "e2"})

    respx.post(UPLOAD).mock(side_effect=_upload_side_effect)
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": []}))

    svc = _service()
    # Two identical targets in one batch: first fails (releases reservation), second succeeds!
    res = svc.upload([f1, f1], "/", policy=ConflictPolicy.FAIL)
    assert [it.status for it in res] == ["failed", "ok"]

    # Empty dir in --dry-run succeeds without creating remote folders.
    dry_empty = svc.upload([empty], "/", policy=ConflictPolicy.FAIL, recursive=True, dry_run=True)
    assert dry_empty[0].status == "ok"
    assert dry_empty[0].detail == {"dry_run": True}
    svc.close()


@respx.mock
def test_download_dry_run_single_file_conflict_and_empty_dir(tmp_path: Path) -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folders(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("parentid") == "1":
            return _ok({"folders": [{"id": 20, "name": "Empty", "parentid": 1}]})
        return _ok({"folders": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folders)

    def _media(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("folderid") == "1":
            return _ok({"media": [{"id": "d1", "name": "a.txt", "mediatype": "file"}]})
        return _ok({"media": []})

    respx.get(f"{SAPI}/media").mock(side_effect=_media)
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "d1",
                        "name": "a.txt",
                        "size": 10,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=a",
                    }
                ]
            }
        )
    )

    existing = tmp_path / "a.txt"
    existing.write_text("old")

    svc = _service()
    dry_conflict = svc.download(["/a.txt"], tmp_path, policy=ConflictPolicy.FAIL, dry_run=True)
    assert dry_conflict[0].status == "conflict"

    dry_skip = svc.download(["/a.txt"], tmp_path, policy=ConflictPolicy.SKIP, dry_run=True)
    assert dry_skip[0].status == "skipped"

    dry_rename = svc.download(["/a.txt"], tmp_path, policy=ConflictPolicy.RENAME, dry_run=True)
    assert dry_rename[0].status == "ok"
    assert dry_rename[0].detail is not None
    assert dry_rename[0].detail["path"].endswith("a (1).txt")
    assert not (tmp_path / "a (1).txt").exists()

    dry_empty = svc.download(
        ["/Empty"],
        tmp_path / "not_created",
        policy=ConflictPolicy.FAIL,
        recursive=True,
        dry_run=True,
    )
    assert dry_empty[0].status == "ok"
    assert not (tmp_path / "not_created").exists()
    svc.close()


@respx.mock
def test_verify_edge_cases_and_cat_transport_error(tmp_path: Path) -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folders": [{"id": 10, "name": "Dir", "parentid": 1}]})
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "1", "name": "nosize.txt", "mediatype": "file"},
                    {"id": "2", "name": "nourl.txt", "mediatype": "file"},
                    {"id": "3", "name": "drop.txt", "mediatype": "file"},
                ]
            }
        )
    )

    def _detail(request: httpx.Request) -> httpx.Response:
        ids = json.loads(request.content)["data"]["ids"]
        catalog = {
            "1": {"id": "1", "name": "nosize.txt", "mediatype": "file"},
            "2": {"id": "2", "name": "nourl.txt", "size": 5, "mediatype": "file"},
            "3": {
                "id": "3",
                "name": "drop.txt",
                "size": 5,
                "mediatype": "file",
                "url": "/sapi/download/file?action=get&k=drop",
            },
        }
        return _ok({"files": [catalog[i] for i in ids if i in catalog]})

    respx.post(f"{SAPI}/media/file").mock(side_effect=_detail)
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=drop").mock(
        side_effect=httpx.ReadError("boom")
    )

    svc = _service()
    # Missing local path -> NotFoundError.
    with pytest.raises(NotFoundError):
        svc.verify(tmp_path / "missing.txt", "/nosize.txt")

    f = tmp_path / "nosize.txt"
    f.write_text("hello")
    # File vs remote folder -> UsageError.
    with pytest.raises(UsageError):
        svc.verify(f, "/Dir")

    # Remote item without size -> unknown_size -> verified=False.
    rep = svc.verify(f, "/nosize.txt")
    assert rep["verified"] is False
    assert rep["unknown_size"] == ["nosize.txt"]

    # Missing URL on cat / download_url -> ServerError.
    with pytest.raises(ServerError):
        svc.cat("/nourl.txt", io.BytesIO())
    with pytest.raises(ServerError):
        svc.download_url("/nourl.txt")

    # Transport error in cat -> NetworkError.
    with pytest.raises(NetworkError):
        svc.cat("/drop.txt", io.BytesIO())

    # Invalid size bounds in SyncEngine.plan / run -> UsageError.
    engine = SyncEngine(svc, profile="default")
    with pytest.raises(UsageError):
        engine.plan(tmp_path, "/", direction=SyncDirection.UP, min_size=100, max_size=50)
    with pytest.raises(UsageError):
        engine.run(tmp_path, "/", direction=SyncDirection.UP, min_size=100, max_size=50)
    svc.close()


def test_doctor_base_url_mismatch_and_missing_validation_key(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(browser, "is_available", lambda: False)
    SecretStore("default", origin=AppConfig().base_url).set("cookie", "JSESSIONID=onlysession")
    save_session(SessionMetadata(profile="default", base_url="https://other.example.com"))

    res = runner.invoke(app, ["doctor", "--offline", "--json"])
    assert res.exit_code == 2
    by_target = {item["target"]: item for item in json.loads(res.stdout)["data"]}
    assert by_target["credentials"]["status"] == "failed"
    assert "validationKey" in by_target["credentials"]["message"]
    assert by_target["session_meta"]["status"] == "failed"
    assert "base_url" in by_target["session_meta"]["message"]


def test_human_output_sync_empty_and_summary_and_labels_empty() -> None:
    buf_sync_empty = io.StringIO()
    output.emit_success(
        "sync",
        {"direction": "two-way", "dry_run": False, "actions": [], "conflicts": 0, "failures": 0},
        json_mode=False,
        out=buf_sync_empty,
    )
    assert "already in sync" in buf_sync_empty.getvalue()

    buf_sync_warn = io.StringIO()
    output.emit_success(
        "sync",
        {
            "direction": "two-way",
            "dry_run": False,
            "actions": [{"op": "conflict", "path": "x.txt", "reason": "both modified"}],
            "conflicts": 1,
            "failures": 0,
        },
        json_mode=False,
        out=buf_sync_warn,
    )
    assert "Summary: 1 conflict(s), 0 failure(s)" in buf_sync_warn.getvalue()

    buf_lbl_empty = io.StringIO()
    output.emit_success("labels", [], json_mode=False, out=buf_lbl_empty)
    assert buf_lbl_empty.getvalue().strip() == "(no labels)"
