"""EN VIVO · ciclo completo de ficheros y carpetas dentro de la carpeta sandbox.

Cubre lo que la hoja de ruta declara «confirmado solo leyendo el portal» o «sin verificar en
vivo»: crear, subir, listar, descargar byte a byte, verificar, copiar, mover, renombrar,
borrar, restaurar y deduplicar; además de colisiones y nombres difíciles.

Las aserciones miran el sobre JSON (`ok`, `error.code`, estado por elemento). Los códigos de
salida del proceso se prueban aparte en test_00.
"""

from __future__ import annotations

import ssl
import unicodedata
import urllib.request
from pathlib import Path

import pytest
from livekit import batch_ok, blob, by_name, names, png, sha, wait_for, wav, write

from conftest import Live

pytestmark = [pytest.mark.live, pytest.mark.mutating]


# --------------------------------------------------------------------------- utilidades
def mkdir(live: Live, remote: str, *flags: str) -> None:
    live.j("mkdir", remote, *flags)


def ls(live: Live, remote: str, *flags: str) -> list[dict]:
    return live.j("ls", remote, *flags)


def upload(live: Live, local: Path, remote_dir: str, *flags: str) -> list[dict]:
    data = live.j("upload", str(local), "--to", remote_dir, *flags)
    batch_ok(data)
    return data


def appears(live: Live, remote_dir: str, name: str, count: int = 1) -> list[dict]:
    return wait_for(
        lambda: (lambda hits: hits if len(hits) >= count else None)(
            by_name(ls(live, remote_dir), name)
        ),
        what=f"{name!r} visible en {remote_dir}",
    )


def gone(live: Live, remote_dir: str, name: str) -> None:
    wait_for(
        lambda: not by_name(ls(live, remote_dir), name), what=f"{name!r} ausente de {remote_dir}"
    )


def err(live: Live, *args: str) -> dict:
    res = live.run(*args, "--json")
    doc = res.try_json()
    assert isinstance(doc, dict) and doc.get("ok") is False, f"se esperaba error: {res.brief()}"
    return doc["error"]


@pytest.fixture
def area(live: Live, request: pytest.FixtureRequest) -> str:
    """Subcarpeta remota propia de cada prueba (aislamiento entre pruebas).

    El nombre se reduce a ASCII alfanumérico: el id de pytest de los casos con acentos contiene
    barras invertidas (`\\xf1`), que el producto interpreta como separadores de ruta.
    """
    import hashlib
    import re

    raw = request.node.name
    safe = re.sub(r"[^A-Za-z0-9_]+", "_", raw)[:40].strip("_")
    remote = live.r(f"{safe}_{hashlib.sha256(raw.encode()).hexdigest()[:6]}")
    mkdir(live, remote)
    return remote


# --------------------------------------------------------------------------- carpetas
def test_mkdir_crea_y_se_lista(live: Live, area: str):
    mkdir(live, f"{area}/nueva")
    hit = appears(live, area, "nueva")[0]
    assert hit["mediatype"] == "folder"
    st = live.j("stat", f"{area}/nueva")
    assert st["id"] == hit["id"] and st["mediatype"] == "folder"
    assert ls(live, f"{area}/nueva") == []


@pytest.mark.finding("H1")
def test_mkdir_sobre_carpeta_existente_no_la_duplica(live: Live, area: str):
    """Crear dos veces la misma carpeta no debe dejar dos carpetas homónimas: a partir de ahí
    toda ruta que pase por ella sería «ambigua» (conflicto 4) para cualquier comando."""
    mkdir(live, f"{area}/repetida")
    second = live.run("mkdir", f"{area}/repetida", "--json")
    same = wait_for(lambda: by_name(ls(live, area), "repetida"), what="carpeta visible")
    assert len(same) == 1, f"mkdir repetido creó {len(same)} carpetas con el mismo nombre"
    if second.ok is False:
        assert second.error_code == "conflict", f"mkdir sobre existente → {second.error_code}"
    assert live.j("stat", f"{area}/repetida")["mediatype"] == "folder"


def test_mkdir_p_anidado_e_idempotente(live: Live, area: str):
    mkdir(live, f"{area}/a/b/c", "--parents")
    mkdir(live, f"{area}/a/b/c", "--parents")
    assert len(by_name(ls(live, f"{area}/a/b"), "c")) == 1
    assert len(by_name(ls(live, area), "a")) == 1


def test_mkdir_sin_padre_es_not_found(live: Live, area: str):
    assert err(live, "mkdir", f"{area}/no/existe/aun")["code"] == "not_found"
    assert by_name(ls(live, area), "no") == []


@pytest.mark.parametrize(
    "name", ["con espacios", "ñandú-año", "日本語", "emoji 🙂", "punto.medio", "MAYÚS-minús"]
)
def test_mkdir_nombres_unicode(live: Live, area: str, name: str):
    mkdir(live, f"{area}/{name}")
    appears(live, area, name)
    assert live.j("stat", f"{area}/{name}")["name"] == name


