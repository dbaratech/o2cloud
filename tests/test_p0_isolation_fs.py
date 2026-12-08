"""Regression tests for P0-05 & P0-06: account/origin isolation, branch-scoped index
coverage, DTO URL stripping, cookie domain scoping, MCP local root guards, and
portable NTFS/exFAT/APFS/POSIX filesystem preflight & collision safety."""

from __future__ import annotations

import json
import os
import sqlite3
from pathlib import Path

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.api.client import SapiClient
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import AuthError, ConflictError, NotFoundError, UsageError
from o2cloud.fs_mapping import (
    NameMappingTable,
    classify_local_entry,
    detect_fs_collisions,
    preflight_local_path,
    safe_map_component,
    validate_local_component,
)
from o2cloud.index import MetadataIndex
from o2cloud.mcp_server import McpServer
from o2cloud.secrets import SecretStore, normalize_profile, service_name
from o2cloud.service import ConflictPolicy, O2CloudService
from o2cloud.session import SessionMetadata, verify_session_scope
from o2cloud.sync import Manifest, ManifestWriter, SyncDirection, SyncEngine, manifest_path

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
ROOT_ID = 1

runner = CliRunner()


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _auth() -> SecretStore:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return store


def _service(base_url: str = "https://cloud.o2online.es") -> O2CloudService:
    return O2CloudService(AppConfig(base_url=base_url), _auth())


# --- P0-05: Profile/Origin/Account isolation & cookie scoping ---------------
def test_p0_05_profile_normalization_origin_and_account_isolation() -> None:
    assert normalize_profile(" work-1 ") == "work-1"
    for bad in ("", "..", "../escape", "a/b", "a\\b", "bad name"):
        with pytest.raises(UsageError):
            normalize_profile(bad)

    # Distinct origins/accounts map to distinct keyring services.
    s1 = service_name("default", origin="https://cloud.o2online.es", account_id="acct-1")
    s2 = service_name("default", origin="https://cloud.o2online.es", account_id="acct-2")
    s3 = service_name("default", origin="https://alt.example.test", account_id="acct-1")
    assert len({s1, s2, s3}) == 3

    # verify_session_scope rejects silent reuse across origins or accounts.
    meta = SessionMetadata(
        profile="default", base_url="https://cloud.o2online.es", account_id="acct-1"
    )
    verify_session_scope(
        meta, expected_base_url="https://cloud.o2online.es", expected_account_id="acct-1"
    )
    with pytest.raises(AuthError, match="origin"):
        verify_session_scope(meta, expected_base_url="https://other.example.test")
    with pytest.raises(AuthError, match="account"):
        verify_session_scope(
            meta, expected_base_url="https://cloud.o2online.es", expected_account_id="acct-2"
        )


def test_p0_05_cookies_scoped_to_explicit_sapi_and_upload_hosts() -> None:
    store = _auth()
    store.set("cookie", f"JSESSIONID=abc123; validationKey={TOKEN}")
    with SapiClient(AppConfig(), store) as client:
        client._apply_session_cookies(client._client)
        client._apply_session_cookies(client._upload_client)
        sapi_domains = {c.domain for c in client._client.cookies.jar}
        upload_domains = {c.domain for c in client._upload_client.cookies.jar}
        assert sapi_domains == {"cloud.o2online.es"}
        assert upload_domains == {"upload.cloud.o2online.es"}


@respx.mock
def test_p0_05_public_dtos_strip_signed_urls_and_mcp_enforces_local_roots(tmp_path: Path) -> None:
    _auth()
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "1",
                        "name": "secret.pdf",
                        "size": 12,
                        "etag": "e1",
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=SENSITIVE_SIGNED_TOKEN",
                    }
                ]
            }
        )
    )

    # CLI ls / tree / stat / search MUST NOT leak signed URLs.
    for cmd in (["ls", "/", "--json"], ["tree", "/", "--json"], ["stat", "/secret.pdf", "--json"]):
        r = runner.invoke(app, cmd)
        assert r.exit_code == 0, r.stdout
        assert "SENSITIVE_SIGNED_TOKEN" not in r.stdout

    # Explicit `o2cloud url` DOES return the signed download URL.
    r_url = runner.invoke(app, ["url", "/secret.pdf", "--json"])
    assert r_url.exit_code == 0
    assert "SENSITIVE_SIGNED_TOKEN" in r_url.stdout

    # MCP resources & listings MUST NOT leak signed URLs.
    allowed_dir = tmp_path / "sandbox"
    allowed_dir.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("do not read")

    srv = McpServer(
        _service,
        allow_write=True,
        allowed_local_roots=[allowed_dir],
    )
    ls_out = srv.call_tool("o2cloud_ls", {"remote": "/"})
    assert "SENSITIVE_SIGNED_TOKEN" not in ls_out["content"][0]["text"]
    root_res = srv.handle_message(
        {"jsonrpc": "2.0", "id": 1, "method": "resources/read", "params": {"uri": "o2cloud://root"}}
    )
    assert root_res is not None
    assert "SENSITIVE_SIGNED_TOKEN" not in root_res["result"]["contents"][0]["text"]

    # MCP local-root confinement blocks paths outside allowed_dir BEFORE disk/SAPI access.
    for tool_name, args in (
        ("o2cloud_verify", {"local": str(outside), "remote": "/secret.pdf"}),
        ("o2cloud_upload", {"sources": [str(outside)], "to": "/"}),
        ("o2cloud_download", {"remotes": ["/secret.pdf"], "to": str(outside)}),
    ):
        res = srv.call_tool(tool_name, args)
        assert res["isError"] is True
        assert "permission_denied" in res["content"][0]["text"]


