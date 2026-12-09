"""Estado local: configuración, perfiles, permisos, guardas de sync y arranque automático.

Nada de esto necesita red ni sesión. Todo ocurre dentro del directorio temporal de la prueba;
el arranque automático se genera SIEMPRE con ``--dir`` (nunca en ~/Library/LaunchAgents).
"""

from __future__ import annotations

import json
import os
import plistlib
import stat
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from conftest import FAKE_TOKEN, Sandbox, assert_error, assert_ok

pytestmark = pytest.mark.offline

POSIX = os.name == "posix"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


# --------------------------------------------------------------------------- config
def test_config_valores_por_defecto(box: Sandbox):
    data = assert_ok(box.run("config", "get", "--json"))
    assert data["base_url"] == "https://cloud.o2online.es"
    assert data["upload_base_url"] == "https://upload.cloud.o2online.es"
    assert data["request_rate_per_sec"] == 4.0
    assert not (box.config / "config.toml").exists(), "leer la config no debe crear ficheros"


def test_config_set_get_unset_ida_y_vuelta(box: Sandbox):
    assert_ok(box.run("config", "set", "device_id", "qa-device", "--json"))
    assert assert_ok(box.run("config", "get", "device_id", "--json")) == {"device_id": "qa-device"}
    assert assert_ok(box.run("config", "unset", "device_id", "--json"))["removed"] is True
    assert assert_ok(box.run("config", "get", "device_id", "--json")) == {"device_id": ""}
    assert assert_ok(box.run("config", "unset", "device_id", "--json"))["removed"] is False


def test_config_tipos_se_coercionan(box: Sandbox):
    assert (
        assert_ok(box.run("config", "set", "request_rate_per_sec", "2", "--json"))["value"] == 2.0
    )
    parsed = tomllib.loads((box.config / "config.toml").read_text())
    assert parsed["profiles"]["default"]["request_rate_per_sec"] == 2.0


@pytest.mark.parametrize(
    "evil",
    [
        'l1\nbase_url = "https://evil.example"',
        'x"\n[profiles.default]\nbase_url = "https://evil.example"',
        "tab\tcr\rnul-like\x01fin",
        'C:\\tmp\\"comillas"',
        "ñandú 日本語 🙂",
    ],
)
def test_config_no_admite_inyeccion_toml(box: Sandbox, evil: str):
    """Un valor con saltos de línea/comillas se guarda como UN valor y no altera otras claves."""
    assert_ok(box.run("config", "set", "user_agent", evil, "--json"))
    parsed = tomllib.loads((box.config / "config.toml").read_text())
    assert parsed["profiles"]["default"] == {"user_agent": evil}
    data = assert_ok(box.run("config", "get", "--json"))
    assert data["user_agent"] == evil and data["base_url"] == "https://cloud.o2online.es"


def test_entorno_gana_a_fichero(box: Sandbox):
    assert_ok(box.run("config", "set", "user_agent", "desde-toml", "--json"))
    got = assert_ok(
        box.run(
            "config", "get", "user_agent", "--json", env_extra={"O2CLOUD_USER_AGENT": "desde-env"}
        )
    )
    assert got == {"user_agent": "desde-env"}


def test_entorno_con_url_insegura_es_error_limpio(box: Sandbox):
    """Una variable de entorno inválida da un error de uso legible, no una traza."""
    res = box.run("whoami", "--json", env_extra={"O2CLOUD_BASE_URL": "http://inseguro.example"})
    assert_error(res, "usage")


CORRUPT_CONFIG_CMDS = [
    ["config", "get"],
    ["config", "get", "base_url"],
    ["config", "set", "device_id", "x"],
    ["config", "unset", "device_id"],
    ["config", "profiles"],
    ["whoami"],
    ["ls", "/"],
    ["doctor", "--offline"],
    ["index", "status"],
    ["sync", ".", "/x", "--status"],
]


