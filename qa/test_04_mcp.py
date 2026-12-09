"""Servidor MCP (`o2cloud mcp`): privilegio mínimo y protocolo JSON-RPC, en caja negra.

Un agente de IA que maneje la nube del usuario es la superficie de mayor riesgo: aquí se
comprueba qué puede hacer con cada combinación de permisos y que no puede salirse de ellos.
Sin sesión ni red: lo que se valida ocurre antes de llegar al servidor de O2.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from conftest import Sandbox, assert_error, assert_ok

pytestmark = pytest.mark.offline

# docs/agent-usage.md §6 — conjunto EXACTO de herramientas por defecto (solo lectura remota).
DEFAULT_TOOLS = {
    "whoami", "account", "quota", "ls", "tree", "stat", "du", "search", "dedupe", "index_status",
    "read_text", "labels", "share_list", "trash_ls", "doctor", "jobs_list", "jobs_show",
}  # fmt: skip
WRITE = {"mkdir", "index_refresh", "mv", "cp", "trash_restore"}
DELETE = {"rm", "share_revoke", "trash_empty"}
LOCAL_READ = {"verify", "sync_status", "sync_plan"}
# Herramientas capaces de exponer o destruir datos: nunca disponibles sin su permiso explícito.
DANGEROUS = WRITE | DELETE | {"share_create", "url", "upload", "download"}


def tool_names(box: Sandbox, *flags: str) -> set[str]:
    data = assert_ok(box.run("mcp", *flags, "--list-tools", "--json"))
    return {t["name"].removeprefix("o2cloud_") for t in data["tools"]}


def rpc(box: Sandbox, flags: list[str], *messages: Any) -> list[dict]:
    """Envía líneas JSON-RPC por stdin y devuelve las respuestas (una por línea de stdout)."""
    payload = "".join((m if isinstance(m, str) else json.dumps(m)) + "\n" for m in messages)
    res = box.run("mcp", *flags, stdin=payload, timeout=60)
    assert res.rc == 0, f"el servidor MCP terminó con {res.rc}: {res.err[-300:]}"
    out = []
    for line in res.out.splitlines():
        out.append(json.loads(line))  # cualquier línea no-JSON en stdout rompe el protocolo
    return out


def call(
    box: Sandbox, flags: list[str], name: str, arguments: dict | None = None, rid: int = 1
) -> dict:
    msg = {
        "jsonrpc": "2.0",
        "id": rid,
        "method": "tools/call",
        "params": {"name": f"o2cloud_{name}", "arguments": arguments or {}},
    }
    (resp,) = rpc(box, flags, msg)
    assert resp["id"] == rid
    return resp["result"]


def tool_error(result: dict) -> dict:
    assert result["isError"] is True, f"se esperaba error de herramienta: {result}"
    return json.loads(result["content"][0]["text"])


@pytest.fixture
def root(box: Sandbox) -> Path:
    r = box.root / "raiz_permitida"
    r.mkdir()
    (r / "f.txt").write_text("hola")
    (box.root / "fuera.txt").write_text("fuera de la raíz permitida")
    (r / "enlace").symlink_to(box.root / "fuera.txt")
    return r


# --------------------------------------------------------------------------- permisos
def test_por_defecto_solo_lectura_remota(box: Sandbox):
    assert tool_names(box) == DEFAULT_TOOLS
    data = assert_ok(box.run("mcp", "--list-tools", "--json"))
    caps = {k: v for k, v in data.items() if k.startswith("allow_")}
    assert caps and not any(caps.values()), f"algún permiso viene activado por defecto: {caps}"


@pytest.mark.parametrize(
    ("flags", "added"),
    [
        (["--allow-write"], WRITE),
        (["--allow-delete"], DELETE),
        (["--allow-share"], {"share_create"}),
        (["--allow-signed-urls"], {"url"}),
    ],
    ids=["write", "delete", "share", "signed-urls"],
)
def test_cada_permiso_desbloquea_solo_lo_suyo(box: Sandbox, flags: list, added: set):
    assert tool_names(box, *flags) == DEFAULT_TOOLS | added


def test_permisos_locales(box: Sandbox, root: Path):
    r = ["--allow-local-root", str(root)]
    assert tool_names(box, *r) == DEFAULT_TOOLS | LOCAL_READ
    assert tool_names(box, *r, "--no-allow-local-read") == DEFAULT_TOOLS
    assert tool_names(box, *r, "--allow-write") == DEFAULT_TOOLS | LOCAL_READ | WRITE | {
        "upload",
        "download",
    }
    assert tool_names(box, *r, "--allow-write", "--no-allow-local-write") == (
        DEFAULT_TOOLS | LOCAL_READ | WRITE | {"upload"}
    )
    # Escribir en disco local exige también --allow-write.
    assert "download" not in tool_names(box, *r, "--allow-local-write")


def test_escribir_no_implica_publicar_ni_borrar(box: Sandbox):
    """`--allow-write` no puede crear enlaces públicos, ni URLs firmadas, ni borrar."""
    names = tool_names(box, "--allow-write")
    assert not names & (DELETE | {"share_create", "url"})


def test_las_anotaciones_reflejan_el_riesgo(box: Sandbox):
    data = assert_ok(
        box.run("mcp", "--allow-write", "--allow-delete", "--allow-share", "--list-tools", "--json")
    )
    by_name = {t["name"].removeprefix("o2cloud_"): t for t in data["tools"]}
    for name in DEFAULT_TOOLS:
        assert by_name[name]["annotations"]["readOnlyHint"] is True, name
    for name in DELETE:
        ann = by_name[name]["annotations"]
        assert ann["readOnlyHint"] is False and ann["destructiveHint"] is True, (name, ann)
    for name in WRITE | {"share_create"}:
        assert by_name[name]["annotations"]["readOnlyHint"] is False, name
    for tool in data["tools"]:
        assert tool["inputSchema"]["type"] == "object"
        assert tool["inputSchema"].get("additionalProperties") is False, tool["name"]


@pytest.mark.parametrize("name", sorted(DANGEROUS))
def test_herramienta_peligrosa_desactivada_no_se_puede_invocar(box: Sandbox, name: str):
    """Ocultarla de tools/list no basta: la llamada directa también debe rechazarse."""
    err = tool_error(call(box, [], name, {"remote": "/x", "confirm": True, "permanent": True}))
    assert err["code"] == "permission_denied", err
    assert "disabled" in err["message"]


def test_borrado_permanente_exige_confirmacion(box: Sandbox):
    flags = ["--allow-delete"]
    err = tool_error(call(box, flags, "rm", {"remote": "/x", "permanent": True}))
    assert err["code"] == "usage" and "confirm" in err["message"]
    err = tool_error(call(box, flags, "trash_empty", {}))
    assert err["code"] == "usage" and "confirm" in err["message"]
    err = tool_error(call(box, flags, "trash_empty", {"confirm": False}))
    assert err["code"] == "usage"


# --------------------------------------------------------------------------- confinamiento local
@pytest.mark.parametrize("variant", ["fuera", "punto_punto", "symlink", "relativa"])
def test_no_se_puede_leer_fuera_de_la_raiz_permitida(box: Sandbox, root: Path, variant: str):
    target = {
        "fuera": str(box.root / "fuera.txt"),
        "punto_punto": str(root / ".." / "fuera.txt"),
        "symlink": str(root / "enlace"),
        "relativa": "../fuera.txt",
    }[variant]
    flags = ["--allow-local-root", str(root)]
    err = tool_error(call(box, flags, "verify", {"local": target, "remote": "/x"}))
    assert "outside allowed roots" in err["message"] or "symlink" in err["message"], err
    assert err["code"] != "auth", "se llegó a usar la sesión con una ruta local no permitida"


def test_dentro_de_la_raiz_si_funciona(box: Sandbox, root: Path):
    result = call(
        box, ["--allow-local-root", str(root)], "sync_status", {"local": str(root), "remote": "/x"}
    )
    assert result["isError"] is False
    assert result["structuredContent"]["initialized"] is False


# --------------------------------------------------------------------------- validación
@pytest.mark.parametrize(
    ("arguments", "needle"),
    [
        ({"remote": 123}, "must be a string"),
        ({"remote": "/", "bogus": 1}, "unexpected argument"),
        ({"remote": None}, "must not be null"),
        ({"remote": "/", "limit": "diez"}, "limit"),
        ({"remote": ["/"]}, "must be a string"),
    ],
    ids=["tipo", "desconocido", "null", "limit_texto", "lista"],
)
def test_argumentos_invalidos_se_rechazan_antes_de_actuar(
    box: Sandbox, arguments: dict, needle: str
):
    err = tool_error(call(box, [], "ls", arguments))
    assert err["code"] == "usage" and needle in err["message"], err


def test_herramienta_inexistente(box: Sandbox):
    err = tool_error(call(box, [], "no_existe"))
    assert err["code"] == "not_found"


def test_sin_sesion_la_herramienta_informa_auth(box: Sandbox):
    err = tool_error(call(box, [], "whoami"))
    assert err["code"] == "auth"


# --------------------------------------------------------------------------- protocolo
INIT = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-03-26",
        "capabilities": {},
        "clientInfo": {"name": "qa", "version": "0"},
    },
}


def test_handshake_y_listado(box: Sandbox):
    import o2cloud

    init, listing, pong = rpc(
        box,
        [],
        INIT,
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        {"jsonrpc": "2.0", "id": 3, "method": "ping"},
    )
    assert init["result"]["protocolVersion"] == "2025-03-26"
    assert init["result"]["serverInfo"] == {"name": "o2cloud", "version": o2cloud.__version__}
    assert {t["name"].removeprefix("o2cloud_") for t in listing["result"]["tools"]} == DEFAULT_TOOLS
    assert pong == {"jsonrpc": "2.0", "id": 3, "result": {}}


def test_recursos_declarados(box: Sandbox):
    (resp,) = rpc(box, [], {"jsonrpc": "2.0", "id": 1, "method": "resources/list"})
    uris = {r["uri"] for r in resp["result"]["resources"]}
    assert uris == {"o2cloud://quota", "o2cloud://root", "o2cloud://labels"}


@pytest.mark.parametrize(
    ("line", "code"),
    [
        ("{esto no es json", -32700),
        ({"jsonrpc": "2.0", "id": 4, "method": "no/existe"}, -32601),
        ({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": "x"}, -32602),
        ("[1, 2, 3", -32700),
        ("null", -32600),
        ('"cadena"', -32600),
    ],
    ids=["malformado", "metodo_desconocido", "params_no_objeto", "array_roto", "null", "cadena"],
)
def test_errores_de_protocolo(box: Sandbox, line: Any, code: int):
    (resp,) = rpc(box, [], line)
    assert resp["error"]["code"] == code, resp


def test_el_servidor_sobrevive_a_basura_y_a_una_linea_gigante(box: Sandbox):
    """Tras entradas inválidas (incluida una línea > 1 MiB) sigue atendiendo peticiones."""
    huge = json.dumps(
        {"jsonrpc": "2.0", "id": 9, "method": "ping", "params": {"pad": "x" * (1024 * 1024 + 64)}}
    )
    responses = rpc(
        box, [], "{roto", "", huge, "\x00\x01\x02", {"jsonrpc": "2.0", "id": 10, "method": "ping"}
    )
    assert responses[-1] == {"jsonrpc": "2.0", "id": 10, "result": {}}
    assert any("maximum line size" in (r.get("error") or {}).get("message", "") for r in responses)


def test_stdout_solo_contiene_jsonrpc_aunque_haya_logs(box: Sandbox):
    payload = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "ping"}) + "\n"
    res = box.run("mcp", "--verbose", stdin=payload, timeout=60)
    assert [json.loads(line) for line in res.out.splitlines()] == [
        {"jsonrpc": "2.0", "id": 1, "result": {}}
    ]


def test_nombres_unicode_viajan_intactos(box: Sandbox):
    """UTF-8 real por tuberías: el nombre vuelve tal cual en el mensaje de error."""
    err = tool_error(call(box, [], "jobs_show", {"job_id": "año-ñandú-日本"}))
    assert "año-ñandú-日本" in json.dumps(err, ensure_ascii=False)


@pytest.mark.finding("F-018")
def test_las_notificaciones_no_reciben_respuesta(box: Sandbox):
    """JSON-RPC 2.0 §4.1: un mensaje sin `id` es una notificación y el servidor NO debe contestar."""
    responses = rpc(
        box,
        [],
        {"jsonrpc": "2.0", "method": "ping"},
        {"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}},
        {"jsonrpc": "2.0", "id": 7, "method": "ping"},
    )
    assert responses == [{"jsonrpc": "2.0", "id": 7, "result": {}}], responses


@pytest.mark.finding("F-018")
def test_lotes_jsonrpc_segun_la_version_declarada(box: Sandbox):
    """El servidor negocia MCP 2025-03-26, que obliga a aceptar lotes (arrays) JSON-RPC."""
    batch = [
        {"jsonrpc": "2.0", "id": 1, "method": "ping"},
        {"jsonrpc": "2.0", "id": 2, "method": "ping"},
    ]
    res = box.run("mcp", stdin=json.dumps(batch) + "\n", timeout=60)
    first = json.loads(res.out.splitlines()[0])
    assert isinstance(first, list) and {r["id"] for r in first} == {1, 2}, first


def test_mcp_list_tools_respeta_el_perfil(box: Sandbox):
    data = assert_ok(box.run("--profile", "trabajo", "mcp", "--list-tools", "--json"))
    assert data["profile"] == "trabajo"
    assert_error(box.run("--profile", "../x", "mcp", "--list-tools", "--json"), "usage")
