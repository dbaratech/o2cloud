"""Robustez: estado local corrupto, entradas hostiles y ciclo de vida del demonio (sin red).

Regla del producto: cualquier fallo se comunica con un error legible (sobre JSON con --json),
nunca con una traza de Python, y un servidor local no se cae ni deja de responder por una
entrada malformada. Varias de estas pruebas nacen de hipótesis de lectura de código que aquí
se ejecutan de verdad.
"""

from __future__ import annotations

import base64
import contextlib
import json
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest
from test_05_servidores_http import serve

from conftest import _ENTRY_CODE, ENTRY, Sandbox, assert_ok

pytestmark = pytest.mark.offline


def clean_failure(res, what: str) -> None:
    assert "Traceback" not in res.both(), f"{what}: traza de Python en lugar de un error legible"
    assert res.try_json() is not None, f"{what}: stdout no es un sobre JSON"


def json_documents(text: str) -> list:
    out, dec, i, text = [], json.JSONDecoder(), 0, text.strip()
    while i < len(text):
        obj, i = dec.raw_decode(text, i)
        out.append(obj)
        while i < len(text) and text[i].isspace():
            i += 1
    return out


@pytest.fixture
def state(box: Sandbox) -> Path:
    d = box.state / "default"
    d.mkdir(parents=True)
    return d


# --------------------------------------------------------------------------- estado corrupto
@pytest.mark.finding("F-026")
@pytest.mark.parametrize(
    ("label", "relpath", "content", "cmd"),
    [
        ("indice_corrupto_status", "index.db", "no es sqlite", ["index", "status"]),
        ("indice_corrupto_ls_cache", "index.db", "no es sqlite", ["ls", "/", "--cache"]),
        ("daemon_json_lista", "daemon.json", "[]", ["daemon", "status"]),
        ("trabajo_vacio", "jobs/job-a.json", "{}", ["jobs", "show", "job-a"]),
        ("trabajo_lista", "jobs/job-a.json", "[]", ["jobs", "show", "job-a"]),
        (
            "plan_corrupto",
            "plans/abc123.json",
            "{roto",
            ["sync", ".", "/x", "--apply-plan", "abc123"],
        ),
    ],
)
def test_estado_corrupto_es_error_legible(
    box: Sandbox, state: Path, dead_net: dict, label: str, relpath: str, content: str, cmd: list
):
    target = state / relpath
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content)
    clean_failure(box.run(*cmd, "--json", env_extra=dead_net), label)


@pytest.mark.finding("F-026")
def test_inventario_malformado_es_error_legible(box: Sandbox):
    (box.cwd / "inv.json").write_text('{"entries": ["x"]}')
    clean_failure(box.run("jobs", "restore-dry-run", "inv.json", "dest", "--json"), "inventario")
    assert not (box.cwd / "dest").exists()


@pytest.mark.finding("F-026")
def test_exportar_sobre_un_directorio_es_error_legible(box: Sandbox):
    _seed(box, "[]", complete=True)
    (box.cwd / "undir").mkdir()
    clean_failure(box.run("index", "export", "undir", "--json"), "index export sobre directorio")


@pytest.mark.finding("F-026")
@pytest.mark.parametrize("kind", ["webdav", "web"])
def test_puerto_ocupado_es_error_legible(box: Sandbox, dead_net: dict, kind: str):
    with socket.socket() as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        port = str(blocker.getsockname()[1])
        res = box.run("serve", kind, "--port", port, env_extra=dead_net, timeout=30)
    assert res.rc != 0 and "Traceback" not in res.both(), "puerto ocupado → traza de Python"
    assert "in use" in res.err.lower() or "ocupado" in res.err.lower()


