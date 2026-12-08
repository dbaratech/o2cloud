"""Regression tests for P0-01 & P0-02: sync locking, generations, root/manifest guards,
incomplete inventories, content equivalence, and edit-vs-delete safety."""

from __future__ import annotations

import json
import subprocess
import sys
import threading
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud import sync as sync_mod
from o2cloud.api.models import MediaItem
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import ConflictError, O2CloudError
from o2cloud.secrets import SecretStore
from o2cloud.service import O2CloudService
from o2cloud.sync import (
    BaselineEntry,
    ConflictResolution,
    Manifest,
    ManifestWriter,
    SyncDirection,
    SyncEngine,
    SyncLock,
    diff,
    load_manifest,
    local_signature,
    manifest_path,
    remote_signature,
)

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _service() -> O2CloudService:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return O2CloudService(AppConfig(), store)


def _mock_root(children: list[dict] | None = None) -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": 1, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": children or []}))


# --- P0-01: Concurrent runs never apply the same generation ----------------
@respx.mock
def test_p0_01_concurrent_sync_locked_before_baseline_and_distinct_generations(
    tmp_path: Path,
) -> None:
    local = tmp_path / "sync_concurrent"
    local.mkdir()
    (local / "a.txt").write_text("hello")

    entered_scan = threading.Event()
    release_scan = threading.Event()
    scan_calls = [0]

    _mock_root([])

    def _media_get(_req: httpx.Request) -> httpx.Response:
        scan_calls[0] += 1
        if scan_calls[0] == 1:
            entered_scan.set()
            assert release_scan.wait(timeout=5.0)
            return _ok({"media": [], "more": False})
        return _ok({"media": [{"id": "u1", "mediatype": "file"}], "more": False})

    respx.get(f"{SAPI}/media").mock(side_effect=_media_get)
    respx.post(UPLOAD).mock(
        return_value=httpx.Response(200, json={"success": True, "id": "u1", "etag": "e1"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": [{"id": "u1", "status": "U"}]}))
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {"files": [{"id": "u1", "name": "a.txt", "size": 5, "etag": "e1", "mediatype": "file"}]}
        )
    )

    first_result: dict[str, object] = {}

    def _run_first() -> None:
        svc1 = _service()
        try:
            plan1 = SyncEngine(svc1, profile="default").run(
                local, "/", direction=SyncDirection.TWO_WAY
            )
            first_result["plan"] = plan1
        finally:
            svc1.close()

    t1 = threading.Thread(target=_run_first)
    t1.start()
    assert entered_scan.wait(timeout=5.0)

    # Second concurrent sync MUST fail immediately BEFORE reading baseline or scanning remote!
    svc2 = _service()
    try:
        with pytest.raises(O2CloudError, match="already running"):
            SyncEngine(svc2, profile="default").run(local, "/", direction=SyncDirection.TWO_WAY)
    finally:
        svc2.close()
    assert scan_calls[0] == 1  # Second run NEVER reached remote scan!

    release_scan.set()
    t1.join(timeout=5.0)
    plan1 = first_result["plan"]
    assert plan1.generation == 1  # type: ignore[attr-defined]

    # Subsequent run observes generation 1 (never re-applies generation 0) and is noop.
    svc3 = _service()
    try:
        plan2 = SyncEngine(svc3, profile="default").run(local, "/", direction=SyncDirection.TWO_WAY)
    finally:
        svc3.close()
    assert plan2.generation == 1
    assert {a.path: a.op for a in plan2.actions} == {"a.txt": "noop"}


def test_p0_01_cross_process_kernel_lock_and_crash_recovery(tmp_path: Path) -> None:
    mpath = tmp_path / "pair.manifest.json"
    ready_file = tmp_path / "ready"
    script = (
        "import sys, time; from pathlib import Path; "
        "from o2cloud.sync import SyncLock; "
        f"mpath = Path({str(mpath)!r}); "
        f"ready = Path({str(ready_file)!r}); "
        "lock = SyncLock(mpath); lock.__enter__(); "
        "ready.write_text('locked'); "
        "time.sleep(30)"
    )
    proc = subprocess.Popen([sys.executable, "-c", script])
    try:
        # Wait until child holds the kernel lock.
        for _ in range(100):
            if ready_file.exists():
                break
            import time

            time.sleep(0.05)
        assert ready_file.exists()

        # Parent MUST be rejected by kernel advisory lock.
        with pytest.raises(O2CloudError, match="already running"), SyncLock(mpath):
            pass
    finally:
        # Simulate abrupt crash (SIGKILL) leaving lockfile on disk.
        proc.kill()
        proc.wait(timeout=5)

    # Lockfile still exists on disk, yet SyncLock recovers IMMEDIATELY without os.kill!
    lock = SyncLock(mpath)
    assert lock.lockfile.exists()
    with lock:
        assert lock.lockfile.exists()
    assert not lock.lockfile.exists()


# --- P0-01: Unmounted volume, missing/file root, corrupt manifest, v1 migration ---
@respx.mock
def test_p0_01_unmounted_drive_file_root_and_corrupt_manifest_block_all_deletes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    local = tmp_path / "mounted_drive"
    local.mkdir()
    f = local / "precious.txt"
    f.write_text("do not lose")

    # Seed baseline with precious.txt and recorded local_device_id.
    mpath = manifest_path(local, "/", profile="default")
    m = Manifest(local_device_id=sync_mod._get_device_id(local))
    ManifestWriter(mpath, m).commit(
        "precious.txt", local_sig=local_signature(f), remote_sig="etag:p1", remote_id="p1"
    )

    delete_route = respx.post(f"{SAPI}/media/file").mock(return_value=_ok({"files": []}))
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "p1", "mediatype": "file"}], "more": False})
    )

    # Case 1: Volume unmounted (directory disappeared) -> zero remote deletes!
    f.unlink()
    local.rmdir()
    r_missing = runner.invoke(app, ["sync", str(local), "/", "--two-way", "--delete", "--json"])
    assert r_missing.exit_code != 0
    assert "does not exist" in json.loads(r_missing.stdout)["error"]["message"]
    assert delete_route.call_count == 0

    # Case 2: Local root turned into a regular file -> UsageError, zero deletes!
    local.write_text("not a dir")
    r_file = runner.invoke(app, ["sync", str(local), "/", "--two-way", "--delete", "--json"])
    assert r_file.exit_code == 1
    assert "not a directory" in json.loads(r_file.stdout)["error"]["message"]
    assert delete_route.call_count == 0
    local.unlink()

    # Case 3: Empty mountpoint on a DIFFERENT device_id (unmounted external disk) -> blocked!
    local.mkdir()
    monkeypatch.setattr(sync_mod, "_get_device_id", lambda _p: 999_999_999)
    r_dev = runner.invoke(app, ["sync", str(local), "/", "--two-way", "--delete", "--json"])
    assert r_dev.exit_code != 0
    assert "different filesystem/volume" in json.loads(r_dev.stdout)["error"]["message"]
    assert delete_route.call_count == 0

    # Case 4: Corrupt manifest -> quarantined backup created, actionable error, ZERO deletes!
    mpath.write_text("{corrupt manifest bytes", encoding="utf-8")
    r_corrupt = runner.invoke(app, ["sync", str(local), "/", "--two-way", "--delete", "--json"])
    assert r_corrupt.exit_code != 0
    err = json.loads(r_corrupt.stdout)["error"]
    assert "corrupt or unreadable sync manifest" in err["message"]
    assert Path(err["detail"]["backup"]).exists()
    assert delete_route.call_count == 0


