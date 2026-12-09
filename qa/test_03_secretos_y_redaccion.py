"""Secretos: nunca en salidas ni en disco; y el filtro que los oculta no debe corromper datos.

Se usan credenciales SINTÉTICAS (``FAKE_TOKEN`` / ``FAKE_JSESSION``). Si cualquiera de esas
cadenas aparece en stdout, stderr o en un fichero, es una fuga. Ninguna petición sale de la
máquina: las pruebas que llegan al transporte usan un proxy muerto.
"""

from __future__ import annotations

import json
import os
import stat

import pytest

from conftest import FAKE_COOKIE, FAKE_JSESSION, FAKE_TOKEN, Sandbox, assert_error, assert_ok

pytestmark = pytest.mark.offline

SECRETS = (FAKE_TOKEN, FAKE_JSESSION)


def _no_secret(text: str, where: str) -> None:
    for s in SECRETS:
        assert s not in text, f"secreto sintético visible en {where}"


# --------------------------------------------------------------------------- fugas
LEAK_CMDS = [
    ["whoami"],
    ["ls", "/"],
    ["quota", "--counts"],
    ["mkdir", "/qa"],
    ["rm", "/qa/x"],
    ["search", "x"],
    ["trash", "ls"],
    ["share", "list"],
    ["doctor"],
    ["upload", "a.txt", "--to", "/"],
    ["download", "/qa/x", "--to", "."],
    ["sync", ".", "/qa", "--dry-run"],
    ["index", "refresh", "/"],
]


@pytest.mark.parametrize("cmd", LEAK_CMDS, ids=[" ".join(c[:2]) for c in LEAK_CMDS])
@pytest.mark.parametrize("mode", ["json", "humano", "verbose"])
def test_ninguna_salida_contiene_el_token_ni_la_cookie(
    box: Sandbox, dead_net: dict, cmd: list, mode: str
):
    """Con la red caída (el error de transporte incluye la URL con ?validationkey=) nada se filtra."""
    (box.cwd / "a.txt").write_text("a")
    flags = {"json": ["--json"], "humano": [], "verbose": ["--json", "--verbose"]}[mode]
    res = box.run(*cmd, *flags, env_extra=dead_net)
    _no_secret(res.out, "stdout")
    _no_secret(res.err, "stderr")
    assert "Traceback" not in res.both()


def test_verbose_registra_en_stderr_y_no_en_stdout(box: Sandbox, dead_net: dict):
    res = box.run("whoami", "--json", "--verbose", env_extra=dead_net)
    json.loads(res.out)
    assert "DEBUG" in res.err, "--verbose no produjo logs de depuración en stderr"
    assert "validationkey" not in res.err.lower() or "REDACTED" in res.err


def test_quiet_silencia_los_logs(box: Sandbox, dead_net: dict):
    res = box.run("whoami", "--json", "--quiet", env_extra=dead_net)
    json.loads(res.out)
    assert "DEBUG" not in res.err and "INFO" not in res.err


def test_ningun_fichero_contiene_secretos_tras_operar(box: Sandbox, dead_net: dict):
    (box.cwd / "a.txt").write_text("a")
    for cmd in (
        ["whoami"],
        ["upload", "a.txt", "--to", "/"],
        ["sync", ".", "/qa", "--up"],
        ["doctor"],
    ):
        box.run(*cmd, "--json", "--verbose", env_extra=dead_net)
    box.run("daemon", "start", "--once", "--json", env_extra=dead_net, timeout=30)
    for rel in box.tree():
        data = (box.root / rel).read_bytes().decode("utf-8", "replace")
        _no_secret(data, f"fichero {rel}")


# --------------------------------------------------------------------------- login
def test_login_valor_invalido_no_se_repite_en_la_salida(box: Sandbox):
    raw = "MI-SECRETO-NO-HEX-9f8e7d"
    res = box.run("login", "--import-token", raw, "--json")
    assert_error(res, "auth")
    assert raw not in res.both(), "el valor pegado (posible secreto) se repite en la salida"


