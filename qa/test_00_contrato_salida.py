"""Contrato de interfaz para agentes: códigos de salida, sobre JSON y regla de flujos.

El README y ``docs/agent-usage.md`` prometen códigos de salida congelados
(0 ok · 1 uso · 2 auth · 3 no encontrado · 4 conflicto · 5 red · 6 límite · 7 cuota · 8 lote parcial)
y que con ``--json`` stdout contiene únicamente el sobre JSON.
"""

from __future__ import annotations

import json

import pytest

from conftest import EXIT, Result, Sandbox, assert_error, assert_ok, run_cli

pytestmark = pytest.mark.offline


# Errores de DOMINIO que no necesitan red: (id, args, código de error esperado).
DOMAIN_ERRORS = [
    ("auth_whoami", ["whoami"], "auth"),
    ("auth_ls", ["ls", "/"], "auth"),
    ("auth_quota", ["quota"], "auth"),
    ("usage_rm_permanent_sin_yes", ["rm", "/x", "--permanent"], "usage"),
    ("usage_trash_empty_sin_yes", ["trash", "empty"], "usage"),
    ("usage_sort_invalido", ["ls", "--sort", "bogus"], "usage"),
    ("usage_force_y_skip", ["upload", "a.txt", "--force", "--skip"], "usage"),
    ("usage_perfil_invalido", ["--profile", "../evil", "config", "get"], "usage"),
    ("usage_config_clave", ["config", "get", "no_existe"], "usage"),
    ("usage_size_invalido", ["ls", "--min-size", "12XYZ"], "usage"),
    ("usage_sync_modos", ["sync", ".", "/x", "--up", "--down"], "usage"),
    ("usage_cat_json", ["cat", "/x"], "usage"),
    ("usage_tui_json", ["tui"], "usage"),
    ("notfound_daemon_pause", ["daemon", "pause"], "not_found"),
    ("notfound_job", ["jobs", "show", "no-such-job"], "not_found"),
]


@pytest.mark.finding("F-004")
@pytest.mark.parametrize(("case", "args", "code"), DOMAIN_ERRORS, ids=[c[0] for c in DOMAIN_ERRORS])
def test_error_de_dominio_sale_con_su_codigo(box: Sandbox, case: str, args: list, code: str):
    """Cada error de dominio emite su sobre JSON y el proceso sale con el código del contrato."""
    res = box.run(*args, "--json")
    assert_error(res, code)


@pytest.mark.finding("F-004")
def test_lote_fallido_sale_con_codigo_de_la_causa(box: Sandbox, fake_creds: dict):
    """Un lote cuyos elementos fallan por la misma causa sale con el código de esa causa (3)."""
    res = box.run("upload", "no_existe.bin", "--to", "/", "--json", env_extra=fake_creds)
    doc = res.json
    assert doc["ok"] is False and doc["data"][0]["status"] == "failed"
    assert doc["data"][0]["code"] == "not_found"
    assert doc["error"]["code"] == "not_found" and doc["error"]["counts"] == {"failed": 1}
    assert res.rc == EXIT["not_found"], f"lote not_found salió con {res.rc}"


PARSER_ERRORS = [
    ("opcion_desconocida", ["ls", "--no-existe"]),
    ("falta_argumento", ["stat"]),
    ("comando_desconocido", ["frobnicate"]),
    ("tipo_invalido", ["ls", "--limit", "abc"]),
    ("subcomando_desconocido", ["trash", "purge"]),
    ("fuera_de_rango", ["jobs", "list", "--limit", "0"]),
]


@pytest.mark.parametrize(("case", "args"), PARSER_ERRORS, ids=[c[0] for c in PARSER_ERRORS])
def test_error_de_sintaxis_es_uso_1_con_json(box: Sandbox, case: str, args: list):
    """Los errores del parser salen con 1 (no con el 2 de Click, que aquí significa 'auth')."""
    res = box.run(*args, "--json")
    assert_error(res, "usage", exit_code=1)


@pytest.mark.parametrize(("case", "args"), PARSER_ERRORS, ids=[c[0] for c in PARSER_ERRORS])
def test_error_de_sintaxis_modo_humano(box: Sandbox, case: str, args: list):
    """Sin --json: salida 1, mensaje en stderr, stdout vacío y sin traza."""
    res = box.run(*args)
    assert res.rc == 1, res.brief()
    assert res.out.strip() == "", f"stdout debería estar vacío: {res.out[:200]!r}"
    assert res.err.strip(), "stderr sin mensaje de error"
    assert "Traceback" not in res.err