# --------------------------------------------------------------------------- subida
def test_subida_simple_y_metadatos(live: Live, area: str, workdir: Path):
    f = write(workdir / "datos.bin", 70_000, seed=1)
    item = upload(live, f, area)[0]
    assert item["detail"]["id"] and item["detail"]["validation_state"] in (
        "validated",
        "validation_pending",
    )
    hit = appears(live, area, "datos.bin")[0]
    assert hit["size"] == 70_000 and hit["id"] == str(item["detail"]["id"])
    assert hit["mediatype"] == "file"
    st = live.j("stat", f"{area}/datos.bin")
    assert st["id"] == hit["id"] and st["size"] == 70_000
    assert live.j("stat", hit["id"])["name"] == "datos.bin", "stat por id no resuelve"
    assert "url" not in st


def test_subida_vacia_cero_bytes(live: Live, area: str, workdir: Path):
    f = workdir / "vacio.txt"
    f.write_bytes(b"")
    res = live.run("upload", str(f), "--to", area, "--json")
    assert res.ok is True, (
        f"no se puede subir un fichero vacío: {res.json.get('error') or res.json['data']}"
    )
    hit = appears(live, area, "vacio.txt")[0]
    assert hit["size"] == 0
    out = workdir / "bajado"
    batch_ok(live.j("download", f"{area}/vacio.txt", "--to", str(out)))
    assert out.read_bytes() == b""


def test_subida_no_pisa_por_defecto(live: Live, area: str, workdir: Path):
    f = write(workdir / "doc.txt", 1000, seed=2)
    upload(live, f, area)
    appears(live, area, "doc.txt")
    f.write_bytes(blob(1500, seed=3))
    res = live.run("upload", str(f), "--to", area, "--json")
    doc = res.json
    assert (
        doc["ok"] is False
        and doc["data"][0]["status"] == "conflict"
        and doc["error"]["code"] == "conflict"
    )
    same = by_name(ls(live, area), "doc.txt")
    assert len(same) == 1 and same[0]["size"] == 1000, "la subida sin flags modificó el destino"


def test_subida_skip_y_rename(live: Live, area: str, workdir: Path):
    f = write(workdir / "doc.txt", 1000, seed=2)
    upload(live, f, area)
    appears(live, area, "doc.txt")
    skipped = live.j("upload", str(f), "--to", area, "--skip")
    assert skipped[0]["status"] == "skipped"
    renamed = live.j("upload", str(f), "--to", area, "--rename")
    assert renamed[0]["status"] == "ok" and "doc (1).txt" in renamed[0]["message"]
    appears(live, area, "doc (1).txt")
    again = live.j("upload", str(f), "--to", area, "--rename")
    assert "doc (2).txt" in again[0]["message"]
    assert names(ls(live, area)) == ["doc (1).txt", "doc (2).txt", "doc.txt"]


@pytest.mark.finding("H2")
def test_subida_force_reemplaza_sin_duplicar(live: Live, area: str, workdir: Path):
    """`--force` promete «Overwrite an existing destination»: tras forzar debe quedar UN fichero
    con ese nombre y con el contenido nuevo."""
    f = write(workdir / "doc.txt", 1000, seed=2)
    upload(live, f, area)
    appears(live, area, "doc.txt")
    f.write_bytes(blob(2222, seed=4))
    upload(live, f, area, "--force")
    hits = wait_for(
        lambda: (lambda h: h if any(i["size"] == 2222 for i in h) else None)(
            by_name(ls(live, area), "doc.txt")
        ),
        what="contenido nuevo visible",
    )
    assert len(hits) == 1, (
        f"--force dejó {len(hits)} ficheros llamados doc.txt (tamaños {[h['size'] for h in hits]})"
    )
    out = workdir / "bajado.txt"
    batch_ok(live.j("download", f"{area}/doc.txt", "--to", str(out)))
    assert sha(out) == sha(f)


NOMBRES_DIFICILES = [
    "con espacios y (paréntesis).txt",
    "acentos áéíóú ñ Ñ ü.txt",
    "simbolos #1 100% a+b & c=d.txt",
    "comilla ' simple.txt",
    ".oculto",
    "sin_extension",
    "doble.ext.tar.gz",
    "emoji 🙂🚀.txt",
    "日本語のファイル.txt",
    "a" * 180 + ".txt",
]


@pytest.mark.parametrize("name", NOMBRES_DIFICILES, ids=[n[:24] for n in NOMBRES_DIFICILES])
def test_nombres_dificiles_ida_y_vuelta(live: Live, area: str, workdir: Path, name: str):
    f = write(workdir / "src" / name, 3000, seed=len(name))
    upload(live, f, area)
    hit = appears(live, area, name)[0]
    assert hit["size"] == 3000
    assert live.j("stat", f"{area}/{name}")["id"] == hit["id"]
    dest = workdir / "dst"
    dest.mkdir()
    batch_ok(live.j("download", f"{area}/{name}", "--to", str(dest)))
    assert sha(dest / name) == sha(f)
    assert live.j("search", name[:10], "--in", area), "search no encuentra el fichero por su nombre"