@pytest.mark.parametrize("flag", ["--import-token", "--import-cookie"])
def test_login_avisa_si_el_secreto_va_en_argv(box: Sandbox, flag: str):
    value = FAKE_TOKEN if flag == "--import-token" else FAKE_COOKIE
    res = box.run("login", flag, value, "--json")
    assert "argv" in res.err and "warning" in res.err.lower()
    _no_secret(res.out, "stdout")
    _no_secret(res.err, "stderr")


def test_login_por_stdin_no_avisa_ni_filtra(box: Sandbox):
    res = box.run("login", "--import-cookie", "-", "--json", stdin=FAKE_COOKIE + "\n")
    data = assert_ok(res)
    assert data == {
        "profile": "default",
        "base_url": "https://cloud.o2online.es",
        "mode": "import-cookie",
    }
    assert "warning" not in res.err.lower()
    _no_secret(res.both(), "salida de login")


def test_login_guarda_solo_metadatos_no_secretos(box: Sandbox):
    assert_ok(box.run("login", "--import-cookie", "-", "--json", stdin=FAKE_COOKIE))
    session = box.state / "default" / "session.json"
    assert session.is_file()
    meta = json.loads(session.read_text())
    assert set(meta) <= {
        "profile",
        "base_url",
        "account_id",
        "expires_at",
        "keyring_key",
        "source",
        "created_at",
    }
    _no_secret(session.read_text(), "session.json")
    if os.name == "posix":
        assert stat.S_IMODE(session.stat().st_mode) == 0o600
    out = assert_ok(box.run("logout", "--json"))
    assert out["session_removed"] is True and not session.exists()


def test_login_verify_fallido_no_persiste_nada(box: Sandbox, dead_net: dict):
    """Validar antes de guardar: si la verificación no pasa, no queda sesión a medias."""
    proxy_only = {k: v for k, v in dead_net.items() if "PROXY" in k}
    res = box.run(
        "login",
        "--import-cookie",
        "-",
        "--verify",
        "--json",
        stdin=FAKE_COOKIE,
        env_extra=proxy_only,
    )
    assert_error(res, "network")
    assert not (box.state / "default" / "session.json").exists()
    _no_secret(res.both(), "salida de login --verify")


@pytest.mark.parametrize(
    "cookie",
    [
        f"JSESSIONID=a; validationKey={FAKE_TOKEN}\r\nX-Evil: 1",
        f"JSESSIONID=a; validationKey={FAKE_TOKEN}\nSet-Cookie: x=1",
    ],
)
def test_login_rechaza_cookies_con_saltos_de_linea(box: Sandbox, cookie: str):
    """SEC-11: una cookie con CR/LF no puede acabar inyectando cabeceras HTTP."""
    res = box.run("login", "--import-cookie", cookie, "--json")
    assert res.ok is False and res.error_code == "auth"
    assert not (box.state / "default" / "session.json").exists()


def test_login_acepta_el_formato_copiar_como_curl(box: Sandbox):
    curl = f"curl 'https://cloud.o2online.es/sapi/profile?action=get' -H 'accept: */*' -b '{FAKE_COOKIE}'"
    assert_ok(box.run("login", "--import-cookie", "-", "--json", stdin=curl))


# --------------------------------------------------------------------------- doctor
def test_doctor_no_revela_valores(box: Sandbox, fake_creds: dict):
    res = box.run("doctor", "--offline", "--json", env_extra=fake_creds)
    _no_secret(res.both(), "doctor")
    cred = next(i for i in res.json["data"] if i["target"] == "credentials")
    assert cred["status"] == "ok"
    assert cred["detail"] == {
        "token_source": "env",
        "cookie_source": "env",
        "has_jsessionid": True,
        "has_validation_key": True,
    }


