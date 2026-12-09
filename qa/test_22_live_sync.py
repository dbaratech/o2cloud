"""EN VIVO · sincronización de extremo a extremo dentro de la carpeta sandbox.

La hoja de ruta declara `sync` como «Complete (mocked) | Unverified live». Estas pruebas son
la primera verificación real: idempotencia, edición, borrados recuperables, conflictos, planes
guardados y vigilancia continua. El lado local es siempre un directorio temporal de la prueba.
"""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from livekit import batch_ok, blob, by_name, names, sha, wait_for, write

from conftest import _ENTRY_CODE, ENTRY, Live

pytestmark = [pytest.mark.live, pytest.mark.mutating]


def sync(live: Live, local: Path, remote: str, *flags: str, timeout: float = 600) -> dict:
    """Ejecuta sync y devuelve el resultado (el de éxito o el `detail` del error)."""
    doc = live.run("sync", str(local), remote, *flags, "--json", timeout=timeout).json
    result = doc["data"] if doc["ok"] else dict(doc["error"].get("detail") or {})
    result["_ok"] = doc["ok"]
    result["_code"] = None if doc["ok"] else doc["error"]["code"]
    result["_message"] = None if doc["ok"] else doc["error"]["message"]
    return result


def ops(result: dict) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for a in result.get("actions", []):
        out.setdefault(a["op"], []).append(a["path"])
    return {k: sorted(v) for k, v in out.items()}


def remote_files(live: Live, remote: str) -> dict[str, int]:
    return {
        i["path"].removeprefix(remote + "/"): i["size"]
        for i in live.j("tree", remote)
        if i["mediatype"] != "folder"
    }


def settle(live: Live, remote: str, expected: set[str]) -> dict[str, int]:
    return wait_for(
        lambda: (lambda r: r if set(r) == expected else None)(remote_files(live, remote)),
        what=f"remoto con {sorted(expected)}",
    )


@pytest.fixture
def pair(live: Live, request: pytest.FixtureRequest, workdir: Path) -> tuple[Path, str]:
    remote = live.r("sync_" + request.node.name.replace("[", "_").replace("]", "")[:50])
    live.j("mkdir", remote)
    local = workdir / "local"
    local.mkdir()
    return local, remote


@pytest.fixture
def seeded(live: Live, pair) -> tuple[Path, str]:
    """Par ya sincronizado con tres ficheros (dos en la raíz y uno anidado)."""
    local, remote = pair
    write(local / "a.txt", 1000, 1)
    write(local / "b.bin", 2000, 2)
    write(local / "sub" / "c.txt", 3000, 3)
    first = sync(live, local, remote, "--up")
    assert first["_ok"], first["_message"]
    settle(live, remote, {"a.txt", "b.bin", "sub/c.txt"})
    return local, remote


# --------------------------------------------------------------------------- lo básico
def test_primera_subida_crea_baseline_y_trabajo(live: Live, pair):
    local, remote = pair
    write(local / "a.txt", 1000, 1)
    write(local / "sub" / "c.txt", 3000, 3)
    preview = sync(live, local, remote, "--up", "--dry-run")
    assert preview["dry_run"] is True and ops(preview) == {"upload": ["a.txt", "sub/c.txt"]}
    assert remote_files(live, remote) == {}, "--dry-run subió ficheros"
    assert live.j("sync", str(local), remote, "--status")["initialized"] is False, (
        "--dry-run creó baseline"
    )
    done = sync(live, local, remote, "--up")
    assert done["_ok"] and ops(done) == {"upload": ["a.txt", "sub/c.txt"]}
    assert done["direction"] == "up" and done["job_id"] and done["generation"] == 1
    assert settle(live, remote, {"a.txt", "sub/c.txt"}) == {"a.txt": 1000, "sub/c.txt": 3000}
    status = live.j("sync", str(local), remote, "--status")
    assert status["initialized"] is True and status["entries"] == 2 and status["locked"] is False
    job = live.j("jobs", "show", done["job_id"])
    assert job["kind"] == "sync" and job["state"] == "completed"


@pytest.mark.finding("S5")
@pytest.mark.parametrize("direction", ["--up", "--two-way", "--down"])
def test_sincronizar_dos_veces_no_hace_nada_la_segunda(live: Live, seeded, direction: str):
    """Idempotencia: sin cambios en ningún lado, una segunda pasada no transfiere nada.

    Si la firma que se guarda tras subir no coincide con la que el servidor devuelve después,
    cada pasada volvería a descargar o subir todo (efecto ping-pong)."""
    local, remote = seeded
    before = {p.name: sha(p) for p in local.rglob("*") if p.is_file()}
    again = sync(live, local, remote, direction)
    assert again["_ok"], again["_message"]
    assert set(ops(again)) <= {"noop"}, f"segunda pasada con trabajo pendiente: {ops(again)}"
    assert {p.name: sha(p) for p in local.rglob("*") if p.is_file()} == before


