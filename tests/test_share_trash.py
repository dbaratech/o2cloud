"""Unit tests for ShareApi, TrashApi, AuthApi, and their CLI commands (respx)."""

from __future__ import annotations

import json

import httpx
import pytest
import respx
from typer.testing import CliRunner

from o2cloud.api.auth import AuthApi
from o2cloud.api.client import SapiClient
from o2cloud.api.share import ShareApi
from o2cloud.api.trash import TrashApi
from o2cloud.cli import app
from o2cloud.config import AppConfig
from o2cloud.errors import AuthError
from o2cloud.secrets import SecretStore

TOKEN = "0123456789abcdef0123456789abcdef"
SAPI = "https://cloud.o2online.es/sapi"
runner = CliRunner()


def _client() -> SapiClient:
    store = SecretStore("default")
    store.set("token", TOKEN)
    return SapiClient(AppConfig(), store)


def _ok(data: dict) -> httpx.Response:
    return httpx.Response(200, json={"data": data, "responsetime": 1})


@respx.mock
def test_auth_api_whoami_refresh_and_logout() -> None:
    respx.get(f"{SAPI}/profile").mock(return_value=_ok({"userid": "u9", "username": "bob"}))
    with _client() as client:
        api = AuthApi(client)
        acct = api.whoami()
        assert acct.account_id == "u9"
        assert acct.username == "bob"
        revoke = respx.post(f"{SAPI}/login").mock(return_value=_ok({}))
        assert api.logout() is None
        assert revoke.call_count == 1
        assert revoke.calls.last.request.url.params["action"] == "logout"
        with pytest.raises(AuthError):
            api.refresh()


@respx.mock
def test_share_api_media_and_folder_links() -> None:
    respx.get(f"{SAPI}/media/set").mock(
        return_value=_ok(
            {"links": [{"id": "s1", "item_id": "m1", "url": "https://cloud.o2online.es/s/1"}]}
        )
    )
    link_post = respx.post(f"{SAPI}/link").mock(
        return_value=_ok(
            {
                "links": [
                    {
                        "id": 42,
                        "folderid": 7,
                        "foldername": "Trips",
                        "url": "https://cloud.o2online.es/d/folder42",
                    }
                ]
            }
        )
    )
    set_post = respx.post(f"{SAPI}/media/set").mock(
        return_value=_ok({"id": 99, "url": "https://cloud.o2online.es/s/99"})
    )
    folder_share_post = respx.post(f"{SAPI}/link/folder").mock(
        return_value=_ok({"id": 55, "url": "https://cloud.o2online.es/d/55", "success": "ok"})
    )

    with _client() as client:
        api = ShareApi(client)
        links = api.list()
        assert [(lk.kind, lk.id) for lk in links] == [("media", "s1"), ("folder", "42")]
        assert links[1].folder_id == "7"

        created_media = api.create("100", expires_at="2026-12-31T00:00:00Z")
        assert created_media.id == "99" and created_media.kind == "media"
        assert set_post.calls[0].request.url.params["action"] == "save"
        assert set_post.calls[1].request.url.params["action"] == "update"

        created_folder = api.create("7", is_folder=True)
        assert created_folder.id == "55" and created_folder.kind == "folder"
        assert folder_share_post.calls.last.request.url.params["action"] == "save"

        api.revoke("99", is_folder=False)
        assert set_post.calls.last.request.url.params["action"] == "delete"
        api.revoke("55", is_folder=True)
        assert link_post.calls.last.request.url.params["action"] == "delete"