def test_p0_01_manifest_v1_to_v2_non_destructive_migration(tmp_path: Path) -> None:
    mpath = tmp_path / "legacy.manifest.json"
    v1_payload = {
        "entries": {
            "a.txt": {"local": "5:100", "remote": "etag:e1", "remote_id": "101"},
        },
        "tombstones": ["old.txt"],
    }
    mpath.write_text(json.dumps(v1_payload), encoding="utf-8")

    loaded = load_manifest(mpath)
    assert loaded.schema_version == 1
    assert loaded.generation == 0
    assert loaded.entries["a.txt"].remote_id == "101"
    assert loaded.tombstones == {"old.txt"}

    writer = ManifestWriter(mpath, loaded)
    writer.commit("b.txt", local_sig="2:200", remote_sig="etag:e2", remote_id="102")
    upgraded = load_manifest(mpath)
    assert upgraded.schema_version == 2
    assert upgraded.generation == 1
    assert "a.txt" in upgraded.entries and "b.txt" in upgraded.entries
    assert "old.txt" in upgraded.tombstones


@respx.mock
def test_p0_01_destructive_batch_guard_precondition_and_local_trash_recovery(
    tmp_path: Path,
) -> None:
    local = tmp_path / "batch_guard"
    local.mkdir()
    f1 = local / "one.txt"
    f2 = local / "two.txt"
    f1.write_text("first")
    f2.write_text("second")

    mpath = manifest_path(local, "/", profile="default")
    writer = ManifestWriter(mpath, Manifest(local_device_id=sync_mod._get_device_id(local)))
    writer.commit("one.txt", local_sig=local_signature(f1), remote_sig="etag:1", remote_id="1")
    writer.commit("two.txt", local_sig=local_signature(f2), remote_sig="etag:2", remote_id="2")

    # Remote now empty -> 2 local deletes planned.
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    svc = _service()
    engine = SyncEngine(svc, profile="default")

    # Dry-run produces plan_id and NEVER touches files or manifest.
    preview = engine.run(
        local, "/", direction=SyncDirection.TWO_WAY, delete=True, dry_run=True, max_deletes=1
    )
    assert preview.plan_id is not None
    assert f1.exists() and f2.exists()

    # Executing without --confirm-deletes blocks with ConflictError and deletes ZERO files.
    with pytest.raises(ConflictError) as exc_info:
        engine.run(local, "/", direction=SyncDirection.TWO_WAY, delete=True, max_deletes=1)
    assert exc_info.value.detail["plan_id"] == preview.plan_id
    assert f1.exists() and f2.exists()

    # Confirming with matching plan_id executes deletes AND saves recoverable copies in sync trash!
    applied = engine.run(
        local,
        "/",
        direction=SyncDirection.TWO_WAY,
        delete=True,
        max_deletes=1,
        confirm_deletes=preview.plan_id,
    )
    svc.close()
    assert not f1.exists() and not f2.exists()
    assert applied.local_trash_dir is not None
    trash = Path(applied.local_trash_dir)
    assert (trash / "one.txt").read_text() == "first"
    assert (trash / "two.txt").read_text() == "second"


