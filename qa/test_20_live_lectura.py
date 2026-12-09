"""EN VIVO · solo lectura sobre la cuenta real.

No modifica nada. Para preservar la privacidad, ninguna aserción incluye nombres, rutas ni
identificadores reales: solo se comparan estructuras, recuentos y conjuntos.
"""

from __future__ import annotations

import json
import re

import pytest

from conftest import FAKE_TOKEN, Live

pytestmark = pytest.mark.live

MEDIATYPES = {"folder", "file", "picture", "video", "audio"}


def _no_capability_urls(doc: object) -> None:
    text = json.dumps(doc)
    assert "/sapi/download" not in text and "&k=" not in text and '"url"' not in text, (
        "un listado expone URLs firmadas de descarga"
    )


def test_identidad_y_cuenta(live_env: Live):
    who = live_env.j("whoami")
    assert set(who) == {"userid", "username", "email", "firstname", "lastname", "msisdn", "active"}
    assert who["userid"] or who["username"], "whoami no identifica la cuenta"
    acct = live_env.j("account")
    assert set(acct) == {"account", "plans"} and acct["account"]["userid"] == who["userid"]
    for plan in acct["plans"]:
        assert set(plan) == {"name", "price", "currency", "period", "quota", "nolimit"}


def test_cuota_coherente(live_env: Live):
    q = live_env.j("quota", "--counts")
    for key in ("quota", "free", "used", "softdeleted"):
        assert isinstance(q[key], int) and q[key] >= 0, key
    if not q["nolimit"]:
        assert q["used"] <= q["quota"]
        assert abs(q["quota"] - q["used"] - q["free"]) <= max(1024 * 1024, q["quota"] // 1000), (
            "used + free no cuadra con la cuota total"
        )
    counts = q["counts"]
    assert counts["total"] == sum(counts[t] for t in ("file", "picture", "video", "audio"))
    assert all(v >= 0 for v in counts.values())


def test_doctor_con_sesion_valida(live_env: Live):
    res = live_env.run("doctor", "--json")
    doc = res.json
    by_target = {i["target"]: i for i in doc["data"]}
    assert by_target["session"]["status"] == "ok"
    assert by_target["credentials"]["status"] == "ok"
    assert doc["ok"] is True and res.rc == 0
    assert FAKE_TOKEN not in res.both()
    assert not re.search(r"\b[0-9a-f]{32}\b", res.both()), (
        "doctor imprime algo con forma de validationKey"
    )


def test_listado_raiz_bien_formado(live_env: Live):
    items = live_env.j("ls", "/")
    assert isinstance(items, list)
    for it in items:
        assert it["mediatype"] in MEDIATYPES and isinstance(it["id"], str) and it["id"]
        assert set(it) <= {
            "id",
            "mediatype",
            "name",
            "path",
            "size",
            "etag",
            "date",
            "folder_id",
            "contenttype",
            "status",
        }
        if it["mediatype"] != "folder":
            assert it.get("name"), "fichero sin nombre en un listado con detalle"
            assert isinstance(it.get("size"), int)
    ids = [i["id"] for i in items]
    assert len(ids) == len(set(ids)), "identificadores repetidos en el listado raíz"
    _no_capability_urls(items)


def test_listado_filtros_y_orden(live_env: Live):
    full = live_env.j("ls", "/")
    folders = live_env.j("ls", "/", "--type", "folder")
    assert {i["id"] for i in folders} == {i["id"] for i in full if i["mediatype"] == "folder"}
    by_name_sorted = live_env.j("ls", "/", "--sort", "name")
    keys = [(i.get("name") or i["id"]).casefold() for i in by_name_sorted]
    assert keys == sorted(keys)
    rev = live_env.j("ls", "/", "--sort", "name", "--reverse")
    assert [i["id"] for i in rev] == [i["id"] for i in reversed(by_name_sorted)] or sorted(
        i["id"] for i in rev
    ) == sorted(i["id"] for i in by_name_sorted)
    by_size = [
        i.get("size") if i.get("size") is not None else -1
        for i in live_env.j("ls", "/", "--sort", "size")
    ]
    assert by_size == sorted(by_size)
    big = live_env.j("ls", "/", "--min-size", "1")
    assert all(i.get("size", 0) >= 1 for i in big) and all(i["mediatype"] != "folder" for i in big)


def test_sin_detalle_devuelve_los_mismos_elementos(live_env: Live):
    full = {i["id"] for i in live_env.j("ls", "/")}
    sparse = {i["id"] for i in live_env.j("ls", "/", "--no-detail")}
    assert sparse == full


def test_paginacion_recorre_todo_sin_duplicar(live_env: Live):
    full = [i["id"] for i in live_env.j("ls", "/", "--sort", "name")]
    seen: list[str] = []
    cursor = None
    for _ in range(len(full) + 3):
        args = ["ls", "/", "--sort", "name", "--limit", "3"] + (
            ["--cursor", cursor] if cursor else []
        )
        page = live_env.j(*args)
        assert page["count"] == len(page["items"]) <= 3 and page["limit"] == 3
        assert page["has_more"] == (page["next_cursor"] is not None)
        assert page["incomplete"] is False
        seen += [i["id"] for i in page["items"]]
        cursor = page["next_cursor"]
        if cursor is None:
            break
    assert seen == full, "la paginación no reproduce el listado completo en el mismo orden"


