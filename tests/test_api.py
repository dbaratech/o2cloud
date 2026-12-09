"""SAPI resource parsing/choreography against the captured JSON shapes (respx)."""

from __future__ import annotations

from pathlib import Path

import httpx
import respx

from o2cloud.api.client import SapiClient
from o2cloud.api.folders import FoldersApi
from o2cloud.api.media import MediaApi
from o2cloud.api.quota import QuotaApi
from o2cloud.config import AppConfig
from o2cloud.secrets import SecretStore

TOKEN = "0123456789abcdef0123456789abcdef"  # placeholder validationKey (not real)
SAPI = "https://cloud.o2online.es/sapi"
UPLOAD = "https://upload.cloud.o2online.es/sapi/upload"


def _client() -> SapiClient:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return SapiClient(AppConfig(), store)


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


@respx.mock
def test_quota_parsing_from_storage_space_shape() -> None:
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "quota": 10995116277760,
                "free": 10995116277000,
                "used": 760,
                "softdeleted": 0,
                "nolimit": False,
                "individual": {"used": 760, "softdeleted": 0},
            }
        )
    )
    with _client() as client:
        quota = QuotaApi(client).get_quota()
    assert quota.total_bytes == 10995116277760
    assert quota.used_bytes == 760
    assert quota.individual is not None
    assert quota.individual.used == 760


@respx.mock
def test_account_parsing_userid_alias() -> None:
    respx.get(f"{SAPI}/profile").mock(
        return_value=_ok({"userid": "user-123", "username": "someone", "email": "a@b.c"})
    )
    with _client() as client:
        account = QuotaApi(client).get_account()
    assert account.account_id == "user-123"
    assert account.username == "someone"


@respx.mock
def test_plan_parsing() -> None:
    respx.get(f"{SAPI}/subscription/plan").mock(
        return_value=_ok(
            {"plans": [{"name": "Free 10TB", "quota": 10995116277760, "nolimit": False}]}
        )
    )
    with _client() as client:
        plans = QuotaApi(client).get_plan()
    assert len(plans) == 1
    assert plans[0].name == "Free 10TB"


@respx.mock
def test_folder_listing_uses_root_and_parentid() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": 1, "name": "/", "magic": True}]})
    )
    list_route = respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok(
            {
                "folders": [
                    {
                        "name": "Pictures",
                        "id": 1001,
                        "parentid": 1,
                        "status": "N",
                        "magic": True,
                        "offline": False,
                        "creationdate": "20260722T000000Z",
                        "date": 1600000000000,
                    }
                ]
            }
        )
    )
    with _client() as client:
        folders = list(FoldersApi(client).list())
    assert folders[0].name == "Pictures"
    assert folders[0].id == "1001"  # numeric id coerced to str
    assert folders[0].parent_id == "1"
    assert folders[0].magic is True
    assert list_route.calls.last.request.url.params["action"] == "list"
    assert list_route.calls.last.request.url.params["parentid"] == "1"


@respx.mock
def test_folder_create_unwraps_folder_object() -> None:
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": 1, "name": "/", "magic": True}]})
    )
    route = respx.post(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folder": {"id": 2002, "name": "New"}, "success": "ok"})
    )
    with _client() as client:
        folder = FoldersApi(client).create("New")
    assert folder.id == "2002"
    assert folder.name == "New"
    assert route.calls.last.request.url.params["action"] == "save"


@respx.mock
def test_media_listing_is_sparse_and_paginates() -> None:
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {
                        "id": "m1",
                        "date": 1600000000000,
                        "mediatype": "file",
                        "status": "U",
                        "userid": "u1",
                    },
                    {
                        "id": "m2",
                        "date": 1600000000001,
                        "mediatype": "picture",
                        "status": "U",
                        "userid": "u1",
                    },
                ],
                "more": True,
            }
        )
    )
    with _client() as client:
        listing = MediaApi(client).list(limit=2)
    assert listing.more is True
    assert [m.id for m in listing.media] == ["m1", "m2"]
    assert listing.media[0].name is None  # sparse: no name until detail


