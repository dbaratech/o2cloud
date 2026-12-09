"""Arnés de la batería QA de caja negra de o2cloud.

Principios:

* **Caja negra**: cada prueba lanza la CLI como proceso, igual que un usuario o un agente.
* **Punto de entrada real**: por defecto se usa el declarado en ``pyproject.toml``
  (``o2cloud.cli:entrypoint``), que es lo que obtiene una instalación limpia. Con
  ``O2CLOUD_QA_ENTRY=app`` se usa el antiguo (``o2cloud.cli:app``) para comparar.
* **Aislamiento del ordenador**: las pruebas offline corren con ``HOME`` falso, config/estado
  en un directorio temporal y un llavero nulo. Las pruebas en vivo usan el llavero real solo
  para leer la sesión; config/estado siguen aislados.
* **Privacidad**: ninguna aserción vuelca listados reales de la cuenta; la evidencia completa
  se guarda en un JSONL local (``O2CLOUD_QA_EVIDENCE``) con permisos 0600.
"""

from __future__ import annotations

import dataclasses
import json
import os
import shutil
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from pathlib import Path
from typing import Any

import pytest

ENTRY = os.environ.get("O2CLOUD_QA_ENTRY", "entrypoint")
NET_ENABLED = os.environ.get("O2CLOUD_QA_NET") == "1"
LIVE_ENABLED = os.environ.get("O2CLOUD_QA_LIVE") == "1"
EVIDENCE = os.environ.get("O2CLOUD_QA_EVIDENCE")

_ENTRY_CODE = {
    # Equivale al console-script que genera el instalador para cada entry point.
    "entrypoint": (
        "import sys; sys.argv[0] = 'o2cloud'; "
        "from o2cloud.cli import entrypoint; sys.exit(entrypoint())"
    ),
    "app": "import sys; sys.argv[0] = 'o2cloud'; from o2cloud.cli import app; sys.exit(app())",
}

EXIT = {
    "ok": 0,
    "usage": 1,
    "auth": 2,
    "not_found": 3,
    "conflict": 4,
    "network": 5,
    "rate_limited": 6,
    "quota": 7,
    "partial_failure": 8,
}

# Material secreto sintético: si aparece en cualquier salida, es una fuga.
FAKE_TOKEN = "0123456789abcdef0123456789abcdef"  # noqa: S105 - valor sintético
FAKE_JSESSION = "QASESSION0DEADBEEF0CAFEBABE0FEED"
FAKE_COOKIE = f"JSESSIONID={FAKE_JSESSION}; validationKey={FAKE_TOKEN}"


@dataclasses.dataclass
class Result:
    """Resultado de una invocación de la CLI."""

    args: list[str]
    rc: int
    out: str
    err: str
    elapsed: float

    @property
    def json(self) -> Any:
        """El documento JSON de stdout (falla si stdout no es exactamente un JSON)."""
        return json.loads(self.out)

    def try_json(self) -> Any | None:
        try:
            return json.loads(self.out)
        except ValueError:
            return None

    @property
    def ok(self) -> bool | None:
        doc = self.try_json()
        return doc.get("ok") if isinstance(doc, dict) else None

    @property
    def data(self) -> Any:
        return self.json["data"]

    @property
    def error_code(self) -> str | None:
        doc = self.try_json()
        if isinstance(doc, dict) and isinstance(doc.get("error"), dict):
            return doc["error"].get("code")
        return None

    def brief(self) -> str:
        """Resumen sin datos de usuario, apto para mensajes de aserción."""
        return f"rc={self.rc} ok={self.ok} error={self.error_code} args={self.args[:3]}"

    def both(self) -> str:
        return self.out + "\n" + self.err


Runner = Callable[..., Result]


def _record(kind: str, res: Result) -> None:
    if not EVIDENCE:
        return
    path = Path(EVIDENCE)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(
            json.dumps(
                {
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%S"),
                    "kind": kind,
                    "test": os.environ.get("PYTEST_CURRENT_TEST", ""),
                    "args": res.args,
                    "rc": res.rc,
                    "elapsed": round(res.elapsed, 3),
                    "stdout": res.out[-20000:],
                    "stderr": res.err[-8000:],
                },
                ensure_ascii=False,
            )
            + "\n"
        )


def run_cli(
    args: Sequence[str],
    *,
    env: dict[str, str],
    cwd: Path,
    stdin: str | None = None,
    timeout: float = 120.0,
    kind: str = "offline",
    entry: str | None = None,
) -> Result:
    cmd = [sys.executable, "-c", _ENTRY_CODE[entry or ENTRY], *args]
    started = time.monotonic()
    proc = subprocess.run(  # noqa: S603 - argv fijo, sin shell
        cmd,
        input=stdin,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=env,
        cwd=str(cwd),
        timeout=timeout,
        check=False,
    )
    res = Result(list(args), proc.returncode, proc.stdout, proc.stderr, time.monotonic() - started)
    _record(kind, res)
    return res


