"""Tests for P3.5: Rich stderr progress, large-file async uploads, and resumable downloads."""

from __future__ import annotations

import io
import json
from pathlib import Path

import httpx
import pytest
import respx
from rich.console import Console
from typer.testing import CliRunner

from o2cloud.api import client as client_mod
from o2cloud.api.client import SapiClient
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import NetworkError, QuotaError
from o2cloud.progress import TransferProgress, make_transfer_progress
from o2cloud.secrets import SecretStore
from o2cloud.state import AppState

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"
runner = CliRunner()


def _client() -> SapiClient:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return SapiClient(AppConfig(), store)


# --- TransferProgress & stream rule -----------------------------------------
def test_transfer_progress_disabled_under_json_or_quiet() -> None:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True)
    with make_transfer_progress(AppState(json=True), console=console) as prog:
        assert prog.enabled is False
        cb = prog.track("↑ a.txt", total=100)
        cb(50, 100)
        cb(100, 100)
    assert buf.getvalue() == ""

    with make_transfer_progress(AppState(quiet=True), console=console) as prog2:
        assert prog2.enabled is False
        prog2.track("↓ b.txt", total=10)(10, 10)
    assert buf.getvalue() == ""


def test_transfer_progress_renders_to_stderr_console_in_human_mode() -> None:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=True, width=80)
    with TransferProgress(enabled=True, console=console) as prog:
        cb = prog.track("↑ photo.jpg", total=100)
        cb(40, 100)
        cb(100, 100)
        cb(100, None)
    assert prog._progress is None  # stopped cleanly on exit


# --- Large-file & progress-tracked uploads ----------------------------------
@respx.mock
def test_upload_reports_byte_progress_and_sets_async_flag_for_large_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(client_mod, "ASYNC_UPLOAD_THRESHOLD_BYTES", 5)
    src = tmp_path / "big.bin"
    src.write_bytes(b"0123456789")  # 10 bytes > threshold (5)

    route = respx.post(UPLOAD).mock(
        return_value=httpx.Response(200, json={"success": True, "id": "u99", "etag": "e99"})
    )
    events: list[tuple[int, int | None]] = []
    with _client() as client:
        res = client.upload_save(src, on_progress=lambda done, total: events.append((done, total)))

    assert res["id"] == "u99"
    assert route.calls.last.request.url.params.get("acceptasynchronous") == "true"
    assert events[0] == (0, 10)
    assert events[-1] == (10, 10)


def test_upload_rejects_file_exceeding_max_size_before_network(tmp_path: Path) -> None:
    src = tmp_path / "huge.bin"
    src.write_bytes(b"1234567890")
    with _client() as client, pytest.raises(QuotaError) as exc:
        client.upload_save(src, max_size_bytes=5)
    assert exc.value.detail["size"] == 10
    assert exc.value.detail["max_size_bytes"] == 5


# --- Resumable streaming downloads (HTTP Range + If-Range + .part) ----------
@respx.mock
def test_resumable_download_continues_via_http_range_and_if_range(tmp_path: Path) -> None:
    dest = tmp_path / "movie.bin"
    part = tmp_path / ".movie.bin.o2cloud.part"
    part.write_bytes(b"hello ")  # 6 bytes already on disk from interrupted run

    dl_url = "https://cloud.o2online.es/sapi/download/file?action=get&k=ok"
    route = respx.get(dl_url).mock(
        return_value=httpx.Response(
            206,
            content=b"world!",
            headers={
                "content-length": "6",
                "content-range": "bytes 6-11/12",
            },
        )
    )

    events: list[tuple[int, int | None]] = []
    with _client() as client:
        total = client.stream_download_url(
            "/sapi/download/file?action=get&k=ok",
            dest,
            chunk_size=3,
            resume=True,
            etag='"etag-123"',
            on_progress=lambda done, tot: events.append((done, tot)),
        )

    assert total == 12
    assert dest.read_bytes() == b"hello world!"
    assert not part.exists()
    req_headers = {k.lower(): v for k, v in route.calls.last.request.headers.items()}
    assert req_headers["range"] == "bytes=6-"
    assert req_headers["if-range"] == '"etag-123"'
    assert events[0] == (6, 12)
    assert events[-1] == (12, 12)