@pytest.mark.finding("F-015")
@pytest.mark.parametrize(
    "cmd", CORRUPT_CONFIG_CMDS, ids=[" ".join(c[:2]) for c in CORRUPT_CONFIG_CMDS]
)
def test_config_corrupta_es_error_limpio(box: Sandbox, cmd: list):
    """Un config.toml ilegible da un error legible (sobre JSON), nunca una traza de Python.

    Importa sobre todo en `config set/unset`: son los comandos con los que el usuario lo arreglaría.
    """
    box.config.mkdir(parents=True)
    (box.config / "config.toml").write_text("esto = no [ es toml")
    res = box.run(*cmd, "--json")
    assert "Traceback" not in res.both(), f"{' '.join(cmd)}: config.toml corrupto provoca una traza"
    assert res.try_json() is not None, f"{' '.join(cmd)}: stdout no es JSON"


# --------------------------------------------------------------------------- perfiles
def test_perfiles_estan_aislados(box: Sandbox):
    assert_ok(box.run("--profile", "trabajo", "config", "set", "device_id", "abc", "--json"))
    assert assert_ok(box.run("config", "get", "device_id", "--json")) == {"device_id": ""}
    got = assert_ok(box.run("config", "get", "device_id", "--profile", "trabajo", "--json"))
    assert got == {"device_id": "abc"}
    profs = assert_ok(box.run("config", "profiles", "--json"))
    assert profs["profiles"] == ["default", "trabajo"] and profs["active"] == "default"


BAD_PROFILES = ["../evil", "..", ".", "a/b", "a\\b", "a b", "", "a]\n[profiles.default", "ñ"]
OFFLINE_CMDS = [
    ["config", "get"],
    ["config", "set", "device_id", "x"],
    ["config", "unset", "device_id"],
    ["config", "profiles"],
    ["daemon", "status"],
    ["index", "status"],
    ["index", "clear"],
    ["jobs", "list"],
    ["sync", ".", "/x", "--status"],
    ["sync", ".", "/x", "--reset-baseline"],
    ["doctor", "--offline"],
    ["logout"],
    ["mcp", "--list-tools"],
    ["desktop", "--status"],
]


@pytest.mark.parametrize("profile", BAD_PROFILES, ids=[repr(p)[:18] for p in BAD_PROFILES])
def test_perfil_invalido_se_rechaza_en_todos_los_comandos_offline(box: Sandbox, profile: str):
    """SEC-04: un --profile con traversal o inyección no llega a tocar disco en ningún comando."""
    before = box.tree()
    for cmd in OFFLINE_CMDS:
        res = box.run("--profile", profile, *cmd, "--json")
        doc = res.try_json()
        assert isinstance(doc, dict) and doc.get("ok") is False, f"{cmd}: {res.brief()}"
        assert doc["error"]["code"] == "usage", f"{cmd}: {doc['error']}"
        assert "Traceback" not in res.both()
    assert box.tree() == before, "un perfil inválido creó ficheros"
    assert not (box.root / "evil").exists()


@pytest.mark.finding("F-016")
@pytest.mark.parametrize("cmd", OFFLINE_CMDS, ids=[" ".join(c[:2]) for c in OFFLINE_CMDS])
def test_perfil_demasiado_largo_no_provoca_traza(box: Sandbox, cmd: list):
    """Un nombre de perfil de 300 caracteres válidos excede el límite de nombre de fichero.

    Debe rechazarse con un error de uso (o funcionar), pero nunca acabar en una traza.
    """
    res = box.run("--profile", "x" * 300, *cmd, "--json")
    assert "Traceback" not in res.both(), f"{' '.join(cmd)}: traza con perfil de 300 caracteres"
    assert res.try_json() is not None, f"{' '.join(cmd)}: stdout no es JSON"


# --------------------------------------------------------------------------- permisos
@pytest.mark.skipif(not POSIX, reason="permisos POSIX")
def test_permisos_privados_de_config(box: Sandbox):
    assert_ok(box.run("config", "set", "device_id", "x", "--json"))
    assert _mode(box.config / "config.toml") == 0o600
    assert _mode(box.config) == 0o700