# --------------------------------------------------------------------------- offline
@dataclasses.dataclass
class Sandbox:
    """Directorios locales desechables de una prueba offline."""

    root: Path
    home: Path
    config: Path
    state: Path
    cwd: Path
    env: dict[str, str]

    def run(self, *args: str, **kw: Any) -> Result:
        extra = kw.pop("env_extra", None) or {}
        env = {**self.env, **extra}
        return run_cli(args, env=env, cwd=kw.pop("cwd", self.cwd), **kw)

    def tree(self) -> list[str]:
        """Todos los ficheros creados bajo el sandbox local (rutas relativas)."""
        return sorted(str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file())


def _base_env(home: Path, config: Path, state: Path) -> dict[str, str]:
    return {
        "PATH": "/usr/bin:/bin:/usr/sbin:/sbin",
        "HOME": str(home),
        "LANG": "en_US.UTF-8",
        "LC_ALL": "en_US.UTF-8",
        "PYTHONUTF8": "1",
        "NO_COLOR": "1",
        "TERM": "dumb",
        "COLUMNS": "200",
        "O2CLOUD_CONFIG_DIR": str(config),
        "O2CLOUD_STATE_DIR": str(state),
        # Llavero nulo: lecturas -> None, escrituras -> no-op. No toca el llavero de macOS.
        "PYTHON_KEYRING_BACKEND": "keyring.backends.null.Keyring",
    }


@pytest.fixture
def box(tmp_path: Path) -> Sandbox:
    """Entorno offline aislado: HOME falso, llavero nulo, sin variables O2CLOUD_* heredadas."""
    home, config, state, cwd = (tmp_path / n for n in ("home", "config", "state", "cwd"))
    for d in (home, cwd):
        d.mkdir()
    return Sandbox(tmp_path, home, config, state, cwd, _base_env(home, config, state))


@pytest.fixture
def cli(box: Sandbox) -> Runner:
    return box.run


@pytest.fixture
def fake_creds() -> dict[str, str]:
    """Credenciales sintéticas inyectadas por entorno (nunca válidas)."""
    return {"O2CLOUD_TOKEN": FAKE_TOKEN, "O2CLOUD_COOKIE": FAKE_COOKIE}


@pytest.fixture
def dead_net(fake_creds: dict[str, str]) -> dict[str, str]:
    """Credenciales sintéticas + proxy muerto: toda petición falla sin salir de la máquina."""
    dead = "http://127.0.0.1:9"
    return {**fake_creds, "HTTPS_PROXY": dead, "HTTP_PROXY": dead, "ALL_PROXY": dead}


# --------------------------------------------------------------------------- envelopes
def assert_error(res: Result, code: str, *, exit_code: int | None = None) -> dict[str, Any]:
    """El resultado es un sobre de error ``code`` bien formado y el proceso sale con su código."""
    doc = res.try_json()
    assert isinstance(doc, dict), f"stdout no es JSON puro: {res.brief()} stdout={res.out[:300]!r}"
    assert doc.get("ok") is False, res.brief()
    err = doc.get("error")
    assert isinstance(err, dict) and err.get("code") == code, f"esperaba error {code}: {err}"
    assert isinstance(err.get("message"), str) and err["message"], "error sin mensaje"
    assert "Traceback" not in res.both(), "traza de Python visible para el usuario"
    want = EXIT[code] if exit_code is None else exit_code
    assert res.rc == want, f"código de salida {res.rc}, el contrato dice {want} para '{code}'"
    return doc


def assert_ok(res: Result) -> Any:
    doc = res.try_json()
    assert isinstance(doc, dict), f"stdout no es JSON puro: {res.brief()} stdout={res.out[:300]!r}"
    assert doc.get("ok") is True, f"{res.brief()} error={doc.get('error')}"
    assert "data" in doc and "command" in doc
    assert res.rc == 0, f"éxito con código de salida {res.rc}"
    return doc["data"]


# --------------------------------------------------------------------------- gating
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    skip_net = pytest.mark.skip(reason="define O2CLOUD_QA_NET=1 para hablar con el servidor real")
    skip_live = pytest.mark.skip(reason="define O2CLOUD_QA_LIVE=1 para usar la cuenta real")
    for item in items:
        if "live" in item.keywords and not LIVE_ENABLED:
            item.add_marker(skip_live)
        elif "net" in item.keywords and not (NET_ENABLED or LIVE_ENABLED):
            item.add_marker(skip_net)


# --------------------------------------------------------------------------- live
def _real_state_dir() -> Path:
    from platformdirs import user_state_dir

    return Path(user_state_dir("o2cloud"))


# Pausa antes de cada llamada en vivo y cortacircuitos: el 9-dic-2026 el servidor de subidas de
# O2 rechazó durante horas toda subida con contenido (``MED-1048``), también desde su portal
# web. Seguir insistiendo no aporta información y puede agravar una restricción de la cuenta.
LIVE_PACE_S = float(os.environ.get("O2CLOUD_QA_PACE", "1.5"))
UPLOAD_REJECTIONS_LIMIT = int(os.environ.get("O2CLOUD_QA_MAX_UPLOAD_REJECTIONS", "4"))
_UPLOAD_HEALTH = {"rejected_in_a_row": 0}


