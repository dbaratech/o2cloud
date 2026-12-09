"""Sesión caducada o inválida contra el servidor REAL de O2 (sin sesión válida).

Es el fallo más frecuente en producción: la sesión dura horas y no se renueva sola. Cada
comando debe responder con el sobre `auth` y código 2, rápido, sin traza y sin efectos locales.

Se usan credenciales SINTÉTICAS inyectadas por entorno: el servidor las rechaza. Volumen
deliberadamente bajo (una petición por comando). Requiere ``O2CLOUD_QA_NET=1``.
"""

from __future__ import annotations

import base64
import json

import pytest
from test_05_servidores_http import _boot, _json, serve

from conftest import FAKE_JSESSION, FAKE_TOKEN, Sandbox, assert_error

pytestmark = pytest.mark.net

READS = [
    ["whoami"],
    ["account"],
    ["quota"],
    ["ls", "/"],
    ["tree", "/", "-L", "1"],
    ["stat", "/cualquiera.txt"],
    ["du", "/"],
    ["search", "x"],
    ["labels"],
    ["trash", "ls"],
    ["share", "list"],
    ["url", "/cualquiera.txt"],
    ["index", "refresh", "/"],
]
WRITES = [
    ["mkdir", "/_qa_no_debe_crearse"],
    ["rm", "/_qa_no_existe"],
    ["mv", "/_qa_a", "/_qa_b"],
    ["cp", "/_qa_a", "/_qa_b"],
    ["trash", "restore", "999999999999"],
    ["share", "revoke", "999999999999"],
]


@pytest.mark.parametrize("cmd", READS + WRITES, ids=[" ".join(c[:2]) for c in READS + WRITES])
def test_cada_comando_responde_auth_2(box: Sandbox, fake_creds: dict, cmd: list):
    res = box.run(*cmd, "--json", env_extra=fake_creds, timeout=60)
    assert_error(res, "auth")
    assert FAKE_TOKEN not in res.both() and FAKE_JSESSION not in res.both()
    # Sin umbral de tiempo: la latencia del servidor real varía; un cuelgue lo corta `timeout`.


def test_mensaje_humano_dice_como_arreglarlo(box: Sandbox, fake_creds: dict):
    res = box.run("ls", "/", env_extra=fake_creds)
    assert res.rc == 2 and res.out == ""
    assert "o2cloud login" in res.err, "el error de sesión no indica el siguiente paso"


def test_lote_con_sesion_invalida_sale_con_auth(box: Sandbox, fake_creds: dict):
    """Todos los elementos fallan por la misma causa → código de esa causa (2), no 8."""
    (box.cwd / "a.txt").write_text("a")
    (box.cwd / "b.txt").write_text("b")
    res = box.run(
        "upload", "a.txt", "b.txt", "--to", "/", "--json", env_extra=fake_creds, timeout=60
    )
    doc = res.json
    assert doc["ok"] is False and doc["error"]["code"] == "auth"
    assert res.rc == 2


@pytest.mark.finding("F-024")
@pytest.mark.parametrize(
    "cmd",
    [["upload", "a.txt", "b.txt", "--to", "/"], ["download", "/x", "/y", "--to", "dest"]],
    ids=["upload", "download"],
)
def test_los_comandos_de_lote_siempre_devuelven_data(box: Sandbox, fake_creds: dict, cmd: list):
    """agent-usage §2: en un lote «`data` is always present, even on failure» (un elemento por
    cada origen). Un agente que recorre `doc["data"]` no debe encontrarse con que no existe."""
    (box.cwd / "a.txt").write_text("a")
    (box.cwd / "b.txt").write_text("b")
    doc = box.run(*cmd, "--json", env_extra=fake_creds, timeout=60).json
    assert "data" in doc, f"sobre de lote sin `data`: claves={sorted(doc)}"
    assert len(doc["data"]) == 2 and {i["status"] for i in doc["data"]} == {"failed"}
    assert {i["code"] for i in doc["data"]} == {"auth"}


def test_download_con_sesion_invalida_no_deja_restos(box: Sandbox, fake_creds: dict):
    res = box.run(
        "download", "/x.bin", "--to", "dest", "--resume", "--json", env_extra=fake_creds, timeout=60
    )
    assert res.json["data"][0]["code"] == "auth" and res.rc == 2
    assert not (box.cwd / "dest").exists(), "la descarga fallida creó ficheros locales"
    assert [p for p in box.cwd.rglob("*") if p.is_file()] == []


def test_cat_con_sesion_invalida_no_escribe_en_stdout(box: Sandbox, fake_creds: dict):
    res = box.run("cat", "/x.bin", env_extra=fake_creds, timeout=60)
    assert res.rc == 2 and res.out == "" and "error [auth]" in res.err