@pytest.mark.finding("F-017")
@pytest.mark.skipif(not POSIX, reason="permisos POSIX")
def test_permisos_privados_de_todo_el_arbol_de_estado(box: Sandbox, dead_net: dict):
    """README/SECURITY: todo el estado se crea con 0700 (directorios) y 0600 (ficheros).

    Se deja que el PRODUCTO cree el árbol (la prueba no crea nada bajo state/).
    """
    local = box.cwd / "local"
    local.mkdir()
    (local / "f.txt").write_text("x")
    box.run("sync", "local", "/x", "--reset-baseline", "--json")  # crea state/<perfil>/sync
    box.run("sync", "local", "/x", "--up", "--json", env_extra=dead_net)  # lock + intento
    box.run("index", "status", "--json")
    box.run("jobs", "list", "--json")
    box.run("daemon", "start", "--once", "--json", timeout=30)
    assert box.state.exists(), "el producto no creó directorio de estado"
    loose_dirs = [
        f"{oct(_mode(p))} {p.relative_to(box.root)}"
        for p in [box.state, *box.state.rglob("*")]
        if p.is_dir() and not p.is_symlink() and _mode(p) & 0o077
    ]
    loose_files = [
        f"{oct(_mode(p))} {p.relative_to(box.root)}"
        for p in box.state.rglob("*")
        if p.is_file() and not p.is_symlink() and _mode(p) & 0o077
    ]
    assert not loose_files, f"ficheros de estado legibles por otros usuarios: {loose_files}"
    assert not loose_dirs, f"directorios de estado accesibles por otros usuarios: {loose_dirs}"


# --------------------------------------------------------------------------- sync (guardas)
def _manifest_path(box: Sandbox, local: str = "local", remote: str = "/x") -> Path:
    return Path(assert_ok(box.run("sync", local, remote, "--status", "--json"))["manifest"])


@pytest.fixture
def pair(box: Sandbox) -> Sandbox:
    (box.cwd / "local").mkdir()
    (box.cwd / "local" / "a.txt").write_text("contenido")
    return box


def test_sync_status_no_crea_nada_ni_usa_red(pair: Sandbox, dead_net: dict):
    data = assert_ok(pair.run("sync", "local", "/x", "--status", "--json", env_extra=dead_net))
    assert data["initialized"] is False and data["entries"] == 0 and data["locked"] is False
    assert not Path(data["manifest"]).exists()
    assert data["remote"] == "/x"


def test_sync_reset_sin_baseline(pair: Sandbox):
    data = assert_ok(pair.run("sync", "local", "/x", "--reset-baseline", "--json"))
    assert data["removed"] is False
    assert (pair.cwd / "local" / "a.txt").read_text() == "contenido"


def test_sync_manifiesto_corrupto_cero_escrituras(pair: Sandbox, dead_net: dict):
    """P0-01: manifiesto corrupto → error accionable, copia de seguridad y original intacto."""
    man = _manifest_path(pair)
    man.parent.mkdir(parents=True, exist_ok=True)
    man.write_text("{roto")
    status = assert_ok(pair.run("sync", "local", "/x", "--status", "--json"))
    assert status["corrupt"] is True
    for mode_flags in (["--dry-run"], ["--up"], ["--two-way", "--delete"]):
        res = pair.run("sync", "local", "/x", *mode_flags, "--json", env_extra=dead_net)
        doc = res.json
        assert doc["ok"] is False, res.brief()
        assert doc["error"]["code"] != "network", "se llegó a la red con el manifiesto corrupto"
        assert "reset-baseline" in doc["error"]["message"]
        assert Path(doc["error"]["detail"]["backup"]).is_file()
    assert man.read_text() == "{roto", "el manifiesto corrupto fue sobrescrito"
    assert (pair.cwd / "local" / "a.txt").read_text() == "contenido"


def _write_baseline(man: Path, local_root: Path, **over: object) -> None:
    payload = {
        "schema_version": 2,
        "generation": 3,
        "local_root": str(local_root),
        "remote_root": "/x",
        "local_device_id": local_root.stat().st_dev,
        "base_url": "https://cloud.o2online.es",
        "account_id": None,
        "entries": {
            "a.txt": {"local": "1:1", "remote": "etag:x", "remote_id": "1", "sig_version": 2}
        },
        "tombstones": [],
    }
    payload.update(over)
    man.parent.mkdir(parents=True, exist_ok=True)
    man.write_text(json.dumps(payload))


