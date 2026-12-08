"""Regression tests for P0-03 & P0-04: verifiable resumable transfers, concurrent
destination reservation, upload validation states, content verify, dedupe proof,
and permanent-delete confirmation."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.api.client import MAX_UPLOAD_SIZE_BYTES, SapiClient
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import NetworkError
from o2cloud.secrets import SecretStore
from o2cloud.service import ConflictPolicy, O2CloudService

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


def _client() -> SapiClient:
    return SapiClient(AppConfig(request_rate_per_sec=0.0), _auth())


# --- P0-03: Resumable download identity, Content-Range, ETag, and 416 guards ---
@respx.mock
def test_p0_03_resumable_download_identity_meta_wrong_range_etag_and_416(tmp_path: Path) -> None:
    dest = tmp_path / "report.bin"
    dest.write_bytes(b"original-must-survive-failure")
    part = tmp_path / ".report.bin.o2cloud.part"
    meta = tmp_path / ".report.bin.o2cloud.part.meta.json"

    # Case 1: Stale .part from a DIFFERENT item_id is discarded & downloaded fresh (no corruption).
    part.write_bytes(b"WRONG")
    meta.write_text(
        json.dumps(
            {
                "origin": "https://cloud.o2online.es",
                "item_id": "other-item",
                "etag": "e-old",
                "expected_size": 10,
                "bytes_written": 5,
            }
        ),
        encoding="utf-8",
    )
    url = "https://cloud.o2online.es/sapi/download/file?action=get&k=id1"
    route = respx.get(url).mock(
        return_value=httpx.Response(
            200,
            content=b"0123456789",
            headers={"content-length": "10", "etag": '"e-new"'},
        )
    )
    with _client() as c:
        n = c.stream_download_url(
            "/sapi/download/file?action=get&k=id1",
            dest,
            resume=True,
            item_id="item-1",
            etag="e-new",
            expected_size=10,
        )
    assert n == 10
    assert dest.read_bytes() == b"0123456789"
    assert not part.exists() and not meta.exists()
    # Must NOT have sent Range because stale item_id was discarded before request!
    assert "range" not in {k.lower() for k in route.calls.last.request.headers}

    # Case 2: Wrong Content-Range offset on 206 triggers bounded clean restart -> exact bytes.
    part.write_bytes(b"01234")
    meta.write_text(
        json.dumps(
            {
                "origin": "https://cloud.o2online.es",
                "item_id": "item-2",
                "etag": "e2",
                "expected_size": 10,
                "bytes_written": 5,
            }
        ),
        encoding="utf-8",
    )
    calls = [0]

    def _bad_range_then_full(_req: httpx.Request) -> httpx.Response:
        calls[0] += 1
        if calls[0] == 1:
            return httpx.Response(
                206,
                content=b"56789",
                headers={"content-length": "5", "content-range": "bytes 0-4/10", "etag": '"e2"'},
            )
        return httpx.Response(
            200,
            content=b"abcdefghij",
            headers={"content-length": "10", "etag": '"e2"'},
        )

    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=id2").mock(
        side_effect=_bad_range_then_full
    )
    with _client() as c:
        n2 = c.stream_download_url(
            "/sapi/download/file?action=get&k=id2",
            dest,
            resume=True,
            item_id="item-2",
            etag="e2",
            expected_size=10,
        )
    assert n2 == 10 and calls[0] == 2
    assert dest.read_bytes() == b"abcdefghij"

    # Case 3: 416 with matching byte count on an ORPHAN .part (no meta) does NOT blindly publish!
    dest.write_bytes(b"keep-me-safe")
    part.write_bytes(b"CORRUPT_6B")
    calls3 = [0]

    def _416_then_fresh(_req: httpx.Request) -> httpx.Response:
        calls3[0] += 1
        if calls3[0] == 1 and "range" in {k.lower() for k in _req.headers}:
            return httpx.Response(416, headers={"content-range": "bytes */10"})
        return httpx.Response(
            200,
            content=b"TRUE_BYTES",
            headers={"content-length": "10", "etag": '"e3"'},
        )

    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=id3").mock(
        side_effect=_416_then_fresh
    )
    with _client() as c:
        n3 = c.stream_download_url(
            "/sapi/download/file?action=get&k=id3",
            dest,
            resume=True,
            item_id="item-3",
            etag="e3",
            expected_size=10,
        )
    assert n3 == 10
    assert dest.read_bytes() == b"TRUE_BYTES"

    # Case 4: Truncated download raises NetworkError and preserves original dest intact!
    dest.write_bytes(b"preexisting-good-copy")
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=trunc").mock(
        return_value=httpx.Response(
            200,
            content=b"short",
            headers={"content-length": "20"},
        )
    )
    with _client() as c, pytest.raises(NetworkError, match="incomplete download"):
        c.stream_download_url(
            "/sapi/download/file?action=get&k=trunc",
            dest,
            resume=True,
            item_id="item-4",
            expected_size=20,
        )
    assert dest.read_bytes() == b"preexisting-good-copy"


# --- P0-03: Concurrent homonymous downloads & upload validation states ------
@respx.mock
def test_p0_03_concurrent_homonymous_downloads_preview_matches_execution(tmp_path: Path) -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        side_effect=lambda req: (
            _ok(
                {
                    "folders": [
                        {"id": 10, "name": "A", "parentid": 1},
                        {"id": 20, "name": "B", "parentid": 1},
                    ]
                }
            )
            if req.url.params.get("parentid") == "1"
            else _ok({"folders": []})
        )
    )
    respx.get(f"{SAPI}/media").mock(
        side_effect=lambda req: _ok(
            {
                "media": [
                    {
                        "id": "mA" if req.url.params.get("folderid") == "10" else "mB",
                        "mediatype": "file",
                    }
                ]
            }
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        side_effect=lambda req: _ok(
            {
                "files": [
                    {
                        "id": "mA",
                        "name": "same.txt",
                        "size": 4,
                        "etag": "eA",
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=kA",
                    }
                    if "mA" in req.content.decode()
                    else {
                        "id": "mB",
                        "name": "same.txt",
                        "size": 4,
                        "etag": "eB",
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=kB",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=kA").mock(
        return_value=httpx.Response(200, content=b"AAAA", headers={"content-length": "4"})
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=kB").mock(
        return_value=httpx.Response(200, content=b"BBBB", headers={"content-length": "4"})
    )

    svc = _service()
    # Preview with RENAME predicts distinct paths same.txt and same (1).txt.
    preview = svc.download(
        ["/A/same.txt", "/B/same.txt"],
        tmp_path,
        policy=ConflictPolicy.RENAME,
        dry_run=True,
    )
    preview_paths = {Path(str(it.detail["path"])).name for it in preview}
    assert preview_paths == {"same.txt", "same (1).txt"}

    # Concurrent execution (--jobs 2) writes BOTH distinct files without overwriting either!
    real = svc.download(
        ["/A/same.txt", "/B/same.txt"],
        tmp_path,
        policy=ConflictPolicy.RENAME,
        jobs=2,
    )
    svc.close()
    assert all(it.status == "ok" for it in real)
    written_contents = {
        (tmp_path / "same.txt").read_bytes(),
        (tmp_path / "same (1).txt").read_bytes(),
    }
    assert written_contents == {b"AAAA", b"BBBB"}


@respx.mock
def test_p0_03_upload_validation_states_and_4gib_dry_run_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    sample = tmp_path / "f.bin"
    sample.write_bytes(b"payload")

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    # 1. Server validation rejects upload -> BatchItem MUST fail (never ok!).
    respx.post(UPLOAD).mock(
        return_value=httpx.Response(200, json={"success": True, "id": "u-rej", "etag": "e1"})
    )
    respx.post(f"{SAPI}/media").mock(
        return_value=_ok({"ids": [{"id": "u-rej", "status": "REJECTED"}]})
    )
    svc = _service()
    res_rej = svc.upload([sample], "/", policy=ConflictPolicy.FORCE)
    assert res_rej[0].status == "failed"
    assert res_rej[0].detail is not None and res_rej[0].detail["id"] == "u-rej"

    # 2. Server validation pending -> preserves id & surfaces validation_state="validation_pending".
    respx.post(f"{SAPI}/media").mock(
        return_value=_ok({"ids": [{"id": "u-rej", "status": "PENDING"}]})
    )
    res_pend = svc.upload([sample], "/", policy=ConflictPolicy.FORCE)
    assert res_pend[0].status == "ok"
    assert res_pend[0].detail is not None
    assert res_pend[0].detail["validation_state"] == "validation_pending"
    assert res_pend[0].detail["id"] == "u-rej"

    # 3. Validation check transport error -> validation_state="unknown" & preserves id!
    respx.post(f"{SAPI}/media").mock(return_value=httpx.Response(500, json={}))
    res_unk = svc.upload([sample], "/", policy=ConflictPolicy.FORCE)
    assert res_unk[0].status == "ok"
    assert res_unk[0].detail is not None
    assert res_unk[0].detail["validation_state"] == "unknown"
    assert res_unk[0].detail["id"] == "u-rej"

    # 4. Dry-run preview catches >4 GiB single-file limit (QuotaError)!
    import stat as stat_mod

    real_stat = Path.stat

    class _HugeStat:
        st_size = MAX_UPLOAD_SIZE_BYTES + 1
        st_mode = stat_mod.S_IFREG | 0o644

    monkeypatch.setattr(
        Path, "stat", lambda self, *a, **kw: _HugeStat() if self == sample else real_stat(self)
    )
    res_big = svc.upload([sample], "/", policy=ConflictPolicy.FORCE, dry_run=True)
    svc.close()
    assert res_big[0].status == "failed" and res_big[0].code == "quota"


# --- P0-04: verify --verify-content, dedupe content proof, rm --permanent ---
@respx.mock
def test_p0_04_verify_metadata_vs_content_sha256_catches_same_size_diff(tmp_path: Path) -> None:
    _auth()
    f = tmp_path / "doc.txt"
    f.write_bytes(b"12345")

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "v1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "v1",
                        "name": "doc.txt",
                        "size": 5,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=v1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=v1").mock(
        return_value=httpx.Response(200, content=b"ABCDE")
    )

    # Default metadata-only mode reports verification_mode="metadata_only".
    r_meta = runner.invoke(app, ["verify", str(f), "/doc.txt", "--json"])
    assert r_meta.exit_code == 0
    d_meta = json.loads(r_meta.stdout)["data"]
    assert d_meta["verification_mode"] == "metadata_only"
    assert d_meta["metadata_matched"] == 1 and d_meta["content_verified"] == 0

    # Content mode catches same-size different-bytes -> exit 4 + content_mismatch!
    r_cnt = runner.invoke(app, ["verify", str(f), "/doc.txt", "--verify-content", "--json"])
    assert r_cnt.exit_code == 4
    detail = json.loads(r_cnt.stdout)["error"]["detail"]
    assert detail["verification_mode"] == "content_sha256"
    assert len(detail["content_mismatch"]) == 1


@respx.mock
def test_p0_04_dedupe_blocks_different_bytes_changed_candidate_and_surfaces_partial_failures() -> (
    None
):
    _auth()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "1", "mediatype": "file", "date": 100},
                    {"id": "2", "mediatype": "file", "date": 200},
                ]
            }
        )
    )
    deleted_ids: list[str] = []

    def _file_post(req: httpx.Request) -> httpx.Response:
        if req.url.params.get("action") == "delete":
            ids = json.loads(req.content)["data"]["files"]
            deleted_ids.extend(ids)
            return httpx.Response(500, json={"error": {"code": "ERR", "message": "boom"}})
        ids = json.loads(req.content)["data"]["ids"]
        cat = {
            "1": {
                "id": "1",
                "name": "same.txt",
                "size": 5,
                "etag": "e1",
                "date": 100,
                "mediatype": "file",
                "url": "/sapi/download/file?action=get&k=f1",
            },
            "2": {
                "id": "2",
                "name": "same-copy.txt",
                "size": 5,
                "etag": "e2",
                "date": 200,
                "mediatype": "file",
                "url": "/sapi/download/file?action=get&k=f2",
            },
        }
        return _ok({"files": [cat[i] for i in ids if i in cat]})

    respx.post(f"{SAPI}/media/file").mock(side_effect=_file_post)
    # Same size (5 bytes), DIFFERENT content -> MUST be blocked, NEVER trashed!
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=f1").mock(
        return_value=httpx.Response(200, content=b"11111")
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=f2").mock(
        return_value=httpx.Response(200, content=b"22222")
    )

    r_block = runner.invoke(
        app, ["dedupe", "/", "--by", "size", "--trash-duplicates", "--yes", "--json"]
    )
    assert r_block.exit_code == 4
    err_detail = json.loads(r_block.stdout)["error"]["detail"]
    assert err_detail["trashed"] == 0
    assert err_detail["blocked"][0]["code"] == "content_mismatch"
    assert deleted_ids == []

    # Matching content, but delete returns 500 -> MUST exit 8 (PartialBatchError), NEVER ok=True!
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=f2").mock(
        return_value=httpx.Response(200, content=b"11111")
    )
    r_fail = runner.invoke(
        app, ["dedupe", "/", "--by", "size", "--trash-duplicates", "--yes", "--json"]
    )
    assert r_fail.exit_code == 8
    fail_env = json.loads(r_fail.stdout)
    assert fail_env["ok"] is False
    assert fail_env["error"]["detail"]["failed"][0]["id"] == "2"

    # Mismatched --plan-id is rejected with ConflictError (exit 4) before touching anything.
    r_plan = runner.invoke(
        app,
        [
            "dedupe",
            "/",
            "--by",
            "size",
            "--plan-id",
            "wrongplan123",
            "--trash-duplicates",
            "--yes",
            "--json",
        ],
    )
    assert r_plan.exit_code == 4


@respx.mock
def test_p0_04_rm_permanent_requires_explicit_yes_confirmation() -> None:
    _auth()
    r_refuse = runner.invoke(app, ["rm", "/file.txt", "--permanent", "--json"])
    assert r_refuse.exit_code == 1
    assert "pass --yes" in json.loads(r_refuse.stdout)["error"]["message"]

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "9", "name": "file.txt", "mediatype": "file"}]})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok({"files": [{"id": "9", "name": "file.txt", "mediatype": "file"}]})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"success": True}))

    r_ok = runner.invoke(app, ["rm", "/file.txt", "--permanent", "--yes", "--json"])
    assert r_ok.exit_code == 0
    d = json.loads(r_ok.stdout)["data"]
    assert d["permanent"] is True and d["recoverable"] is False