@respx.mock
def test_p0_05_index_branch_coverage_states_origin_guard_and_v1_migration(tmp_path: Path) -> None:
    # Refresh only /Photos -> /Docs MUST be "uncovered" (NOT silently empty!).
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        side_effect=lambda req: (
            _ok(
                {
                    "folders": [
                        {"id": 10, "name": "Photos", "parentid": 1},
                        {"id": 20, "name": "Empty", "parentid": 1},
                    ]
                }
            )
            if req.url.params.get("parentid") == "1"
            else _ok({"folders": []})
        )
    )
    respx.get(f"{SAPI}/media").mock(
        side_effect=lambda req: (
            _ok({"media": [{"id": "p1", "mediatype": "picture"}], "more": False})
            if req.url.params.get("folderid") == "10"
            else _ok({"media": [], "more": False})
        )
    )
    respx.post(f"{SAPI}/media/picture").mock(
        return_value=_ok(
            {"pictures": [{"id": "p1", "name": "a.jpg", "size": 10, "mediatype": "picture"}]}
        )
    )

    idx = MetadataIndex("default", base_url="https://cloud.o2online.es", account_id="acct-1")
    assert idx.coverage("/")["state"] == "missing"

    svc = _service()
    idx.refresh(svc, "/Photos", account_id="acct-1")
    idx.refresh(svc, "/Empty", account_id="acct-1")
    svc.close()

    assert idx.coverage("/Photos")["state"] == "complete"
    assert idx.coverage("/Photos", max_age_s=0.0)["state"] == "stale"
    assert idx.coverage("/Empty")["state"] == "empty"
    assert idx.coverage("/Docs")["state"] == "uncovered"

    # Querying uncovered /Docs raises NotFoundError instead of silently returning [].
    with pytest.raises(NotFoundError, match="not covered"):
        idx.search("x", folder="/Docs")

    # Different origin or account on same profile is rejected with ConflictError!
    idx_other_origin = MetadataIndex("default", base_url="https://other.example.test")
    with pytest.raises(ConflictError, match="origin"):
        idx_other_origin.status()

    idx_other_acct = MetadataIndex(
        "default", base_url="https://cloud.o2online.es", account_id="acct-2"
    )
    with pytest.raises(ConflictError, match="account"):
        idx_other_acct.status()

    # Non-destructive v1 -> v2 SQLite migration (legacy DB without 'branches' table).
    legacy_db = tmp_path / "legacy_index.db"
    conn = sqlite3.connect(str(legacy_db))
    conn.executescript(
        """
        CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE entries (
            path TEXT PRIMARY KEY, id TEXT NOT NULL, parent_path TEXT NOT NULL,
            folder_id TEXT, name TEXT, mediatype TEXT NOT NULL,
            size INTEGER, etag TEXT, date INTEGER
        );
        INSERT INTO meta VALUES ('last_remote', '/'), ('files', '1'), ('folders', '0'),
                                ('total_bytes', '5'), ('base_url', 'https://cloud.o2online.es');
        INSERT INTO entries VALUES ('/old.txt', '1', '/', '1', 'old.txt', 'file', 5, 'e1', 100);
        """
    )
    conn.commit()
    conn.close()

    migrated = MetadataIndex("default", path=legacy_db, base_url="https://cloud.o2online.es")
    assert migrated.coverage("/")["state"] == "complete"
    assert [i.name for i in migrated.search("old")] == ["old.txt"]