def test_sync_unidad_desmontada_no_borra(pair: Sandbox, dead_net: dict):
    """P0-01: raíz local desaparecida con baseline → se niega a ejecutar (no infiere borrados)."""
    man = _manifest_path(pair)
    local = (pair.cwd / "local").resolve()
    _write_baseline(man, local)
    local.rename(pair.cwd / "movida")
    res = pair.run("sync", "local", "/x", "--up", "--delete", "--json", env_extra=dead_net)
    doc = res.json
    assert doc["ok"] is False and doc["error"]["code"] != "network"
    assert "does not exist" in doc["error"]["message"]


def test_sync_cambio_de_volumen_se_detiene(pair: Sandbox, dead_net: dict):
    man = _manifest_path(pair)
    _write_baseline(man, (pair.cwd / "local").resolve(), local_device_id=424242)
    res = pair.run("sync", "local", "/x", "--up", "--delete", "--json", env_extra=dead_net)
    doc = res.json
    assert doc["ok"] is False and "different filesystem/volume" in doc["error"]["message"]
    assert doc["error"]["code"] != "network"


def test_sync_manifiesto_de_otro_origen_es_conflicto(pair: Sandbox, dead_net: dict):
    """SEC-03: una baseline de otro servidor no se reutiliza en silencio."""
    man = _manifest_path(pair)
    _write_baseline(man, (pair.cwd / "local").resolve())
    env = {**dead_net, "O2CLOUD_BASE_URL": "https://otro.example.test"}
    assert_error(pair.run("sync", "local", "/x", "--dry-run", "--json", env_extra=env), "conflict")


@pytest.mark.finding("F-014")
@pytest.mark.parametrize("caso", ["corrupto", "volumen", "raiz_ausente"])
def test_sync_guardas_usan_un_codigo_documentado(pair: Sandbox, dead_net: dict, caso: str):
    """Las guardas de sync deben usar un `error.code` de la taxonomía documentada.

    Hoy devuelven el slug genérico `error` (exit 1 = «corrige la invocación»), que un agente no
    puede distinguir de un error de uso ni de «hay otro sync en curso, reintenta».
    """
    man = _manifest_path(pair)
    local = (pair.cwd / "local").resolve()
    if caso == "corrupto":
        man.parent.mkdir(parents=True, exist_ok=True)
        man.write_text("{roto")
    elif caso == "volumen":
        _write_baseline(man, local, local_device_id=424242)
    else:
        _write_baseline(man, local)
        local.rename(pair.cwd / "movida")
    res = pair.run("sync", "local", "/x", "--up", "--json", env_extra=dead_net)
    documented = {
        "usage",
        "auth",
        "not_found",
        "conflict",
        "network",
        "rate_limited",
        "quota",
        "partial_failure",
    }
    assert res.error_code in documented, f"slug no documentado: {res.error_code!r}"