@pytest.mark.finding("S1")
def test_editar_un_fichero_y_resincronizar_no_lo_duplica(live: Live, seeded, workdir: Path):
    """El caso de uso número uno: editar un fichero y volver a sincronizar.

    Debe quedar UN fichero remoto con el contenido nuevo, y la siguiente pasada debe estar
    limpia. Si quedaran dos homónimos, la ruta sería «ambigua» para siempre."""
    local, remote = seeded
    (local / "a.txt").write_bytes(blob(1500, seed=42))
    second = sync(live, local, remote, "--up")
    assert second["_ok"], second["_message"]
    assert ops(second).get("upload") == ["a.txt"]
    wait_for(
        lambda: any(i["size"] == 1500 for i in by_name(live.j("ls", remote), "a.txt")),
        what="contenido nuevo",
    )
    twins = by_name(live.j("ls", remote), "a.txt")
    assert len(twins) == 1, (
        f"tras editar y sincronizar hay {len(twins)} ficheros «a.txt» en la nube"
    )
    out = workdir / "comprobacion.txt"
    batch_ok(live.j("download", f"{remote}/a.txt", "--to", str(out)))
    assert sha(out) == sha(local / "a.txt")
    third = sync(live, local, remote, "--two-way")
    assert third["_ok"] and set(ops(third)) <= {"noop"}, (
        f"tercera pasada: {ops(third)} {third['_message']}"
    )


def test_bajar_a_una_carpeta_nueva(live: Live, seeded, workdir: Path):
    local, remote = seeded
    fresh = workdir / "otro_equipo"
    refused = sync(live, fresh, remote, "--down")
    assert refused["_code"] == "not_found" and not fresh.exists(), (
        "creó la carpeta sin --create-local"
    )
    done = sync(live, fresh, remote, "--down", "--create-local")
    assert done["_ok"], done["_message"]
    assert ops(done) == {"download": ["a.txt", "b.bin", "sub/c.txt"]}
    for rel in ("a.txt", "b.bin", "sub/c.txt"):
        assert sha(fresh / rel) == sha(local / rel), rel
    assert not [p for p in fresh.rglob("*") if ".part" in p.name]


def test_bidireccional_propaga_novedades_de_ambos_lados(live: Live, seeded, workdir: Path):
    local, remote = seeded
    write(local / "nuevo_local.txt", 111, 7)
    extra = write(workdir / "nuevo_remoto.txt", 222, 8)
    batch_ok(live.j("upload", str(extra), "--to", remote))
    settle(live, remote, {"a.txt", "b.bin", "sub/c.txt", "nuevo_remoto.txt"})
    done = sync(live, local, remote, "--two-way")
    assert done["_ok"], done["_message"]
    assert ops(done).get("upload") == ["nuevo_local.txt"] and ops(done).get("download") == [
        "nuevo_remoto.txt"
    ]
    assert sha(local / "nuevo_remoto.txt") == sha(extra)
    settle(live, remote, {"a.txt", "b.bin", "sub/c.txt", "nuevo_remoto.txt", "nuevo_local.txt"})


def test_cambio_remoto_se_descarga(live: Live, seeded, workdir: Path):
    local, remote = seeded
    newer = workdir / "b.bin"
    newer.write_bytes(blob(2500, seed=77))
    live.j("rm", f"{remote}/b.bin", "--permanent", "--yes")
    batch_ok(live.j("upload", str(newer), "--to", remote))
    wait_for(lambda: remote_files(live, remote).get("b.bin") == 2500, what="b.bin remoto nuevo")
    done = sync(live, local, remote, "--two-way")
    assert done["_ok"], done["_message"]
    assert ops(done).get("download") == ["b.bin"]
    assert sha(local / "b.bin") == sha(newer)


# --------------------------------------------------------------------------- borrados
def test_borrado_local_sin_delete_no_toca_la_nube(live: Live, seeded):
    local, remote = seeded
    (local / "a.txt").unlink()
    done = sync(live, local, remote, "--up")
    assert done["_ok"] and "delete_remote" not in ops(done)
    assert "a.txt" in remote_files(live, remote)