@respx.mock
def test_upload_choreography_saves_then_validates(tmp_path: Path) -> None:
    src = tmp_path / "hello.txt"
    src.write_text("hi")

    save = respx.post(UPLOAD).mock(
        return_value=httpx.Response(
            200,
            json={"success": True, "id": "new-1", "etag": "etag-1", "status": "U", "type": "file"},
        )
    )
    validate = respx.post(f"{SAPI}/media").mock(
        return_value=_ok({"ids": [{"id": "new-1", "status": "U"}]})
    )
    with _client() as client:
        result = MediaApi(client).upload(src)
    assert result.id == "new-1"
    assert result.etag == "etag-1"
    assert save.called
    assert validate.called
    # X-deviceid header is present on the upload request.
    assert "x-deviceid" in {k.lower() for k in save.calls.last.request.headers}


@respx.mock
def test_upload_accepts_the_live_success_message(tmp_path: Path) -> None:
    """The real upload host sends ``success`` as text and a numeric-looking id.

    Observed live on 2026-12-09: ``{"success": "Media uploaded successfully", "status": "V",
    ...}``. Declaring ``success`` as a strict boolean made every accepted upload end in an
    uncaught ``ValidationError`` after the file was already stored.
    """
    src = tmp_path / "hello.txt"
    src.write_text("hi")
    respx.post(UPLOAD).mock(
        return_value=httpx.Response(
            200,
            json={
                "success": "Media uploaded successfully",
                "id": 123456789,
                "etag": "etag-1",
                "status": "V",
                "type": "file",
                "responsetime": 1796800000000,
            },
        )
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"ids": []}))
    with _client() as client:
        result = MediaApi(client).upload(src)
    assert result.success is True
    assert result.id == "123456789"
    assert result.validation_state == "validated"


def test_upload_result_treats_negative_text_as_not_successful() -> None:
    from o2cloud.api.models import UploadResult

    assert UploadResult.model_validate({"success": "false", "id": "1"}).success is False
    assert UploadResult.model_validate({"success": "", "id": "1"}).success is False
    assert UploadResult.model_validate({"id": "1"}).success is False


@respx.mock
def test_delete_soft_by_default_and_permanent() -> None:
    soft_route = respx.post(f"{SAPI}/media/picture").mock(return_value=_ok({"success": True}))
    hard_route = respx.post(f"{SAPI}/media").mock(return_value=_ok({"success": True}))
    with _client() as client:
        MediaApi(client).delete("m1", mediatype="picture")
        assert soft_route.calls.last.request.url.params["action"] == "delete"
        assert soft_route.calls.last.request.url.params["softdelete"] == "true"
        MediaApi(client).delete("m1", permanent=True, mediatype="picture")
        assert hard_route.calls.last.request.url.params["action"] == "delete"


@respx.mock
def test_media_get_many_supports_all_mediatype_plurals() -> None:
    respx.post(f"{SAPI}/media/picture").mock(
        return_value=_ok(
            {
                "pictures": [
                    {"id": "p1", "name": "cat.jpg", "size": 42, "folder": 7, "mediatype": "picture"}
                ]
            }
        )
    )
    respx.post(f"{SAPI}/media/video").mock(
        return_value=_ok(
            {"videos": [{"id": "v1", "name": "clip.mp4", "size": 99, "mediatype": "video"}]}
        )
    )
    with _client() as client:
        pics = list(MediaApi(client).get_many(["p1"], mediatype="picture"))
        vids = list(MediaApi(client).get_many(["v1"], mediatype="video"))
    assert pics[0].name == "cat.jpg" and pics[0].folder_id == "7"
    assert vids[0].name == "clip.mp4"


@respx.mock
def test_media_count_by_type() -> None:
    respx.get(f"{SAPI}/media/picture").mock(return_value=_ok({"count": 42}))
    with _client() as client:
        assert MediaApi(client).count(mediatype="picture") == 42