@pytest.mark.finding("F-001")
def test_doctor_mensaje_de_credenciales_integro(box: Sandbox, fake_creds: dict):
    """El mensaje informa del ORIGEN de cada credencial; el filtro de secretos no debe cortarlo."""
    res = box.run("doctor", "--offline", "--json", env_extra=fake_creds)
    cred = next(i for i in res.json["data"] if i["target"] == "credentials")
    msg = cred["message"]
    assert "REDACTED" not in msg and msg.endswith(")"), f"mensaje mutilado: {msg!r}"
    assert msg.count("env") == 2, f"el mensaje no indica el origen de cookie y token: {msg!r}"


@pytest.mark.finding("F-011")
def test_doctor_sin_sesion_sale_con_codigo_de_auth(box: Sandbox):
    """agent-usage: «exit 2 = sesión caducada» y «usa doctor como comprobación previa».

    Sin credenciales, la única causa de fallo es de autenticación: el proceso debería salir 2.
    """
    res = box.run("doctor", "--offline", "--json")
    failed = [i for i in res.json["data"] if i["status"] == "failed"]
    assert {i["code"] for i in failed} == {"auth"}
    assert res.rc == 2, f"doctor con solo fallos de auth sale con {res.rc}"


# --------------------------------------------------------------------------- sobre-redacción
TRICKY_NAMES = [
    "token=informe.txt",
    "password: lista de la compra.txt",
    "k=3 apuntes.txt",
    "cookie: recetas.txt",
    "secret=santa.txt",
    "authorization: firmas.pdf",
    "Bearer abcdef notas.txt",
]


@pytest.mark.finding("F-006")
@pytest.mark.parametrize("name", TRICKY_NAMES)
def test_el_filtro_no_corrompe_nombres_de_fichero_en_mensajes(
    box: Sandbox, fake_creds: dict, name: str
):
    """Un nombre de fichero legítimo que contiene `token=`, `password:`… debe verse entero.

    El mensaje de error es lo que lee el usuario para saber QUÉ fichero falló.
    """
    res = box.run("upload", name, "--to", "/", "--json", env_extra=fake_creds)
    item = res.json["data"][0]
    assert item["target"] == name
    assert name in item["message"], (
        f"nombre mutilado por el filtro de secretos: {item['message']!r}"
    )


@pytest.mark.finding("F-006")
def test_el_filtro_no_se_come_la_pista_de_solucion(box: Sandbox, fake_creds: dict):
    """Con una carpeta llamada `cookie: recetas`, el filtro borra hasta el final de la línea y
    con ello la indicación «pass --recursive / -r», que es lo que el usuario necesita leer."""
    (box.cwd / "cookie: recetas").mkdir()
    res = box.run("upload", "cookie: recetas", "--to", "/", "--json", env_extra=fake_creds)
    msg = res.json["data"][0]["message"]
    assert "--recursive" in msg, f"pista de solución eliminada: {msg!r}"


@pytest.mark.finding("F-006")
def test_el_filtro_no_corrompe_rutas_en_los_datos_json():
    """Caja gris: `detail` es DATO que consumen agentes (rutas de verify/sync/dedupe).

    Una ruta no es un secreto; redactarla hace que el agente opere sobre un fichero inexistente.
    """
    from o2cloud.errors import ConflictError

    report = {
        "missing_remote": ["docs/token=informe.txt", "k=3 apuntes.txt"],
        "items": [{"path": "password: lista.txt", "status": "missing_remote"}],
    }
    out = ConflictError("local and remote differ", detail=report).to_error_dict()["detail"]
    assert out == report, f"rutas alteradas en detail: {out}"