@pytest.mark.finding("H9")
@pytest.mark.parametrize("form", ["NFC", "NFD"])
def test_normalizacion_unicode_no_rompe_las_rutas(live: Live, area: str, workdir: Path, form: str):
    """macOS puede entregar «canción.txt» descompuesto (NFD) y el usuario teclearlo compuesto
    (NFC). Subido en una forma, debe poder consultarse tecleando la otra."""
    base = "canción añeja.txt"
    stored = unicodedata.normalize(form, base)
    typed = unicodedata.normalize("NFD" if form == "NFC" else "NFC", base)
    assert stored != typed
    f = write(workdir / stored, 1234, seed=7)
    upload(live, f, area)
    wait_for(lambda: len(ls(live, area)) == 1, what="fichero visible")
    assert live.j("stat", f"{area}/{stored}")["size"] == 1234
    res = live.run("stat", f"{area}/{typed}", "--json")
    assert res.ok is True, (
        f"subido en {form}, no se encuentra tecleando la otra forma ({res.error_code})"
    )


def test_subida_recursiva_con_exclusiones(live: Live, area: str, workdir: Path):
    src = workdir / "proyecto"
    write(src / "a.txt", 100, 1)
    write(src / "sub" / "b.txt", 200, 2)
    write(src / "sub" / "deep" / "c.bin", 300, 3)
    write(src / "cache" / "tmp.log", 400, 4)
    write(src / "ignorar.log", 50, 5)
    (src / "vacia").mkdir()
    data = live.j(
        "upload", str(src), "--to", area, "--recursive", "--exclude", "*.log", "--exclude", "cache/"
    )
    batch_ok(data)
    tree = wait_for(
        lambda: (lambda t: t if len([i for i in t if i["mediatype"] != "folder"]) == 3 else None)(
            live.j("tree", f"{area}/proyecto")
        ),
        what="3 ficheros subidos",
    )
    rel = sorted(i["path"].removeprefix(f"{area}/proyecto/") for i in tree)
    assert rel == ["a.txt", "sub", "sub/b.txt", "sub/deep", "sub/deep/c.bin", "vacia"], rel
    du = live.j("du", f"{area}/proyecto")
    assert du["total_bytes"] == 600 and du["files"] == 3 and du["folders"] == 3


def test_subida_dry_run_no_muta(live: Live, area: str, workdir: Path):
    src = workdir / "proyecto"
    write(src / "a.txt", 100, 1)
    write(src / "sub" / "b.txt", 200, 2)
    data = live.j("upload", str(src), "--to", area, "--recursive", "--dry-run")
    assert all(i["status"] == "ok" and i["detail"]["dry_run"] is True for i in data)
    assert {Path(i["target"]).name for i in data} == {"a.txt", "b.txt"}
    assert ls(live, area) == [], "--dry-run creó elementos remotos"


def test_subida_concurrente(live: Live, area: str, workdir: Path):
    files = [write(workdir / f"f{i:02d}.bin", 5000 + i, seed=i) for i in range(8)]
    data = live.j("upload", *[str(f) for f in files], "--to", area, "--jobs", "4")
    batch_ok(data)
    listed = wait_for(
        lambda: (lambda x: x if len(x) == 8 else None)(ls(live, area)), what="8 ficheros"
    )
    assert {i["name"]: i["size"] for i in listed} == {f.name: f.stat().st_size for f in files}


def test_subida_mixta_devuelve_resultado_por_elemento(live: Live, area: str, workdir: Path):
    good = write(workdir / "bien.txt", 100, 1)
    res = live.run("upload", str(good), str(workdir / "no_existe.txt"), "--to", area, "--json")
    doc = res.json
    assert [i["status"] for i in doc["data"]] == ["ok", "failed"]
    assert doc["ok"] is False and doc["error"]["code"] == "not_found"
    appears(live, area, "bien.txt")


def test_subida_a_carpeta_inexistente(live: Live, area: str, workdir: Path):
    f = write(workdir / "x.txt", 10, 1)
    doc = live.run("upload", str(f), "--to", f"{area}/no_existe", "--json").json
    assert doc["ok"] is False and doc["data"][0]["code"] == "not_found"


# --------------------------------------------------------------------------- descarga
@pytest.fixture
def remoto(live: Live, area: str, workdir: Path) -> tuple[str, Path]:
    f = write(workdir / "origen" / "datos.bin", 300_000, seed=11)
    upload(live, f, area)
    appears(live, area, "datos.bin")
    return area, f


def test_descarga_exacta_a_carpeta_y_a_ruta(live: Live, remoto, workdir: Path):
    area, f = remoto
    d = workdir / "dest"
    d.mkdir()
    data = live.j("download", f"{area}/datos.bin", "--to", str(d))
    batch_ok(data)
    assert sha(d / "datos.bin") == sha(f) and data[0]["detail"]["bytes"] == 300_000
    target = workdir / "otro_nombre.bin"
    batch_ok(live.j("download", f"{area}/datos.bin", "--to", str(target)))
    assert sha(target) == sha(f)
    assert not [p for p in workdir.rglob("*") if ".part" in p.name], "quedaron ficheros parciales"


