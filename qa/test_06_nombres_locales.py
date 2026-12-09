"""Nombres de fichero al descargar: mismas reglas por cualquier camino (caja gris, sin red).

`download <fichero>` y `sync --down` validan el nombre con el perfil `windows_ntfs` fijo
(service.py `_download_one`, sync.py `_apply`), mientras que `download -r` usa el perfil del
sistema real. En macOS/Linux eso significa que un mismo fichero remoto se puede bajar dentro de
su carpeta pero no solo, ni sincronizar. Estas pruebas ejercitan la función que ambos caminos
comparten (`preflight_local_path`) con el perfil que cada uno le pasa.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.offline

# Nombres legales en macOS (APFS) y Linux, y habituales en nubes llenadas desde un móvil o un Mac.
VALID_ON_POSIX = [
    "Informe: versión final.pdf",
    "¿Qué hacemos?.txt",
    'Foto "boda" 2026.jpg',
    "a|b.txt",
    "notas*.md",
    "menor<mayor>.txt",
    "CON.txt",
    "aux",
    "NUL.tar.gz",
    "termina en punto.",
    "termina en espacio ",
]


def _check(root: Path, name: str, profile: str):
    from o2cloud.fs_mapping import preflight_local_path

    return preflight_local_path(
        root,
        [name],
        remote_path=f"/qa/{name}",
        item_id="1",
        profile=profile,
        auto_map=False,  # type: ignore[arg-type]
    )


@pytest.mark.skipif(os.name != "posix", reason="comportamiento en macOS/Linux")
def test_perfil_automatico_en_este_sistema(tmp_path: Path):
    from o2cloud.fs_mapping import resolve_fs_profile

    expected = "macos_apfs" if sys.platform == "darwin" else "posix"
    assert resolve_fs_profile("auto", root=tmp_path) == expected


@pytest.mark.skipif(os.name != "posix", reason="comportamiento en macOS/Linux")
@pytest.mark.parametrize("name", VALID_ON_POSIX)
def test_el_sistema_real_admite_estos_nombres(tmp_path: Path, name: str):
    """Control: el propio sistema de ficheros acepta el nombre y `download -r` lo permitiría."""
    from o2cloud.fs_mapping import resolve_fs_profile

    (tmp_path / name).write_text("x")
    assert (tmp_path / name).read_text() == "x"
    auto = _check(tmp_path / "dest", name, resolve_fs_profile("auto", root=tmp_path))
    assert auto.ok, f"el perfil automático rechaza {name!r}: {[i.message for i in auto.issues]}"


@pytest.mark.finding("F-022")
@pytest.mark.skipif(os.name != "posix", reason="comportamiento en macOS/Linux")
@pytest.mark.parametrize("name", VALID_ON_POSIX)
def test_descarga_individual_y_sync_admiten_lo_mismo_que_la_recursiva(tmp_path: Path, name: str):
    """El perfil que usan `download <fichero>` y `sync --down` no debe rechazar en macOS/Linux
    un nombre que el sistema admite y que `download -r` sí descarga."""
    single = _check(tmp_path, name, "windows_ntfs")  # perfil fijado en _download_one y sync._apply
    assert single.ok, (
        f"{name!r} se puede bajar con `download -r` pero no solo ni con sync: "
        f"{[i.message for i in single.issues]}"
    )


def test_el_codigo_fija_el_perfil_windows_en_esos_dos_caminos():
    """Ancla la causa: si alguien cambia el perfil fijo, esta prueba avisa para revisar la anterior."""
    import inspect

    from o2cloud import service, sync

    assert 'profile="windows_ntfs"' in inspect.getsource(service.O2CloudService._download_one)
    assert 'profile="windows_ntfs"' in inspect.getsource(sync.SyncEngine._apply)
    assert 'resolve_fs_profile("auto"' in inspect.getsource(service.O2CloudService._download_dir)


@pytest.mark.parametrize("name", ["..", ".", "a/b", "a\x00b", ""])
def test_nombres_realmente_peligrosos_se_rechazan_en_cualquier_perfil(tmp_path: Path, name: str):
    """Lo que SÍ debe bloquearse siempre: salir del destino o nombres imposibles."""
    for profile in ("windows_ntfs", "macos_apfs", "posix"):
        res = _check(tmp_path, name, profile)
        assert not res.ok, f"{name!r} aceptado con perfil {profile}"
