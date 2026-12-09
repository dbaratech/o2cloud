"""Validación de argumentos sin red: cada invocación incorrecta debe fallar pronto, con el
código de error correcto, sin traza de Python y sin tocar el servidor.

Tres entornos:
* ``none``  – sin credenciales (llavero nulo).
* ``fake``  – credenciales sintéticas por entorno.
* ``dead``  – credenciales sintéticas + proxy muerto: si la CLI intenta hablar con el servidor
  antes de validar, el resultado es ``network`` en vez de ``usage`` y la prueba lo delata.
"""

from __future__ import annotations

import pytest

from conftest import Sandbox, assert_error, assert_ok

pytestmark = pytest.mark.offline


@pytest.fixture
def files(box: Sandbox) -> Sandbox:
    (box.cwd / "a.txt").write_text("a")
    (box.cwd / "b.txt").write_text("b")
    (box.cwd / "dir").mkdir()
    return box


def _env(name: str, fake_creds: dict, dead_net: dict) -> dict:
    return {"none": {}, "fake": fake_creds, "dead": dead_net}[name]


# (id, args, entorno, código esperado)
USAGE = [
    # --- transferencias
    ("upload_2_fuentes_sin_to", ["upload", "a.txt", "b.txt"], "dead", "usage"),
    ("upload_jobs_0", ["upload", "a.txt", "--to", "/", "--jobs", "0"], "dead", "usage"),
    ("upload_jobs_9", ["upload", "a.txt", "--to", "/", "-j", "9"], "dead", "usage"),
    ("upload_bwlimit_0", ["upload", "a.txt", "--bwlimit", "0"], "dead", "usage"),
    ("upload_bwlimit_texto", ["upload", "a.txt", "--bwlimit", "abc"], "dead", "usage"),
    ("upload_force_y_rename", ["upload", "a.txt", "--force", "--rename"], "dead", "usage"),
    ("upload_skip_y_rename", ["upload", "a.txt", "--skip", "--rename"], "dead", "usage"),
    ("upload_dir_sin_recursive", ["upload", "dir", "--to", "/"], "fake", "usage"),
    ("download_2_remotos_sin_to", ["download", "/a", "/b"], "dead", "usage"),
    ("download_jobs_99", ["download", "/a", "--jobs", "99"], "dead", "usage"),
    ("download_bwlimit_0", ["download", "/a", "--bwlimit", "0"], "dead", "usage"),
    # --- listados
    ("ls_type_invalido", ["ls", "--type", "bogus"], "dead", "usage"),
    ("ls_sort_invalido", ["ls", "--sort", "bogus"], "dead", "usage"),
    ("ls_min_mayor_que_max", ["ls", "--min-size", "2M", "--max-size", "1M"], "dead", "usage"),
    ("ls_size_invalido", ["ls", "--min-size", "12XYZ"], "dead", "usage"),
    ("ls_cache_limit_0", ["ls", "--cache", "--limit", "0"], "none", "usage"),
    ("tree_depth_0", ["tree", "--max-depth", "0"], "dead", "usage"),
    ("tree_type_invalido", ["tree", "--type", "bogus"], "dead", "usage"),
    ("du_depth_0", ["du", "--max-depth", "0"], "dead", "usage"),
    ("search_type_folder", ["search", "x", "--type", "folder"], "dead", "usage"),
    (
        "search_min_mayor_que_max",
        ["search", "x", "--min-size", "2", "--max-size", "1"],
        "dead",
        "usage",
    ),
    # --- mutaciones
    ("rm_raiz", ["rm", "/"], "dead", "usage"),
    ("rm_permanent_sin_yes", ["rm", "/x", "--permanent"], "dead", "usage"),
    ("mv_raiz", ["mv", "/", "/x"], "dead", "usage"),
    ("mv_force_y_skip", ["mv", "/a", "/b", "--force", "--skip"], "dead", "usage"),
    ("cp_raiz", ["cp", "/", "/x"], "dead", "usage"),
    ("url_raiz", ["url", "/"], "dead", "usage"),
    ("dedupe_trash_sin_yes", ["dedupe", "--trash-duplicates"], "dead", "usage"),
    (
        "dedupe_trash_con_cache",
        ["dedupe", "--trash-duplicates", "--cache", "--yes"],
        "dead",
        "usage",
    ),
    ("trash_empty_sin_yes", ["trash", "empty"], "dead", "usage"),
    ("trash_restore_type_invalido", ["trash", "restore", "1", "--type", "bogus"], "dead", "usage"),
    ("trash_ls_type_invalido", ["trash", "ls", "--type", "bogus"], "dead", "usage"),
    (
        "trash_ls_type_invalido_paginado",
        ["trash", "ls", "-t", "bogus", "--limit", "5"],
        "dead",
        "usage",
    ),
    ("share_list_type_invalido", ["share", "list", "--type", "bogus"], "dead", "usage"),
    # --- sync
    ("sync_up_y_down", ["sync", ".", "/x", "--up", "--down"], "dead", "usage"),
    ("sync_up_y_two_way", ["sync", ".", "/x", "--up", "--two-way"], "dead", "usage"),
    (
        "sync_prefer_ambos",
        ["sync", ".", "/x", "--prefer-local", "--prefer-remote"],
        "dead",
        "usage",
    ),
    ("sync_status_y_reset", ["sync", ".", "/x", "--status", "--reset-baseline"], "dead", "usage"),
    ("sync_watch_y_status", ["sync", ".", "/x", "--watch", "--status"], "dead", "usage"),
    (
        "sync_save_y_apply",
        ["sync", ".", "/x", "--save-plan", "--apply-plan", "abc"],
        "dead",
        "usage",
    ),
    ("sync_interval_0", ["sync", ".", "/x", "--interval", "0"], "dead", "usage"),
    ("sync_max_runs_0", ["sync", ".", "/x", "--max-runs", "0"], "dead", "usage"),
    (
        "sync_ignore_ambos",
        ["sync", ".", "/x", "--ignore-file", "a.txt", "--no-ignore-file"],
        "dead",
        "usage",
    ),
    ("sync_bwlimit_0", ["sync", ".", "/x", "--bwlimit", "0"], "dead", "usage"),
    ("sync_size_invalido", ["sync", ".", "/x", "--min-size", "zz"], "dead", "usage"),
    ("sync_jobs_0", ["sync", ".", "/x", "--jobs", "0"], "dead", "usage"),
    ("sync_jobs_9", ["sync", ".", "/x", "--jobs", "9"], "dead", "usage"),
    ("sync_max_deletes_negativo", ["sync", ".", "/x", "--max-deletes=-1"], "dead", "usage"),
    (
        "sync_min_mayor_que_max",
        ["sync", ".", "/x", "--min-size", "2", "--max-size", "1"],
        "dead",
        "usage",
    ),
    ("sync_raiz_local_es_fichero", ["sync", "a.txt", "/x", "--dry-run"], "dead", "usage"),
    # --- trabajos / índice / servicios
    ("jobs_list_state_invalido", ["jobs", "list", "--state", "bogus"], "none", "usage"),
    (
        "jobs_resolve_choose_invalido",
        ["jobs", "resolve", "j", "k", "--choose", "bogus"],
        "none",
        "usage",
    ),
    ("jobs_show_id_con_traversal", ["jobs", "show", "../../etc/passwd"], "none", "usage"),
    (
        "jobs_restore_fs_invalido",
        ["jobs", "restore-dry-run", "i.json", "o", "--fs-profile", "x"],
        "none",
        "usage",
    ),
    ("index_search_limit_0", ["index", "search", "x", "--limit", "0"], "none", "usage"),
    ("mcp_local_read_sin_root", ["mcp", "--allow-local-read"], "none", "usage"),
    ("mcp_local_write_sin_root", ["mcp", "--allow-local-write"], "none", "usage"),
    ("daemon_autostart_sin_modo", ["daemon", "autostart"], "none", "usage"),
    ("daemon_autostart_ambos", ["daemon", "autostart", "--enable", "--disable"], "none", "usage"),
    # --- login / config
    (
        "login_ambos_import",
        ["login", "--import-token", "x", "--import-cookie", "y"],
        "none",
        "usage",
    ),
    ("config_set_clave_desconocida", ["config", "set", "nope", "1"], "none", "usage"),
    ("config_unset_clave_desconocida", ["config", "unset", "nope"], "none", "usage"),
    ("config_get_clave_desconocida", ["config", "get", "nope"], "none", "usage"),
    ("config_set_http", ["config", "set", "base_url", "http://inseguro.example"], "none", "usage"),
    (
        "config_set_url_con_credenciales",
        ["config", "set", "base_url", "https://u:p@h.example"],
        "none",
        "usage",
    ),
    (
        "config_set_rate_no_numerico",
        ["config", "set", "request_rate_per_sec", "abc"],
        "none",
        "usage",
    ),
    ("config_set_rate_nan", ["config", "set", "request_rate_per_sec", "nan"], "none", "usage"),
    ("config_set_rate_inf", ["config", "set", "request_rate_per_sec", "inf"], "none", "usage"),
]