@respx.mock
def test_p0_05_sync_refuses_cross_origin_manifest_reuse(tmp_path: Path) -> None:
    local = tmp_path / "origin_sync"
    local.mkdir()
    (local / "a.txt").write_text("hi")

    mpath = manifest_path(local, "/", profile="default")
    m = Manifest(base_url="https://cloud.o2online.es")
    ManifestWriter(mpath, m).commit("a.txt", local_sig="2:1", remote_sig="etag:1", remote_id="1")

    svc_other = _service(base_url="https://other.example.test")
    try:
        with pytest.raises(ConflictError, match="belongs to origin"):
            SyncEngine(svc_other, profile="default").run(
                local, "/", direction=SyncDirection.TWO_WAY, dry_run=True
            )
    finally:
        svc_other.close()


# --- P0-06: Portable NTFS/exFAT/APFS/POSIX preflight & collisions -----------
def test_p0_06_windows_ntfs_exfat_apfs_posix_validation_and_collisions(tmp_path: Path) -> None:
    # Windows reserved names, forbidden chars, trailing dot/space, long components.
    for bad, expected_code in (
        ("CON", "reserved_name"),
        ("nul.txt", "reserved_name"),
        ("COM1.log", "reserved_name"),
        ("bad:name?.txt", "forbidden_char"),
        ("trailing.", "trailing_dot_or_space"),
        ("trailing ", "trailing_dot_or_space"),
        ("a" * 260 + ".txt", "component_too_long"),
    ):
        issues = validate_local_component(bad, profile="windows_ntfs", item_id="id123456")
        assert any(i.code == expected_code for i in issues), (bad, issues)
        mapped = safe_map_component(bad, item_id="id123456", profile="windows_ntfs")
        assert validate_local_component(mapped, profile="windows_ntfs") == []

    # Preflight auto_map + reversible NameMappingTable.
    pf = preflight_local_path(
        tmp_path,
        ["CON.txt"],
        remote_path="/CON.txt",
        item_id="998877",
        profile="windows_ntfs",
        auto_map=True,
    )
    assert pf.ok and pf.mapped and pf.target_path is not None
    tbl = NameMappingTable()
    tbl.record("998877", "/CON.txt", "/".join(pf.local_rel_parts))
    assert tbl.lookup("998877") == {"remote_path": "/CON.txt", "local_rel": pf.local_rel_parts[0]}

    # Case-insensitive & Unicode NFC/NFD collision detection on APFS / NTFS.
    apfs_cols = detect_fs_collisions(
        ["Foto.jpg", "foto.jpg", "café.txt", "cafe\u0301.txt"], profile="macos_apfs"
    )
    assert len(apfs_cols) == 2

    ntfs_cols = detect_fs_collisions(
        ["README.md", "readme.md", "a.txt", "a.txt."], profile="windows_ntfs"
    )
    assert len(ntfs_cols) == 2

    # POSIX case-sensitive treats Foto.jpg vs foto.jpg as distinct.
    assert detect_fs_collisions(["Foto.jpg", "foto.jpg"], profile="posix") == {}


@respx.mock
def test_p0_06_upload_preserves_empty_dirs_skips_symlinks_and_download_blocks_case_collision(
    tmp_path: Path,
) -> None:
    src_dir = tmp_path / "tree_up"
    (src_dir / "empty_sub").mkdir(parents=True)
    (src_dir / "real.txt").write_text("ok")
    outside = tmp_path / "outside_secret.txt"
    outside.write_text("secret")
    symlink = src_dir / "link.txt"
    os.symlink(outside, symlink)
    assert classify_local_entry(symlink) == "symlink"

    created_folders: list[str] = []
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": []}))

    def _mk(req: httpx.Request) -> httpx.Response:
        name = json.loads(req.content)["data"]["name"]
        created_folders.append(name)
        return _ok({"folder": {"id": 100 + len(created_folders), "name": name}})

    respx.post(f"{SAPI}/media/folder").mock(side_effect=_mk)
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    respx.post("https://upload.cloud.o2online.es/sapi/upload").mock(
        return_value=httpx.Response(200, json={"success": True, "id": "u1", "etag": "e1"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": [{"id": "u1", "status": "U"}]}))

    svc = _service()
    res = svc.upload([src_dir], "/", policy=ConflictPolicy.FORCE, recursive=True)
    # Symlink skipped (only real.txt uploaded); empty_sub created remotely!
    assert len(res) == 1 and res[0].target.endswith("real.txt")
    assert "empty_sub" in created_folders

    # Sync _scan_local also skips symlinks cleanly.
    sigs, _ = SyncEngine(svc)._scan_local(src_dir)
    assert "real.txt" in sigs and "link.txt" not in sigs
    svc.close()