def test_estado_corrupto_que_si_se_gestiona_bien(box: Sandbox, state: Path):
    """Controles positivos: estos casos ya dan un resultado limpio."""
    (state / "daemon.json").write_text("basura")
    assert assert_ok(box.run("daemon", "status", "--json"))["running"] is False
    (state / "jobs").mkdir()
    (state / "jobs" / "job-b.json").write_text("{")
    res = box.run("jobs", "show", "job-b", "--json")
    assert res.error_code == "conflict"
    assert assert_ok(box.run("jobs", "list", "--json"))["items"] == []


# --------------------------------------------------------------------------- índice
def _seed(box: Sandbox, rows: str, *, complete: bool, remote: str = "/") -> None:
    code = (
        "from o2cloud.index import MetadataIndex\n"
        "from o2cloud.api.models import MediaItem as M\n"
        f"MetadataIndex('default').populate_entries({remote!r}, {rows}, complete={complete}, "
        f"issues={None if complete else ['max_pages_reached']!r}, base_url='https://cloud.o2online.es')\n"
    )
    p = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=box.env,
        cwd=box.cwd,
        check=False,
    )
    assert p.returncode == 0, p.stderr[-300:]


ROWS = (
    "[M(id='d1',name='Docs',path='/Docs',mediatype='folder'),"
    " M(id='101',name='a.txt',path='/Docs/a.txt',mediatype='file',size=10,etag='e1'),"
    " M(id='102',name='a.txt',path='/Docs/a.txt',mediatype='file',size=10,etag='e1'),"
    " M(id='103',name='Straße.pdf',path='/Docs/Straße.pdf',mediatype='file',size=20,etag='e3')]"
)


def test_indice_sembrado_funciona_sin_red(box: Sandbox, dead_net: dict):
    _seed(box, ROWS, complete=True)
    st = assert_ok(box.run("index", "status", "--json", env_extra=dead_net))
    assert st["initialized"] is True and st["coverage_state"] == "complete"
    names = [
        i["name"]
        for i in assert_ok(box.run("ls", "/Docs", "--cache", "--json", env_extra=dead_net))
    ]
    assert "Straße.pdf" in names
    page = assert_ok(box.run("ls", "/Docs", "--cache", "--limit", "1", "--json"))
    assert page["coverage_state"] == "complete" and page["has_more"] is True


@pytest.mark.finding("F-029")
def test_indice_parcial_se_senaliza_tambien_sin_paginar(box: Sandbox):
    """Un índice incompleto no puede presentarse como completo: con `--limit` se avisa
    (`incomplete: true`), pero sin él la respuesta es una lista sin ninguna señal."""
    _seed(box, ROWS, complete=False)
    paged = assert_ok(box.run("ls", "/Docs", "--cache", "--limit", "10", "--json"))
    assert paged["incomplete"] is True
    res = box.run("ls", "/Docs", "--cache", "--json")
    assert "incomplete" in res.out or "partial" in res.out, "lista de un índice parcial sin aviso"


@pytest.mark.finding("F-029")
@pytest.mark.parametrize("cmd", [["ls", "/Docs/NoExiste"], ["du", "/NoExiste"]], ids=["ls", "du"])
def test_ruta_inexistente_en_cache_es_not_found_como_en_vivo(box: Sandbox, cmd: list):
    _seed(box, ROWS, complete=True)
    res = box.run(*cmd, "--cache", "--json")
    assert res.ok is False and res.error_code == "not_found", (
        f"{' '.join(cmd)} --cache devuelve éxito vacío para una carpeta que no existe"
    )


@pytest.mark.finding("F-029")
def test_el_indice_conserva_ficheros_homonimos(box: Sandbox):
    """Dos ficheros con el mismo nombre en una carpeta son justo lo que `dedupe` debe encontrar;
    el índice usa la ruta como clave y se queda con uno solo."""
    _seed(box, ROWS, complete=True)
    assert assert_ok(box.run("index", "status", "--json"))["files"] == 3
    report = assert_ok(box.run("dedupe", "/", "--cache", "--by", "etag", "--json"))
    assert report["duplicate_groups"] == 1