def test_borrado_local_con_delete_va_a_la_papelera_remota(live: Live, seeded):
    local, remote = seeded
    item_id = by_name(live.j("ls", remote), "a.txt")[0]["id"]
    (local / "a.txt").unlink()
    preview = sync(live, local, remote, "--up", "--delete", "--dry-run")
    assert ops(preview).get("delete_remote") == ["a.txt"] and "a.txt" in remote_files(live, remote)
    done = sync(live, local, remote, "--up", "--delete")
    assert done["_ok"], done["_message"]
    assert ops(done).get("delete_remote") == ["a.txt"]
    settle(live, remote, {"b.bin", "sub/c.txt"})
    assert [t for t in live.j("trash", "ls") if t["id"] == item_id], (
        "el borrado propagado no es recuperable"
    )
    live.j("trash", "restore", item_id)


def test_borrado_remoto_con_delete_guarda_copia_local_recuperable(live: Live, seeded):
    local, remote = seeded
    original = sha(local / "b.bin")
    live.j("rm", f"{remote}/b.bin")
    settle(live, remote, {"a.txt", "sub/c.txt"})
    done = sync(live, local, remote, "--down", "--delete")
    assert done["_ok"], done["_message"]
    assert ops(done).get("delete_local") == ["b.bin"] and not (local / "b.bin").exists()
    trash_dir = Path(done["local_trash_dir"])
    assert sha(trash_dir / "b.bin") == original, (
        "el fichero local borrado no quedó en la papelera de sync"
    )
    assert str(trash_dir).startswith(live.env["O2CLOUD_STATE_DIR"]), (
        "la papelera de sync está fuera del estado"
    )


def test_tope_de_borrados_exige_confirmacion_del_plan(live: Live, seeded):
    local, remote = seeded
    for rel in ("a.txt", "b.bin", "sub/c.txt"):
        (local / rel).unlink()
    blocked = sync(live, local, remote, "--up", "--delete", "--max-deletes", "2")
    assert (
        blocked["_code"] == "conflict" and blocked["deletes"] == 3 and blocked["max_deletes"] == 2
    )
    assert set(remote_files(live, remote)) == {"a.txt", "b.bin", "sub/c.txt"}, (
        "se borró pese al tope"
    )
    wrong = sync(
        live,
        local,
        remote,
        "--up",
        "--delete",
        "--max-deletes",
        "2",
        "--confirm-deletes",
        "000000000000",
    )
    assert wrong["_code"] == "conflict"
    done = sync(
        live,
        local,
        remote,
        "--up",
        "--delete",
        "--max-deletes",
        "2",
        "--confirm-deletes",
        blocked["plan_id"],
    )
    assert done["_ok"], done["_message"]
    settle(live, remote, set())


# --------------------------------------------------------------------------- conflictos
def test_editar_en_ambos_lados_es_conflicto_y_no_pierde_nada(live: Live, seeded, workdir: Path):
    local, remote = seeded
    (local / "a.txt").write_bytes(blob(1111, seed=50))
    theirs = workdir / "a.txt"
    theirs.write_bytes(blob(1222, seed=51))
    live.j("rm", f"{remote}/a.txt", "--permanent", "--yes")
    batch_ok(live.j("upload", str(theirs), "--to", remote))
    wait_for(lambda: remote_files(live, remote).get("a.txt") == 1222, what="a.txt remoto editado")
    mine = sha(local / "a.txt")
    res = sync(live, local, remote, "--two-way")
    assert res["_code"] == "conflict" and ops(res).get("conflict") == ["a.txt"]
    assert sha(local / "a.txt") == mine and remote_files(live, remote)["a.txt"] == 1222, (
        "un conflicto modificó datos"
    )
    job = live.j("jobs", "show", res["job_id"])
    assert job["state"] == "conflict"
    fixed = sync(live, local, remote, "--two-way", "--prefer-remote")
    assert fixed["_ok"] and ops(fixed).get("download") == ["a.txt"]
    assert sha(local / "a.txt") == sha(theirs)


def test_editar_frente_a_borrar_es_conflicto(live: Live, seeded):
    local, remote = seeded
    (local / "a.txt").write_bytes(blob(1300, seed=60))
    live.j("rm", f"{remote}/a.txt")
    settle(live, remote, {"b.bin", "sub/c.txt"})
    res = sync(live, local, remote, "--two-way", "--delete")
    assert res["_code"] == "conflict" and (local / "a.txt").exists(), (
        "se borró un fichero editado en local"
    )
    assert ops(res).get("conflict") == ["a.txt"]


