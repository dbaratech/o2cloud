"""Servidores locales: consola web + API v1 (`serve web`) y puente WebDAV (`serve webdav`).

Caja negra sobre socket real. Garantías de la prueba:
* los servidores escuchan SOLO en 127.0.0.1, en un puerto libre que elige el sistema;
* credenciales sintéticas + proxy muerto: ninguna petición puede llegar a O2;
* cada prueba termina únicamente el proceso que ella misma arrancó.
"""

from __future__ import annotations

import base64
import contextlib
import http.client
import json
import re
import socket
import subprocess
import sys
import time
from collections.abc import Iterator

import pytest

from conftest import _ENTRY_CODE, ENTRY, FAKE_JSESSION, FAKE_TOKEN, Sandbox

pytestmark = pytest.mark.offline

WEBDAV_PASSWORD = "pw-sintetica-qa"  # noqa: S105 - valor sintético


class Server:
    def __init__(self, proc: subprocess.Popen, port: int) -> None:
        self.proc, self.port = proc, port
        self.host = f"127.0.0.1:{port}"

    def request(
        self,
        method: str,
        path: str,
        headers: dict | None = None,
        body: bytes | None = None,
        host: str | None = None,
    ) -> tuple[int, dict, bytes]:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=30)
        hdrs = dict(headers or {})
        conn.putrequest(method, path, skip_host=True, skip_accept_encoding=True)
        conn.putheader("Host", self.host if host is None else host)
        if body is not None:
            hdrs.setdefault("Content-Length", str(len(body)))
        for k, v in hdrs.items():
            conn.putheader(k, v)
        conn.endheaders()
        if body is not None:
            # Rechazo temprano: el servidor puede contestar y cerrar sin leer el cuerpo completo.
            with contextlib.suppress(BrokenPipeError, ConnectionResetError):
                conn.send(body)
        resp = conn.getresponse()
        data = resp.read()
        out = (resp.status, {k.lower(): v for k, v in resp.getheaders()}, data)
        conn.close()
        return out

    def stop(self) -> str:
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        return (self.proc.stderr.read() if self.proc.stderr else "") or ""


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextlib.contextmanager
def serve(box: Sandbox, dead_net: dict, *args: str, extra: dict | None = None) -> Iterator[Server]:
    port = _free_port()
    proc = subprocess.Popen(  # noqa: S603 - argv fijo
        [sys.executable, "-c", _ENTRY_CODE[ENTRY], "serve", *args, "--port", str(port)],
        env={**box.env, **dead_net, **(extra or {})},
        cwd=box.cwd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    server = Server(proc, port)
    try:
        deadline = time.time() + 25
        while True:
            if proc.poll() is not None:
                raise AssertionError(
                    f"el servidor terminó al arrancar: {proc.stderr.read()[-400:]}"
                )
            try:
                with socket.create_connection(("127.0.0.1", port), timeout=0.3):
                    break
            except OSError:
                if time.time() > deadline:
                    raise AssertionError("el servidor no abrió el puerto en 25 s") from None
                time.sleep(0.1)
        yield server
    finally:
        server.stop()


def _boot(html: str) -> dict:
    m = re.search(r'<script id="o2cloud-boot"[^>]*>(.*?)</script>', html, re.S)
    assert m, "no se encontró el bloque de arranque de la consola"
    return json.loads(m.group(1))


def _json(data: bytes) -> dict:
    doc = json.loads(data)
    assert isinstance(doc, dict)
    return doc


# =========================================================================== consola web
@pytest.fixture
def web(box: Sandbox, dead_net: dict) -> Iterator[tuple[Server, dict]]:
    with serve(box, dead_net, "web") as srv:
        status, _, body = srv.request("GET", "/")
        assert status == 200
        token = _boot(body.decode())["token"]
        yield srv, {"X-O2Cloud-Token": token}


@pytest.fixture
def web_ro(box: Sandbox, dead_net: dict) -> Iterator[tuple[Server, dict]]:
    with serve(box, dead_net, "web", "--read-only") as srv:
        _, _, body = srv.request("GET", "/")
        boot = _boot(body.decode())
        assert boot["readOnly"] is True
        yield srv, {"X-O2Cloud-Token": boot["token"], "Content-Type": "application/json"}


def test_web_cabeceras_de_seguridad(web):
    srv, _ = web
    status, h, body = srv.request("GET", "/")
    csp = h["content-security-policy"]
    assert "'unsafe-inline'" not in csp and "'unsafe-eval'" not in csp
    for directive in (
        "default-src 'none'",
        "form-action 'self'",
        "base-uri 'none'",
        "frame-ancestors 'none'",
        "object-src 'none'",
    ):
        assert directive in csp, f"falta {directive!r} en la CSP"
    assert h["x-content-type-options"] == "nosniff"
    assert h["referrer-policy"] == "no-referrer"
    assert h["cross-origin-resource-policy"] == "same-origin"
    assert h["cache-control"] == "no-store"
    assert "access-control-allow-origin" not in h, (
        "CORS abierto en un servidor local con credenciales"
    )
    html = body.decode()
    # Comprobación negativa sobre el HTML servido (sumideros de XSS); esta prueba no evalúa código.
    assert "innerHTML" not in html and "onclick=" not in html and "eval(" not in html


def test_web_nonce_distinto_por_respuesta_y_token_estable(web):
    srv, auth = web
    seen = set()
    for _ in range(3):
        _, h, body = srv.request("GET", "/")
        nonce = re.search(r"'nonce-([^']+)'", h["content-security-policy"]).group(1)
        seen.add(nonce)
        html = body.decode()
        assert f'nonce="{nonce}"' in html, "el nonce de la CSP no coincide con el del HTML"
        assert _boot(html)["token"] == auth["X-O2Cloud-Token"]
    assert len(seen) == 3, "el nonce de la CSP se reutiliza entre respuestas"
    assert len(auth["X-O2Cloud-Token"]) >= 32


def test_web_openapi_describe_la_api(web):
    srv, auth = web
    status, _, body = srv.request("GET", "/api/v1/openapi.json", auth)
    spec = _json(body)
    assert status == 200 and spec["openapi"].startswith("3.1")
    paths = spec["paths"]
    for expected in (
        "/api/v1/session",
        "/api/v1/items",
        "/api/v1/jobs",
        "/api/v1/trash",
        "/api/v1/shares",
        "/api/v1/capabilities",
    ):
        assert expected in paths


def test_web_toda_ruta_get_exige_token(web):
    srv, auth = web
    spec = _json(srv.request("GET", "/api/v1/openapi.json", auth)[2])
    protected = [
        p
        for p, ops in spec["paths"].items()
        if "get" in ops and "{" not in p and not p.endswith("openapi.json")
    ]
    assert len(protected) >= 7
    for path in protected:
        for hdrs in ({}, {"X-O2Cloud-Token": "x" * 43}, {"X-O2Cloud-Token": ""}):
            status, _, body = srv.request("GET", path, hdrs)
            assert status == 401, f"{path} accesible sin token válido ({status})"
            assert _json(body)["ok"] is False


@pytest.mark.parametrize(
    ("label", "headers", "host"),
    [
        ("host_atacante", {}, "attacker.example:{port}"),
        ("host_otro_puerto", {}, "127.0.0.1:1"),
        ("host_ip_lan", {}, "192.168.1.10:{port}"),
        ("origin_cruzado", {"Origin": "https://evil.example"}, None),
        ("origin_loopback_otro_puerto", {"Origin": "http://127.0.0.1:9999"}, None),
        ("origin_https_mismo_host", {"Origin": "https://127.0.0.1:{port}"}, None),
        ("origin_null", {"Origin": "null"}, None),
        ("fetch_site_cross_site", {"Sec-Fetch-Site": "cross-site"}, None),
    ],
)
def test_web_bloquea_dns_rebinding_y_csrf(web, label: str, headers: dict, host: str | None):
    """Una web maliciosa abierta en el navegador no puede hablar con la consola local."""
    srv, auth = web
    hdrs = {k: v.format(port=srv.port) for k, v in headers.items()}
    real_host = host.format(port=srv.port) if host else None
    for path in ("/", "/api/v1/session", "/api/v1/items?path=/"):
        status, _, body = srv.request("GET", path, {**auth, **hdrs}, host=real_host)
        assert status in (403, 421), f"{label}: {path} respondió {status}"
        assert auth["X-O2Cloud-Token"] not in body.decode("utf-8", "replace"), (
            "el token se filtró en un rechazo"
        )


def test_web_origen_legitimo_si_pasa(web):
    srv, auth = web
    ok = {**auth, "Origin": f"http://127.0.0.1:{srv.port}", "Sec-Fetch-Site": "same-origin"}
    assert srv.request("GET", "/api/v1/session", ok)[0] == 200
    assert srv.request("GET", "/api/v1/session", auth, host=f"localhost:{srv.port}")[0] == 200


def test_web_sin_sesion_informa_estado_y_no_filtra(web):
    srv, auth = web
    status, _, body = srv.request("GET", "/api/v1/session", auth)
    doc = _json(body)
    assert (
        status == 200
        and doc["ok"] is True
        and doc["data"]["state"] in ("offline", "expired", "unauthenticated")
    )
    for path in ("/api/v1/session", "/api/v1/doctor", "/api/v1/capabilities", "/api/v1/jobs"):
        text = srv.request("GET", path, auth)[2].decode("utf-8", "replace")
        assert FAKE_TOKEN not in text and FAKE_JSESSION not in text, f"{path} filtra credenciales"


def test_web_red_caida_es_503_con_codigo_network(web):
    srv, auth = web
    status, _, body = srv.request("GET", "/api/v1/items?path=/", auth)
    doc = _json(body)
    assert status in (502, 503) and doc["error"]["code"] == "network"
    assert FAKE_TOKEN not in body.decode()


def test_web_parametros_invalidos_son_400(web):
    srv, auth = web
    for query in ("limit=abc", "limit=1.5", "limit=1e3", "limit=0x10"):
        status, _, body = srv.request("GET", f"/api/v1/items?path=/&{query}", auth)
        assert status == 400, f"{query} → {status} {body[:120]!r}"


@pytest.mark.finding("F-010")
def test_web_limit_fuera_de_rango_no_llega_a_la_red(web):
    srv, auth = web
    for query in ("limit=0", "limit=-1", "limit=1001", "limit=99999999999999999999"):
        status, _, body = srv.request("GET", f"/api/v1/items?path=/&{query}", auth)
        assert status == 400, (
            f"{query} → {status} ({_json(body)['error']['code']}): validación tras la red"
        )


def test_web_rutas_y_metodos_desconocidos(web):
    srv, auth = web
    for method, path in (
        ("GET", "/api/v1/nope"),
        ("GET", "/../../etc/passwd"),
        ("GET", "/api/v2/session"),
        ("PUT", "/api/v1/session"),
    ):
        status, h, body = srv.request(method, path, auth)
        assert status in (404, 405, 501), f"{method} {path} → {status}"
        assert b"root:" not in body


def test_web_post_malformado_y_gigante(web):
    srv, auth = web
    j = {**auth, "Content-Type": "application/json"}
    status, _, body = srv.request("POST", "/api/v1/items/copy", j, b"{roto")
    assert status == 400, f"JSON malformado → {status} {body[:120]!r}"
    status, _, body = srv.request("POST", "/api/v1/items/copy", j, b"[1,2,3]")
    assert status == 400, f"JSON no-objeto → {status} {body[:120]!r}"
    huge = b'{"src":"' + b"a" * (8 * 1024 * 1024) + b'"}'
    status, _, _ = srv.request("POST", "/api/v1/items/copy", j, huge)
    assert status in (400, 413), f"cuerpo de 8 MiB aceptado ({status})"


def test_web_post_exige_token_y_confirmaciones(web):
    srv, auth = web
    j = {**auth, "Content-Type": "application/json"}
    assert (
        srv.request(
            "POST", "/api/v1/trash/empty", {"Content-Type": "application/json"}, b'{"confirm":true}'
        )[0]
        == 401
    )
    status, _, body = srv.request("POST", "/api/v1/trash/empty", j, b"{}")
    assert status == 400 and "confirm" in _json(body)["error"]["message"]
    status, _, _ = srv.request("POST", "/api/v1/trash/empty", j, b'{"confirm":"si"}')
    assert status == 400, "trash/empty acepta una confirmación que no es el booleano true"


def test_web_importar_sesion_nunca_persiste_sin_verificar(web, box: Sandbox):
    """Importar credenciales por la API local solo vale si se verifican contra O2 primero."""
    srv, auth = web
    j = {**auth, "Content-Type": "application/json"}
    cookie = f"JSESSIONID=a; validationKey={FAKE_TOKEN}"
    status, _, _ = srv.request(
        "POST", "/api/v1/session/import", j, json.dumps({"value": cookie, "verify": False}).encode()
    )
    assert status == 400
    for payload in (
        {"value": cookie},
        {"value": cookie, "verify": True},
        {"value": cookie, "verify": "false"},
        {"value": cookie, "verify": 0},
    ):
        status, _, body = srv.request(
            "POST", "/api/v1/session/import", j, json.dumps(payload).encode()
        )
        assert status != 200, (
            f"verify={payload.get('verify')!r} importó sin poder verificar (red caída)"
        )
        assert FAKE_TOKEN not in body.decode()
    assert not (box.state / "default" / "session.json").exists(), (
        "se guardó una sesión no verificada"
    )


def test_web_solo_lectura_bloquea_todas_las_mutaciones(web_ro):
    srv, j = web_ro
    spec = _json(srv.request("GET", "/api/v1/openapi.json", j)[2])
    mutating = [
        (
            verb.upper(),
            path.replace("{job_id}", "j1").replace("{item_key}", "k1").replace("{share_id}", "1"),
        )
        for path, ops in spec["paths"].items()
        for verb in ops
        if verb in ("post", "delete", "put", "patch") and path != "/api/v1/session/import"
    ]
    assert len(mutating) >= 8
    leaked = []
    for verb, path in mutating:
        body = json.dumps(
            {
                "confirm": True,
                "verify": True,
                "value": "x",
                "path": "/qa",
                "src": "/a",
                "dst": "/b",
                "ids": ["1"],
                "choose": "skip",
            }
        ).encode()
        status, _, data = srv.request(verb, path, j, body)
        if status != 403:
            leaked.append(f"{verb} {path} → {status} {data[:80]!r}")
    assert not leaked, "mutaciones no bloqueadas en --read-only: " + "; ".join(leaked)


def test_web_solo_lectura_rechaza_importar_sin_verificar(web_ro):
    srv, j = web_ro
    payload = json.dumps(
        {"value": f"JSESSIONID=a; validationKey={FAKE_TOKEN}", "verify": False}
    ).encode()
    assert srv.request("POST", "/api/v1/session/import", j, payload)[0] == 403


def test_web_solo_lectura_sigue_leyendo(web_ro):
    srv, j = web_ro
    assert srv.request("GET", "/api/v1/session", j)[0] == 200
    assert srv.request("GET", "/api/v1/jobs", j)[0] == 200


# =========================================================================== WebDAV
@pytest.fixture
def dav(box: Sandbox, dead_net: dict) -> Iterator[Server]:
    with serve(box, dead_net, "webdav") as srv:
        yield srv


@pytest.fixture
def dav_auth(box: Sandbox, dead_net: dict) -> Iterator[tuple[Server, dict]]:
    extra = {"O2CLOUD_WEBDAV_PASSWORD": WEBDAV_PASSWORD}
    with serve(box, dead_net, "webdav", "--read-only", "--auth-user", "qa", extra=extra) as srv:
        cred = base64.b64encode(f"qa:{WEBDAV_PASSWORD}".encode()).decode()
        yield srv, {"Authorization": f"Basic {cred}"}


def test_webdav_options_declara_sus_capacidades(dav: Server):
    status, h, _ = dav.request("OPTIONS", "/")
    assert status == 200 and h["dav"].startswith("1")
    allowed = {m.strip() for m in h["allow"].split(",")}
    assert {
        "OPTIONS",
        "GET",
        "HEAD",
        "PROPFIND",
        "PUT",
        "DELETE",
        "MKCOL",
        "MOVE",
        "COPY",
    } <= allowed


@pytest.mark.parametrize(
    "host",
    [
        "attacker.example:{port}",
        "127.0.0.1:1",
        "",
        "10.0.0.5:{port}",
        "evil.127.0.0.1.nip.io:{port}",
    ],
)
def test_webdav_valida_host(dav: Server, host: str):
    for method in ("OPTIONS", "PROPFIND", "GET", "PUT", "DELETE"):
        status, _, _ = dav.request(
            method,
            "/x",
            {"Depth": "0"},
            b"x" if method == "PUT" else None,
            host=host.format(port=dav.port),
        )
        assert status in (400, 403, 421), f"{method} con Host={host!r} → {status}"


def test_webdav_limites_de_cuerpo_y_xml(dav: Server):
    big = b"<a>" + b"x" * 70_000 + b"</a>"
    assert dav.request("PROPFIND", "/", {"Depth": "0"}, big)[0] == 413
    dtd = b'<?xml version="1.0"?><!DOCTYPE x [<!ENTITY a "b">]><D:propfind xmlns:D="DAV:"><D:allprop/></D:propfind>'
    assert dav.request("PROPFIND", "/", {"Depth": "0"}, dtd)[0] == 400
    assert dav.request("PROPFIND", "/", {"Depth": "0"}, b"<D:propfind")[0] == 400
    props = b"".join(b"<D:p%d/>" % i for i in range(70))
    many = (
        b'<?xml version="1.0"?><D:propfind xmlns:D="DAV:"><D:prop>'
        + props
        + b"</D:prop></D:propfind>"
    )
    assert dav.request("PROPFIND", "/", {"Depth": "0"}, many)[0] == 400
    assert dav.request("PROPFIND", "/", {"Depth": "infinity"})[0] in (400, 403)


@pytest.mark.parametrize(
    "path",
    [
        "/CON.txt",
        "/NUL",
        "/a:b.txt",
        "/%2e%2e/x.txt",
        "/a/%2e%2e/%2e%2e/x",
        "/a%00b.txt",
        "/a%5cb.txt",
        "/fin.",
        "/aux.tar.gz",
    ],
)
def test_webdav_put_rechaza_nombres_peligrosos(dav: Server, path: str):
    status, _, body = dav.request("PUT", path, {}, b"x")
    assert status in (400, 403), f"PUT {path} → {status} {body[:80]!r}"


def test_webdav_destination_debe_ser_del_mismo_servidor(dav: Server):
    assert dav.request("MOVE", "/a", {})[0] == 400
    for dest in ("http://evil.example/b", f"http://127.0.0.1:{dav.port + 1}/b", "//evil.example/b"):
        status, _, _ = dav.request("MOVE", "/a", {"Destination": dest})
        assert status in (400, 403, 502), f"Destination={dest!r} → {status}"
    assert dav.request("COPY", "/a", {"Destination": "/../../b"})[0] in (400, 403)
    assert dav.request("DELETE", "/")[0] in (403, 405)


def test_webdav_red_caida_en_lecturas_es_error_de_pasarela(dav: Server):
    for method, hdrs in (("PROPFIND", {"Depth": "1"}), ("GET", {}), ("HEAD", {})):
        status, _, body = dav.request(method, "/carpeta/f.txt", hdrs)
        assert status in (502, 503, 504), f"{method} → {status}"
        assert FAKE_TOKEN.encode() not in body


@pytest.mark.finding("F-019")
@pytest.mark.parametrize("method", ["PUT", "MKCOL"])
def test_webdav_fallo_del_servidor_remoto_no_se_disfraza_de_409(dav: Server, method: str):
    """Con la nube inalcanzable (o la sesión caducada), escribir debe fallar como error de
    pasarela/autenticación. Hoy responde «409 Parent collection does not exist», que dice al
    cliente que cree la carpeta padre: diagnóstico falso."""
    status, _, body = dav.request(
        method, "/carpeta/nuevo", {}, b"hola" if method == "PUT" else None
    )
    assert status in (401, 502, 503, 504), f"{method} con la red caída → {status} {body[:60]!r}"


def test_webdav_autenticacion_basica(dav_auth):
    srv, good = dav_auth
    bad = {"Authorization": "Basic " + base64.b64encode(b"qa:otra").decode()}
    for hdrs in (
        {},
        bad,
        {"Authorization": "Basic %%%"},
        {"Authorization": "Bearer x"},
        {
            "Authorization": "Basic "
            + base64.b64encode(b"otro:" + WEBDAV_PASSWORD.encode()).decode()
        },
    ):
        status, h, _ = srv.request("PROPFIND", "/", {**hdrs, "Depth": "0"})
        assert status == 401 and h["www-authenticate"].startswith("Basic")
    assert srv.request("PROPFIND", "/", {**good, "Depth": "0"})[0] != 401


def test_webdav_autentica_antes_de_leer_el_cuerpo(dav_auth):
    srv, _ = dav_auth
    started = time.monotonic()
    status, _, _ = srv.request("PUT", "/grande.bin", {}, b"x" * 2_000_000)
    assert status == 401 and time.monotonic() - started < 5


def test_webdav_solo_lectura(dav_auth):
    srv, good = dav_auth
    dest = {"Destination": f"http://127.0.0.1:{srv.port}/b"}
    for method, hdrs, body in (
        ("PUT", {}, b"x"),
        ("DELETE", {}, None),
        ("MKCOL", {}, None),
        ("MOVE", dest, None),
        ("COPY", dest, None),
    ):
        status, _, _ = srv.request(method, "/a", {**good, **hdrs}, body)
        assert status == 403, f"{method} permitido en --read-only ({status})"


def test_webdav_no_registra_la_contrasena(box: Sandbox, dead_net: dict):
    extra = {"O2CLOUD_WEBDAV_PASSWORD": WEBDAV_PASSWORD}
    with serve(box, dead_net, "webdav", "--auth-user", "qa", "--verbose", extra=extra) as srv:
        cred = base64.b64encode(f"qa:{WEBDAV_PASSWORD}".encode()).decode()
        srv.request("PROPFIND", "/", {"Authorization": f"Basic {cred}", "Depth": "0"})
        srv.request("PROPFIND", "/", {"Depth": "0"})
        stderr = srv.stop()
    assert WEBDAV_PASSWORD not in stderr and cred not in stderr and FAKE_TOKEN not in stderr


def test_webdav_password_en_argv_avisa(box: Sandbox, dead_net: dict):
    with serve(
        box, dead_net, "webdav", "--auth-user", "qa", "--auth-password", WEBDAV_PASSWORD
    ) as srv:
        srv.request("OPTIONS", "/")
        stderr = srv.stop()
    assert "argv" in stderr and WEBDAV_PASSWORD not in stderr


@pytest.mark.parametrize(
    "method", ["LOCK", "UNLOCK", "PROPPATCH", "POST", "TRACE", "CONNECT", "PATCH"]
)
def test_webdav_metodos_no_soportados(dav: Server, method: str):
    status, h, body = dav.request(
        method, "/a", {}, b"<x/>" if method in ("LOCK", "PROPPATCH", "POST", "PATCH") else None
    )
    assert status in (405, 501), f"{method} → {status}"


def test_los_servidores_no_escuchan_fuera_de_loopback(dav: Server):
    """El socket está ligado a 127.0.0.1: no es alcanzable por las demás interfaces del equipo."""
    try:
        lan_ip = socket.gethostbyname(socket.gethostname())
    except OSError:
        pytest.skip("sin IP de red local resoluble")
    if lan_ip.startswith("127."):
        pytest.skip("el equipo solo resuelve a loopback")
    with pytest.raises(OSError):
        socket.create_connection((lan_ip, dav.port), timeout=1.5).close()