# --------------------------------------------------------------------------- MCP
PING = json.dumps({"jsonrpc": "2.0", "id": 2, "method": "ping"}) + "\n"


@pytest.mark.finding("F-027")
def test_mcp_sobrevive_a_json_muy_anidado(box: Sandbox):
    res = box.run("mcp", stdin="[" * 5000 + "\n" + PING, timeout=60)
    assert "Traceback" not in res.err, "el servidor MCP muere con un JSON muy anidado"
    assert json.loads(res.out.splitlines()[-1]) == {"jsonrpc": "2.0", "id": 2, "result": {}}


@pytest.mark.finding("F-027")
def test_mcp_sobrevive_a_un_indice_corrupto(box: Sandbox, state: Path):
    (state / "index.db").write_text("no es sqlite")
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "o2cloud_index_status", "arguments": {}},
    }
    res = box.run("mcp", stdin=json.dumps(call) + "\n" + PING, timeout=60)
    assert "Traceback" not in res.err, "el servidor MCP muere si el índice local está corrupto"
    lines = [json.loads(line) for line in res.out.splitlines()]
    assert lines[0]["result"]["isError"] is True and lines[-1]["id"] == 2


# --------------------------------------------------------------------------- servidores HTTP
def _raw(port: int, request: bytes) -> bytes:
    data = b""
    with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
        s.sendall(request)
        with contextlib.suppress(OSError):
            while chunk := s.recv(65536):
                data += chunk
    return data


@pytest.mark.finding("F-028")
def test_webdav_acepta_contrasenas_con_acentos(box: Sandbox, dead_net: dict):
    """Una contraseña como «contraseña» es normal para un usuario español. Hoy la comparación
    falla internamente y la conexión se corta sin respuesta: el servidor queda inutilizable."""
    extra = {"O2CLOUD_WEBDAV_PASSWORD": "contraseña"}
    with serve(box, dead_net, "webdav", "--auth-user", "qa", extra=extra) as srv:
        cred = base64.b64encode("qa:contraseña".encode()).decode()
        head = f"OPTIONS / HTTP/1.1\r\nHost: {srv.host}\r\nAuthorization: Basic {cred}\r\n\r\n"
        reply = _raw(srv.port, head.encode())
    assert reply.startswith(b"HTTP/1.1 200"), (
        f"respuesta: {reply[:40]!r} (vacío = conexión cortada)"
    )


@pytest.mark.finding("F-028")
@pytest.mark.parametrize(
    "header",
    ["X-O2Cloud-Token: é", "Content-Length: ²"],
    ids=["token_no_ascii", "content_length_raro"],
)
def test_web_responde_siempre_aunque_la_peticion_sea_rara(
    box: Sandbox, dead_net: dict, header: str
):
    with serve(box, dead_net, "web") as srv:
        req = f"POST /api/v1/trash/empty HTTP/1.1\r\nHost: {srv.host}\r\n{header}\r\n\r\n"
        reply = _raw(srv.port, req.encode("latin-1"))
        assert srv.request("GET", "/api/v1/openapi.json")[0] == 200, "el servidor dejó de atender"
    assert reply.startswith(b"HTTP/1.1 4"), f"sin respuesta HTTP (conexión cortada): {reply[:40]!r}"


@pytest.mark.finding("F-030")
def test_web_idioma_declarado_coincide_con_el_contenido(box: Sandbox, dead_net: dict):
    """WCAG 3.1.1: el atributo `lang` debe describir el idioma real de la página."""
    for flag, expected in ((["--lang", "es"], "es"), (["--lang", "en"], "en")):
        with serve(box, dead_net, "web", *flag) as srv:
            html = srv.request("GET", "/")[2].decode()
        assert f'<html lang="{expected}"' in html
        spanish = "Almacenamiento" in html or "Papelera" in html or "Archivos" in html
        assert spanish == (expected == "es"), (
            f"lang={expected} pero el contenido {'es' if spanish else 'no es'} castellano"
        )