def test_primer_encuentro_con_contenido_identico(live: Live, pair, workdir: Path):
    """Carpeta local y remota ya iguales antes de la primera sincronización: sin prueba de
    contenido es conflicto (no se asume igualdad por tamaño); con --verify-content se fusionan."""
    local, remote = pair
    f = write(local / "igual.bin", 4000, 9)
    write(local / "distinto.bin", 4000, 10)
    other = workdir / "distinto.bin"
    other.write_bytes(blob(4000, seed=11))
    batch_ok(live.j("upload", str(f), str(other), "--to", remote))
    settle(live, remote, {"igual.bin", "distinto.bin"})
    blind = sync(live, local, remote, "--two-way", "--dry-run")
    assert ops(blind) == {"conflict": ["distinto.bin", "igual.bin"]}
    checked = sync(live, local, remote, "--two-way", "--verify-content")
    assert ops(checked) == {"conflict": ["distinto.bin"], "noop": ["igual.bin"]}
    assert checked["_code"] == "conflict"


# --------------------------------------------------------------------------- filtros
def test_exclusiones_y_fichero_de_ignorados(live: Live, pair):
    local, remote = pair
    write(local / "si.txt", 10, 1)
    write(local / "no.log", 10, 2)
    write(local / "build" / "x.o", 10, 3)
    write(local / "docs" / "leer.md", 10, 4)
    (local / ".o2cloudignore").write_text("# comentario\n*.log\nbuild/\n")
    done = sync(live, local, remote, "--up")
    assert done["_ok"], done["_message"]
    assert ops(done)["upload"] == [".o2cloudignore", "docs/leer.md", "si.txt"]
    again = sync(
        live, local, remote, "--up", "--no-ignore-file", "--exclude", "docs/**", "--dry-run"
    )
    assert ops(again).get("upload") == ["build/x.o", "no.log"]


def test_los_directorios_vacios_tambien_se_sincronizan(live: Live, pair):
    """`upload -r` conserva carpetas vacías; un respaldo por `sync` debería hacer lo mismo."""
    local, remote = pair
    write(local / "f.txt", 10, 1)
    (local / "carpeta_vacia").mkdir()
    done = sync(live, local, remote, "--up")
    assert done["_ok"], done["_message"]
    wait_for(lambda: by_name(live.j("ls", remote), "f.txt"), what="f.txt remoto")
    assert by_name(live.j("ls", remote), "carpeta_vacia"), "sync no reproduce directorios vacíos"


@pytest.mark.finding("F-022")
def test_nombres_validos_en_mac_se_sincronizan_hacia_local(live: Live, pair, workdir: Path):
    """Un fichero remoto llamado «¿Qué hacemos?.txt» debe bajar con sync en macOS/Linux."""
    local, remote = pair
    names_ = ["¿Qué hacemos?.txt", "Informe: final.txt"]
    for n in names_:
        batch_ok(live.j("upload", str(write(workdir / n, 300, seed=len(n))), "--to", remote))
    settle(live, remote, set(names_))
    res = sync(live, local, remote, "--down")
    assert res["_ok"], (
        f"sync --down no puede bajar nombres válidos en este sistema: {ops(res)} {res['_message']}"
    )
    assert sorted(p.name for p in local.iterdir()) == sorted(names_)


# --------------------------------------------------------------------------- planes y vigilancia
@pytest.mark.finding("F-020")
def test_aplicar_un_plan_guardado_ejecuta_lo_que_se_reviso(live: Live, pair):
    """`--save-plan` existe para revisar antes de ejecutar. Si entre guardar y aplicar cambia
    el contenido, `--apply-plan` debe negarse (o limitarse a lo revisado), no ejecutar un plan
    distinto bajo el identificador del que se aprobó."""
    local, remote = pair
    write(local / "revisado.txt", 100, 1)
    saved = sync(live, local, remote, "--up", "--save-plan")
    assert saved["plan_saved"] is True and ops(saved) == {"upload": ["revisado.txt"]}
    assert remote_files(live, remote) == {}, "--save-plan ejecutó el plan"
    write(local / "colado_despues.txt", 100, 2)
    applied = sync(live, local, remote, "--apply-plan", saved["plan_id"])
    uploaded = set(ops(applied).get("upload", []))
    assert "colado_despues.txt" not in uploaded, (
        f"--apply-plan {saved['plan_id']} subió un fichero que no estaba en el plan revisado: {sorted(uploaded)}"
    )