def test_sync_dos_procesos_no_comparten_el_lock(pair: Sandbox):
    """P0-01: mientras un proceso tiene el lock del par, `--status` lo ve y otro no entra."""
    man = _manifest_path(pair)
    lock = man.with_suffix(man.suffix + ".lock")
    lock.parent.mkdir(parents=True, exist_ok=True)
    holder = subprocess.Popen(  # noqa: S603 - proceso auxiliar que retiene el flock
        [
            sys.executable,
            "-c",
            "import fcntl,os,sys,time; fd=os.open(sys.argv[1], os.O_CREAT|os.O_RDWR, 0o600); "
            "fcntl.flock(fd, fcntl.LOCK_EX); print('locked', flush=True); time.sleep(60)",
            str(lock),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None and holder.stdout.readline().strip() == "locked"
        assert assert_ok(pair.run("sync", "local", "/x", "--status", "--json"))["locked"] is True
        res = pair.run("sync", "local", "/x", "--reset-baseline", "--json")
        assert res.ok is False and "already running" in res.json["error"]["message"]
    finally:
        holder.kill()
        holder.wait()
    # El kernel libera el lock al morir el proceso: recuperación sin señales ni limpieza manual.
    status = assert_ok(pair.run("sync", "local", "/x", "--status", "--json"))
    assert status["locked"] is False
    assert_ok(pair.run("sync", "local", "/x", "--reset-baseline", "--json"))


# --------------------------------------------------------------------------- índice / trabajos
def test_indice_ausente_se_distingue_de_carpeta_vacia(box: Sandbox):
    st = assert_ok(box.run("index", "status", "--json"))
    assert st["initialized"] is False and st["coverage_state"] == "missing"
    assert_error(box.run("ls", "/", "--cache", "--json"), "not_found")
    assert assert_ok(box.run("index", "clear", "--json"))["removed"] is False


def test_trabajos_almacen_vacio(box: Sandbox):
    page = assert_ok(box.run("jobs", "list", "--json"))
    assert page["items"] == [] and page["has_more"] is False and page["next_cursor"] is None


# --------------------------------------------------------------------------- daemon / autostart
def test_daemon_status_sin_daemon(box: Sandbox):
    data = assert_ok(box.run("daemon", "status", "--json"))
    assert data["running"] is False
    assert "ipc_token" not in json.dumps(data)


def test_daemon_once_arranca_verifica_y_sale(box: Sandbox):
    """`daemon start --once` toma el lock, levanta IPC y termina sin dejar proceso ni socket."""
    res = box.run("daemon", "start", "--once", "--json", timeout=30)
    data = assert_ok(res)
    assert FAKE_TOKEN not in res.both()
    assert "ipc_token" not in json.dumps(data), "el token IPC no debe salir en la respuesta"
    assert assert_ok(box.run("daemon", "status", "--json"))["running"] is False


def test_autostart_se_confina_al_directorio_indicado(box: Sandbox):
    agents = box.root / "agents"
    agents.mkdir()
    data = assert_ok(box.run("daemon", "autostart", "--enable", "--dir", str(agents), "--json"))
    target = Path(data["path"])
    assert data["enabled"] is True and target.parent == agents and target.is_file()
    if POSIX:
        assert _mode(target) == 0o600
    assert not (box.home / "Library").exists(), "se escribió fuera del directorio indicado"
    off = assert_ok(box.run("daemon", "autostart", "--disable", "--dir", str(agents), "--json"))
    assert off["enabled"] is False and list(agents.iterdir()) == []
    again = assert_ok(box.run("daemon", "autostart", "--disable", "--dir", str(agents), "--json"))
    assert again["enabled"] is False


@pytest.mark.finding("F-013")
@pytest.mark.skipif(sys.platform != "darwin", reason="descriptor LaunchAgent de macOS")
def test_autostart_genera_un_comando_que_se_puede_ejecutar(box: Sandbox):
    """El descriptor de arranque debe lanzar un comando que EXISTA y arranque el daemon.

    Se ejecuta el mismo `ProgramArguments` con `daemon start --help` en lugar de `daemon start`
    para comprobar que el binario/módulo resuelve, sin dejar ningún proceso en marcha.
    """
    agents = box.root / "agents"
    agents.mkdir()
    data = assert_ok(box.run("daemon", "autostart", "--enable", "--dir", str(agents), "--json"))
    plist = plistlib.loads(Path(data["path"]).read_bytes())
    argv = list(plist["ProgramArguments"])
    assert argv[-4:] == ["daemon", "start", "--profile", "default"], argv
    assert Path(argv[0]).is_absolute(), f"ejecutable relativo en autostart: {argv[0]!r}"
    probe = subprocess.run(  # noqa: S603 - se ejecuta lo que el propio producto generó
        [*argv[:-2], "--help"],
        capture_output=True,
        text=True,
        env=box.env,
        cwd=box.cwd,
        timeout=60,
        check=False,
    )
    assert probe.returncode == 0, (
        f"el comando de autostart no se puede ejecutar: {argv[:3]} → rc={probe.returncode} "
        f"{probe.stderr.strip()[-200:]}"
    )


# --------------------------------------------------------------------------- huella
def test_comandos_de_lectura_no_escriben_en_disco(box: Sandbox):
    """Los comandos de consulta no dejan rastro en config/estado ni en el HOME."""
    for cmd in (
        ["config", "get"],
        ["config", "profiles"],
        ["index", "status"],
        ["jobs", "list"],
        ["daemon", "status"],
        ["doctor", "--offline"],
        ["sync", ".", "/x", "--status"],
        ["mcp", "--list-tools"],
        ["desktop", "--status"],
        ["whoami"],
        ["--version"],
    ):
        box.run(*cmd, "--json")
    written = [f for f in box.tree() if not f.startswith("cwd/")]
    assert written == [], f"comandos de solo lectura crearon ficheros: {written}"
