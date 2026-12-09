"""EN VIVO · las demás puertas de entrada al mismo producto, sobre la carpeta sandbox.

Índice local (`index` / `--cache`), servidor MCP, puente WebDAV, consola web/API, TUI y demonio.
Cada interfaz debe ver exactamente lo mismo que la CLI y respetar las mismas garantías.
Los servidores escuchan solo en 127.0.0.1 y se cierran al acabar cada prueba.
"""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote

import pytest
from livekit import batch_ok, blob, by_name, names, sha, wait_for, write
from test_05_servidores_http import _boot, _json, serve

from conftest import _ENTRY_CODE, ENTRY, Live

pytestmark = [pytest.mark.live, pytest.mark.mutating]

TEXT = "línea 1: hola ñ\nlínea 2: 日本語\n" * 20


@pytest.fixture(scope="module")
def arbol(live: Live, tmp_path_factory: pytest.TempPathFactory) -> tuple[str, dict[str, Path]]:
    """Árbol remoto de referencia compartido por las pruebas de este módulo."""
    src = tmp_path_factory.mktemp("arbol") / "datos"
    files = {
        "leeme.txt": src / "leeme.txt",
        "docs/informe.pdf": write(src / "docs" / "informe.pdf", 6000, 1),
        "docs/notas.md": write(src / "docs" / "notas.md", 700, 2),
        "media/grande.bin": write(src / "media" / "grande.bin", 150_000, 3),
    }
    files["leeme.txt"].write_text(TEXT, encoding="utf-8")
    remote = live.r("interfaces")
    live.j("mkdir", remote)
    batch_ok(live.j("upload", str(src), "--to", remote, "-r"))
    root = f"{remote}/datos"
    wait_for(
        lambda: len([i for i in live.j("tree", root) if i["mediatype"] != "folder"]) == 4,
        what="árbol de referencia",
    )
    return root, files


# --------------------------------------------------------------------------- índice / caché
def test_indice_refleja_la_nube_y_trabaja_sin_red(live: Live, arbol):
    root, files = arbol
    info = live.j("index", "refresh", root)
    assert info["files"] == 4 and info["folders"] == 2
    assert info["total_bytes"] == sum(p.stat().st_size for p in files.values())
    status = live.j("index", "status")
    assert status["initialized"] is True and status["files"] == 4
    db = Path(status["db_path"])
    assert db.is_file() and oct(db.stat().st_mode & 0o777) == "0o600"
    raw = db.read_bytes()
    assert b"/sapi/download" not in raw and b"&k=" not in raw, "el índice guarda URLs firmadas"

    offline = {"HTTPS_PROXY": "http://127.0.0.1:9", "ALL_PROXY": "http://127.0.0.1:9"}  # sin red
    live_ls = names(live.j("ls", f"{root}/docs"))
    assert names(live.j("ls", f"{root}/docs", "--cache", env_extra=offline)) == live_ls
    assert names(live.j("search", "informe", "--cache", "--in", root, env_extra=offline)) == [
        "informe.pdf"
    ]
    assert names(live.j("index", "search", "*.md", "--glob", "--in", root, env_extra=offline)) == [
        "notas.md"
    ]
    du_live = live.j("du", root)
    du_cache = live.j("du", root, "--cache", env_extra=offline)
    assert (du_cache["total_bytes"], du_cache["files"], du_cache["folders"]) == (
        du_live["total_bytes"],
        du_live["files"],
        du_live["folders"],
    )
    page = live.j("ls", f"{root}/docs", "--cache", "--limit", "1", env_extra=offline)
    assert page["count"] == 1 and page["has_more"] is True and page["generation"] is not None


def test_indice_distingue_ambito_no_cubierto_de_carpeta_vacia(live: Live, arbol):
    root, _ = arbol
    live.j("index", "refresh", root)
    res = live.run("ls", live.remote, "--cache", "--json")
    assert res.ok is False, "una carpeta NO indexada se presentó como si estuviera vacía"
    assert res.error_code in ("not_found", "conflict")