def test_descarga_politicas_de_colision(live: Live, remoto, workdir: Path):
    area, f = remoto
    d = workdir / "dest"
    d.mkdir()
    (d / "datos.bin").write_text("local previo")
    doc = live.run("download", f"{area}/datos.bin", "--to", str(d), "--json").json
    assert (
        doc["data"][0]["status"] == "conflict" and (d / "datos.bin").read_text() == "local previo"
    )
    assert (
        live.j("download", f"{area}/datos.bin", "--to", str(d), "--skip")[0]["status"] == "skipped"
    )
    assert (d / "datos.bin").read_text() == "local previo"
    batch_ok(live.j("download", f"{area}/datos.bin", "--to", str(d), "--rename"))
    assert sha(d / "datos (1).bin") == sha(f) and (d / "datos.bin").read_text() == "local previo"
    batch_ok(live.j("download", f"{area}/datos.bin", "--to", str(d), "--force"))
    assert sha(d / "datos.bin") == sha(f)


def test_descarga_dry_run_no_escribe(live: Live, remoto, workdir: Path):
    area, _ = remoto
    d = workdir / "dest"
    data = live.j("download", area, "--to", str(d), "--recursive", "--dry-run")
    assert data[0]["detail"]["dry_run"] is True and data[0]["detail"]["bytes"] == 300_000
    assert not d.exists(), "--dry-run creó directorios o ficheros locales"


def test_descarga_recursiva_conserva_la_estructura(live: Live, area: str, workdir: Path):
    src = workdir / "arbol"
    originals = {
        "a.txt": write(src / "a.txt", 1000, 1),
        "n1/b.bin": write(src / "n1" / "b.bin", 2000, 2),
        "n1/n2/c.bin": write(src / "n1" / "n2" / "c.bin", 3000, 3),
    }
    batch_ok(live.j("upload", str(src), "--to", area, "-r"))
    wait_for(
        lambda: (
            len([i for i in live.j("tree", f"{area}/arbol") if i["mediatype"] != "folder"]) == 3
        ),
        what="árbol subido",
    )
    dest = workdir / "bajada"
    batch_ok(live.j("download", f"{area}/arbol", "--to", str(dest), "-r", "--jobs", "3"))
    for rel, original in originals.items():
        assert sha(dest / rel) == sha(original), rel
    report = live.j("verify", str(dest), f"{area}/arbol", "--verify-content")
    assert report["verified"] is True and report["content_verified"] == 3


def test_descargar_carpeta_sin_recursive_es_uso(live: Live, area: str, workdir: Path):
    mkdir(live, f"{area}/carpeta")
    doc = live.run("download", f"{area}/carpeta", "--to", str(workdir / "x"), "--json").json
    assert doc["data"][0]["code"] == "usage" and "--recursive" in doc["data"][0]["message"]


def test_reanudar_descarga_interrumpida(live: Live, remoto, workdir: Path):
    """Simula un corte: deja medio fichero en el `.part` con su metadato y reanuda."""
    area, f = remoto
    dest = workdir / "datos.bin"
    first = live.j("download", f"{area}/datos.bin", "--to", str(dest), "--resume")
    batch_ok(first)
    assert sha(dest) == sha(f)
    assert not list(workdir.glob(".datos.bin.o2cloud.part*")), (
        "la reanudación dejó ficheros auxiliares"
    )
    # Un parcial huérfano (sin metadato) no es de fiar: debe descartarse y bajar entero.
    dest.unlink()
    (workdir / ".datos.bin.o2cloud.part").write_bytes(b"BASURA" * 1000)
    batch_ok(live.j("download", f"{area}/datos.bin", "--to", str(dest), "--resume"))
    assert sha(dest) == sha(f), "se reutilizó un parcial corrupto"


def test_cat_y_url_entregan_los_mismos_bytes(live: Live, remoto, workdir: Path):
    area, f = remoto
    out = workdir / "cat.bin"
    with out.open("wb") as fh:
        import subprocess
        import sys

        from conftest import _ENTRY_CODE, ENTRY

        proc = subprocess.run(  # noqa: S603 - bytes crudos: no se puede capturar como texto
            [sys.executable, "-c", _ENTRY_CODE[ENTRY], "cat", f"{area}/datos.bin"],
            stdout=fh, stderr=subprocess.PIPE, env=live.env, cwd=live.cwd, check=False, timeout=300,
        )  # fmt: skip
    assert proc.returncode == 0 and sha(out) == sha(f), "cat no entrega el contenido exacto"
    info = live.j("url", f"{area}/datos.bin")
    assert info["size"] == 300_000 and info["url"].startswith("https://")
    host = info["url"].split("/")[2]
    assert host == "o2online.es" or host.endswith(".o2online.es"), (
        "la URL firmada apunta a un host inesperado"
    )
    # La URL firmada se usa solo aquí, en local, y nunca se imprime. El esquema https y el
    # host ya están comprobados arriba, por eso se permite abrirla.
    tls = ssl.create_default_context()
    with urllib.request.urlopen(info["url"], context=tls, timeout=120) as resp:  # noqa: S310
        assert sha(resp.read()) == sha(f)
    assert live.run("cat", area, "--json").error_code == "usage"


