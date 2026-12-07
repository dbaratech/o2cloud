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