@respx.mock
def test_share_cli_commands() -> None:
    SecretStore("default").set("token", TOKEN)
    respx.get(f"{SAPI}/media/folder/root").mock(
        return_value=_ok({"folders": [{"id": 1, "name": "/", "magic": True}]})
    )
    respx.get(f"{SAPI}/media/folder").mock(
        return_value=_ok({"folders": [{"id": 7, "name": "SharedDir", "parentid": 1}]})
    )
    respx.get(f"{SAPI}/media").mock(
        return_value=_ok({"media": [{"id": "m1", "name": "a.txt", "mediatype": "file"}]})
    )
    respx.get(f"{SAPI}/media/set").mock(
        return_value=_ok({"links": [{"id": "s1", "url": "https://cloud.o2online.es/s/1"}]})
    )
    respx.post(f"{SAPI}/link").mock(
        return_value=_ok(
            {"links": [{"id": 42, "folderid": 7, "url": "https://cloud.o2online.es/d/42"}]}
        )
    )
    respx.post(f"{SAPI}/media/set").mock(
        return_value=_ok({"id": "s2", "url": "https://cloud.o2online.es/s/2"})
    )
    respx.post(f"{SAPI}/link/folder").mock(
        return_value=_ok({"id": 43, "url": "https://cloud.o2online.es/d/43"})
    )

    listed = runner.invoke(app, ["share", "list", "--json"])
    assert listed.exit_code == 0
    assert [x["id"] for x in json.loads(listed.stdout)["data"]] == ["s1", "42"]

    created_file = runner.invoke(app, ["share", "create", "/a.txt", "--json"])
    assert created_file.exit_code == 0
    assert json.loads(created_file.stdout)["data"]["id"] == "s2"

    created_folder = runner.invoke(app, ["share", "create", "/SharedDir", "--json"])
    assert created_folder.exit_code == 0
    assert json.loads(created_folder.stdout)["data"]["kind"] == "folder"

    revoked_folder = runner.invoke(app, ["share", "revoke", "42", "--json"])
    assert revoked_folder.exit_code == 0
    assert json.loads(revoked_folder.stdout)["data"] == {"revoked": "42", "kind": "folder"}


@respx.mock
def test_trash_api_cursor_paginates_restores_media_and_folder_and_empties() -> None:
    def _trash_handler(request: httpx.Request) -> httpx.Response:
        action = request.url.params.get("action")
        if action == "empty":
            return _ok({"success": True})
        body = json.loads(request.content.decode()) if request.content else {}
        if body.get("data", {}).get("cursor") == "c2":
            return _ok(
                {
                    "entries": [
                        {"id": 77, "name": "OldDir", "type": "folder"},
                    ]
                }
            )
        return _ok(
            {
                "entries": [
                    {"id": "p1", "name": "pic.jpg", "type": "media", "mediatype": "picture"},
                ],
                "cursor": "c2",
            }
        )

    trash_route = respx.post(f"{SAPI}/media/trash").mock(side_effect=_trash_handler)
    media_restore = respx.post(f"{SAPI}/media").mock(return_value=_ok({"success": True}))
    folder_restore = respx.post(f"{SAPI}/trash/folder").mock(return_value=_ok({"success": True}))

    with _client() as client:
        api = TrashApi(client)
        trashed = api.list()
        assert [(t.kind, t.id, t.mediatype) for t in trashed] == [
            ("media", "p1", "picture"),
            ("folder", "77", "folder"),
        ]

        # Auto-detect media restore -> POST /media?action=restore {data:{pictures:["p1"]}}
        api.restore("p1")
        assert media_restore.calls.last.request.url.params["action"] == "restore"
        assert json.loads(media_restore.calls.last.request.content) == {
            "data": {"pictures": ["p1"]}
        }

        # Auto-detect folder restore -> POST /trash/folder?action=restore {data:{id:77}}
        api.restore("77")
        assert folder_restore.calls.last.request.url.params["action"] == "restore"
        assert json.loads(folder_restore.calls.last.request.content) == {"data": {"id": 77}}

        removed = api.empty()
        assert removed == 2
        assert trash_route.calls.last.request.url.params["action"] == "empty"


@respx.mock
def test_trash_ls_and_restore_cli() -> None:
    SecretStore("default").set("token", TOKEN)
    respx.post(f"{SAPI}/media/trash").mock(
        return_value=_ok(
            {"entries": [{"id": "t1", "name": "old.txt", "type": "media", "mediatype": "file"}]}
        )
    )
    respx.post(f"{SAPI}/media").mock(return_value=_ok({"success": True}))

    ls_res = runner.invoke(app, ["trash", "ls", "--json"])
    assert ls_res.exit_code == 0
    assert json.loads(ls_res.stdout)["data"][0]["id"] == "t1"

    rest_res = runner.invoke(app, ["trash", "restore", "t1", "--json"])
    assert rest_res.exit_code == 0
    assert json.loads(rest_res.stdout)["data"] == {"restored": "t1"}
