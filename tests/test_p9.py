"""Tests for P9: --bwlimit throttling, o2cloud dedupe, and o2cloud sync --watch."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.api.client import BandwidthLimiter, SapiClient
from o2cloud.cli import app
from o2cloud.commands import sync_cmd
from o2cloud.config import AppConfig
from o2cloud.secrets import SecretStore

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


def test_bandwidth_limiter_throttles_bytes_with_fake_clock() -> None:
    now = [0.0]
    sleeps: list[float] = []

    def _sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    lim = BandwidthLimiter(100_000, clock=lambda: now[0], sleep=_sleep)
    assert lim.bytes_per_sec == 100_000
    # First 100_000 bytes fit in initial burst capacity without sleeping.
    lim.consume(100_000)
    assert sleeps == []
    # Next 50_000 bytes require 0.5s pacing.
    lim.consume(50_000)
    assert len(sleeps) == 1 and pytest.approx(sleeps[0], rel=1e-3) == 0.5

    # Disabled limiter never sleeps.
    off = BandwidthLimiter(0, clock=lambda: now[0], sleep=_sleep)
    off.consume(1_000_000)
    assert len(sleeps) == 1


@respx.mock
def test_bwlimit_applies_on_streaming_upload_and_download(tmp_path: Path) -> None:
    now = [0.0]
    sleeps: list[float] = []

    def _sleep(dt: float) -> None:
        sleeps.append(dt)
        now[0] += dt

    big = tmp_path / "chunk.bin"
    big.write_bytes(b"x" * 150_000)
    respx.post(UPLOAD).mock(return_value=_ok({"success": True, "id": "u1", "etag": "e1"}))
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=b1").mock(
        return_value=httpx.Response(200, content=b"y" * 150_000)
    )

    with SapiClient(
        AppConfig(request_rate_per_sec=0.0),
        _auth(),
        bwlimit_bytes_per_sec=65_536,
        _clock=lambda: now[0],
        _sleep=_sleep,
    ) as client:
        client.upload_save(big)
        assert len(sleeps) >= 1
        up_sleeps = len(sleeps)
        dest = tmp_path / "out.bin"
        n = client.stream_download_url("/sapi/download/file?action=get&k=b1", dest)
        assert n == 150_000
        assert len(sleeps) > up_sleeps

    # CLI rejects --bwlimit 0.
    r_bad = runner.invoke(app, ["upload", str(big), "--bwlimit", "0", "--json"])
    assert r_bad.exit_code == 1


@respx.mock
def test_dedupe_audit_keep_policies_and_safe_trash() -> None:
    _auth()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folders": [{"id": 10, "name": "Backup", "parentid": ROOT_ID}]})
    )

    def _media(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == "1":
            return _ok(
                {
                    "media": [
                        {"id": "1", "mediatype": "file", "date": 100},
                        {"id": "2", "mediatype": "file", "date": 200},
                    ]
                }
            )
        if fid == "10":
            return _ok({"media": [{"id": "3", "mediatype": "file", "date": 300}]})
        return _ok({"media": []})

    respx.get(f"{SAPI}/media").mock(side_effect=_media)

    def _detail(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("action") == "delete":
            return _ok({"success": True})
        ids = json.loads(request.content)["data"]["ids"]
        catalog = {
            "1": {
                "id": "1",
                "name": "doc.pdf",
                "size": 500,
                "etag": "same-etag",
                "date": 100,
                "mediatype": "file",
                "url": "/sapi/download/file?action=get&k=dup1",
            },
            "2": {
                "id": "2",
                "name": "unique.txt",
                "size": 10,
                "etag": "uniq",
                "date": 200,
                "mediatype": "file",
                "url": "/sapi/download/file?action=get&k=uniq2",
            },
            "3": {
                "id": "3",
                "name": "doc-copy.pdf",
                "size": 500,
                "etag": "same-etag",
                "date": 300,
                "mediatype": "file",
                "url": "/sapi/download/file?action=get&k=dup3",
            },
        }
        return _ok({"files": [catalog[i] for i in ids if i in catalog]})

    file_post = respx.post(f"{SAPI}/media/file").mock(side_effect=_detail)
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=dup1").mock(
        return_value=httpx.Response(200, content=b"x" * 500)
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=dup3").mock(
        return_value=httpx.Response(200, content=b"x" * 500)
    )

    # Read-only audit by etag keeps oldest (id 1) and flags id 3.
    r_audit = runner.invoke(app, ["dedupe", "/", "--by", "etag", "--keep", "oldest", "--json"])
    assert r_audit.exit_code == 0, r_audit.stdout
    data = json.loads(r_audit.stdout)["data"]
    assert data["duplicate_groups"] == 1
    assert data["duplicate_files"] == 1
    assert data["wasted_bytes"] == 500
    assert data["groups"][0]["keep"]["id"] == "1"
    assert [d["id"] for d in data["groups"][0]["duplicates"]] == ["3"]

    # Human mode prints a readable table.
    r_human = runner.invoke(app, ["dedupe", "/", "--by", "size", "--keep", "newest"])
    assert r_human.exit_code == 0
    assert "reclaimable=500 B" in r_human.stdout

    # --trash-duplicates without --yes fails cleanly (exit 1).
    r_noyes = runner.invoke(app, ["dedupe", "/", "--trash-duplicates", "--json"])
    assert r_noyes.exit_code == 1

    # --trash-duplicates --dry-run previews without calling delete.
    r_dry = runner.invoke(app, ["dedupe", "/", "--trash-duplicates", "--dry-run", "--json"])
    assert r_dry.exit_code == 0
    assert json.loads(r_dry.stdout)["data"]["would_trash"] == 1

    # --trash-duplicates --yes soft-deletes ONLY id 3 (never keeper id 1).
    r_trash = runner.invoke(app, ["dedupe", "/", "--trash-duplicates", "--yes", "--json"])
    assert r_trash.exit_code == 0, r_trash.stdout
    assert json.loads(r_trash.stdout)["data"]["trashed"] == 1
    del_calls = [c for c in file_post.calls if c.request.url.params.get("action") == "delete"]
    assert len(del_calls) == 1
    assert del_calls[0].request.url.params.get("softdelete") == "true"
    assert json.loads(del_calls[0].request.content)["data"]["files"] == ["3"]


@respx.mock
def test_sync_watch_runs_bounded_cycles_and_stops_on_auth_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _auth()
    slept: list[float] = []
    monkeypatch.setattr(sync_cmd, "_watch_sleep", lambda s: slept.append(s))

    local = tmp_path / "watch"
    local.mkdir()

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    r_ok = runner.invoke(
        app,
        [
            "sync",
            str(local),
            "/",
            "--up",
            "--dry-run",
            "--watch",
            "--interval",
            "5",
            "--max-runs",
            "2",
            "--json",
        ],
    )
    assert r_ok.exit_code == 0, r_ok.stdout
    wdata = json.loads(r_ok.stdout)["data"]
    assert wdata["watch"] is True
    assert wdata["cycles"] == 2
    assert slept == [5.0]

    # Auth expiry stops immediately with exit 2.
    respx.get(f"{SAPI}/media/folder/root").mock(return_value=httpx.Response(401, json={}))
    r_auth = runner.invoke(
        app,
        ["sync", str(local), "/", "--watch", "--interval", "5", "--max-runs", "3", "--json"],
    )
    assert r_auth.exit_code == 2

    # Invalid flags rejected.
    assert runner.invoke(app, ["sync", str(local), "/", "--watch", "--status"]).exit_code == 1
    assert (
        runner.invoke(app, ["sync", str(local), "/", "--watch", "--interval", "0"]).exit_code == 1
    )
    assert (
        runner.invoke(app, ["sync", str(local), "/", "--watch", "--max-runs", "0"]).exit_code == 1
    )