def test_sync_con_sesion_invalida_no_toca_nada(box: Sandbox, fake_creds: dict):
    local = box.cwd / "local"
    local.mkdir()
    (local / "a.txt").write_text("contenido")
    for flags in (["--dry-run"], ["--up"], ["--two-way", "--delete"]):
        res = box.run(
            "sync", "local", "/_qa_sync", *flags, "--json", env_extra=fake_creds, timeout=60
        )
        assert_error(res, "auth")
    assert (local / "a.txt").read_text() == "contenido"
    status = box.run("sync", "local", "/_qa_sync", "--status", "--json").json["data"]
    assert status["initialized"] is False, "un sync que falló por sesión creó una baseline"


def test_watch_se_detiene_al_primer_fallo_de_sesion(box: Sandbox, fake_creds: dict):
    """CHANGELOG: `--watch` se para de inmediato con exit 2 y deja un trabajo «needs_session»."""
    (box.cwd / "local").mkdir()
    res = box.run(
        "sync", "local", "/_qa_sync", "--up", "--watch", "--interval", "1", "--max-runs", "5", "--events",
        env_extra=fake_creds, timeout=60,
    )  # fmt: skip
    assert res.rc == 2, f"watch con sesión inválida salió con {res.rc}"
    events = [json.loads(line) for line in res.out.splitlines() if line.startswith("{")]
    assert [e["event"] for e in events] == ["needs_session"], (
        "siguió iterando tras perder la sesión"
    )
    jobs = box.run("jobs", "list", "--state", "needs_session", "--json").json["data"]
    assert jobs["count"] == 1
    assert events[0]["job_id"] == jobs["items"][0]["job_id"]


@pytest.mark.finding("F-011")
def test_doctor_online_detecta_la_sesion_caducada_con_codigo_2(box: Sandbox, fake_creds: dict):
    res = box.run("doctor", "--json", env_extra=fake_creds, timeout=60)
    session = next(i for i in res.json["data"] if i["target"] == "session")
    assert session["status"] == "failed" and session["code"] == "auth"
    assert res.rc == 2, (
        f"doctor con sesión caducada sale con {res.rc} (la guía dice que 2 = caducada)"
    )


def test_login_verify_rechaza_y_no_persiste(box: Sandbox):
    cookie = f"JSESSIONID={FAKE_JSESSION}; validationKey={FAKE_TOKEN}"
    res = box.run("login", "--import-cookie", "-", "--verify", "--json", stdin=cookie, timeout=60)
    assert_error(res, "auth")
    assert not (box.state / "default" / "session.json").exists()


def test_mcp_informa_auth_y_sigue_vivo(box: Sandbox, fake_creds: dict):
    lines = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "o2cloud_quota", "arguments": {}},
        },
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    res = box.run(
        "mcp", stdin="".join(json.dumps(m) + "\n" for m in lines), env_extra=fake_creds, timeout=60
    )
    first, second = (json.loads(line) for line in res.out.splitlines())
    assert first["result"]["isError"] is True
    assert json.loads(first["result"]["content"][0]["text"])["code"] == "auth"
    assert second == {"jsonrpc": "2.0", "id": 2, "result": {}}


def test_consola_web_distingue_sesion_caducada(box: Sandbox, fake_creds: dict):
    with serve(box, fake_creds, "web") as srv:
        token = _boot(srv.request("GET", "/")[2].decode())["token"]
        auth = {"X-O2Cloud-Token": token}
        status, _, body = srv.request("GET", "/api/v1/session", auth)
        session = _json(body)["data"]
        assert status == 200 and session["state"] in (
            "expired",
            "unauthenticated",
            "needs_session",
        ), session["state"]
        status, _, body = srv.request("GET", "/api/v1/items?path=/", auth)
        assert status == 401 and _json(body)["error"]["code"] == "auth"
        assert FAKE_TOKEN not in body.decode()


def test_webdav_no_confunde_sesion_caducada_con_su_propia_contrasena(
    box: Sandbox, fake_creds: dict
):
    """Si la sesión de O2 caduca, el puente NO debe responder 401 + WWW-Authenticate: el cliente
    (Finder, rclone) interpretaría que la contraseña del propio WebDAV es incorrecta y volvería
    a pedirla en bucle. Debe ser un error de pasarela (502/503) con mensaje claro."""
    extra = {**fake_creds, "O2CLOUD_WEBDAV_PASSWORD": "pw-sintetica"}
    cred = base64.b64encode(b"qa:pw-sintetica").decode()
    with serve(box, extra, "webdav", "--read-only", "--auth-user", "qa") as srv:
        status, headers, body = srv.request(
            "PROPFIND", "/", {"Authorization": f"Basic {cred}", "Depth": "1"}
        )
    assert status != 207
    assert not (status == 401 and "www-authenticate" in headers), (
        "la sesión caducada de O2 se presenta como fallo de la contraseña de WebDAV"
    )
    assert status in (502, 503), f"sesión caducada → {status} {body[:80]!r}"