def test_plan_guardado_caduca_y_valida_sus_raices(live: Live, pair, workdir: Path):
    local, remote = pair
    write(local / "a.txt", 100, 1)
    saved = sync(live, local, remote, "--up", "--save-plan", "--plan-ttl", "1")
    other = workdir / "otra"
    other.mkdir()
    assert sync(live, other, remote, "--apply-plan", saved["plan_id"])["_code"] == "conflict"
    import time

    time.sleep(2.5)
    expired = sync(live, local, remote, "--apply-plan", saved["plan_id"])
    assert expired["_code"] == "conflict" and "expired" in expired["_message"]
    assert remote_files(live, remote) == {}


def test_vigilancia_acotada_emite_un_evento_por_ciclo(live: Live, seeded):
    local, remote = seeded
    res = live.run(
        "sync",
        str(local),
        remote,
        "--up",
        "--watch",
        "--interval",
        "1",
        "--max-runs",
        "3",
        "--events",
        timeout=300,
    )
    lines = [json.loads(line) for line in res.out.splitlines() if line.startswith('{"event"')]
    assert [e["event"] for e in lines] == ["cycle_ok"] * 3 and [e["cycle"] for e in lines] == [
        1,
        2,
        3,
    ]
    assert res.rc == 0


@pytest.mark.finding("F-002")
def test_el_resumen_por_ciclo_refleja_lo_transferido(live: Live, pair):
    """El progreso humano de `--watch` debe contar las subidas del ciclo (hoy siempre dice 0)."""
    local, remote = pair
    write(local / "a.txt", 100, 1)
    write(local / "b.txt", 100, 2)
    res = live.run(
        "sync",
        str(local),
        remote,
        "--up",
        "--watch",
        "--interval",
        "1",
        "--max-runs",
        "1",
        timeout=300,
    )
    assert "[watch cycle 1] ok: up=2" in res.err, (
        f"resumen del ciclo: {res.err.strip().splitlines()[-2:]}"
    )


@pytest.mark.finding("F-021")
def test_vigilar_sin_cambios_no_acumula_trabajos(live: Live, seeded):
    """Cada ciclo sin nada que hacer deja hoy un trabajo nuevo en disco, sin poda: un
    `--watch` cada 60 s genera ~1.440 al día, y `jobs list` los relee todos."""
    local, remote = seeded
    before = live.j("jobs", "list", "--limit", "1000")["total_scanned"]
    live.run(
        "sync",
        str(local),
        remote,
        "--up",
        "--watch",
        "--interval",
        "1",
        "--max-runs",
        "4",
        timeout=300,
    )
    after = live.j("jobs", "list", "--limit", "1000")["total_scanned"]
    assert after - before <= 1, f"4 ciclos sin cambios crearon {after - before} trabajos"


def test_dos_sincronizaciones_simultaneas_del_mismo_par(live: Live, pair):
    """Mientras una sincronización está en marcha, una segunda sobre el mismo par se rechaza."""
    local, remote = pair
    for i in range(6):
        write(local / f"f{i}.bin", 400_000, seed=i)
    cmd = [sys.executable, "-c", _ENTRY_CODE[ENTRY], "sync", str(local), remote, "--up", "--json"]
    first = subprocess.Popen(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=live.env, cwd=live.cwd
    )  # noqa: S603
    try:
        wait_for(
            lambda: live.j("sync", str(local), remote, "--status")["locked"],
            timeout=30,
            interval=0.3,
            what="lock tomado",
        )
        second = sync(live, local, remote, "--up")
        assert second["_ok"] is False and "already running" in second["_message"]
    finally:
        out, _ = first.communicate(timeout=600)
    assert json.loads(out)["ok"] is True
    assert len(settle(live, remote, {f"f{i}.bin" for i in range(6)})) == 6
    assert live.j("sync", str(local), remote, "--status")["locked"] is False


def test_reset_de_baseline_no_borra_ficheros(live: Live, seeded):
    local, remote = seeded
    assert live.j("sync", str(local), remote, "--reset-baseline")["removed"] is True
    assert live.j("sync", str(local), remote, "--status")["initialized"] is False
    assert names([{"name": p.name, "id": ""} for p in local.rglob("*") if p.is_file()]) == [
        "a.txt",
        "b.bin",
        "c.txt",
    ]
    assert set(remote_files(live, remote)) == {"a.txt", "b.bin", "sub/c.txt"}
    again = sync(live, local, remote, "--two-way", "--verify-content")
    assert again["_ok"] and set(ops(again)) == {"noop"}, (
        "tras el reset, contenido idéntico debería fusionarse"
    )