@pytest.mark.finding("F-030")
def test_web_el_boton_de_subir_esta_conectado(box: Sandbox, dead_net: dict):
    with serve(box, dead_net, "web") as srv:
        html = srv.request("GET", "/")[2].decode()
    assert 'id="btn-upload"' in html
    script = html[html.rfind("<script") :]
    assert "btn-upload" in script, "el botón «Subir» existe pero ningún código lo gestiona"


# --------------------------------------------------------------------------- demonio
@pytest.fixture
def daemon(box: Sandbox) -> Iterator[subprocess.Popen]:
    proc = subprocess.Popen(  # noqa: S603
        [sys.executable, "-c", _ENTRY_CODE[ENTRY], "daemon", "start"],
        env=box.env, cwd=box.cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )  # fmt: skip
    deadline = time.time() + 20
    while not (box.state / "default" / "daemon.json").exists():
        assert proc.poll() is None and time.time() < deadline, "el demonio no arrancó"
        time.sleep(0.1)
    yield proc
    if proc.poll() is None:
        proc.kill()
        proc.wait()


@pytest.mark.finding("F-025")
def test_daemon_status_da_una_sola_respuesta(box: Sandbox, daemon: subprocess.Popen):
    """Con el demonio en marcha, `daemon status` debe decir una cosa: que está en marcha."""
    res = box.run("daemon", "status", "--json")
    docs = json_documents(res.out)
    assert len(docs) == 1, (
        f"{len(docs)} documentos JSON en stdout: running={[d['data'].get('running') for d in docs]}"
    )
    assert docs[0]["data"]["running"] is True and docs[0]["data"]["pid"] == daemon.pid
    human = box.run("daemon", "status").out.strip().splitlines()
    assert len(human) == 1 and "running" in human[0], human


def test_daemon_pausa_reanuda_y_para_por_ipc(box: Sandbox, daemon: subprocess.Popen):
    assert assert_ok(box.run("daemon", "pause", "--json"))["paused"] is True
    assert assert_ok(box.run("daemon", "resume", "--json"))["paused"] is False
    second = box.run("daemon", "start", "--once", "--json")
    assert second.ok is False and second.error_code == "conflict", "se admitió un segundo demonio"
    assert_ok(box.run("daemon", "stop", "--json"))
    assert daemon.wait(timeout=20) == 0
    assert not (box.state / "default" / "daemon.json").exists(), "quedó el fichero con el token IPC"


@pytest.mark.finding("F-031")
def test_daemon_limpia_su_token_al_recibir_sigterm(box: Sandbox, daemon: subprocess.Popen):
    """SIGTERM es la señal con la que el sistema (launchd, cierre de sesión) para un servicio."""
    daemon.send_signal(signal.SIGTERM)
    daemon.wait(timeout=20)
    leftover = box.state / "default" / "daemon.json"
    assert not leftover.exists(), "tras SIGTERM queda en disco el estado con el token IPC"


@pytest.mark.finding("F-031")
def test_desktop_status_refleja_al_demonio_real(box: Sandbox, daemon: subprocess.Popen):
    assert_ok(box.run("daemon", "pause", "--json"))
    tray = assert_ok(box.run("desktop", "--status", "--json"))
    assert tray.get("paused") is True, (
        f"el estado de escritorio ignora al demonio en marcha: {tray.get('status_text')!r}"
    )


def test_no_quedan_sockets_ni_procesos_tras_parar(box: Sandbox, daemon: subprocess.Popen):
    assert_ok(box.run("daemon", "stop", "--json"))
    daemon.wait(timeout=20)
    assert not list(box.root.rglob("*.sock")), (
        "quedó un socket del demonio en el directorio de estado"
    )
    assert assert_ok(box.run("daemon", "status", "--json"))["running"] is False