def test_cursor_de_otra_consulta_se_rechaza(live_env: Live):
    page = live_env.j("ls", "/", "--limit", "1")
    if page["next_cursor"] is None:
        pytest.skip("la raíz tiene un solo elemento")
    res = live_env.run(
        "ls", "/", "--limit", "1", "--sort", "size", "--cursor", page["next_cursor"], "--json"
    )
    assert res.ok is False and res.error_code == "usage"


def test_tree_nivel_1_equivale_a_ls(live_env: Live):
    ls_ids = {i["id"] for i in live_env.j("ls", "/")}
    tree_ids = {i["id"] for i in live_env.j("tree", "/", "-L", "1")}
    assert tree_ids == ls_ids
    tree = live_env.j("tree", "/", "-L", "1")
    assert all(i.get("path", "").startswith("/") for i in tree)
    _no_capability_urls(tree)


def test_stat_de_la_raiz_y_de_una_carpeta(live_env: Live):
    root = live_env.j("stat", "/")
    assert root["mediatype"] == "folder" and root["name"] == "/"
    folders = [
        i
        for i in live_env.j("ls", "/", "--type", "folder")
        if i.get("name") and "/" not in i["name"]
    ]
    names_count: dict[str, int] = {}
    for f in folders:
        names_count[f["name"]] = names_count.get(f["name"], 0) + 1
    unique = [f for f in folders if names_count[f["name"]] == 1]
    if not unique:
        pytest.skip("no hay carpetas de nombre único en la raíz")
    target = unique[0]
    st = live_env.j("stat", "/" + target["name"])
    assert st["id"] == target["id"] and st["mediatype"] == "folder"
    assert st["folder_id"] == root["id"], "la carpeta raíz no figura como padre"


def test_no_encontrado_es_3(live_env: Live):
    for cmd in (
        ["stat", "/_qa_no_existe_/x.txt"],
        ["ls", "/_qa_no_existe_"],
        ["stat", "999999999999999"],
        ["url", "/_qa_no_existe.bin"],
    ):
        res = live_env.run(*cmd, "--json")
        assert res.ok is False and res.error_code == "not_found", f"{cmd[0]}: {res.brief()}"


def test_papelera_enlaces_y_albumes_tienen_forma_estable(live_env: Live):
    for it in live_env.j("trash", "ls"):
        assert set(it) == {"id", "kind", "name", "mediatype", "original_path", "deleted_at"}
        assert it["kind"] in ("media", "folder")
    for it in live_env.j("share", "list"):
        assert set(it) == {
            "id",
            "kind",
            "name",
            "item_id",
            "item_ids",
            "folder_id",
            "url",
            "expires_at",
            "expiry_confirmed",
            "expiry_status",
            "expiry_error",
            "scope",
        }
    for it in live_env.j("labels"):
        assert set(it) == {"id", "name", "type", "count", "shared", "date"}
    paged = live_env.j("trash", "ls", "--limit", "2")
    assert paged["count"] <= 2 and {"items", "next_cursor", "has_more"} <= set(paged)


def test_salida_humana_no_revienta_ni_inyecta_control(live_env: Live):
    for cmd in (
        ["ls", "/"],
        ["quota"],
        ["whoami"],
        ["trash", "ls"],
        ["labels"],
        ["share", "list"],
        ["tree", "/", "-L", "1"],
    ):
        res = live_env.run(*cmd)
        assert res.rc == 0 and "Traceback" not in res.both(), cmd[0]
        assert "\x1b" not in res.out, f"{cmd[0]}: secuencias de escape en la salida"
        assert not re.search(r"\b[0-9a-f]{32}\b", res.err), "algo con forma de token en stderr"


def test_verbose_no_filtra_la_sesion_real(live_env: Live):
    """Con la sesión REAL: los logs de depuración no pueden contener la clave ni la cookie."""
    res = live_env.run("ls", "/", "--no-detail", "--json", "--verbose")
    assert res.ok is True
    assert "validationkey=" not in res.err.lower().replace("validationkey=***redacted***", "")
    assert "JSESSIONID=" not in res.err.replace("JSESSIONID=***REDACTED***", "")
    assert not re.search(r"\b[0-9a-f]{32}\b", res.err), (
        "cadena de 32 hex (validationKey) en los logs"
    )


def test_campo_command_coincide_con_el_comando(live_env: Live):
    for cmd, expected in (
        (["quota"], "quota"),
        (["ls", "/"], "ls"),
        (["whoami"], "whoami"),
        (["labels"], "labels"),
    ):
        assert live_env.run(*cmd, "--json").json["command"] == expected