def _note_upload_health(args: Sequence[str], res: Result) -> None:
    if "MED-1048" in res.out or "MED-1048" in res.err:
        _UPLOAD_HEALTH["rejected_in_a_row"] += 1
    elif args and args[0] == "upload" and "--dry-run" not in args and res.rc == 0:
        _UPLOAD_HEALTH["rejected_in_a_row"] = 0


@pytest.fixture(autouse=True)
def _stop_when_uploads_are_rejected(request: pytest.FixtureRequest) -> Iterator[None]:
    """Detiene la sesión (con su limpieza) si el servidor rechaza varias subidas seguidas."""
    yield
    if _UPLOAD_HEALTH["rejected_in_a_row"] >= UPLOAD_REJECTIONS_LIMIT:
        request.session.shouldstop = (
            f"el servidor de O2 ha rechazado {_UPLOAD_HEALTH['rejected_in_a_row']} subidas "
            "seguidas (MED-1048); se detiene la tanda para no insistir"
        )


@dataclasses.dataclass
class Live:
    """Sesión real: llavero real (lectura), config/estado aislados, carpeta remota sandbox."""

    root: Path
    cwd: Path
    env: dict[str, str]
    remote: str = ""

    def run(self, *args: str, **kw: Any) -> Result:
        extra = kw.pop("env_extra", None) or {}
        kw.setdefault("timeout", 300.0)
        if LIVE_PACE_S > 0:
            time.sleep(LIVE_PACE_S)  # no lanzar ráfagas contra un servicio sin API oficial
        res = run_cli(
            args, env={**self.env, **extra}, cwd=kw.pop("cwd", self.cwd), kind="live", **kw
        )
        _note_upload_health(args, res)
        return res

    def j(self, *args: str, **kw: Any) -> Any:
        """Ejecuta con --json y devuelve ``data`` exigiendo éxito."""
        res = self.run(*args, "--json", **kw)
        doc = res.try_json()
        assert isinstance(doc, dict) and doc.get("ok") is True, (
            f"{res.brief()} error={doc.get('error') if isinstance(doc, dict) else res.out[:200]}"
        )
        return doc["data"]

    def r(self, *parts: str) -> str:
        """Ruta remota dentro del sandbox."""
        return "/".join([self.remote.rstrip("/"), *[p.strip("/") for p in parts]])


@pytest.fixture(scope="session")
def live_env(tmp_path_factory: pytest.TempPathFactory) -> Live:
    if not LIVE_ENABLED:
        pytest.skip("define O2CLOUD_QA_LIVE=1 para usar la cuenta real")
    root = tmp_path_factory.mktemp("live")
    config, state, cwd = root / "config", root / "state", root / "cwd"
    cwd.mkdir()
    # Metadatos NO secretos de la sesión real, para que la CLI localice el secreto en el llavero.
    real_session = _real_state_dir() / "default" / "session.json"
    if real_session.is_file():
        (state / "default").mkdir(parents=True)
        shutil.copy2(real_session, state / "default" / "session.json")
    env = {k: v for k, v in os.environ.items() if not k.startswith("O2CLOUD_")}
    env.update(
        {
            "O2CLOUD_CONFIG_DIR": str(config),
            "O2CLOUD_STATE_DIR": str(state),
            "NO_COLOR": "1",
            "TERM": "dumb",
            "COLUMNS": "200",
            "PYTHONUTF8": "1",
        }
    )
    env.pop("PYTHON_KEYRING_BACKEND", None)
    live = Live(root, cwd, env)
    probe = live.run("whoami", "--json", timeout=60)
    if probe.ok is not True:
        pytest.skip(
            f"sin sesión válida de O2 Cloud ({probe.error_code}); ejecuta 'o2cloud login' y repite"
        )
    return live


@pytest.fixture(scope="session")
def live(live_env: Live) -> Iterator[Live]:
    """Sesión real + carpeta sandbox remota exclusiva de esta ejecución."""
    name = os.environ.get("O2CLOUD_QA_SANDBOX") or time.strftime("_qa_o2cloud_%Y%m%d-%H%M%S")
    live_env.remote = "/" + name.strip("/")
    made = live_env.run("mkdir", live_env.remote, "--json")
    assert made.ok is True, f"no se pudo crear el sandbox remoto: {made.brief()}"
    yield live_env
    if os.environ.get("O2CLOUD_QA_KEEP") == "1":
        return
    # Limpieza: borrado PERMANENTE solo de la carpeta sandbox creada por esta ejecución.
    live_env.run("rm", live_env.remote, "--permanent", "--yes", "--json")


@pytest.fixture
def workdir(tmp_path: Path) -> Path:
    d = tmp_path / "work"
    d.mkdir()
    return d