@respx.mock
def test_p0_01_bootstrap_new_local_dir_and_dry_run_no_side_effects(tmp_path: Path) -> None:
    new_local = tmp_path / "brand_new_dest"
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "r1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "r1",
                        "name": "hi.txt",
                        "size": 2,
                        "etag": "e1",
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=b1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=b1").mock(
        return_value=httpx.Response(200, content=b"hi")
    )

    svc = _service()
    engine = SyncEngine(svc, profile="default")

    # Dry-run with bootstrap_local creates NEITHER directory NOR manifest.
    plan = engine.run(
        new_local, "/", direction=SyncDirection.DOWN, dry_run=True, bootstrap_local=True
    )
    assert {a.path: a.op for a in plan.actions} == {"hi.txt": "download"}
    assert not new_local.exists()
    assert not manifest_path(new_local, "/", profile="default").exists()

    # Real run with bootstrap_local creates destination and downloads safely.
    applied = engine.run(new_local, "/", direction=SyncDirection.DOWN, bootstrap_local=True)
    svc.close()
    assert (new_local / "hi.txt").read_bytes() == b"hi"
    assert applied.failures == []


# --- P0-02: Incomplete inventory -> ZERO deletes (all failure modes) -------
@pytest.mark.parametrize(
    "scenario",
    ["empty_page_with_more", "repeated_page_with_more", "enrich_failed", "ambiguous_paths"],
)
@respx.mock
def test_p0_02_incomplete_remote_inventory_blocks_all_deletes(
    tmp_path: Path, scenario: str
) -> None:
    local = tmp_path / f"inv_{scenario}"
    local.mkdir()
    keep = local / "keep.txt"
    keep.write_text("precious local file")

    mpath = manifest_path(local, "/", profile="default")
    ManifestWriter(mpath, Manifest(local_device_id=sync_mod._get_device_id(local))).commit(
        "keep.txt", local_sig=local_signature(keep), remote_sig="etag:k1", remote_id="k1"
    )

    _mock_root([])
    if scenario == "empty_page_with_more":
        respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": True}))
    elif scenario == "repeated_page_with_more":
        respx.get(f"{SAPI}/media").mock(
            return_value=_ok({"media": [{"id": "other", "mediatype": "file"}], "more": True})
        )
        respx.post(f"{SAPI}/media/file").mock(
            return_value=_ok(
                {"files": [{"id": "other", "name": "other.txt", "size": 1, "mediatype": "file"}]}
            )
        )
    elif scenario == "enrich_failed":
        respx.get(f"{SAPI}/media").mock(
            return_value=_ok({"media": [{"id": "k1", "mediatype": "file"}], "more": False})
        )
        respx.post(f"{SAPI}/media/file").mock(return_value=httpx.Response(500, json={}))
    elif scenario == "ambiguous_paths":
        respx.get(f"{SAPI}/media").mock(
            return_value=_ok(
                {
                    "media": [
                        {"id": "a1", "mediatype": "file"},
                        {"id": "a2", "mediatype": "file"},
                    ],
                    "more": False,
                }
            )
        )
        respx.post(f"{SAPI}/media/file").mock(
            return_value=_ok(
                {
                    "files": [
                        {"id": "a1", "name": "dup.txt", "size": 1, "mediatype": "file"},
                        {"id": "a2", "name": "dup.txt", "size": 2, "mediatype": "file"},
                    ]
                }
            )
        )

    svc = _service()
    plan = SyncEngine(svc, profile="default").run(
        local, "/", direction=SyncDirection.TWO_WAY, delete=True
    )
    svc.close()

    assert plan.inventory_complete is False
    assert plan.incomplete_reasons
    assert all(a.op not in ("delete_local", "delete_remote") for a in plan.actions)
    assert keep.exists() and keep.read_text() == "precious local file"
    assert plan.blocked_deletes >= 1