NOT_FOUND = [
    ("sync_ignore_file_inexistente", ["sync", ".", "/x", "--ignore-file", "nope"], "dead"),
    ("sync_raiz_local_inexistente", ["sync", "no_existe", "/x", "--dry-run"], "dead"),
    ("sync_apply_plan_inexistente", ["sync", ".", "/x", "--apply-plan", "deadbeef0000"], "dead"),
    ("verify_local_inexistente", ["verify", "no_existe", "/x"], "dead"),
    ("jobs_show_inexistente", ["jobs", "show", "nope"], "none"),
    ("jobs_cancel_inexistente", ["jobs", "cancel", "nope"], "none"),
    ("jobs_pause_inexistente", ["jobs", "pause", "nope"], "none"),
    ("jobs_retry_inexistente", ["jobs", "retry", "nope"], "none"),
    ("jobs_resolve_inexistente", ["jobs", "resolve", "nope", "k", "--choose", "skip"], "none"),
    ("jobs_restore_inventario_inexistente", ["jobs", "restore-dry-run", "i.json", "o"], "none"),
    ("daemon_pause_sin_daemon", ["daemon", "pause"], "none"),
    ("daemon_resume_sin_daemon", ["daemon", "resume"], "none"),
    ("daemon_stop_sin_daemon", ["daemon", "stop"], "none"),
    ("ls_cache_sin_indice", ["ls", "--cache"], "none"),
    ("du_cache_sin_indice", ["du", "--cache"], "none"),
    ("search_cache_sin_indice", ["search", "x", "--cache"], "none"),
    ("dedupe_cache_sin_indice", ["dedupe", "--cache"], "none"),
    ("index_search_sin_indice", ["index", "search", "x"], "none"),
    ("index_du_sin_indice", ["index", "du"], "none"),
    ("index_dedupe_sin_indice", ["index", "dedupe"], "none"),
    ("index_export_sin_indice", ["index", "export", "inv.json"], "none"),
]


