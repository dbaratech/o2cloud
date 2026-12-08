"""Service-layer orchestration: listing, conflict-aware upload, resolution (respx)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
import respx

from o2cloud.config import AppConfig
from o2cloud.errors import ConflictError, NotFoundError, UsageError
from o2cloud.secrets import SecretStore
from o2cloud.service import ConflictPolicy, O2CloudService, _suffixed

TOKEN = "0123456789abcdef0123456789abcdef"  # placeholder validationKey (not real)
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"
ROOT_ID = 1


def _service() -> O2CloudService:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return O2CloudService(AppConfig(), store)


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


def _mock_root(children: list[dict] | None = None) -> None:
    """Mock GET /media/folder/root and GET /media/folder?action=list."""
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(return_value=_ok({"folders": children or []}))


@respx.mock
def test_list_dir_combines_folders_and_media() -> None:
    _mock_root([{"id": 7, "name": "Pictures", "parentid": ROOT_ID}])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "m1", "mediatype": "file"}], "more": False})
    )
    svc = _service()
    entries = svc.list_dir("/", detail=False)  # raw combine; enrichment tested separately
    svc.close()
    kinds = {e.name or e.id: e.mediatype for e in entries}
    assert kinds["Pictures"] == "folder"
    assert kinds["m1"] == "file"


@respx.mock
def test_list_dir_enriches_file_and_picture_names() -> None:
    """detail=True (default) resolves sparse file & picture ids via batch detail."""
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "m1", "mediatype": "file"},
                    {"id": "p1", "mediatype": "picture"},
                ],
                "more": False,
            }
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {"files": [{"id": "m1", "name": "note.txt", "size": 5, "mediatype": "file"}]}
        )
    )
    respx.post(f"{SAPI}/media/picture").mock(
        return_value=_ok(
            {"pictures": [{"id": "p1", "name": "cat.jpg", "size": 12, "mediatype": "picture"}]}
        )
    )
    svc = _service()
    entries = svc.list_dir("/")  # detail defaults to True
    svc.close()
    by_id = {e.id: e for e in entries}
    assert by_id["m1"].name == "note.txt" and by_id["m1"].size == 5
    assert by_id["p1"].name == "cat.jpg" and by_id["p1"].size == 12


@respx.mock
def test_list_dir_enrichment_falls_back_on_error() -> None:
    """A failing batch detail leaves files sparse — the listing still succeeds."""
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "m1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=httpx.Response(
            200, json={"error": {"code": "MED-9999", "message": "boom"}, "responsetime": 1}
        )
    )
    svc = _service()
    entries = svc.list_dir("/")
    svc.close()
    files = [e for e in entries if e.mediatype == "file"]
    assert files[0].id == "m1"  # still listed, just without a name
    assert files[0].name is None


@respx.mock
def test_upload_conflict_when_destination_exists() -> None:
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "x", "name": "hello.txt"}], "more": False})
    )
    src = Path(__file__).parent / "hello.txt"
    src.write_text("hi")
    try:
        svc = _service()
        items = svc.upload([src], "/", policy=ConflictPolicy.FAIL)
        svc.close()
    finally:
        src.unlink()
    assert len(items) == 1
    assert items[0].status == "conflict"


@respx.mock
def test_upload_skip_when_destination_exists() -> None:
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "x", "name": "hello.txt"}], "more": False})
    )
    collide = Path(__file__).parent / "hello.txt"
    collide.write_text("hi")
    try:
        svc = _service()
        items = svc.upload([collide], "/", policy=ConflictPolicy.SKIP)
        svc.close()
    finally:
        collide.unlink()
    assert items[0].status == "skipped"


@respx.mock
def test_upload_success_when_no_conflict(tmp_path: Path) -> None:
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    upload_route = respx.post(UPLOAD).mock(
        return_value=httpx.Response(200, json={"success": True, "id": "new-1", "etag": "e1"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": [{"id": "new-1", "status": "U"}]}))
    src = tmp_path / "fresh.txt"
    src.write_text("data")
    svc = _service()
    items = svc.upload([src], "/", policy=ConflictPolicy.FAIL)
    svc.close()
    assert items[0].status == "ok"
    assert items[0].detail is not None
    assert items[0].detail["id"] == "new-1"
    assert b'"folderid": 1' in upload_route.calls.last.request.content


@respx.mock
def test_download_uses_detail_url(tmp_path: Path) -> None:
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {"media": [{"id": "d1", "name": "note.txt", "mediatype": "file"}], "more": False}
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "d1",
                        "name": "note.txt",
                        "size": 5,
                        "etag": "e9",
                        "mediatype": "file",
                        "url": "https://cloud.o2online.es/download/d1",
                    }
                ]
            }
        )
    )
    respx.get(url__regex=r"https://cloud\.o2online\.es/download/d1.*").mock(
        return_value=httpx.Response(200, content=b"hello", headers={"content-type": "text/plain"})
    )
    svc = _service()
    items = svc.download(["note.txt"], tmp_path, policy=ConflictPolicy.FAIL)
    svc.close()
    assert items[0].status == "ok"
    assert (tmp_path / "note.txt").read_bytes() == b"hello"


@respx.mock
def test_resolve_folder_walks_named_path() -> None:
    _mock_root([{"id": 7, "name": "Pictures", "parentid": ROOT_ID}])
    svc = _service()
    folder_id = svc.resolver.resolve_folder("/Pictures")
    svc.close()
    assert folder_id == "7"


@respx.mock
def test_resolve_folder_missing_raises_not_found() -> None:
    _mock_root([])
    svc = _service()
    try:
        svc.resolver.resolve_folder("/Nope")
    except NotFoundError as exc:
        assert exc.detail["missing"] == "Nope"
    else:  # pragma: no cover
        raise AssertionError("expected NotFoundError")
    finally:
        svc.close()


@respx.mock
def test_download_rejects_path_traversal_name(tmp_path: Path) -> None:
    """M1 regression: a server-supplied ../ name is confined to a basename in dest."""
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {"media": [{"id": "d1", "name": "note.txt", "mediatype": "file"}], "more": False}
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "d1",
                        "name": "../../evil.txt",
                        "size": 3,
                        "mediatype": "file",
                        "url": "https://cloud.o2online.es/download/d1",
                    }
                ]
            }
        )
    )
    respx.get(url__regex=r"https://cloud\.o2online\.es/download/d1.*").mock(
        return_value=httpx.Response(200, content=b"xxx")
    )
    outdir = tmp_path / "dl"
    outdir.mkdir()
    svc = _service()
    items = svc.download(["note.txt"], outdir, policy=ConflictPolicy.FAIL)
    svc.close()
    assert items[0].status == "ok"
    assert (outdir / "evil.txt").read_bytes() == b"xxx"  # basename, inside dest
    assert not (tmp_path / "evil.txt").exists()  # did NOT escape one level up


@respx.mock
def test_resolve_item_and_download_enrich_sparse_listing(tmp_path: Path) -> None:
    """Sparse listing (no name) is enriched so filename lookup works on real SAPI."""
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "m1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "m1",
                        "name": "budget.csv",
                        "size": 4,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=abc",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=abc").mock(
        return_value=httpx.Response(200, content=b"a,b\n")
    )
    svc = _service()
    items = svc.download(["/budget.csv"], tmp_path, policy=ConflictPolicy.FAIL)
    svc.close()
    assert items[0].status == "ok"
    assert (tmp_path / "budget.csv").read_bytes() == b"a,b\n"


@respx.mock
def test_download_fails_cleanly_on_http_404(tmp_path: Path) -> None:
    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {"media": [{"id": "d1", "name": "gone.txt", "mediatype": "file"}], "more": False}
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "d1",
                        "name": "gone.txt",
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=expired",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=expired").mock(
        return_value=httpx.Response(404, text="<html>Not Found</html>")
    )
    svc = _service()
    items = svc.download(["gone.txt"], tmp_path, policy=ConflictPolicy.FAIL)
    svc.close()
    assert items[0].status == "failed"
    assert items[0].code == "not_found"
    assert not (tmp_path / "gone.txt").exists()


@respx.mock
def test_upload_directory_without_recursive_fails_with_usage(tmp_path: Path) -> None:
    folder = tmp_path / "docs"
    folder.mkdir()
    (folder / "a.txt").write_text("hi")
    svc = _service()
    items = svc.upload([folder], "/", policy=ConflictPolicy.FAIL, recursive=False)
    svc.close()
    assert len(items) == 1
    assert items[0].status == "failed"
    assert items[0].code == "usage"


@respx.mock
def test_upload_directory_recursive_creates_subfolders_and_uploads(tmp_path: Path) -> None:
    folder = tmp_path / "proj"
    (folder / "sub").mkdir(parents=True)
    (folder / "a.txt").write_text("alpha")
    (folder / "sub" / "b.txt").write_text("beta")

    created_folders: dict[tuple[str, str], str] = {}
    counter = [100]

    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _list_handler(request: httpx.Request) -> httpx.Response:
        parent = request.url.params.get("parentid", str(ROOT_ID))
        children = [
            {"id": int(fid), "name": name, "parentid": int(p)}
            for (p, name), fid in created_folders.items()
            if p == parent
        ]
        return _ok({"folders": children})

    def _save_handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode()) if request.content else {}
        data = body.get("data", {})
        counter[0] += 1
        fid = str(counter[0])
        created_folders[(str(data["parentid"]), data["name"])] = fid
        return _ok({"folder": {"id": int(fid), "name": data["name"]}, "success": "ok"})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_list_handler)
    respx.post(f"{SAPI}/media/folder").mock(side_effect=_save_handler)
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))
    upload_route = respx.post(UPLOAD).mock(
        return_value=httpx.Response(200, json={"success": True, "id": "f1", "etag": "e1"})
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": [{"id": "f1", "status": "U"}]}))

    svc = _service()
    items = svc.upload([folder], "/", policy=ConflictPolicy.FAIL, recursive=True)
    svc.close()

    assert [i.status for i in items] == ["ok", "ok"]
    assert upload_route.call_count == 2
    assert (str(ROOT_ID), "proj") in created_folders
    proj_id = created_folders[(str(ROOT_ID), "proj")]
    assert (proj_id, "sub") in created_folders


@respx.mock
def test_upload_empty_directory_recursive_creates_folder(tmp_path: Path) -> None:
    empty = tmp_path / "empty"
    empty.mkdir()

    _mock_root([])
    respx.post(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folder": {"id": 77, "name": "empty"}, "success": "ok"})
    )
    svc = _service()
    items = svc.upload([empty], "/", policy=ConflictPolicy.FAIL, recursive=True)
    svc.close()
    assert len(items) == 1
    assert items[0].status == "ok"


def test_suffixed_handles_dotfiles_and_multi_dot_names() -> None:
    assert _suffixed("photo.jpg") == "photo (1).jpg"
    assert _suffixed("photo.jpg", attempt=2) == "photo (2).jpg"
    assert _suffixed(".bashrc") == ".bashrc (1)"
    assert _suffixed("v1.2.report.pdf") == "v1.2.report (1).pdf"
    assert _suffixed("README") == "README (1)"


@respx.mock
def test_download_rename_avoids_existing_suffixed_collision(tmp_path: Path) -> None:
    (tmp_path / "note.txt").write_text("old-0")
    (tmp_path / "note (1).txt").write_text("old-1")

    _mock_root([])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {"media": [{"id": "d1", "name": "note.txt", "mediatype": "file"}], "more": False}
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "d1",
                        "name": "note.txt",
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=sig",
                    }
                ]
            }
        )
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=sig").mock(
        return_value=httpx.Response(200, content=b"fresh")
    )

    svc = _service()
    items = svc.download(["note.txt"], tmp_path, policy=ConflictPolicy.RENAME)
    svc.close()
    assert items[0].status == "ok"
    assert (tmp_path / "note (2).txt").read_bytes() == b"fresh"
    assert (tmp_path / "note.txt").read_text() == "old-0"
    assert (tmp_path / "note (1).txt").read_text() == "old-1"


@respx.mock
def test_tree_guards_against_folder_id_cycle() -> None:
    """If the backend repeats an already-visited folder id, tree terminates cleanly."""
    _mock_root([{"id": 7, "name": "Pictures", "parentid": ROOT_ID}])
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    svc = _service()
    entries = svc.tree("/", detail=False)
    svc.close()
    assert [e.path for e in entries] == ["/Pictures"]


@respx.mock
def test_stat_returns_root_folder_and_enriches_sparse_file() -> None:
    _mock_root([{"id": 7, "name": "Pictures", "parentid": ROOT_ID}])
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "m1", "mediatype": "file"}], "more": False})
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {"files": [{"id": "m1", "name": "doc.pdf", "size": 123, "mediatype": "file"}]}
        )
    )
    svc = _service()
    root_item = svc.stat("/")
    folder = svc.stat("/Pictures")
    file_item = svc.stat("m1")
    svc.close()
    assert root_item.mediatype == "folder" and root_item.id == str(ROOT_ID)
    assert folder.mediatype == "folder" and folder.id == "7"
    assert file_item.name == "doc.pdf" and file_item.size == 123


@respx.mock
def test_mkdir_creates_folder_under_parent() -> None:
    _mock_root([{"id": 7, "name": "Pictures", "parentid": ROOT_ID}])
    save_route = respx.post(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folder": {"id": 9, "name": "2026"}, "success": "ok"})
    )
    svc = _service()
    svc.mkdir("/Pictures/2026")
    svc.close()
    assert save_route.calls.last.request.url.params["action"] == "save"
    assert json.loads(save_route.calls.last.request.content)["data"]["parentid"] == 7


@respx.mock
def test_move_file_renames_moves_and_honours_conflicts() -> None:
    _mock_root([{"id": 7, "name": "Pictures", "parentid": ROOT_ID}])

    def _media_by_folder(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == str(ROOT_ID):
            return _ok(
                {
                    "media": [
                        {"id": "m1", "name": "a.jpg", "mediatype": "picture", "folder": ROOT_ID}
                    ],
                    "more": False,
                }
            )
        return _ok(
            {
                "media": [{"id": "m2", "name": "taken.jpg", "mediatype": "picture", "folder": 7}],
                "more": False,
            }
        )

    respx.get(f"{SAPI}/media").mock(side_effect=_media_by_folder)
    meta_route = respx.post(f"{SAPI}/upload/picture").mock(return_value=_ok({"success": True}))

    svc = _service()
    # Conflict with FAIL raises ConflictError.
    with pytest.raises(ConflictError):
        svc.move("/a.jpg", "/Pictures/taken.jpg", policy=ConflictPolicy.FAIL)
    # Conflict with SKIP returns "skipped" without calling save-metadata.
    assert svc.move("/a.jpg", "/Pictures/taken.jpg", policy=ConflictPolicy.SKIP) == "skipped"
    assert meta_route.call_count == 0
    # In-place file rename uses POST /upload/picture?action=save-metadata.
    assert svc.move("/a.jpg", "/renamed.jpg", policy=ConflictPolicy.FAIL) == "ok"
    assert meta_route.calls.last.request.url.params["action"] == "save-metadata"
    assert b"renamed.jpg" in meta_route.calls.last.request.content
    # Moving to another folder updates folderid via save-metadata.
    assert svc.move("/a.jpg", "/Pictures/a.jpg", policy=ConflictPolicy.FAIL) == "ok"
    assert b"folderid" in meta_route.calls.last.request.content
    svc.close()


@respx.mock
def test_move_folder_renames_and_rejects_reparent_or_root() -> None:
    _mock_root(
        [
            {"id": 7, "name": "OldName", "parentid": ROOT_ID},
            {"id": 8, "name": "Sub", "parentid": ROOT_ID},
        ]
    )
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": []}))
    save_route = respx.post(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folder": {"id": 7, "name": "NewName"}, "success": "ok"})
    )
    svc = _service()
    with pytest.raises(UsageError):
        svc.move("/", "/Other", policy=ConflictPolicy.FAIL)
    with pytest.raises(UsageError):
        svc.move("/OldName", "/Sub/OldName", policy=ConflictPolicy.FAIL)
    assert svc.move("/OldName", "/Sub", policy=ConflictPolicy.SKIP) == "skipped"
    assert svc.move("/OldName", "/NewName", policy=ConflictPolicy.FAIL) == "ok"
    svc.close()
    assert save_route.calls.last.request.url.params["action"] == "save"
    assert json.loads(save_route.calls.last.request.content)["data"]["parentid"] == 1


@respx.mock
def test_copy_honours_fail_skip_rename_and_force() -> None:
    _mock_root([{"id": 7, "name": "Backup", "parentid": ROOT_ID}])

    def _media_by_folder(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == str(ROOT_ID):
            return _ok(
                {
                    "media": [
                        {"id": "m1", "name": "a.txt", "mediatype": "file", "folder": ROOT_ID}
                    ],
                    "more": False,
                }
            )
        return _ok(
            {
                "media": [{"id": "m2", "name": "dup.txt", "mediatype": "file", "folder": 7}],
                "more": False,
            }
        )

    respx.get(f"{SAPI}/media").mock(side_effect=_media_by_folder)
    copy_route = respx.post(f"{SAPI}/media/file").mock(return_value=_ok({"files": [{"id": "m3"}]}))

    svc = _service()
    with pytest.raises(ConflictError):
        svc.copy("/a.txt", "/Backup/dup.txt", policy=ConflictPolicy.FAIL)
    assert svc.copy("/a.txt", "/Backup/dup.txt", policy=ConflictPolicy.SKIP) == "skipped"
    assert copy_route.call_count == 0
    assert svc.copy("/a.txt", "/Backup/dup.txt", policy=ConflictPolicy.RENAME) == "ok"
    assert json.loads(copy_route.calls.last.request.content)["data"]["name"] == "dup (1).txt"
    assert svc.copy("/a.txt", "/Backup/dup.txt", policy=ConflictPolicy.FORCE) == "ok"
    assert copy_route.call_count == 2
    svc.close()


@respx.mock
def test_remove_deletes_folder_or_file_and_rejects_root() -> None:
    _mock_root([{"id": 7, "name": "Archive", "parentid": ROOT_ID}])
    folder_post = respx.post(f"{SAPI}/media/folder").mock(
        return_value=httpx.Response(200, content=b"")
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {"media": [{"id": "m1", "name": "a.txt", "mediatype": "file"}], "more": False}
        )
    )
    file_post = respx.post(f"{SAPI}/media/file").mock(return_value=_ok({"success": True}))

    svc = _service()
    with pytest.raises(UsageError):
        svc.remove("/")
    svc.remove("/Archive", permanent=True)
    assert folder_post.calls.last.request.url.params["action"] == "delete"
    svc.remove("/a.txt", permanent=False)
    assert file_post.calls.last.request.url.params["action"] == "delete"
    assert file_post.calls.last.request.url.params["softdelete"] == "true"
    svc.close()


@respx.mock
def test_download_folder_requires_recursive_flag(tmp_path: Path) -> None:
    _mock_root([{"id": 10, "name": "Photos", "parentid": ROOT_ID}])
    respx.get(f"{SAPI}/media").mock(return_value=_ok({"media": [], "more": False}))

    svc = _service()
    items = svc.download(["/Photos", "/"], tmp_path, policy=ConflictPolicy.FAIL, recursive=False)
    svc.close()

    assert len(items) == 2
    assert all(it.status == "failed" and it.code == "usage" for it in items)
    assert "--recursive" in (items[0].message or "")
    assert "--recursive" in (items[1].message or "")


@respx.mock
def test_download_recursive_preserves_hierarchy_and_policies(tmp_path: Path) -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folder_list(request: httpx.Request) -> httpx.Response:
        pid = request.url.params.get("parentid")
        if pid == str(ROOT_ID):
            return _ok({"folders": [{"id": 10, "name": "Photos", "parentid": ROOT_ID}]})
        if pid == "10":
            return _ok({"folders": [{"id": 11, "name": "2026", "parentid": 10}]})
        return _ok({"folders": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folder_list)

    def _media_list(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == "10":
            return _ok({"media": [{"id": "p1", "mediatype": "picture"}], "more": False})
        if fid == "11":
            return _ok({"media": [{"id": "p2", "mediatype": "picture"}], "more": False})
        return _ok({"media": [], "more": False})

    respx.get(f"{SAPI}/media").mock(side_effect=_media_list)

    def _pic_detail(request: httpx.Request) -> httpx.Response:
        ids = json.loads(request.content)["data"]["ids"]
        catalog = {
            "p1": {
                "id": "p1",
                "name": "cover.jpg",
                "size": 5,
                "etag": "e1",
                "mediatype": "picture",
                "url": "/sapi/download/file?action=get&k=p1",
            },
            "p2": {
                "id": "p2",
                "name": "trip.jpg",
                "size": 4,
                "etag": "e2",
                "mediatype": "picture",
                "url": "/sapi/download/file?action=get&k=p2",
            },
        }
        return _ok({"pictures": [catalog[i] for i in ids if i in catalog]})

    respx.post(f"{SAPI}/media/picture").mock(side_effect=_pic_detail)
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=p1").mock(
        return_value=httpx.Response(200, content=b"COVER")
    )
    respx.get("https://cloud.o2online.es/sapi/download/file?action=get&k=p2").mock(
        return_value=httpx.Response(200, content=b"TRIP")
    )

    out_dir = tmp_path / "dest"
    out_dir.mkdir()
    svc = _service()
    items = svc.download(["/Photos"], out_dir, policy=ConflictPolicy.FAIL, recursive=True)
    assert [it.status for it in items] == ["ok", "ok"]
    assert (out_dir / "Photos" / "cover.jpg").read_bytes() == b"COVER"
    assert (out_dir / "Photos" / "2026" / "trip.jpg").read_bytes() == b"TRIP"

    # Second pass with --skip leaves existing files untouched and reports skipped.
    skipped = svc.download(["/Photos"], out_dir, policy=ConflictPolicy.SKIP, recursive=True)
    assert [it.status for it in skipped] == ["skipped", "skipped"]

    # Second pass with --rename writes suffixed copies alongside originals.
    renamed = svc.download(["/Photos"], out_dir, policy=ConflictPolicy.RENAME, recursive=True)
    assert [it.status for it in renamed] == ["ok", "ok"]
    assert (out_dir / "Photos" / "cover (1).jpg").read_bytes() == b"COVER"
    assert (out_dir / "Photos" / "2026" / "trip (1).jpg").read_bytes() == b"TRIP"
    svc.close()


@respx.mock
def test_download_recursive_empty_dir_file_dest_and_traversal_guard(tmp_path: Path) -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folder_list(request: httpx.Request) -> httpx.Response:
        pid = request.url.params.get("parentid")
        if pid == str(ROOT_ID):
            return _ok(
                {
                    "folders": [
                        {"id": 20, "name": "Empty", "parentid": ROOT_ID},
                        {"id": 21, "name": "Unsafe", "parentid": ROOT_ID},
                    ]
                }
            )
        return _ok({"folders": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folder_list)

    def _media_list(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == "21":
            return _ok({"media": [{"id": "bad1", "mediatype": "file"}], "more": False})
        return _ok({"media": [], "more": False})

    respx.get(f"{SAPI}/media").mock(side_effect=_media_list)
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {
                        "id": "bad1",
                        "name": "../../escape.txt",
                        "size": 3,
                        "mediatype": "file",
                        "url": "/sapi/download/file?action=get&k=bad",
                    }
                ]
            }
        )
    )

    svc = _service()
    # Destination is an existing regular file -> UsageError.
    existing_file = tmp_path / "already.txt"
    existing_file.write_text("x", encoding="utf-8")
    bad_dest = svc.download(["/Empty"], existing_file, policy=ConflictPolicy.FAIL, recursive=True)
    assert bad_dest[0].status == "failed" and bad_dest[0].code == "usage"

    # Empty remote directory creates local directory and reports ok.
    target = tmp_path / "new-empty"
    empty_res = svc.download(["/Empty"], target, policy=ConflictPolicy.FAIL, recursive=True)
    assert empty_res[0].status == "ok"
    assert target.is_dir()

    # Path traversal item inside remote folder is refused cleanly.
    jail = tmp_path / "jail"
    jail.mkdir()
    trav = svc.download(["/Unsafe"], jail, policy=ConflictPolicy.FAIL, recursive=True)
    assert trav[0].status == "failed" and trav[0].code == "usage"
    assert not (tmp_path / "escape.txt").exists()
    svc.close()


@respx.mock
def test_mkdir_parents_creates_intermediate_folders() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    children: dict[str, list[dict]] = {str(ROOT_ID): []}
    next_id = [100]

    def _list(request: httpx.Request) -> httpx.Response:
        pid = request.url.params.get("parentid", str(ROOT_ID))
        return _ok({"folders": children.get(pid, [])})

    def _save(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)["data"]
        fid = next_id[0]
        next_id[0] += 1
        pid = str(body["parentid"])
        entry = {"id": fid, "name": body["name"], "parentid": body["parentid"]}
        children.setdefault(pid, []).append(entry)
        return _ok({"folder": entry})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_list)
    save_route = respx.post(f"{SAPI}/media/folder").mock(side_effect=_save)

    svc = _service()
    svc.mkdir("/a/b/c", parents=True)
    svc.close()

    assert [json.loads(c.request.content)["data"]["name"] for c in save_route.calls] == [
        "a",
        "b",
        "c",
    ]


@respx.mock
def test_tree_max_depth_and_validation() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )

    def _folders(request: httpx.Request) -> httpx.Response:
        pid = request.url.params.get("parentid")
        if pid == str(ROOT_ID):
            return _ok({"folders": [{"id": 10, "name": "L1", "parentid": ROOT_ID}]})
        if pid == "10":
            return _ok({"folders": [{"id": 20, "name": "L2", "parentid": 10}]})
        return _ok({"folders": []})

    def _media(request: httpx.Request) -> httpx.Response:
        fid = request.url.params.get("folderid")
        if fid == str(ROOT_ID):
            return _ok({"media": [{"id": "m0", "name": "root.txt", "mediatype": "file"}]})
        if fid == "10":
            return _ok({"media": [{"id": "m1", "name": "l1.txt", "mediatype": "file"}]})
        if fid == "20":
            return _ok({"media": [{"id": "m2", "name": "l2.txt", "mediatype": "file"}]})
        return _ok({"media": []})

    respx.get(f"{SAPI}/media/folder").mock(side_effect=_folders)
    respx.get(f"{SAPI}/media").mock(side_effect=_media)

    svc = _service()
    with pytest.raises(UsageError):
        svc.tree("/", detail=False, max_depth=0)

    d1 = svc.tree("/", detail=False, max_depth=1)
    assert [i.path for i in d1] == ["/L1", "/root.txt"]

    d2 = svc.tree("/", detail=False, max_depth=2)
    assert [i.path for i in d2] == ["/L1", "/L1/L2", "/L1/l1.txt", "/root.txt"]

    full = svc.tree("/", detail=False)
    assert [i.path for i in full] == ["/L1", "/L1/L2", "/L1/L2/l2.txt", "/L1/l1.txt", "/root.txt"]
    svc.close()


@respx.mock
def test_list_dir_sort_reverse_and_type_filter() -> None:
    _mock_root([{"id": 10, "name": "ZFolder", "parentid": ROOT_ID, "date": 300}])
    media_route = respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "1", "mediatype": "file", "date": 100},
                    {"id": "2", "mediatype": "picture", "date": 200},
                ],
                "more": False,
            }
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {"files": [{"id": "1", "name": "b.txt", "size": 500, "mediatype": "file"}]}
        )
    )
    respx.post(f"{SAPI}/media/picture").mock(
        return_value=_ok(
            {"pictures": [{"id": "2", "name": "a.jpg", "size": 50, "mediatype": "picture"}]}
        )
    )

    svc = _service()
    by_name = svc.list_dir("/", sort="name")
    assert [e.name for e in by_name] == ["a.jpg", "b.txt", "ZFolder"]

    by_size_desc = svc.list_dir("/", sort="size", reverse=True)
    assert [e.name for e in by_size_desc] == ["b.txt", "a.jpg", "ZFolder"]

    by_date = svc.list_dir("/", sort="date")
    assert [e.name for e in by_date] == ["b.txt", "a.jpg", "ZFolder"]

    only_pics = svc.list_dir("/", mediatype="picture")
    assert [e.name for e in only_pics] == ["a.jpg"]

    calls_before = media_route.call_count
    only_folders = svc.list_dir("/", mediatype="folder")
    assert [e.name for e in only_folders] == ["ZFolder"]
    assert media_route.call_count == calls_before  # skipped media listing entirely

    with pytest.raises(UsageError):
        svc.list_dir("/", sort="invalid")
    with pytest.raises(UsageError):
        svc.list_dir("/", mediatype="unknown")
    svc.close()


@respx.mock
def test_search_scoped_folder_type_and_glob() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": ROOT_ID, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folders": [{"id": 10, "name": "Docs", "parentid": ROOT_ID}]})
    )
    media_route = respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "1", "mediatype": "file"},
                    {"id": "2", "mediatype": "picture"},
                ],
                "more": False,
            }
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {"files": [{"id": "1", "name": "Report-2026.PDF", "size": 10, "mediatype": "file"}]}
        )
    )
    pic_route = respx.post(f"{SAPI}/media/picture").mock(
        return_value=_ok({"pictures": [{"id": "2", "name": "photo.jpg", "mediatype": "picture"}]})
    )

    svc = _service()
    hits = svc.search("*.pdf", folder="/Docs", mediatype="file", use_glob=True)
    assert [h.name for h in hits] == ["Report-2026.PDF"]
    assert media_route.calls.last.request.url.params.get("folderid") == "10"
    assert pic_route.call_count == 0  # picture detail skipped when --type file

    with pytest.raises(UsageError):
        svc.search("x", mediatype="folder")
    svc.close()