def test_exportar_inventario_y_simular_restauracion(live: Live, arbol, workdir: Path):
    root, files = arbol
    live.j("index", "refresh", root)
    inv = workdir / "inventario.json"
    out = live.j("index", "export", str(inv), "--remote", root)
    assert out["files"] == 4 and oct(inv.stat().st_mode & 0o777) == "0o600"
    text = inv.read_text()
    assert (
        "/sapi/download" not in text
        and "validationkey" not in text.lower()
        and "JSESSIONID" not in text
    )
    target = workdir / "restaurar_aqui"
    target.mkdir()
    report = live.j("jobs", "restore-dry-run", str(inv), str(target))
    assert report["files"] == 4 and report["folders"] == 2 and report["safe_to_restore"] is True
    assert list(target.iterdir()) == [], "la simulación de restauración escribió en el destino"


def test_borrar_el_indice_no_toca_la_nube(live: Live, arbol):
    root, _ = arbol
    live.j("index", "refresh", root)
    assert live.j("index", "clear")["removed"] is True
    assert live.j("index", "status")["initialized"] is False
    assert len([i for i in live.j("tree", root) if i["mediatype"] != "folder"]) == 4


# --------------------------------------------------------------------------- MCP
def _mcp(live: Live, flags: list[str], *messages: dict) -> list[dict]:
    payload = "".join(json.dumps(m) + "\n" for m in messages)
    res = live.run("mcp", *flags, stdin=payload, timeout=300)
    return [json.loads(line) for line in res.out.splitlines()]


def _call(live: Live, flags: list[str], name: str, arguments: dict) -> dict:
    (resp,) = _mcp(
        live,
        flags,
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": f"o2cloud_{name}", "arguments": arguments},
        },
    )
    return resp["result"]


def test_mcp_ve_lo_mismo_que_la_cli(live: Live, arbol):
    root, _ = arbol
    result = _call(live, [], "ls", {"remote": f"{root}/docs"})
    assert result["isError"] is False
    listed = result["structuredContent"]
    items = listed["items"] if isinstance(listed, dict) and "items" in listed else listed
    assert names(items) == names(live.j("ls", f"{root}/docs"))
    text = json.dumps(result)
    assert "/sapi/download" not in text and "&k=" not in text, (
        "MCP entrega URLs firmadas sin --allow-signed-urls"
    )
    stat = _call(live, [], "stat", {"remote": f"{root}/leeme.txt"})
    assert stat["isError"] is False and stat["structuredContent"]["name"] == "leeme.txt"
    missing = _call(live, [], "stat", {"remote": f"{root}/no_existe.txt"})
    assert (
        missing["isError"] is True
        and json.loads(missing["content"][0]["text"])["code"] == "not_found"
    )