@pytest.mark.parametrize(("case", "args", "env", "code"), USAGE, ids=[c[0] for c in USAGE])
def test_uso_incorrecto_se_rechaza_antes_de_la_red(
    files: Sandbox, fake_creds: dict, dead_net: dict, case: str, args: list, env: str, code: str
):
    res = files.run(*args, "--json", env_extra=_env(env, fake_creds, dead_net))
    assert_error(res, code)


@pytest.mark.parametrize(("case", "args", "env"), NOT_FOUND, ids=[c[0] for c in NOT_FOUND])
def test_recurso_local_inexistente_es_not_found(
    files: Sandbox, fake_creds: dict, dead_net: dict, case: str, args: list, env: str
):
    res = files.run(*args, "--json", env_extra=_env(env, fake_creds, dead_net))
    assert_error(res, "not_found")


# Validaciones que hoy solo se hacen DESPUÉS de hablar con el servidor.
LATE = [
    ("ls_limit_0", ["ls", "--limit", "0"]),
    ("ls_limit_1001", ["ls", "--limit", "1001"]),
    ("ls_cursor_malformado", ["ls", "--cursor", "!!!"]),
    ("search_limit_0", ["search", "x", "--limit", "0"]),
    ("trash_ls_limit_0", ["trash", "ls", "--limit", "0"]),
    ("dedupe_by_invalido", ["dedupe", "--by", "bogus"]),
    ("dedupe_keep_invalido", ["dedupe", "--keep", "bogus"]),
    ("dedupe_min_mayor_que_max", ["dedupe", "--min-size", "2", "--max-size", "1"]),
    ("mkdir_raiz", ["mkdir", "/"]),
    ("mkdir_vacio", ["mkdir", ""]),
]


@pytest.mark.finding("F-010")
@pytest.mark.parametrize(("case", "args"), LATE, ids=[c[0] for c in LATE])
def test_flag_invalido_no_debe_llegar_a_la_red(
    files: Sandbox, dead_net: dict, case: str, args: list
):
    """Un valor inválido debe rechazarse como `usage` sin haber hecho ninguna petición.

    Con el proxy muerto, cualquier intento de red aparece como `network`: la validación llega
    tarde (en `dedupe`, tras recorrer toda la cuenta).
    """
    res = files.run(*args, "--json", env_extra=dead_net)
    assert res.error_code == "usage", f"se intentó usar la red antes de validar: {res.brief()}"


