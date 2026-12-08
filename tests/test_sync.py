"""Three-way sync diff, manifest persistence, and the exclusive lock (no network)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.api.models import SyncAction
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import O2CloudError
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
    is_excluded,
    load_ignore_patterns,
    load_manifest,
    local_signature,
    manifest_path,
)

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"


def _service() -> O2CloudService:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return O2CloudService(AppConfig(), store)


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _mock_root(children: list[dict] | None = None) -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": 1, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": children or []}))


def _ops(plan) -> dict[str, str]:
    return {a.path: a.op for a in plan.actions}


def test_first_run_new_local_uploads() -> None:
    plan = diff({}, {"a.txt": "size:1"}, {}, direction=SyncDirection.TWO_WAY)
    assert _ops(plan) == {"a.txt": "upload"}


def test_first_run_new_remote_downloads() -> None:
    plan = diff({}, {}, {"a.txt": "etag:x"}, direction=SyncDirection.TWO_WAY)
    assert _ops(plan) == {"a.txt": "download"}


def test_first_run_size_only_is_conflict_and_verified_content_coalesces() -> None:
    # P0-02: matching byte size alone MUST NOT silently coalesce on first sync.
    plan = diff({}, {"a.txt": "10:99"}, {"a.txt": "size:10"}, direction=SyncDirection.TWO_WAY)
    assert _ops(plan) == {"a.txt": "conflict"}

    # Proven content equivalence (matching sha256 or verified content_equal) coalesces to noop.
    plan_hash = diff(
        {},
        {"a.txt": "sha256:abc"},
        {"a.txt": "sha256:abc"},
        direction=SyncDirection.TWO_WAY,
    )
    assert _ops(plan_hash) == {"a.txt": "noop"}
    plan_verified = diff(
        {},
        {"a.txt": "10:99"},
        {"a.txt": "size:10"},
        direction=SyncDirection.TWO_WAY,
        content_equal={"a.txt"},
    )
    assert _ops(plan_verified) == {"a.txt": "noop"}


def test_first_run_differing_is_conflict() -> None:
    plan = diff({}, {"a.txt": "size:10"}, {"a.txt": "size:20"}, direction=SyncDirection.TWO_WAY)
    assert _ops(plan) == {"a.txt": "conflict"}


def test_baseline_local_modified_uploads() -> None:
    baseline = {"a.txt": BaselineEntry(local_sig="10:1", remote_sig="etag:x")}
    plan = diff(baseline, {"a.txt": "10:2"}, {"a.txt": "etag:x"}, direction=SyncDirection.TWO_WAY)
    assert _ops(plan) == {"a.txt": "upload"}


def test_baseline_remote_modified_downloads() -> None:
    baseline = {"a.txt": BaselineEntry(local_sig="10:1", remote_sig="etag:x")}
    plan = diff(baseline, {"a.txt": "10:1"}, {"a.txt": "etag:y"}, direction=SyncDirection.TWO_WAY)
    assert _ops(plan) == {"a.txt": "download"}


def test_baseline_both_modified_is_conflict() -> None:
    baseline = {"a.txt": BaselineEntry(local_sig="10:1", remote_sig="etag:x")}
    plan = diff(baseline, {"a.txt": "10:2"}, {"a.txt": "etag:y"}, direction=SyncDirection.TWO_WAY)
    assert _ops(plan) == {"a.txt": "conflict"}


def test_conflict_resolution_prefers_local() -> None:
    baseline = {"a.txt": BaselineEntry(local_sig="10:1", remote_sig="etag:x")}
    plan = diff(
        baseline,
        {"a.txt": "10:2"},
        {"a.txt": "etag:y"},
        direction=SyncDirection.TWO_WAY,
        resolution=ConflictResolution.PREFER_LOCAL,
    )
    assert _ops(plan) == {"a.txt": "upload"}


def test_deletion_propagation_requires_delete_flag() -> None:
    baseline = {"a.txt": BaselineEntry(local_sig="10:1", remote_sig="etag:x")}
    # Disappeared locally, unchanged remotely, no --delete → noop.
    plan = diff(baseline, {}, {"a.txt": "etag:x"}, direction=SyncDirection.TWO_WAY)
    assert _ops(plan) == {"a.txt": "noop"}
    # With --delete → delete_remote.
    plan2 = diff(baseline, {}, {"a.txt": "etag:x"}, direction=SyncDirection.TWO_WAY, delete=True)
    assert _ops(plan2) == {"a.txt": "delete_remote"}


def test_direction_up_ignores_remote_only_changes() -> None:
    plan = diff({}, {}, {"a.txt": "etag:x"}, direction=SyncDirection.UP)
    # A remote-only new file is not downloaded in --up mode.
    assert plan.actions == []


def test_direction_down_ignores_local_only_changes() -> None:
    plan = diff({}, {"a.txt": "10:1"}, {}, direction=SyncDirection.DOWN)
    assert plan.actions == []


def test_manifest_round_trip() -> None:
    m = Manifest(
        entries={"a": BaselineEntry(local_sig="1", remote_sig="2", remote_id="id1")},
        tombstones={"b"},
    )
    restored = Manifest.from_json(m.to_json())
    assert restored.entries["a"].remote_id == "id1"
    assert restored.tombstones == {"b"}


def test_manifest_writer_advances_and_tombstones(tmp_path) -> None:
    path = tmp_path / "m.json"
    writer = ManifestWriter(path, Manifest())
    writer.commit("a.txt", local_sig="10:1", remote_sig="etag:x", remote_id="id1")
    reloaded = Manifest.from_json(path.read_text())
    assert reloaded.entries["a.txt"].remote_id == "id1"
    # A delete commit (both sigs None) drops the entry and records a tombstone.
    writer.commit("a.txt", local_sig=None, remote_sig=None)
    reloaded2 = Manifest.from_json(path.read_text())
    assert "a.txt" not in reloaded2.entries
    assert "a.txt" in reloaded2.tombstones


def test_sync_lock_is_exclusive(tmp_path) -> None:
    mpath = tmp_path / "pair.manifest.json"
    with SyncLock(mpath), pytest.raises(O2CloudError, match="already running"), SyncLock(mpath):
        pass
    # Lock released on exit — re-acquire succeeds.
    with SyncLock(mpath):
        pass


def test_manifest_path_is_stable_and_pair_specific(tmp_path) -> None:
    a = manifest_path(tmp_path / "x", "/remote", profile="default")
    b = manifest_path(tmp_path / "x", "/other", profile="default")
    assert a != b
    assert a == manifest_path(tmp_path / "x", "/remote", profile="default")


def test_sync_lock_recovers_stale_pid(tmp_path: Path) -> None:
    mpath = tmp_path / "pair.manifest.json"
    lock = SyncLock(mpath)
    lock.lockfile.write_text("99999999", encoding="utf-8")
    with SyncLock(mpath):
        assert lock.lockfile.exists()
    assert not lock.lockfile.exists()


@respx.mock
def test_sync_run_upload_commits_real_id_and_etag_and_is_idempotent(tmp_path: Path) -> None:
    local = tmp_path / "local"
    local.mkdir()
    file_a = local / "a.txt"
    file_a.write_text("hello")

    # Run 1: empty remote -> upload a.txt.
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    respx.post(UPLOAD).mock(
        return_value=httpx.Response(200, json={"success": True, "id": "u1", "etag": "e1"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": [{"id": "u1", "status": "U"}]}))

    svc = _service()
    engine = SyncEngine(svc, profile="default")
    plan1 = engine.run(local, "/", direction=SyncDirection.TWO_WAY)
    assert _ops(plan1) == {"a.txt": "upload"}
    assert plan1.failures == []

    m = load_manifest(manifest_path(local, "/", profile="default"))
    assert "a.txt" in m.entries
    assert m.entries["a.txt"].remote_id == "u1"
    assert m.entries["a.txt"].remote_sig == "etag:e1"
    assert m.entries["a.txt"].local_sig == local_signature(file_a)

    # Run 2: remote now reflects the uploaded item -> noop (no spurious re-transfer).
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "u1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {"files": [{"id": "u1", "name": "a.txt", "size": 5, "etag": "e1", "mediatype": "file"}]}
        )
    )
    plan2 = engine.run(local, "/", direction=SyncDirection.TWO_WAY)
    svc.close()
    assert _ops(plan2) == {"a.txt": "noop"}


@respx.mock
def test_sync_run_failed_upload_does_not_advance_manifest(tmp_path: Path) -> None:
    local = tmp_path / "local"
    local.mkdir()
    (local / "a.txt").write_text("hello")

    _mock_root([])
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    respx.post(UPLOAD).mock(return_value=httpx.Response(500, text="server error"))

    svc = _service()
    plan = SyncEngine(svc, profile="default").run(local, "/", direction=SyncDirection.UP)
    svc.close()

    assert len(plan.failures) == 1
    assert plan.failures[0].path == "a.txt"
    m = load_manifest(manifest_path(local, "/", profile="default"))
    assert "a.txt" not in m.entries


@respx.mock
def test_sync_run_download_recomputes_local_sig_and_is_idempotent(tmp_path: Path) -> None:
    local = tmp_path / "local"
    local.mkdir()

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
                        "name": "doc.txt",
                        "size": 7,
                        "etag": "e7",
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=sig",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=sig").mock(
        return_value=httpx.Response(200, content=b"content")
    )

    svc = _service()
    engine = SyncEngine(svc, profile="default")
    plan1 = engine.run(local, "/", direction=SyncDirection.TWO_WAY)
    assert _ops(plan1) == {"doc.txt": "download"}
    assert (local / "doc.txt").read_bytes() == b"content"

    m = load_manifest(manifest_path(local, "/", profile="default"))
    assert m.entries["doc.txt"].local_sig == local_signature(local / "doc.txt")
    assert m.entries["doc.txt"].remote_sig == "etag:e7"
    assert m.entries["doc.txt"].remote_id == "r1"

    # Second run must be noop.
    plan2 = engine.run(local, "/", direction=SyncDirection.TWO_WAY)
    svc.close()
    assert _ops(plan2) == {"doc.txt": "noop"}


@respx.mock
def test_sync_run_failed_download_does_not_advance_manifest(tmp_path: Path) -> None:
    local = tmp_path / "local"
    local.mkdir()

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
                        "name": "doc.txt",
                        "size": 7,
                        "etag": "e7",
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=sig",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=sig").mock(
        return_value=httpx.Response(404, text="missing")
    )

    svc = _service()
    plan = SyncEngine(svc, profile="default").run(local, "/", direction=SyncDirection.DOWN)
    svc.close()

    assert len(plan.failures) == 1
    assert not (local / "doc.txt").exists()
    m = load_manifest(manifest_path(local, "/", profile="default"))
    assert "doc.txt" not in m.entries


@respx.mock
def test_sync_run_creates_missing_remote_subdir_on_upload(tmp_path: Path) -> None:
    local = tmp_path / "local"
    (local / "sub").mkdir(parents=True)
    (local / "sub" / "nested.txt").write_text("hi")

    folders_created: list[str] = []

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": 1, "name": "/", "magic": True}]})
    )

    def _list_handler(request: httpx.Request) -> httpx.Response:
        parent = request.url.params.get("parentid")
        if parent == "1" and folders_created:
            return _ok({"folders": [{"id": 42, "name": "sub", "parentid": 1}]})
        return _ok({"folders": []})

    def _save_handler(request: httpx.Request) -> httpx.Response:
        folders_created.append("sub")
        return _ok({"folder": {"id": 42, "name": "sub"}, "success": "ok"})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_list_handler)
    respx.post(f"{SAPI}/media/folder").mock(side_effect=_save_handler)
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    respx.post(UPLOAD).mock(
        return_value=httpx.Response(200, json={"success": True, "id": "n1", "etag": "en1"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": [{"id": "n1", "status": "U"}]}))

    svc = _service()
    plan = SyncEngine(svc, profile="default").run(local, "/", direction=SyncDirection.UP)
    svc.close()

    assert _ops(plan) == {"sub/nested.txt": "upload"}
    assert folders_created == ["sub"]
    m = load_manifest(manifest_path(local, "/", profile="default"))
    assert m.entries["sub/nested.txt"].remote_id == "n1"


@respx.mock
def test_sync_run_coalesces_only_when_content_verified(tmp_path: Path) -> None:
    local = tmp_path / "local"
    local.mkdir()
    (local / "same.txt").write_text("12345")

    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "s1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "s1",
                        "name": "same.txt",
                        "size": 5,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=same1",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=same1").mock(
        return_value=httpx.Response(200, content=b"12345")
    )

    svc = _service()
    # Without --verify-content: indeterminate conflict, baseline NOT consolidated.
    plan_conflict = SyncEngine(svc, profile="default").run(
        local, "/", direction=SyncDirection.TWO_WAY
    )
    assert _ops(plan_conflict) == {"same.txt": "conflict"}
    assert "same.txt" not in load_manifest(manifest_path(local, "/", profile="default")).entries

    # With --verify-content and identical bytes: coalesces and stores SHA-256 in baseline.
    plan = SyncEngine(svc, profile="default").run(
        local, "/", direction=SyncDirection.TWO_WAY, verify_content=True
    )
    svc.close()

    assert _ops(plan) == {"same.txt": "noop"}
    m = load_manifest(manifest_path(local, "/", profile="default"))
    assert m.entries["same.txt"].remote_id == "s1"
    assert m.entries["same.txt"].content_sha256 is not None


def test_is_excluded_patterns_and_ignore_file(tmp_path: Path) -> None:
    patterns = [
        "# comment line",
        "",
        "*.tmp",
        ".DS_Store",
        "./.git",
        "node_modules/",
        "docs/*.draft",
        "a/**/cache/*.log",
    ]
    assert is_excluded("foo.tmp", patterns)
    assert is_excluded("sub/bar.tmp", patterns)
    assert is_excluded("nested/.DS_Store", patterns)
    assert is_excluded(".git/HEAD", patterns)
    assert is_excluded("sub/.git/config", patterns)
    assert is_excluded("node_modules/pkg/index.js", patterns)
    assert not is_excluded("node_modules", patterns)  # trailing / matches dir segments only
    assert is_excluded("docs/notes.draft", patterns)
    assert not is_excluded("docs/sub/notes.draft", patterns)
    assert is_excluded("a/cache/x.log", patterns)
    assert is_excluded("a/b/c/cache/x.log", patterns)
    assert not is_excluded("src/main.py", patterns)

    ig = tmp_path / ".o2cloudignore"
    ig.write_text("# header\n\n  *.bak  \n# another\nbuild/\n", encoding="utf-8")
    assert load_ignore_patterns(ig) == ["*.bak", "build/"]


@respx.mock
def test_sync_skips_internal_part_files_and_user_excludes(tmp_path: Path) -> None:
    local = tmp_path / "local"
    local.mkdir()
    (local / "keep.txt").write_text("ok")
    (local / "scratch.tmp").write_text("temp")
    (local / ".keep.txt.o2cloud.part").write_text("partial")
    (local / ".o2cloud-abc123.part").write_text("partial2")
    (local / ".git").mkdir()
    (local / ".git" / "HEAD").write_text("ref: refs/heads/main")

    # Seed baseline with a previously-synced scratch.tmp to prove --exclude + --delete
    # does NOT delete it or strip it from the persisted manifest.
    mpath = manifest_path(local, "/", profile="default")
    m = Manifest(
        entries={
            "scratch.tmp": BaselineEntry(local_sig="4:1", remote_sig="etag:old", remote_id="x")
        }
    )
    ManifestWriter(mpath, m).commit(
        "scratch.tmp", local_sig="4:1", remote_sig="etag:old", remote_id="x"
    )

    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "r1", "mediatype": "file"},
                    {"id": "r2", "mediatype": "file"},
                ],
                "more": False,
            }
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {"id": "r1", "name": "remote.tmp", "size": 2, "mediatype": "file"},
                    {"id": "r2", "name": "remote.txt", "size": 2, "mediatype": "file"},
                ]
            }
        )
    )

    svc = _service()
    plan = SyncEngine(svc, profile="default").plan(
        local,
        "/",
        direction=SyncDirection.TWO_WAY,
        delete=True,
        exclude=["*.tmp", ".git"],
    )
    svc.close()

    assert _ops(plan) == {"keep.txt": "upload", "remote.txt": "download"}
    # Excluded baseline entry remains untouched.
    assert "scratch.tmp" in load_manifest(mpath).entries


def test_sync_delete_local_blocks_path_traversal(tmp_path: Path) -> None:
    outside = tmp_path / "important.txt"
    outside.write_text("do not delete")
    local = tmp_path / "sync_root"
    local.mkdir()

    svc = _service()
    engine = SyncEngine(svc, profile="default")
    writer = ManifestWriter(manifest_path(local, "/", profile="default"), Manifest())
    outcome = engine._apply(
        SyncAction(op="delete_local", path="../important.txt", reason="deleted remotely"),
        local,
        "/",
        {},
        {},
        {},
        writer,
    )
    svc.close()

    assert outcome.op == "failed"
    assert "outside" in (outcome.reason or "")
    assert outside.exists()


@respx.mock
def test_cli_sync_exclude_and_o2cloudignore(tmp_path: Path) -> None:
    SecretStore("default").set("token", TOKEN)
    local = tmp_path / "dir"
    local.mkdir()
    (local / "keep.txt").write_text("a")
    (local / "drop.log").write_text("b")
    (local / "ignored.bak").write_text("c")
    (local / ".o2cloudignore").write_text("*.bak\n.o2cloudignore\n", encoding="utf-8")

    _mock_root([])
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    runner = CliRunner()
    res = runner.invoke(
        app,
        ["sync", str(local), "/", "--up", "--dry-run", "-x", "*.log", "--json"],
    )
    assert res.exit_code == 0, res.stdout
    data = json.loads(res.stdout)["data"]
    assert [a["path"] for a in data["actions"]] == ["keep.txt"]

    # --no-ignore-file skips .o2cloudignore so ignored.bak shows up.
    res2 = runner.invoke(
        app,
        ["sync", str(local), "/", "--up", "--dry-run", "--no-ignore-file", "-x", "*.log", "--json"],
    )
    assert res2.exit_code == 0, res2.stdout
    paths2 = [a["path"] for a in json.loads(res2.stdout)["data"]["actions"]]
    assert "ignored.bak" in paths2
    assert "drop.log" not in paths2

    # Mutually exclusive flags -> exit 1.
    res_bad = runner.invoke(
        app,
        [
            "sync",
            str(local),
            "/",
            "--ignore-file",
            str(local / ".o2cloudignore"),
            "--no-ignore-file",
            "--json",
        ],
    )
    assert res_bad.exit_code == 1

    # Missing explicit --ignore-file -> exit 3 (not_found).
    res_missing = runner.invoke(
        app,
        ["sync", str(local), "/", "--ignore-file", str(tmp_path / "nope.ignore"), "--json"],
    )
    assert res_missing.exit_code == 3