# --- P0-02: Same size different bytes, no-ETag date change, edit-vs-delete ---
@respx.mock
def test_p0_02_same_size_different_bytes_never_consolidates_baseline(tmp_path: Path) -> None:
    local = tmp_path / "same_size"
    local.mkdir()
    (local / "doc.txt").write_bytes(b"12345")

    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "d1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "d1",
                        "name": "doc.txt",
                        "size": 5,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=diff1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=diff1").mock(
        return_value=httpx.Response(200, content=b"abcde")
    )

    svc = _service()
    plan = SyncEngine(svc, profile="default").run(
        local, "/", direction=SyncDirection.TWO_WAY, verify_content=True
    )
    svc.close()

    assert {a.path: a.op for a in plan.actions} == {"doc.txt": "conflict"}
    assert "doc.txt" not in load_manifest(manifest_path(local, "/", profile="default")).entries


def test_p0_02_no_etag_same_size_date_change_and_edit_vs_delete_all_directions() -> None:
    # Remote signature without ETag includes BOTH size and date!
    sig1 = remote_signature(MediaItem(id="1", name="a.txt", size=100, date=1000))
    sig2 = remote_signature(MediaItem(id="1", name="a.txt", size=100, date=2000))
    assert sig1 != sig2

    # Edit vs delete MUST be conflict in UP, DOWN, and TWO_WAY (even with delete=True)!
    baseline = {"a.txt": BaselineEntry(local_sig="10:1", remote_sig="etag:x", remote_id="1")}
    for direction in (SyncDirection.UP, SyncDirection.DOWN, SyncDirection.TWO_WAY):
        # Local edited, remote deleted
        p_ld = diff(baseline, {"a.txt": "10:2"}, {}, direction=direction, delete=True)
        assert {a.path: a.op for a in p_ld.actions} == {"a.txt": "conflict"}
        # Remote edited, local deleted
        p_rd = diff(baseline, {}, {"a.txt": "etag:y"}, direction=direction, delete=True)
        assert {a.path: a.op for a in p_rd.actions} == {"a.txt": "conflict"}

    # Explicit resolution resolves edit-vs-delete safely.
    p_res = diff(
        baseline,
        {"a.txt": "10:2"},
        {},
        direction=SyncDirection.TWO_WAY,
        delete=True,
        resolution=ConflictResolution.PREFER_LOCAL,
    )
    assert {a.path: a.op for a in p_res.actions} == {"a.txt": "upload"}

    # File/directory collision and remote move detection.
    p_col = diff(
        {},
        {"item": "5:1"},
        {},
        direction=SyncDirection.TWO_WAY,
        type_collisions={"item"},
    )
    assert {a.path: a.op for a in p_col.actions} == {"item": "conflict"}
    p_mv = diff(
        baseline,
        {},
        {"renamed.txt": "etag:x"},
        direction=SyncDirection.DOWN,
        remote_moved_from={"renamed.txt": ("a.txt", "1")},
    )
    assert any("remote moved from a.txt" in (a.reason or "") for a in p_mv.actions)
