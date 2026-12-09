"""Tests for P6: tree/upload call optimization, login stdin/--verify, url, and verify."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import UsageError
from o2cloud.secrets import SecretStore, build_secret_store
from o2cloud.service import ConflictPolicy, O2CloudService

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"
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
def test_tree_avoids_redundant_root_rewalks() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folders(request: httpx.Request) -> httpx.Response:
        pid = request.url.params.get("parentid")
        if pid == "1":
            return _ok({"folders": [{"id": 10, "name": "A", "parentid": 1}]})
        if pid == "10":
            return _ok({"folders": [{"id": 20, "name": "B", "parentid": 10}]})
        if pid == "20":
            return _ok({"folders": [{"id": 30, "name": "C", "parentid": 20}]})
        return _ok({"folders": []})

    folder_route = respx.get(f"{SAPI}/media/folder").mock(side_effect=_folders)
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    svc = _service()
    entries = svc.tree("/", detail=False)
    svc.close()

    assert [e.path for e in entries] == ["/A", "/A/B", "/A/B/C"]
    # Exact O(N) calls: once per folder (1, 10, 20, 30) — never re-resolving /A/B from root!
    assert folder_route.call_count == 4


@respx.mock
def test_upload_caches_remote_names_and_handles_parallel_same_basename_rename(
    tmp_path: Path,
) -> None:
    d1 = tmp_path / "d1"
    d2 = tmp_path / "d2"
    d1.mkdir()
    d2.mkdir()
    f1 = d1 / "dup.txt"
    f2 = d2 / "dup.txt"
    f1.write_text("one")
    f2.write_text("two")

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    media_route = respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    uploaded_names: list[str] = []

    def _up(request: httpx.Request) -> httpx.Response:
        body = request.content.decode("utf-8", errors="ignore")
        for cand in ("dup (1).txt", "dup.txt"):
            if f'"{cand}"' in body:
                uploaded_names.append(cand)
                break
        return _ok({"success": True, "id": f"id-{len(uploaded_names)}", "etag": "e"})

    respx.post(UPLOAD).mock(side_effect=_up)
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": []}))

    svc = _service()
    items = svc.upload([f1, f2], "/", policy=ConflictPolicy.RENAME, jobs=2)
    assert [it.status for it in items] == ["ok", "ok"]
    assert media_route.call_count == 1  # single remote listing for the whole batch
    assert sorted(uploaded_names) == ["dup (1).txt", "dup.txt"]

    # FORCE skips GET /media completely.
    calls_before = media_route.call_count
    forced = svc.upload([f1], "/", policy=ConflictPolicy.FORCE)
    svc.close()
    assert forced[0].status == "ok"
    assert media_route.call_count == calls_before


@respx.mock
def test_login_import_cookie_from_stdin_and_verify() -> None:
    cookie_input = f"JSESSIONID=abc123; validationKey={TOKEN}\n"
    respx.get(f"{SAPI}/profile").mock(
        return_value=_ok({"userid": "u42", "username": "alice@example.com"})
    )

    res = runner.invoke(
        app,
        ["login", "--import-cookie", "-", "--verify", "--json"],
        input=cookie_input,
    )
    assert res.exit_code == 0, res.stdout
    data = json.loads(res.stdout)["data"]
    assert data["mode"] == "import-cookie"
    assert data["verified"] is True
    assert data["account_id"] == "u42"
    assert build_secret_store("default", AppConfig()).token == TOKEN

    # Empty stdin -> UsageError (exit 1).
    res_empty = runner.invoke(app, ["login", "--import-cookie", "-", "--json"], input="   \n")
    assert res_empty.exit_code == 1

    # Mutually exclusive flags -> exit 1.
    res_mut = runner.invoke(
        app,
        ["login", "--import-cookie", "a=1", "--import-token", TOKEN, "--json"],
    )
    assert res_mut.exit_code == 1

    # Failed --verify (HTTP 401) -> exit 2 (auth).
    respx.get(f"{SAPI}/profile").mock(return_value=httpx.Response(401, json={}))
    res_fail = runner.invoke(
        app,
        ["login", "--import-token", "-", "--verify", "--json"],
        input=TOKEN,
    )
    assert res_fail.exit_code == 2


@respx.mock
def test_url_command_human_json_and_folder_error() -> None:
    _auth_store()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folders": [{"id": 10, "name": "Docs", "parentid": ROOT_ID}]})
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "m1", "name": "clip.mp4", "mediatype": "video"}]})
    )
    respx.post(f"{SAPI}/media/video").mock(
        return_value=_ok(
            {
                "videos": [
                    {
                        "id": "m1",
                        "name": "clip.mp4",
                        "size": 100,
                        "mediatype": "video",
                        "url": "/sapi/download/file?action=get&k=sig123",
                    }
                ]
            }
        )
    )

    r_human = runner.invoke(app, ["url", "/clip.mp4"])
    assert r_human.exit_code == 0
    assert (
        r_human.stdout.strip() == "https://cloud.o2online.es/sapi/download/file?action=get&k=sig123"
    )

    r_json = runner.invoke(app, ["url", "/clip.mp4", "--json"])
    assert r_json.exit_code == 0
    jdata = json.loads(r_json.stdout)["data"]
    assert jdata["url"] == "https://cloud.o2online.es/sapi/download/file?action=get&k=sig123"
    assert jdata["size"] == 100

    # Folders are rejected cleanly with UsageError.
    svc = _service()
    with pytest.raises(UsageError):
        svc.download_url("/Docs")
    with pytest.raises(UsageError):
        svc.download_url("/")
    svc.close()


@respx.mock
def test_verify_file_and_directory_modes(tmp_path: Path) -> None:
    _auth_store()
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
                    {"id": "1", "name": "ok.txt", "size": 5, "mediatype": "file"},
                    {"id": "2", "name": "diff.txt", "size": 99, "mediatype": "file"},
                    {"id": "3", "name": "only_remote.txt", "size": 3, "mediatype": "file"},
                ]
            }
        )
    )

    # Single-file match -> exit 0.
    local_ok = tmp_path / "ok.txt"
    local_ok.write_bytes(b"12345")
    r_ok = runner.invoke(app, ["verify", str(local_ok), "/ok.txt", "--json"])
    assert r_ok.exit_code == 0, r_ok.stdout
    assert json.loads(r_ok.stdout)["data"]["verified"] is True

    # Single-file mismatch -> exit 4.
    local_bad = tmp_path / "diff.txt"
    local_bad.write_bytes(b"short")
    r_diff = runner.invoke(app, ["verify", str(local_bad), "/diff.txt", "--json"])
    assert r_diff.exit_code == 4
    err = json.loads(r_diff.stdout)["error"]
    assert err["code"] == "conflict"
    assert err["detail"]["size_mismatch"][0]["remote_size"] == 99

    # Directory verification detects mismatch, missing_remote, missing_local.
    vdir = tmp_path / "dir"
    vdir.mkdir()
    (vdir / "ok.txt").write_bytes(b"12345")
    (vdir / "diff.txt").write_bytes(b"x")
    (vdir / "only_local.txt").write_bytes(b"y")
    (vdir / ".ok.txt.o2cloud.part").write_bytes(b"ignored temp")

    r_dir_human = runner.invoke(app, ["verify", str(vdir), "/"])
    assert r_dir_human.exit_code == 4
    assert "size_mismatch" in r_dir_human.stdout
    assert "missing_remote" in r_dir_human.stdout
    assert "missing_local" in r_dir_human.stdout

    # Excluding the differing files makes verify succeed (exit 0).
    r_dir_excl = runner.invoke(
        app,
        [
            "verify",
            str(vdir),
            "/",
            "-x",
            "diff.txt",
            "-x",
            "only_*",
            "--json",
        ],
    )
    assert r_dir_excl.exit_code == 0, r_dir_excl.stdout
    assert json.loads(r_dir_excl.stdout)["data"]["matched"] == 1