def test_el_filtro_si_oculta_secretos_reales():
    """Control positivo (caja gris): los secretos de verdad sí desaparecen."""
    from o2cloud.logging import redact

    samples = [
        f"GET https://cloud.o2online.es/sapi/media?action=get&validationkey={FAKE_TOKEN}",
        f"Cookie: JSESSIONID={FAKE_JSESSION}; validationKey={FAKE_TOKEN}",
        f'{{"token": "{FAKE_TOKEN}", "password": "{FAKE_JSESSION}"}}',
        f"https://cloud.o2online.es/sapi/download/file?action=get&k={FAKE_JSESSION}&node=1",
        f"Authorization: Basic {FAKE_JSESSION}",
        f"Authorization: Bearer {FAKE_TOKEN}",
    ]
    for s in samples:
        _no_secret(redact(s), f"redact({s[:30]}…)")


def test_el_filtro_deja_intacto_el_texto_normal():
    from o2cloud.logging import redact

    for s in (
        "uploaded → /Fotos/verano 2026/IMG_0001.jpg",
        "no such remote folder: 'Documentos'",
        "destination exists (use --force/--skip/--rename)",
        "sync completed with 3 unresolved conflict(s)",
        "/Trabajo/Informe Q4 (final).pdf",
    ):
        assert redact(s) == s