@respx.mock
def test_validation_status_parsing() -> None:
    respx.post(f"{SAPI}/media").mock(
        return_value=_ok({"ids": [{"id": "m1", "status": "U"}, {"id": "m2", "status": "P"}]})
    )
    with _client() as client:
        entries = list(MediaApi(client).validation_status(["m1", "m2"]))
    assert entries[0].id == "m1"
    assert entries[1].status == "P"


@respx.mock
def test_search_is_client_side_filter() -> None:
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [
                    {"id": "m1", "name": "report.pdf", "mediatype": "file"},
                    {"id": "m2", "name": "photo.jpg", "mediatype": "picture"},
                ],
                "more": False,
            }
        )
    )
    with _client() as client:
        hits = list(MediaApi(client).search("report"))
    assert [h.id for h in hits] == ["m1"]


@respx.mock
def test_search_enriches_sparse_media_items() -> None:
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok(
            {
                "media": [{"id": "m1", "mediatype": "file"}, {"id": "m2", "mediatype": "file"}],
                "more": False,
            }
        )
    )
    respx.post(f"{SAPI}/media/file").mock(
        return_value=_ok(
            {
                "files": [
                    {"id": "m1", "name": "invoice-2026.pdf", "mediatype": "file"},
                    {"id": "m2", "name": "notes.txt", "mediatype": "file"},
                ]
            }
        )
    )
    with _client() as client:
        hits = list(MediaApi(client).search("invoice"))
    assert [h.id for h in hits] == ["m1"]
    assert hits[0].name == "invoice-2026.pdf"


@respx.mock
def test_media_list_all_paginates_while_more_is_true() -> None:
    def _pages(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        if offset == 0:
            return _ok(
                {
                    "media": [
                        {"id": "m1", "mediatype": "file"},
                        {"id": "m2", "mediatype": "file"},
                    ],
                    "more": True,
                }
            )
        return _ok({"media": [{"id": "m3", "mediatype": "file"}], "more": False})

    route = respx.get(f"{SAPI}/media").mock(side_effect=_pages)
    with _client() as client:
        items = MediaApi(client).list_all(page_size=2)
    assert [m.id for m in items] == ["m1", "m2", "m3"]
    assert route.call_count == 2


@respx.mock
def test_media_list_all_guards_against_repeated_page_loop() -> None:
    """If the server ignores offset= and repeats the same page, list_all stops cleanly."""
    route = respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "m1", "mediatype": "file"}], "more": True})
    )
    with _client() as client:
        items = MediaApi(client).list_all(page_size=1)
    assert [m.id for m in items] == ["m1"]
    assert route.call_count == 2


@respx.mock
def test_folder_rename_delete_and_item_membership() -> None:
    route = respx.post(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folder": {"id": 7, "name": "Renamed"}})
    )
    with _client() as client:
        api = FoldersApi(client)
        renamed = api.rename("7", "Renamed", parent_id="1")
        assert renamed.name == "Renamed"
        api.delete("7", permanent=False)
        assert route.calls.last.request.url.params["action"] == "softdelete"
        api.delete("7", permanent=True)
        assert route.calls.last.request.url.params["action"] == "delete"
        api.add_item("7", "m1")
        assert route.calls.last.request.url.params["action"] == "add-item"
        api.remove_item("7", "m1")
        assert route.calls.last.request.url.params["action"] == "remove-item"


@respx.mock
def test_media_copy_sends_parentid_and_name() -> None:
    import json

    route = respx.post(f"{SAPI}/media/file").mock(return_value=_ok({"files": [{"id": "m2"}]}))
    with _client() as client:
        copied = MediaApi(client).copy("m1", folder_id="7", name="copy.txt")
    assert copied.id == "m2"
    assert route.calls.last.request.url.params["action"] == "copy"
    body = json.loads(route.calls.last.request.content)
    assert body == {"data": {"id": "m1", "parentid": 7, "name": "copy.txt"}}