# --------------------------------------------------------------------------- verificación
def test_verify_detecta_diferencias(live: Live, area: str, workdir: Path):
    src = workdir / "copia"
    write(src / "igual.bin", 5000, 1)
    write(src / "cambia.bin", 5000, 2)
    write(src / "solo_local.bin", 100, 3)
    batch_ok(live.j("upload", str(src / "igual.bin"), str(src / "cambia.bin"), "--to", area))
    extra = write(workdir / "solo_remoto.bin", 100, 4)
    upload(live, extra, area)
    wait_for(lambda: len(ls(live, area)) == 3, what="3 ficheros remotos")
    (src / "cambia.bin").write_bytes(blob(5000, seed=99))  # mismo tamaño, otro contenido
    meta = live.run("verify", str(src), area, "--json").json
    rep = meta["error"]["detail"] if meta["ok"] is False else meta["data"]
    assert rep["verification_mode"] == "metadata_only"
    assert rep["missing_remote"] == ["solo_local.bin"] and rep["missing_local"] == [
        "solo_remoto.bin"
    ]
    assert rep["size_mismatch"] == [], "tamaños iguales: metadatos no puede verlo"
    deep = live.run("verify", str(src), area, "--verify-content", "--json").json
    assert deep["ok"] is False and deep["error"]["code"] == "conflict"
    rep = deep["error"]["detail"]
    assert [m["path"] for m in rep["content_mismatch"]] == ["cambia.bin"]
    assert rep["content_verified"] == 1 and rep["verified"] is False


# --------------------------------------------------------------------------- copiar / mover
@pytest.fixture
def par(live: Live, area: str, workdir: Path) -> tuple[str, Path]:
    f = write(workdir / "uno.txt", 4000, seed=21)
    upload(live, f, area)
    appears(live, area, "uno.txt")
    mkdir(live, f"{area}/destino")
    return area, f


def test_copiar_fichero(live: Live, par, workdir: Path):
    area, f = par
    assert live.j("cp", f"{area}/uno.txt", f"{area}/copia.txt")["status"] == "ok"
    assert live.j("cp", f"{area}/uno.txt", f"{area}/destino/uno.txt")["status"] == "ok"
    appears(live, area, "copia.txt")
    appears(live, f"{area}/destino", "uno.txt")
    assert len(by_name(ls(live, area), "uno.txt")) == 1, "copiar eliminó o duplicó el original"
    out = workdir / "c.txt"
    batch_ok(live.j("download", f"{area}/destino/uno.txt", "--to", str(out)))
    assert sha(out) == sha(f)
    assert err(live, "cp", f"{area}/uno.txt", f"{area}/copia.txt")["code"] == "conflict"
    assert live.j("cp", f"{area}/uno.txt", f"{area}/copia.txt", "--skip")["status"] == "skipped"
    live.j("cp", f"{area}/uno.txt", f"{area}/copia.txt", "--rename")
    appears(live, area, "copia (1).txt")


def test_copiar_carpeta_recursiva(live: Live, area: str, workdir: Path):
    src = workdir / "orig"
    write(src / "a.txt", 100, 1)
    write(src / "sub" / "b.txt", 200, 2)
    batch_ok(live.j("upload", str(src), "--to", area, "-r"))
    wait_for(lambda: len(live.j("tree", f"{area}/orig")) == 3, what="árbol origen")
    assert err(live, "cp", f"{area}/orig", f"{area}/clon")["code"] == "usage"
    assert live.j("cp", f"{area}/orig", f"{area}/clon", "-r")["status"] == "ok"
    clon = wait_for(
        lambda: (lambda t: t if len(t) == 3 else None)(live.j("tree", f"{area}/clon")),
        what="árbol copiado",
    )
    assert sorted(i["path"].removeprefix(f"{area}/clon/") for i in clon) == [
        "a.txt",
        "sub",
        "sub/b.txt",
    ]
    assert err(live, "cp", f"{area}/orig", f"{area}/orig/dentro", "-r")["code"] == "usage"
    assert err(live, "cp", f"{area}/orig", f"{area}/clon", "-r")["code"] == "conflict"


def test_renombrar_y_mover_fichero(live: Live, par, workdir: Path):
    area, f = par
    original_id = by_name(ls(live, area), "uno.txt")[0]["id"]
    assert live.j("mv", f"{area}/uno.txt", f"{area}/renombrado.txt")["status"] == "ok"
    moved = appears(live, area, "renombrado.txt")[0]
    gone(live, area, "uno.txt")
    assert moved["id"] == original_id, "renombrar cambió el identificador del fichero"
    assert (
        live.j("mv", f"{area}/renombrado.txt", f"{area}/destino/renombrado.txt")["status"] == "ok"
    )
    appears(live, f"{area}/destino", "renombrado.txt")
    gone(live, area, "renombrado.txt")
    live.j("mv", f"{area}/destino/renombrado.txt", f"{area}/final.txt")
    appears(live, area, "final.txt")
    out = workdir / "m.txt"
    batch_ok(live.j("download", f"{area}/final.txt", "--to", str(out)))
    assert sha(out) == sha(f), "mover/renombrar alteró el contenido"