# --------------------------------------------------------------------------- aislamiento de origen
@pytest.mark.finding("F-009")
def test_la_sesion_guardada_no_se_envia_a_otro_origen(monkeypatch, tmp_path):
    """README/SECURITY: llavero aislado por origen «sin retroceso silencioso a la entrada antigua».

    Caja gris con llavero en memoria: existe una sesión antigua (servicio `o2cloud:default`,
    como las que guardaban versiones anteriores) y NO hay session.json (p. ej. se cambió
    O2CLOUD_STATE_DIR o se borró el estado). Al apuntar la CLI a otro servidor, el almacén de
    secretos no debe entregar ese token.
    """
    import keyring

    from o2cloud.config import AppConfig
    from o2cloud.secrets import build_secret_store

    store: dict[tuple[str, str], str] = {
        ("o2cloud:default", "token"): FAKE_TOKEN,
        ("o2cloud:default", "cookie"): FAKE_COOKIE,
    }
    monkeypatch.setattr(keyring, "get_password", lambda service, key: store.get((service, key)))
    monkeypatch.setenv("O2CLOUD_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("O2CLOUD_CONFIG_DIR", str(tmp_path / "config"))
    for var in ("O2CLOUD_TOKEN", "O2CLOUD_COOKIE", "O2CLOUD_BASE_URL"):
        monkeypatch.delenv(var, raising=False)

    other = AppConfig(base_url="https://otro-servidor.example.test")
    leaked = build_secret_store("default", other)
    assert leaked.token is None and leaked.cookie is None, (
        "la sesión antigua se entregaría a https://otro-servidor.example.test"
    )


def test_con_session_json_el_cambio_de_origen_se_bloquea(box: Sandbox, dead_net: dict):
    """SEC-03 (criterio de aceptación): con metadatos de sesión, cambiar base_url → auth (2)
    sin llegar a la red (con el proxy muerto, llegar a la red daría `network`)."""
    assert_ok(box.run("login", "--import-cookie", "-", "--json", stdin=FAKE_COOKIE))
    proxy_only = {k: v for k, v in dead_net.items() if "PROXY" in k}
    env = {**proxy_only, "O2CLOUD_BASE_URL": "https://otro-servidor.example.test"}
    assert_error(box.run("ls", "/", "--json", env_extra=env), "auth")


# --------------------------------------------------------------------------- red caída
RED = [
    ["whoami"],
    ["ls", "/"],
    ["quota"],
    ["mkdir", "/qa"],
    ["stat", "/x"],
    ["trash", "ls"],
    ["labels"],
]


@pytest.mark.parametrize("cmd", RED, ids=[" ".join(c) for c in RED])
def test_sin_red_es_error_de_red_5(box: Sandbox, dead_net: dict, cmd: list):
    res = box.run(*cmd, "--json", env_extra=dead_net)
    assert_error(res, "network")


def test_sin_red_no_se_cuelga(box: Sandbox, dead_net: dict):
    """Las lecturas reintentan con espera acotada; una mutación no se reintenta a ciegas."""
    read = box.run("whoami", "--json", env_extra=dead_net)
    write = box.run("mkdir", "/qa", "--json", env_extra=dead_net)
    assert read.elapsed < 20 and write.elapsed < 20, (
        f"lectura {read.elapsed:.1f}s, escritura {write.elapsed:.1f}s"
    )


# --------------------------------------------------------------------------- identidad
@pytest.mark.finding("F-032")
def test_whoami_entiende_la_forma_real_del_perfil():
    """El servidor real devuelve la identidad anidada en `user.generic` (observado en vivo el
    9-dic-2026; aquí con valores sintéticos). Si el modelo solo mira el primer nivel, `whoami`
    sale vacío y `login --verify` nunca obtiene el `account_id` que activa el aislamiento por
    cuenta (SEC-03)."""
    from o2cloud.api.models import Account

    profile = {
        "user": {
            "generic": {
                "firstname": "",
                "lastname": "",
                "useremail": "qa@example.test",
                "active": True,
                "userid": "qa-user-1",
            },
            "phones": [],
            "roles": [],
        }
    }
    public = Account.model_validate(profile).to_public_dict()
    assert public["userid"] == "qa-user-1", f"whoami no extrae el identificador: {public}"
    assert public["email"] == "qa@example.test"
    assert public["active"] is True


# --------------------------------------------------------------------------- subida
@pytest.mark.finding("F-033")
def test_la_respuesta_real_de_subida_se_puede_interpretar():
    """El servidor responde a una subida aceptada con `success` como TEXTO
    («Media uploaded successfully») y `status: "V"` (observado en vivo el 9-dic-2026). El modelo
    lo declara booleano y la validación revienta: el fichero queda subido, pero la CLI termina
    con una traza, sin sobre JSON y sin devolver el `id`."""
    from o2cloud.api.models import UploadResult

    accepted = {
        "success": "Media uploaded successfully",
        "id": "123456789",
        "etag": "abc",
        "status": "V",
        "type": "file",
        "responsetime": 1796800000000,
    }
    result = UploadResult.model_validate(accepted)
    assert result.id == "123456789" and bool(result.success) is True


# --------------------------------------------------------------------------- cierre de sesión
def test_logout_intenta_cerrar_la_sesion_en_el_servidor(box: Sandbox, dead_net: dict):
    """`logout` debe cerrar la sesión en O2, no solo borrar lo local. Si O2 no responde, lo
    dice con el código de red (5) en vez de aparentar éxito, y aun así limpia este equipo."""
    assert_ok(box.run("login", "--import-cookie", "-", "--json", stdin=FAKE_COOKIE))
    session = box.state / "default" / "session.json"
    assert session.is_file()
    res = box.run("logout", "--json", env_extra=dead_net, timeout=90)
    doc = assert_error(res, "network")
    assert doc["error"]["detail"]["local_cleared"] is True
    assert doc["error"]["detail"]["server_session"] == "not_revoked"
    assert not session.exists(), "el logout fallido dejó metadatos de sesión en disco"
    _no_secret(res.both(), "salida de logout")


def test_logout_local_only_no_usa_la_red(box: Sandbox, dead_net: dict):
    res = box.run("logout", "--local-only", "--json", env_extra=dead_net)
    data = assert_ok(res)
    assert data["server_session"] == "not_attempted" and data["reason"] == "local_only"
    assert res.elapsed < 10, "con --local-only no debería esperar a la red"


def test_logout_sin_sesion_no_usa_la_red(box: Sandbox, dead_net: dict):
    proxy_only = {k: v for k, v in dead_net.items() if "PROXY" in k}
    data = assert_ok(box.run("logout", "--json", env_extra=proxy_only))
    assert data["server_session"] == "none" and data["session_removed"] is False