def test_mcp_lee_texto_acotado(live: Live, arbol):
    root, _ = arbol
    (listing,) = _mcp(live, [], {"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    schema = next(t for t in listing["result"]["tools"] if t["name"] == "o2cloud_read_text")[
        "inputSchema"
    ]
    limit_key = next(k for k in schema["properties"] if "byte" in k or "max" in k)
    full = _call(live, [], "read_text", {"remote": f"{root}/leeme.txt"})
    assert full["isError"] is False and "línea 1: hola ñ" in json.dumps(full, ensure_ascii=False)
    small = _call(live, [], "read_text", {"remote": f"{root}/leeme.txt", limit_key: 40})
    body = json.dumps(small["structuredContent"], ensure_ascii=False)
    assert len(body) < 600 and "línea 2" not in body.split("línea 1")[-1][60:], (
        "read_text ignoró el límite de bytes"
    )
    huge = _call(
        live, [], "read_text", {"remote": f"{root}/leeme.txt", limit_key: 50 * 1024 * 1024}
    )
    assert huge["isError"] is True, "read_text aceptó un límite por encima de 1 MiB"


def test_mcp_solo_lectura_no_puede_modificar_la_nube(live: Live, arbol):
    root, _ = arbol
    for name, arguments in (
        ("mkdir", {"remote": f"{root}/creado_por_agente"}),
        ("rm", {"remote": f"{root}/leeme.txt"}),
        ("mv", {"src": f"{root}/leeme.txt", "dst": f"{root}/x.txt"}),
    ):
        result = _call(live, [], name, arguments)
        assert (
            result["isError"] is True
            and json.loads(result["content"][0]["text"])["code"] == "permission_denied"
        )
    assert names(live.j("ls", root)) == ["docs", "leeme.txt", "media"]


def test_mcp_con_permiso_de_escritura_crea_pero_no_borra(live: Live, arbol):
    root, _ = arbol
    made = _call(live, ["--allow-write"], "mkdir", {"remote": f"{root}/creado_por_agente"})
    assert made["isError"] is False
    wait_for(
        lambda: by_name(live.j("ls", root), "creado_por_agente"), what="carpeta creada vía MCP"
    )
    denied = _call(live, ["--allow-write"], "rm", {"remote": f"{root}/creado_por_agente"})
    assert denied["isError"] is True
    live.j("rm", f"{root}/creado_por_agente", "--permanent", "--yes")


def test_mcp_descarga_confinada_a_la_raiz_local(live: Live, arbol, workdir: Path):
    root, files = arbol
    allowed = workdir / "permitido"
    allowed.mkdir()
    flags = ["--allow-write", "--allow-local-root", str(allowed)]
    outside = _call(
        live,
        flags,
        "download",
        {"remotes": [f"{root}/docs/notas.md"], "to": str(workdir / "fuera")},
    )
    assert outside["isError"] is True and not (workdir / "fuera").exists()
    inside = _call(
        live, flags, "download", {"remotes": [f"{root}/docs/notas.md"], "to": str(allowed)}
    )
    assert inside["isError"] is False, inside["content"][0]["text"][:300]
    assert sha(allowed / "notas.md") == sha(files["docs/notas.md"])


# --------------------------------------------------------------------------- WebDAV
def _dav(path: str) -> str:
    return quote(path, safe="/")


def test_webdav_lee_la_nube(live: Live, arbol):
    root, files = arbol
    with serve(live, {}, "webdav", "--read-only") as srv:
        status, _, body = srv.request("PROPFIND", _dav(root) + "/", {"Depth": "1"})
        text = body.decode()
        assert status == 207
        for name in ("leeme.txt", "docs", "media"):
            assert name in text
        assert "validationkey" not in text.lower() and "/sapi/download" not in text
        status, h, data = srv.request("GET", _dav(f"{root}/media/grande.bin"))
        assert status == 200 and sha(data) == sha(files["media/grande.bin"])
        assert (
            h["x-content-type-options"] == "nosniff" and "sandbox" in h["content-security-policy"]
        )
        status, h, part = srv.request(
            "GET", _dav(f"{root}/media/grande.bin"), {"Range": "bytes=1000-1999"}
        )
        assert status == 206 and part == files["media/grande.bin"].read_bytes()[1000:2000]
        status, h, _ = srv.request("HEAD", _dav(f"{root}/leeme.txt"))
        assert status == 200 and int(h["content-length"]) == len(TEXT.encode())
        assert srv.request("GET", _dav(f"{root}/no_existe.bin"))[0] == 404
        assert srv.request("PUT", _dav(f"{root}/nuevo.txt"), {}, b"x")[0] == 403


def test_webdav_escribe_como_un_cliente_real(live: Live, arbol):
    """Guardar, sobrescribir, crear carpeta, renombrar, copiar y borrar, como haría rclone."""
    root, _ = arbol
    base = f"{root}/dav"
    with serve(live, {}, "webdav", "--cache-ttl", "0") as srv:
        host = f"http://127.0.0.1:{srv.port}"
        assert srv.request("MKCOL", _dav(base))[0] == 201
        assert srv.request("MKCOL", _dav(base))[0] in (405, 409), (
            "MKCOL sobre una colección existente"
        )
        v1, v2 = blob(5000, 1), blob(7000, 2)
        assert srv.request("PUT", _dav(f"{base}/doc.bin"), {}, v1)[0] == 201
        wait_for(
            lambda: srv.request("GET", _dav(f"{base}/doc.bin"))[0] == 200,
            what="doc.bin legible por DAV",
        )
        assert srv.request("GET", _dav(f"{base}/doc.bin"))[2] == v1
        status = srv.request("PUT", _dav(f"{base}/doc.bin"), {}, v2)[0]
        assert status in (200, 201, 204)
        wait_for(
            lambda: srv.request("GET", _dav(f"{base}/doc.bin"))[2] == v2,
            what="contenido sobrescrito",
        )
        twins = by_name(live.j("ls", base), "doc.bin")
        assert len(twins) == 1, f"guardar dos veces por WebDAV dejó {len(twins)} ficheros «doc.bin»"
        dest = {"Destination": f"{host}{_dav(base)}/renombrado.bin"}
        assert srv.request("MOVE", _dav(f"{base}/doc.bin"), dest)[0] in (201, 204)
        wait_for(lambda: names(live.j("ls", base)) == ["renombrado.bin"], what="renombrado por DAV")
        assert srv.request(
            "COPY", _dav(f"{base}/renombrado.bin"), {"Destination": f"{host}{_dav(base)}/copia.bin"}
        )[0] in (201, 204)
        wait_for(
            lambda: names(live.j("ls", base)) == ["copia.bin", "renombrado.bin"],
            what="copiado por DAV",
        )
        blocked = srv.request(
            "COPY",
            _dav(f"{base}/renombrado.bin"),
            {"Destination": f"{host}{_dav(base)}/copia.bin", "Overwrite": "F"},
        )[0]
        assert blocked == 412, f"COPY con Overwrite: F sobre un destino existente → {blocked}"
        item_id = by_name(live.j("ls", base), "copia.bin")[0]["id"]
        assert srv.request("DELETE", _dav(f"{base}/copia.bin"))[0] == 204
        wait_for(lambda: names(live.j("ls", base)) == ["renombrado.bin"], what="borrado por DAV")
        assert [t for t in live.j("trash", "ls") if t["id"] == item_id], (
            "DELETE por WebDAV no fue a la papelera"
        )


def _raw_http(port: int, request: bytes) -> bytes:
    import contextlib
    import socket

    data = b""
    with socket.create_connection(("127.0.0.1", port), timeout=60) as sock:
        sock.sendall(request)
        sock.shutdown(socket.SHUT_WR)
        with contextlib.suppress(OSError):
            while chunk := sock.recv(65536):
                data += chunk
    return data


@pytest.mark.finding("H-DAV1")
def test_webdav_subida_troceada_no_crea_un_fichero_vacio(live: Live, arbol):
    """`curl -T -` y rclone (tamaño desconocido) suben con `Transfer-Encoding: chunked`.
    El puente debe guardar el contenido o rechazar la petición (411), nunca crear un fichero
    de 0 bytes y responder 201."""
    root, _ = arbol
    with serve(live, {}, "webdav", "--cache-ttl", "0") as srv:
        srv.request("MKCOL", _dav(f"{root}/dav_chunked"))
        body = b"hola mundo"
        req = (
            (
                f"PUT {_dav(root)}/dav_chunked/troceado.txt HTTP/1.1\r\nHost: {srv.host}\r\n"
                "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
            ).encode()
            + b"%x\r\n" % len(body)
            + body
            + b"\r\n0\r\n\r\n"
        )
        status = int(_raw_http(srv.port, req).split(b" ", 2)[1])
    if status in (400, 411, 501):
        return  # rechazo explícito: aceptable
    assert status in (201, 204), status
    hit = wait_for(
        lambda: by_name(live.j("ls", f"{root}/dav_chunked"), "troceado.txt"),
        what="fichero troceado",
    )
    assert hit[0]["size"] == 10, (
        f"subida troceada aceptada ({status}) pero guardada con {hit[0]['size']} bytes"
    )


@pytest.mark.finding("H-DAV2")
def test_webdav_subida_cortada_no_se_guarda(live: Live, arbol):
    """Si el cliente se corta a mitad de la subida, no debe quedar en la nube un fichero
    truncado con aspecto de completo."""
    root, _ = arbol
    with serve(live, {}, "webdav", "--cache-ttl", "0") as srv:
        srv.request("MKCOL", _dav(f"{root}/dav_cortado"))
        req = (
            f"PUT {_dav(root)}/dav_cortado/cortado.bin HTTP/1.1\r\nHost: {srv.host}\r\n"
            "Content-Length: 1000\r\n\r\n"
        ).encode() + b"solo-tres-bytes"[:3]
        _raw_http(srv.port, req)
    import time

    time.sleep(8)
    assert by_name(live.j("ls", f"{root}/dav_cortado"), "cortado.bin") == [], (
        "una subida interrumpida (3 de 1000 bytes) quedó guardada en la nube"
    )


# --------------------------------------------------------------------------- consola web / API
def test_api_web_coincide_con_la_cli(live: Live, arbol):
    root, _ = arbol
    with serve(live, {}, "web", "--read-only") as srv:
        token = _boot(srv.request("GET", "/")[2].decode())["token"]
        auth = {"X-O2Cloud-Token": token}
        session = _json(srv.request("GET", "/api/v1/session", auth)[2])["data"]
        assert session["state"] in ("connected", "active", "verified", "ok"), session["state"]
        assert not re.search(r"\b[0-9a-f]{32}\b", json.dumps(session)), (
            "la sesión de la API expone la clave"
        )
        status, _, body = srv.request("GET", "/api/v1/items?path=" + quote(f"{root}/docs"), auth)
        doc = _json(body)
        assert status == 200 and doc["ok"] is True
        data = doc["data"]
        items = data["items"] if isinstance(data, dict) else data
        assert names(items) == names(live.j("ls", f"{root}/docs"))
        assert "/sapi/download" not in body.decode()
        assert (
            srv.request("GET", "/api/v1/items?path=" + quote(f"{root}/no_existe"), auth)[0] == 404
        )
        storage = _json(srv.request("GET", "/api/v1/storage", auth)[2])
        assert storage["ok"] is True
        for path in (
            "/api/v1/trash",
            "/api/v1/shares",
            "/api/v1/jobs",
            "/api/v1/capabilities",
            "/api/v1/doctor",
        ):
            status, _, body = srv.request("GET", path, auth)
            assert status == 200 and _json(body)["ok"] is True, path


# --------------------------------------------------------------------------- TUI
def test_tui_instantanea_legible(live: Live, arbol):
    root, _ = arbol
    plain = live.run("tui", root, "--plain")
    assert plain.rc == 0 and "\x1b" not in plain.out
    for name in ("docs", "media", "leeme.txt"):
        assert name in plain.out
    snap = live.run("tui", root, "--snapshot", "--width", "60")
    assert (
        snap.rc == 0
        and "docs" in snap.out
        and max(len(line) for line in snap.out.splitlines()) <= 60
    )
    assert live.run("tui", f"{root}/no_existe", "--plain").rc != 0


# --------------------------------------------------------------------------- demonio
def test_demonio_ciclo_de_vida(live: Live, workdir: Path):
    """Arranca el demonio en primer plano (sin autoarranque), lo consulta y lo para por IPC."""
    local = workdir / "vigilada"
    local.mkdir()
    write(local / "f.txt", 500, 1)
    remote = live.r("daemon")
    live.j("mkdir", remote)
    cmd = [
        sys.executable,
        "-c",
        _ENTRY_CODE[ENTRY],
        "daemon",
        "start",
        "--local",
        str(local),
        "--remote",
        remote,
    ]
    proc = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=live.env, cwd=live.cwd
    )  # noqa: S603
    try:
        status = wait_for(
            lambda: (lambda s: s if s.get("running") else None)(live.j("daemon", "status")),
            timeout=30,
            interval=0.5,
            what="demonio en marcha",
        )
        assert status["pid"] == proc.pid and "ipc_token" not in json.dumps(status)
        second = live.run("daemon", "start", "--once", "--json")
        assert second.ok is False, "se pudo arrancar un segundo demonio para el mismo perfil"
        assert live.j("daemon", "pause")["paused"] is True
        assert live.j("daemon", "status")["paused"] is True
        assert live.j("daemon", "resume")["paused"] is False
        live.j("daemon", "stop")
        proc.wait(timeout=30)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
    time.sleep(0.5)
    assert live.j("daemon", "status")["running"] is False
    assert (local / "f.txt").exists(), "el demonio borró un fichero local"