def test_mover_respeta_colisiones(live: Live, par, workdir: Path):
    area, _ = par
    other = write(workdir / "dos.txt", 500, seed=22)
    upload(live, other, area)
    appears(live, area, "dos.txt")
    assert err(live, "mv", f"{area}/uno.txt", f"{area}/dos.txt")["code"] == "conflict"
    assert live.j("mv", f"{area}/uno.txt", f"{area}/dos.txt", "--skip")["status"] == "skipped"
    sizes = {i["name"]: i["size"] for i in ls(live, area) if i["mediatype"] != "folder"}
    assert sizes == {"uno.txt": 4000, "dos.txt": 500}, "un mv rechazado modificó algo"
    assert err(live, "mv", f"{area}/uno.txt", f"{area}/destino")["code"] == "conflict"
    assert err(live, "mv", f"{area}/no_existe.txt", f"{area}/x.txt")["code"] == "not_found"


def test_carpetas_renombrar_y_mover(live: Live, area: str, workdir: Path):
    src = workdir / "carp"
    write(src / "a.txt", 100, 1)
    batch_ok(live.j("upload", str(src), "--to", area, "-r"))
    mkdir(live, f"{area}/otra")
    assert live.j("mv", f"{area}/carp", f"{area}/carp2")["status"] == "ok"
    appears(live, area, "carp2")
    gone(live, area, "carp")
    appears(live, f"{area}/carp2", "a.txt")
    assert err(live, "mv", f"{area}/carp2", f"{area}/otra/carp2")["code"] == "usage"
    done = live.j("mv", f"{area}/carp2", f"{area}/otra/carp2", "--copy-and-trash")
    assert (
        done["workflow"] == "copy_verify_trash"
        and done["source_trashed"] is True
        and done["verified_files"] == 1
    )
    appears(live, f"{area}/otra/carp2", "a.txt")
    gone(live, area, "carp2")
    trashed = [
        t
        for t in live.j("trash", "ls", "--type", "folder")
        if t["id"] == str(done["source_folder_id"])
    ]
    assert trashed, "la carpeta origen no quedó en la papelera (no sería recuperable)"


# --------------------------------------------------------------------------- borrar / papelera
def test_borrar_a_papelera_y_restaurar_fichero(live: Live, par, workdir: Path):
    area, f = par
    item_id = by_name(ls(live, area), "uno.txt")[0]["id"]
    out = live.j("rm", f"{area}/uno.txt")
    assert out["recoverable"] is True and out["permanent"] is False
    gone(live, area, "uno.txt")
    entry = wait_for(
        lambda: [t for t in live.j("trash", "ls") if t["id"] == item_id],
        what="elemento en papelera",
    )[0]
    assert entry["name"] == "uno.txt" and entry["kind"] == "media"
    assert not live.j("search", "uno.txt", "--in", area), "search devuelve un fichero borrado"
    live.j("trash", "restore", item_id)
    back = appears(live, area, "uno.txt")[0]
    assert back["id"] == item_id
    dest = workdir / "r.txt"
    batch_ok(live.j("download", f"{area}/uno.txt", "--to", str(dest)))
    assert sha(dest) == sha(f)
    assert not [t for t in live.j("trash", "ls") if t["id"] == item_id]


def test_borrar_y_restaurar_carpeta_con_contenido(live: Live, area: str, workdir: Path):
    src = workdir / "carp"
    write(src / "a.txt", 100, 1)
    write(src / "sub" / "b.txt", 200, 2)
    batch_ok(live.j("upload", str(src), "--to", area, "-r"))
    folder_id = appears(live, area, "carp")[0]["id"]
    live.j("rm", f"{area}/carp")
    gone(live, area, "carp")
    wait_for(
        lambda: [t for t in live.j("trash", "ls", "--type", "folder") if t["id"] == folder_id],
        what="carpeta en papelera",
    )
    live.j("trash", "restore", folder_id, "--type", "folder")
    appears(live, area, "carp")
    tree = wait_for(
        lambda: (lambda t: t if len(t) == 3 else None)(live.j("tree", f"{area}/carp")),
        what="contenido restaurado",
    )
    assert sorted(i["path"].removeprefix(f"{area}/carp/") for i in tree) == [
        "a.txt",
        "sub",
        "sub/b.txt",
    ]


def test_borrado_permanente_no_pasa_por_papelera(live: Live, par):
    area, _ = par
    item_id = by_name(ls(live, area), "uno.txt")[0]["id"]
    assert err(live, "rm", f"{area}/uno.txt", "--permanent")["code"] == "usage"
    assert by_name(ls(live, area), "uno.txt"), "se borró sin --yes"
    out = live.j("rm", f"{area}/uno.txt", "--permanent", "--yes")
    assert out["permanent"] is True and out["recoverable"] is False
    gone(live, area, "uno.txt")
    assert not [t for t in live.j("trash", "ls") if t["id"] == item_id], (
        "un borrado permanente apareció en la papelera"
    )
    assert err(live, "stat", item_id)["code"] == "not_found"


def test_borrar_lo_que_no_existe(live: Live, area: str):
    assert err(live, "rm", f"{area}/fantasma.txt")["code"] == "not_found"
    assert err(live, "rm", "/")["code"] == "usage"


@pytest.mark.finding("H14")
def test_restaurar_un_id_inexistente_no_dice_ok(live: Live):
    """Restaurar un id que no está en la papelera debe informar `not_found`, no «restored»."""
    res = live.run("trash", "restore", "999999999999999", "--json")
    assert res.ok is False, "trash restore de un id inexistente respondió éxito"
    assert res.error_code == "not_found"