def test_json_va_solo_a_stdout_y_errores_humanos_a_stderr(box: Sandbox):
    """Regla de flujos: --json → sobre en stdout; modo humano → error en stderr."""
    j = box.run("whoami", "--json")
    assert j.try_json() is not None and j.out.count("\n{") == 0
    h = box.run("whoami")
    assert h.out.strip() == "", f"modo humano escribió el error en stdout: {h.out[:200]!r}"
    assert "error [auth]" in h.err


def test_json_stdout_puro_incluso_con_verbose(box: Sandbox):
    """--verbose manda los logs a stderr; stdout sigue siendo exactamente un JSON."""
    res = box.run("whoami", "--json", "--verbose")
    json.loads(res.out)


@pytest.mark.parametrize("position", ["antes", "despues"])
def test_opciones_globales_en_ambas_posiciones(box: Sandbox, position: str):
    """`o2cloud --json config get` y `o2cloud config get --json` se comportan igual."""
    args = ["--json", "config", "get"] if position == "antes" else ["config", "get", "--json"]
    data = assert_ok(box.run(*args))
    assert data["base_url"] == "https://cloud.o2online.es"


@pytest.mark.finding("F-005")
@pytest.mark.parametrize(
    ("args", "expected"),
    [
        (["--profile", "../evil", "config", "get"], "config get"),
        (["--profile", "a b", "ls"], "ls"),
        (["--profile", "..", "sync", ".", "/x", "--status"], "sync"),
    ],
)
def test_campo_command_no_incluye_nombre_del_programa(box: Sandbox, args: list, expected: str):
    """El campo `command` del sobre identifica el comando, sea cual sea el lanzador."""
    for entry_code in ("o2cloud", "python -m o2cloud.cli"):
        res = _run_with_argv0(box, entry_code, [*args, "--json"])
        assert res.json["command"] == expected, f"argv0={entry_code!r} → {res.json['command']!r}"


def _run_with_argv0(box: Sandbox, argv0: str, args: list[str]) -> Result:
    import subprocess
    import sys
    import time

    code = (
        f"import sys; sys.argv[0] = {argv0!r}; "
        "from o2cloud.cli import entrypoint; sys.exit(entrypoint())"
    )
    t0 = time.monotonic()
    p = subprocess.run(  # noqa: S603
        [sys.executable, "-c", code, *args],
        capture_output=True,
        text=True,
        env=box.env,
        cwd=box.cwd,
        check=False,
    )
    return Result(args, p.returncode, p.stdout, p.stderr, time.monotonic() - t0)


@pytest.mark.finding("F-004")
def test_entry_point_antiguo_vs_declarado_coinciden(box: Sandbox):
    """En errores de DOMINIO, el console-script antiguo (`cli:app`) y el declarado
    (`cli:entrypoint`) deben dar el mismo código: un entorno de desarrollo con el script
    desfasado no puede comportarse distinto de una instalación limpia.

    Los errores de sintaxis quedan fuera a propósito: el antiguo devuelve el 2 de Click, y
    `entrypoint` existe justamente para normalizarlos a 1 (ver la prueba de abajo).
    """
    diffs = []
    for case, args, _ in DOMAIN_ERRORS:
        a = run_cli([*args, "--json"], env=box.env, cwd=box.cwd, entry="app")
        b = run_cli([*args, "--json"], env=box.env, cwd=box.cwd, entry="entrypoint")
        if a.rc != b.rc:
            diffs.append(f"{case}: app={a.rc} entrypoint={b.rc}")
    assert not diffs, "códigos de salida distintos según el entry point: " + "; ".join(diffs)


def test_solo_el_entry_point_declarado_normaliza_los_errores_de_sintaxis(box: Sandbox):
    """Documenta la diferencia legítima entre ambos puntos de entrada."""
    old = run_cli(["ls", "--no-existe", "--json"], env=box.env, cwd=box.cwd, entry="app")
    new = run_cli(["ls", "--no-existe", "--json"], env=box.env, cwd=box.cwd, entry="entrypoint")
    assert (old.rc, new.rc) == (2, 1)


def test_sin_argumentos_muestra_ayuda(box: Sandbox):
    res = box.run()
    assert "Usage" in res.both() and "login" in res.both()
    assert res.rc in (0, 1, 2)  # informativo: ver test siguiente


def test_version(box: Sandbox):
    res = box.run("--version")
    assert res.rc == 0 and res.out.startswith("o2cloud ")
    import o2cloud

    assert res.out.strip() == f"o2cloud {o2cloud.__version__}"


def test_exito_sale_con_cero(box: Sandbox):
    assert_ok(box.run("config", "get", "--json"))
    assert_ok(box.run("index", "status", "--json"))
    assert_ok(box.run("jobs", "list", "--json"))
    assert_ok(box.run("daemon", "status", "--json"))