@respx.mock
def test_resumable_download_restarts_cleanly_when_server_returns_200(tmp_path: Path) -> None:
    dest = tmp_path / "doc.bin"
    part = tmp_path / ".doc.bin.o2cloud.part"
    part.write_bytes(b"stale")

    dl_url = "https://cloud.o2online.es/sapi/download/file?action=get&k=full"
    respx.get(dl_url).mock(
        return_value=httpx.Response(
            200,
            content=b"fresh-content",
            headers={"content-length": "13"},
        )
    )
    with _client() as client:
        written = client.stream_download_url(
            "/sapi/download/file?action=get&k=full", dest, resume=True, etag="e2"
        )
    assert written == 13
    assert dest.read_bytes() == b"fresh-content"
    assert not part.exists()


@respx.mock
def test_resumable_download_handles_416_complete_and_stale_part(tmp_path: Path) -> None:
    # Case 1: 416 with Content-Range matching existing size -> already complete!
    dest1 = tmp_path / "done.bin"
    part1 = tmp_path / ".done.bin.o2cloud.part"
    part1.write_bytes(b"abcdef")
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=c1").mock(
        return_value=httpx.Response(416, headers={"content-range": "bytes */6"})
    )
    with _client() as client:
        n1 = client.stream_download_url("/sapi/download/file?action=get&k=c1", dest1, resume=True)
    assert n1 == 6
    assert dest1.read_bytes() == b"abcdef"
    assert not part1.exists()

    # Case 2: 416 with smaller remote file -> discard stale .part and download fresh.
    dest2 = tmp_path / "shrink.bin"
    part2 = tmp_path / ".shrink.bin.o2cloud.part"
    part2.write_bytes(b"0123456789")
    calls = [0]

    def _side_effect(_req: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] == 1:
            return httpx.Response(416, headers={"content-range": "bytes */3"})
        return httpx.Response(200, content=b"xyz", headers={"content-length": "3"})

    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=c2").mock(
        side_effect=_side_effect
    )
    with _client() as client:
        n2 = client.stream_download_url("/sapi/download/file?action=get&k=c2", dest2, resume=True)
    assert n2 == 3
    assert dest2.read_bytes() == b"xyz"
    assert calls[0] == 2


@respx.mock
def test_resumable_download_preserves_part_file_on_transport_error(tmp_path: Path) -> None:
    dest = tmp_path / "interrupted.bin"
    part = tmp_path / ".interrupted.bin.o2cloud.part"
    part.write_bytes(b"abc")
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=drop").mock(
        side_effect=httpx.ReadError("connection dropped")
    )
    with _client() as client, pytest.raises(NetworkError):
        client.stream_download_url("/sapi/download/file?action=get&k=drop", dest, resume=True)
    assert part.exists() and part.read_bytes() == b"abc"
    assert not dest.exists()


@respx.mock
def test_cli_download_resume_json_emits_clean_envelope(tmp_path: Path) -> None:
    SecretStore("default").set("token", TOKEN)
    part = tmp_path / ".note.txt.o2cloud.part"
    part.write_bytes(b"hi ")
    meta = tmp_path / ".note.txt.o2cloud.part.meta.json"
    meta.write_text(
        json.dumps(
            {
                "origin": "https://cloud.o2online.es",
                "item_id": "d1",
                "etag": "e8",
                "dest": str(tmp_path / "note.txt"),
                "expected_size": 8,
                "bytes_written": 3,
            }
        ),
        encoding="utf-8",
    )

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=httpx.Response(200, json={"data": {"folders": [{"id": 1, "name": "/"}]}})
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=httpx.Response(
            200,
            json={"data": {"media": [{"id": "d1", "name": "note.txt", "mediatype": "file"}]}},
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=httpx.Response(
            200,
            json={
                "data": {
                    "files": [
                        {
                            "id": "d1",
                            "name": "note.txt",
                            "size": 8,
                            "etag": "e8",
                            "mediatype": "file",
                            "url": "/sapi/download/file?action=get&k=r1",
                        }
                    ]
                }
            },
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=r1").mock(
        return_value=httpx.Response(
            206,
            content=b"there",
            headers={"content-length": "5", "content-range": "bytes 3-7/8"},
        )
    )

    result = runner.invoke(
        app, ["download", "/note.txt", "--to", str(tmp_path), "--resume", "--json"]
    )
    assert result.exit_code == 0
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert (tmp_path / "note.txt").read_bytes() == b"hi there"