@pytest.mark.finding("H14")
def test_revocar_un_enlace_inexistente_no_dice_ok(live: Live):
    res = live.run("share", "revoke", "999999999999999", "--json")
    assert res.ok is False, "share revoke de un id inexistente respondió éxito"


# --------------------------------------------------------------------------- búsqueda / uso / duplicados
def test_busqueda_acotada(live: Live, area: str, workdir: Path):
    for name, size in (
        ("informe-2026.pdf", 3000),
        ("Informe-borrador.PDF", 1500),
        ("foto.jpg", 800),
        ("notas.txt", 20),
    ):
        upload(live, write(workdir / name, size, seed=size), area)
    wait_for(lambda: len(ls(live, area)) == 4, what="4 ficheros")
    assert names(live.j("search", "informe", "--in", area)) == [
        "Informe-borrador.PDF",
        "informe-2026.pdf",
    ]
    assert names(live.j("search", "*.pdf", "--in", area, "--glob")) == [
        "Informe-borrador.PDF",
        "informe-2026.pdf",
    ]
    assert names(live.j("search", "o", "--in", area, "--min-size", "1K")) == [
        "Informe-borrador.PDF",
        "informe-2026.pdf",
    ]
    assert live.j("search", "zzz-no-existe", "--in", area) == []
    page = live.j("search", "o", "--in", area, "--limit", "2")
    assert page["count"] == 2 and page["has_more"] is True


@pytest.mark.finding("H8")
def test_busqueda_no_coincide_por_identificador(live: Live, area: str, workdir: Path):
    """El usuario busca por nombre. Que el texto coincida con el id interno de un fichero
    (cualquier dígito) devuelve resultados que no tienen nada que ver."""
    upload(live, write(workdir / "alfa.txt", 100, 1), area)
    item = appears(live, area, "alfa.txt")[0]
    digit = next(ch for ch in item["id"] if ch.isdigit())
    hits = live.j("search", item["id"][:6] if len(item["id"]) >= 6 else digit, "--in", area)
    assert hits == [], "search devuelve ficheros cuyo NOMBRE no contiene el texto buscado"


def test_uso_de_disco_suma_bien(live: Live, area: str, workdir: Path):
    src = workdir / "uso"
    write(src / "a.bin", 1000, 1)
    write(src / "x" / "b.bin", 2000, 2)
    write(src / "x" / "y" / "c.bin", 4000, 3)
    batch_ok(live.j("upload", str(src), "--to", area, "-r"))
    du = wait_for(
        lambda: (lambda d: d if d["files"] == 3 else None)(live.j("du", f"{area}/uso", "-L", "2")),
        what="du completo",
    )
    assert du["total_bytes"] == 7000 and du["folders"] == 2
    children = {
        c["path"].removeprefix(f"{area}/uso/"): (c["bytes"], c["files"]) for c in du["children"]
    }
    assert children == {"x": (6000, 2), "x/y": (4000, 1)}
    assert du["by_type"]["file"] == {"count": 3, "bytes": 7000}


def test_duplicados_solo_se_limpian_con_prueba_de_contenido(live: Live, area: str, workdir: Path):
    same = blob(9000, seed=5)
    (workdir / "original.bin").write_bytes(same)
    (workdir / "copia.bin").write_bytes(same)
    (workdir / "impostor.bin").write_bytes(blob(9000, seed=6))  # mismo tamaño, otro contenido
    batch_ok(
        live.j(
            "upload",
            *[str(workdir / n) for n in ("original.bin", "copia.bin", "impostor.bin")],
            "--to",
            area,
        )
    )
    wait_for(lambda: len(ls(live, area)) == 3, what="3 ficheros")
    audit = live.j("dedupe", area, "--by", "size")
    assert audit["content_verified"] is False and audit["basis"] == "candidate_heuristic"
    assert audit["duplicate_groups"] == 1 and audit["duplicate_files"] == 2
    preview = live.j("dedupe", area, "--by", "size", "--trash-duplicates", "--dry-run")
    assert preview["would_trash"] == 2 and len(ls(live, area)) == 3, "--dry-run borró algo"
    assert (
        err(
            live,
            "dedupe",
            area,
            "--by",
            "size",
            "--trash-duplicates",
            "--yes",
            "--plan-id",
            "000000000000",
        )["code"]
        == "conflict"
    )
    res = live.run(
        "dedupe",
        area,
        "--by",
        "size",
        "--trash-duplicates",
        "--yes",
        "--plan-id",
        audit["plan_id"],
        "--json",
    )
    doc = res.json
    rep = doc["error"]["detail"] if doc["ok"] is False else doc["data"]
    outcomes = {r["path"].rsplit("/", 1)[-1]: r["status"] for r in rep["results"]}
    survivors = wait_for(
        lambda: (lambda x: x if len(x) == 2 else None)(names(ls(live, area))),
        what="un duplicado en papelera",
    )
    assert "impostor.bin" in survivors, "se envió a la papelera un fichero con contenido DISTINTO"
    assert rep["trashed"] == 1 and "blocked" in outcomes.values() and "ok" in outcomes.values()
    assert doc["ok"] is False and doc["error"]["code"] == "conflict", (
        "un candidato bloqueado debe señalarse"
    )