def test_lote_mixto_es_parcial_8(files: Sandbox, fake_creds: dict):
    """Directorio sin -r (usage) + fichero inexistente (not_found) → causas distintas → 8."""
    res = files.run("upload", "dir", "nope.txt", "--to", "/", "--json", env_extra=fake_creds)
    doc = res.json
    assert [i["status"] for i in doc["data"]] == ["failed", "failed"]
    assert {i["code"] for i in doc["data"]} == {"usage", "not_found"}
    assert doc["error"]["code"] == "partial_failure"
    assert res.rc == 8


@pytest.mark.parametrize("cmd", ["cat", "tui"])
def test_comandos_de_flujo_rechazan_json(files: Sandbox, dead_net: dict, cmd: str):
    assert_error(files.run(cmd, "/x", "--json", env_extra=dead_net), "usage")


def test_cat_error_humano_no_ensucia_stdout(files: Sandbox, dead_net: dict):
    """`cat` vuelca bytes en stdout: un error jamás debe mezclarse con el contenido."""
    res = files.run("cat", "/", env_extra=dead_net)
    assert res.out == "" and "error [usage]" in res.err and res.rc == 1


SERVE_REFUSALS = [
    ("webdav_puerto_0", ["serve", "webdav", "--port", "0"], {}),
    ("webdav_puerto_70000", ["serve", "webdav", "--port", "70000"], {}),
    ("webdav_ttl_negativo", ["serve", "webdav", "--cache-ttl", "-1"], {}),
    ("webdav_bwlimit_0", ["serve", "webdav", "--bwlimit", "0"], {}),
    ("webdav_body_0", ["serve", "webdav", "--max-body-size", "0"], {}),
    ("webdav_usuario_sin_password", ["serve", "webdav", "--auth-user", "u"], {}),
    ("webdav_password_sin_usuario", ["serve", "webdav"], {"O2CLOUD_WEBDAV_PASSWORD": "x"}),
    ("webdav_cert_sin_key", ["serve", "webdav", "--tls-cert", "c.pem"], {}),
    ("webdav_key_sin_cert", ["serve", "webdav", "--tls-key", "k.pem"], {}),
    ("webdav_no_loopback_sin_permiso", ["serve", "webdav", "--host", "0.0.0.0"], {}),
    ("webdav_no_loopback_sin_auth", ["serve", "webdav", "--host", "0.0.0.0", "--allow-remote"], {}),
    (
        "webdav_remoto_sin_tls",
        ["serve", "webdav", "--host", "0.0.0.0", "--allow-remote", "--auth-user", "u"],
        {"O2CLOUD_WEBDAV_PASSWORD": "x"},
    ),
    ("web_no_loopback", ["serve", "web", "--host", "0.0.0.0"], {}),
    ("web_ip_lan", ["serve", "web", "--host", "192.168.1.10"], {}),
    ("web_puerto_0", ["serve", "web", "--port", "0"], {}),
    ("web_puerto_70000", ["serve", "web", "--port", "70000"], {}),
]


@pytest.mark.parametrize(
    ("case", "args", "extra"), SERVE_REFUSALS, ids=[c[0] for c in SERVE_REFUSALS]
)
def test_servidores_rechazan_configuracion_insegura(
    files: Sandbox, case: str, args: list, extra: dict
):
    """Los servidores locales nunca arrancan con una configuración inválida o expuesta.

    Si arrancaran, el proceso no terminaría: el timeout corto convierte ese caso en fallo.
    """
    res = files.run(*args, env_extra=extra, timeout=20)
    assert res.rc == 1, f"esperaba rechazo (1), obtuve {res.rc}: {res.err[-200:]}"
    assert "Traceback" not in res.both()
    assert res.err.strip(), "rechazo sin mensaje"


def test_tui_sort_invalido(files: Sandbox, dead_net: dict):
    res = files.run("tui", "--sort", "bogus", env_extra=dead_net)
    assert res.rc == 1 and "invalid --sort" in res.err


def test_validacion_correcta_si_pasa(files: Sandbox):
    """Control positivo: los mismos comandos con valores válidos no fallan por validación."""
    assert_ok(files.run("jobs", "list", "--state", "failed", "--json"))
    assert_ok(files.run("config", "set", "request_rate_per_sec", "2.5", "--json"))
    assert_ok(files.run("daemon", "status", "--json"))
