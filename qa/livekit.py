"""Utilidades compartidas por las pruebas en vivo (datos sintéticos, esperas, comprobaciones).

Reglas de la batería en vivo:
* Solo se crean, modifican o borran elementos DENTRO de la carpeta sandbox de la ejecución.
* Los datos subidos son sintéticos (bytes pseudoaleatorios deterministas); nada del usuario.
* Nunca se ejecuta `share create`, `trash empty`, `logout` ni servidores fuera de loopback.
* Las aserciones sobre datos reales de la cuenta (fuera del sandbox) solo comparan estructura
  y recuentos: ningún nombre real aparece en mensajes de fallo.
"""

from __future__ import annotations

import hashlib
import random
import struct
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

T = TypeVar("T")


def blob(size: int, seed: int = 0) -> bytes:
    """Bytes pseudoaleatorios deterministas (incompresibles, reproducibles)."""
    return random.Random(seed).randbytes(size)  # noqa: S311 - datos de prueba, no criptografía


def write(path: Path, size: int, seed: int = 0) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(blob(size, seed))
    return path


def sha(path_or_bytes: Path | bytes) -> str:
    data = path_or_bytes if isinstance(path_or_bytes, bytes) else path_or_bytes.read_bytes()
    return hashlib.sha256(data).hexdigest()


def png(width: int = 8, height: int = 8, seed: int = 0) -> bytes:
    """Un PNG RGB válido y mínimo, para que el servidor lo clasifique como imagen."""
    rnd = random.Random(seed)  # noqa: S311

    def chunk(kind: bytes, data: bytes) -> bytes:
        return (
            struct.pack(">I", len(data))
            + kind
            + data
            + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)
        )

    raw = b"".join(
        b"\x00" + bytes(rnd.randrange(256) for _ in range(width * 3)) for _ in range(height)
    )
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(raw))
        + chunk(b"IEND", b"")
    )


def wav(seconds: float = 0.05, seed: int = 0) -> bytes:
    """Un WAV PCM mono válido y mínimo, para que el servidor lo clasifique como audio."""
    rate = 8000
    n = int(rate * seconds)
    rnd = random.Random(seed)  # noqa: S311
    samples = b"".join(struct.pack("<h", rnd.randrange(-3000, 3000)) for _ in range(n))
    fmt = struct.pack("<4sIHHIIHH", b"fmt ", 16, 1, 1, rate, rate * 2, 2, 16)
    data = b"data" + struct.pack("<I", len(samples)) + samples
    return b"RIFF" + struct.pack("<I", 4 + len(fmt) + len(data)) + b"WAVE" + fmt + data


def wait_for(
    fn: Callable[[], T], *, timeout: float = 45.0, interval: float = 2.0, what: str = "condición"
) -> T:
    """Reintenta `fn` hasta que devuelva algo verdadero (la nube es eventualmente consistente)."""
    deadline = time.monotonic() + timeout
    last: Any = None
    while True:
        last = fn()
        if last:
            return last
        if time.monotonic() > deadline:
            raise AssertionError(
                f"no se cumplió en {timeout:.0f}s: {what} (último valor: {last!r})"
            )
        time.sleep(interval)


def names(items: list[dict]) -> list[str]:
    return sorted(i.get("name") or i["id"] for i in items)


def by_name(items: list[dict], name: str) -> list[dict]:
    return [i for i in items if i.get("name") == name]


def batch_ok(data: list[dict]) -> None:
    bad = [
        (i["target"], i["status"], i.get("code"), i.get("message"))
        for i in data
        if i["status"] != "ok"
    ]
    assert not bad, f"elementos del lote no completados: {bad}"