# --------------------------------------------------------------------------- tipos de medio
@pytest.mark.parametrize(
    ("filename", "maker", "expected"),
    [("imagen.png", png, "picture"), ("sonido.wav", wav, "audio")],
)
def test_ciclo_completo_por_tipo_de_medio(
    live: Live, area: str, workdir: Path, filename, maker, expected
):
    """Imágenes y audio usan rutas de servidor distintas a las de los ficheros genéricos para
    renombrar, copiar, borrar y restaurar: cada una se ejercita de verdad."""
    f = workdir / filename
    f.write_bytes(maker())
    upload(live, f, area)
    item = appears(live, area, filename)[0]
    assert item["mediatype"] == expected, (
        f"el servidor clasificó {filename} como {item['mediatype']}"
    )
    assert names(ls(live, area, "--type", expected)) == [filename]
    stem, ext = filename.rsplit(".", 1)
    live.j("mv", f"{area}/{filename}", f"{area}/{stem}-2.{ext}")
    appears(live, area, f"{stem}-2.{ext}")
    cp = live.run("cp", f"{area}/{stem}-2.{ext}", f"{area}/{stem}-copia.{ext}", "--json")
    assert cp.ok is True, (
        f"no se puede copiar un elemento de tipo {expected}: {cp.json.get('error')}"
    )
    appears(live, area, f"{stem}-copia.{ext}")
    out = workdir / "bajado"
    batch_ok(live.j("download", f"{area}/{stem}-2.{ext}", "--to", str(out)))
    assert sha(out) == sha(f)
    live.j("rm", f"{area}/{stem}-2.{ext}")
    gone(live, area, f"{stem}-2.{ext}")
    wait_for(
        lambda: [t for t in live.j("trash", "ls", "--type", expected) if t["id"] == item["id"]],
        what="en papelera con su tipo",
    )
    live.j("trash", "restore", item["id"])
    appears(live, area, f"{stem}-2.{ext}")


# --------------------------------------------------------------------------- ambigüedad
def test_nombres_duplicados_se_tratan_como_conflicto_con_candidatos(
    live: Live, area: str, workdir: Path
):
    """Si en la nube hay dos elementos homónimos (el portal de O2 lo permite), la CLI no elige
    uno al azar: conflicto con la lista de candidatos, y por id sigue funcionando."""
    a = write(workdir / "a" / "gemelo.txt", 100, 1)
    b = write(workdir / "b" / "gemelo.txt", 200, 2)
    upload(live, a, area)
    appears(live, area, "gemelo.txt")
    mkdir(live, f"{area}/tmp")
    upload(live, b, f"{area}/tmp")
    appears(live, f"{area}/tmp", "gemelo.txt")
    # Mover el segundo a la carpeta del primero con --force es la vía de la propia CLI.
    live.run("mv", f"{area}/tmp/gemelo.txt", f"{area}/gemelo.txt", "--force", "--json")
    twins = by_name(ls(live, area), "gemelo.txt")
    if len(twins) < 2:
        pytest.skip("el servidor no permitió dos elementos con el mismo nombre")
    e = err(live, "stat", f"{area}/gemelo.txt")
    assert e["code"] == "conflict" and len(e["detail"]["candidates"]) == 2
    assert {c["id"] for c in e["detail"]["candidates"]} == {t["id"] for t in twins}
    assert live.j("stat", twins[0]["id"])["id"] == twins[0]["id"]
    assert err(live, "rm", f"{area}/gemelo.txt")["code"] == "conflict"
    assert len(by_name(ls(live, area), "gemelo.txt")) == 2, "rm ambiguo borró algo"


# --------------------------------------------------------------------------- fichero grande
@pytest.mark.slow
def test_fichero_grande_subida_asincrona_y_reanudacion(live: Live, area: str, workdir: Path):
    """Por encima de 50 MiB la subida usa otra vía en el servidor (`acceptasynchronous`).
    Es el caso de cualquier vídeo: debe subir, validarse y bajar byte a byte."""
    size = 60 * 1024 * 1024
    f = workdir / "grande.bin"
    with f.open("wb") as fh:
        for i in range(60):
            fh.write(blob(1024 * 1024, seed=i))
    res = live.run("upload", str(f), "--to", area, "--json", timeout=1800)
    doc = res.json
    assert doc["ok"] is True, doc.get("error") or doc["data"]
    state = doc["data"][0]["detail"]["validation_state"]
    assert state in ("validated", "validation_pending"), state
    hit = wait_for(
        lambda: by_name(ls(live, area), "grande.bin"),
        timeout=300,
        interval=10,
        what="fichero grande visible",
    )[0]
    assert hit["size"] == size
    dest = workdir / "bajado.bin"
    data = live.run(
        "download", f"{area}/grande.bin", "--to", str(dest), "--resume", "--json", timeout=1800
    ).json["data"]
    batch_ok(data)
    assert sha(dest) == sha(f)
    report = live.j("verify", str(f), f"{area}/grande.bin", "--verify-content", timeout=1800)
    assert report["verified"] is True
