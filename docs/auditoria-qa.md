# Auditoría QA de producto — `o2cloud`

**Fecha:** 9 de diciembre de 2026
**Versión probada:** `0.6.0`, commit `f90fbcf` (`main` = `origin/main`)
**Actualización del mismo día:** `F-004`, `F-033` y `F-036` corregidos y fusionados en `main`; primera ejecución en vivo en §8
**Plataforma:** macOS ARM64, Python 3.11.15
**Batería:** [`qa/`](../qa) — pruebas de caja negra que lanzan la CLI como proceso, igual que un usuario o un agente.

## 1. Dictamen

El producto tiene buenas defensas de fondo (secretos, aislamiento de perfiles, guardas de `sync`,
privilegio mínimo en MCP, cabeceras y anti-rebinding en los servidores locales), y todas ellas
han pasado las pruebas. **El commit auditado no está listo para publicarse** por un defecto
crítico (ya corregido en `main`), varios altos todavía abiertos y una incógnita en vivo sin
resolver (`F-034`):

1. **`F-004` — los errores salen con código 0 (corregido).** Con el punto de entrada que declara
   `pyproject.toml`, cualquier error de dominio (sin sesión, no encontrado, conflicto…) termina
   con código de salida `0`. Rompe el contrato central del producto y puede causar pérdida de
   datos en scripts (`o2cloud upload f && rm f`).
2. **`F-022` — en macOS/Linux no se pueden sincronizar ni descargar sueltos ficheros con `?`,
   `:`, `"`, `*`, `|`, `<`, `>`** (p. ej. `¿Qué hacemos?.txt`). Regresión del parche `SEC-10`.
3. **`F-020` — `sync --apply-plan` no ejecuta el plan revisado**, sino uno recalculado.
4. **Servidores locales que se caen o dejan de responder** ante entradas corrientes
   (`F-027`, `F-028`): MCP muere con un JSON muy anidado o un índice corrupto; WebDAV queda
   inutilizable si la contraseña lleva acentos.

**La primera ejecución en vivo (§8) quedó bloqueada: la cuenta dejó de aceptar subidas con
contenido durante horas, también desde el portal web oficial de O2** (`F-034`). No está
determinado si lo provocan las subidas de `o2cloud` o fue una avería de O2; hasta saberlo, la
subida con `o2cloud` debe tratarse como **no verificada y potencialmente dañina para la
cuenta**. Además, cuando el servidor sí aceptaba una subida, la CLI terminaba en traza
(`F-033`, corregido). Como casi todas las pruebas que modifican la nube empiezan
subiendo un fichero, `sync`, mover, copiar, borrar y restaurar siguen **sin verificación de
extremo a extremo** (la propia hoja de ruta declara `sync` como «Complete (mocked) |
Unverified live»).

## 2. Alcance y método

- **Lectura:** toda la documentación (`README`, `docs/*`, `SECURITY`, `CONTRIBUTING`,
  `CHANGELOG`) y el código de `src/o2cloud` (CLI, servicio, cliente SAPI, sync, sesión y
  secretos leídos íntegramente; WebDAV, consola web, MCP, demonio/trabajos, índice y TUI
  revisados por lectores independientes y contrastados después ejecutando el producto).
- **Oráculo:** lo que la documentación promete (códigos de salida «congelados», sobre JSON,
  permisos `0700`/`0600`, privilegio mínimo de MCP, criterios de aceptación de las auditorías
  de producto y seguridad).
- **Tres capas de prueba:**

  | Capa | Marcador | Qué usa | Estado |
  | --- | --- | --- | --- |
  | Sin red | `offline` | HOME falso, llavero nulo, config/estado temporales, proxy muerto | ejecutada |
  | Sesión inválida | `net` | servidor real de O2 con credenciales inventadas (1 petición por comando) | ejecutada |
  | En vivo | `live` | sesión real; muta **solo** una carpeta `/_qa_o2cloud_<fecha>` | escrita, pendiente de sesión |

- **Salvaguardas** (pedidas por el titular): nada se publica fuera de la nube ni de este
  equipo; los servidores de prueba escuchan solo en `127.0.0.1`; el arranque automático se
  genera siempre con `--dir` en un temporal; **nunca** se ejecuta `share create`,
  `trash empty`, `logout` del perfil real ni `--allow-remote`. Las pruebas de solo lectura
  sobre datos reales comparan estructura y recuentos, sin nombres en los mensajes.

## 3. Cómo ejecutar la batería

```bash
# Sin red (≈5 min)
.venv/bin/python -m pytest -c qa/pytest.ini qa -q -p no:cacheprovider

# + sesión inválida contra el servidor real
O2CLOUD_QA_NET=1 .venv/bin/python -m pytest -c qa/pytest.ini qa -q -p no:cacheprovider

# En vivo (requiere `o2cloud login` previo; crea y borra /_qa_o2cloud_<fecha>)
O2CLOUD_QA_LIVE=1 .venv/bin/python -m pytest -c qa/pytest.ini qa -m live -q -p no:cacheprovider
#   -m "live and not slow"  omite la subida de 60 MiB
#   O2CLOUD_QA_KEEP=1       conserva la carpeta sandbox para inspeccionarla
```

`O2CLOUD_QA_ENTRY=app` usa el punto de entrada antiguo (`o2cloud.cli:app`) para ver los
resultados sin el ruido de `F-004`. `O2CLOUD_QA_EVIDENCE=<fichero>` guarda cada invocación
(JSONL, `0600`). La batería no forma parte del gate unitario (`testpaths = ["tests"]`) y pasa
`ruff check .` / `ruff format --check .` con su propio `qa/ruff.toml`.

## 4. Resultados

| Bloque | Pruebas | Qué cubre |
| --- | ---: | --- |
| `test_00_contrato_salida` | 40 | códigos de salida, sobre JSON, flujos stdout/stderr |
| `test_01_validaciones_uso` | 121 | 100+ invocaciones incorrectas, rechazo de servidores inseguros |
| `test_02_estado_local` | 63 | config, perfiles, permisos, guardas de sync, autostart |
| `test_03_secretos_y_redaccion` | 75 | fugas de secretos, login, filtro de redacción, aislamiento de origen |
| `test_04_mcp` | 47 | permisos por flag, confinamiento local, protocolo JSON-RPC |
| `test_05_servidores_http` | 57 | consola web/API v1 y WebDAV sobre socket real |
| `test_06_nombres_locales` | 29 | reglas de nombres al descargar |
| `test_07_robustez` | 28 | estado corrupto, entradas hostiles, ciclo de vida del demonio |
| `test_10_sesion_invalida` | 31 | cada comando ante una sesión caducada (servidor real) |
| `test_20`–`test_23` (en vivo) | 115 | lectura, ciclo de ficheros, sync, índice/MCP/WebDAV/web/TUI/demonio |

Ejecución sin sesión (490 pruebas ejecutadas; las de sesión real se saltan):

| Punto de entrada | Fallan | Pasan |
| --- | ---: | ---: |
| Declarado en `pyproject.toml` (`cli:entrypoint`, lo que se instala) | 245 | 245 |
| Antiguo (`cli:app`, el del entorno de desarrollo) | 92 | 398 |

La diferencia (153 pruebas) es un único defecto, `F-004`, visto desde cada comando. De los
92 fallos restantes, 80 corresponden a los demás hallazgos de §5 y 12 son los errores de
sintaxis que el punto de entrada antiguo devuelve con código 2 (lo que `entrypoint` vino a
corregir). Ningún fallo queda sin explicar.

**Tras corregir `F-004`** (rama `qa/bateria-y-fix-codigos-salida`, 491 pruebas ejecutadas
con el punto de entrada declarado): **77 fallan, 414 pasan**. Los 77 corresponden uno a uno
a los hallazgos abiertos de §5. La suite del proyecto queda en 394 pruebas (381 + 13 nuevas
en `tests/test_entrypoint_exit_codes.py`, que fallan con el código anterior y pasan con el
arreglo).

## 5. Hallazgos confirmados

Todos reproducidos ejecutando el producto; cada uno tiene prueba automática marcada con
`@pytest.mark.finding("<id>")`.

### Crítico

| ID | Defecto | Evidencia y causa | Arreglo sugerido |
| --- | --- | --- | --- |
| `F-004` | **Corregido en rama.** Errores de dominio con código de salida `0` | `cli.py:163`: `app(args, standalone_mode=False)` **devuelve** el código (Typer 0.27) y `entrypoint()` lo ignora. Solo los errores de sintaxis dan `1`. Enmascarado porque el `o2cloud` del entorno de desarrollo es un script antiguo (`dist-info` 0.4.0 → `cli:app`); los tests y el *package-smoke* de CI solo prueban errores de sintaxis. | Aplicado: `entrypoint()` propaga el código que devuelve `app(...)`. Pendiente (recomendado): añadir al *package-smoke* de CI un error de dominio (`whoami` sin sesión → 2) y reinstalar el entorno de desarrollo (`uv sync`) para que su script deje de apuntar a `cli:app`. |

### Altos

| ID | Defecto | Evidencia y causa |
| --- | --- | --- |
| `F-022` | Nombres válidos en macOS/Linux rechazados al descargar un fichero suelto y en `sync --down` (`?`, `:`, `"`, `*`, `\|`, `<`, `>`, `CON.txt`, punto o espacio final); `download -r` sí los baja | `service.py:1963` y `sync.py:1728` fijan `profile="windows_ntfs"`; `_download_dir` usa `auto` → `macos_apfs`. En sync (`auto_map=False`) el fichero falla en cada pasada. |
| `F-020` | `--apply-plan` vuelve a planificar y ejecuta lo que salga | `sync_cmd.py:342-359` valida caducidad, raíces y generación; `sync.py:1508-1541` solo compara `plan_id` para el tope de borrados (>50). Hasta 50 borrados no revisados pueden aplicarse bajo el id de un plan aprobado. *Confirmado por código; reproducción de extremo a extremo en la batería en vivo.* |
| `F-006` | El filtro de secretos corrompe nombres y rutas legítimos | `logging.redact` actúa sobre cualquier texto: `token=informe.txt` → `token=***REDACTED***`. `errors._redact_detail` lo aplica también a los **datos** JSON (`detail.missing_remote`, rutas de sync/dedupe). Con una carpeta `cookie: recetas` desaparece la pista «pass --recursive». |
| `F-028` | Peticiones que dejan al servidor sin responder | WebDAV con contraseña no ASCII (`contraseña`): `hmac.compare_digest` lanza `TypeError`, la conexión se corta y el servidor queda inutilizable. Consola web: cabecera `X-O2Cloud-Token` no ASCII o `Content-Length: ²`. |
| `F-027` | El servidor MCP se cae | Un JSON muy anidado (`RecursionError`) o un `index.db` corrupto (`sqlite3.DatabaseError`) matan el proceso: solo se capturan `O2CloudError`, `KeyError`, `TypeError`, `ValueError`. |
| `F-025` | `daemon status` con el demonio en marcha imprime dos resultados contradictorios (JSON inválido) | `daemon_cmd.py:96-111`: `emit_ok` lanza `typer.Exit` dentro de `try … except Exception`; como `typer.Exit` hereda de `Exception`, el éxito se trata como fallo y se emite además «stopped (stale state)». |
| `F-013` | El arranque automático puede generar un comando que no existe y relanzarse en bucle | `daemon.py:629-641`: si `o2cloud` no está en el `PATH`, usa `Path(sys.executable).resolve() -m o2cloud`; no hay `__main__.py` y `.resolve()` sale del entorno virtual. Con `KeepAlive` ante fallo, `launchd` lo relanza indefinidamente. |

### Medios

| ID | Defecto | Evidencia y causa |
| --- | --- | --- |
| `F-009` | **Corregido.** Una sesión antigua del llavero se entregaría a otro servidor si falta `session.json` | `secrets.py:111-136`: sin metadatos, `SecretStore.get` retrocede al servicio `o2cloud:<perfil>` sin comprobar el origen. La documentación afirma lo contrario («no silent cross-origin legacy fallback»). Con `session.json` presente el bloqueo sí funciona. |
| `F-019` | WebDAV disfraza los fallos de la nube como «409 Parent collection does not exist» en `PUT`/`MKCOL` | `webdav.py:805-809, 830` usan `_safe_folder_exists`, que captura cualquier `O2CloudError` (`service.py:1921-1925`). `PROPFIND`/`GET` responden bien (502). |
| `F-026` | Trazas de Python en lugar de errores legibles | `index.db` corrupto (`index status`, `ls --cache`); `daemon.json` = `[]`; fichero de trabajo `{}` o `[]`; plan guardado corrupto; inventario malformado; `index export` sobre un directorio; puerto ocupado en `serve web`/`serve webdav`; `--host ::1`. |
| `F-015` | `config.toml` corrupto → traza en `config get/set/unset/profiles` | `config_cmd` solo captura `O2CloudError`; el propio comando con el que se arreglaría es el que falla. |
| `F-029` | El índice local puede engañar | Sin `--limit`, un índice parcial no se señala; una ruta inexistente devuelve éxito vacío (en vivo es `not_found`); los ficheros homónimos se funden en una fila (la ruta es la clave), así que `dedupe --cache` no los ve. |
| `F-024` | `upload` con sesión inválida devuelve un sobre sin `data` | La guía de agentes dice que en los lotes «`data` is always present»; `download` sí lo cumple. |
| `F-011` | **Corregido.** `doctor` con sesión caducada sale con `8`, no con `2` | La guía recomienda `doctor` como comprobación previa y define `2` = sesión caducada. Confirmado también contra el servidor real. |
| `F-010` | Validaciones que llegan tarde | `ls --limit 0\|1001`, `--cursor` inválido, `search/trash ls --limit 0`, `dedupe --by/--keep` inválidos (tras recorrer toda la cuenta), `mkdir /`, `mkdir ""`, y `limit` fuera de rango en la API web: se rechazan solo después de hablar con el servidor. |
| `F-031` | El demonio deja restos y el escritorio no lo ve | Con `SIGTERM` (la señal de `launchd`) quedan en disco `daemon.json` con el token IPC y el socket; `desktop --status` ignora al demonio en marcha («disconnected»). |
| `F-030` | Consola web: botón «Subir» sin código asociado; `<html lang="en">` con todo el contenido en castellano | `web_ui.py`: `btn-upload` no tiene manejador; `--lang` no cambia el idioma (WCAG 3.1.1). |

### Bajos y cosméticos

| ID | Defecto |
| --- | --- |
| `F-014` | Las guardas de sync (manifiesto corrupto, volumen cambiado, raíz ausente, «sync already running») usan el código `error` (salida 1), fuera de la taxonomía documentada. |
| `F-016` | Un perfil de 300 caracteres válidos acaba en traza (`ENAMETOOLONG`) en `sync --reset-baseline`. |
| `F-017` | El directorio raíz de estado se crea `0755`; la documentación promete `0700` en todos. Los ficheros sí son `0600`. |
| `F-018` | MCP responde con `id: null` a un `ping` sin `id` (es una notificación) y rechaza lotes pese a negociar `2025-03-26`. |
| `F-005` | El campo `command` del sobre incluye el nombre del programa cuando falla la validación de perfil (`python -m o2cloud.cli config get`). |
| `F-001` | `doctor` mostraba el mensaje cortado: `JSESSIONID + validationKey present (cookie:***REDACTED***` (efecto de `F-006`). **Corregido** cambiando el texto del mensaje (`cookie_source=…`, `token_source=…`); la causa de fondo, `F-006`, sigue abierta. |
| `F-012` | **Corregido.** `login` sin Playwright repite dos veces la misma frase. |
| `F-002` | El resumen por ciclo de `--watch` lee `uploads`/`downloads`, que no existen: siempre `up=0 down=0` (`sync_cmd.py:452-455`). *Por código.* |
| `F-021` | El almacén de trabajos no tiene poda: cada sync real deja dos ficheros y `jobs list` los relee todos (≈1.440 trabajos/día con `--watch` a 60 s). *Por código.* |

### Documentación

- `agent-usage.md` §2 muestra `id`/`etag` en el primer nivel de cada elemento de un lote; el
  código los pone en `detail`. Además cita `rm` como comando de lote y solo acepta un remoto.
- «Bilingual CLI UX (`es`/`en`)»: el catálogo tiene 4 cadenas; todos los errores están en inglés.
- `testing.md` y `roadmap.md` no reflejan que el smoke de paquete limpio no cubre ningún error
  de dominio (por eso `F-004` pasa el gate).
- `F-003` (**corregido**): `tests/test_live_smoke.py` construía el almacén de secretos sin origen y
  no habría encontrado una sesión guardada por la versión actual. Pendiente de ejecutar en vivo.

## 6. Lo que funciona y queda protegido por pruebas

- **Secretos:** en 39 combinaciones comando × modo de salida (incluido `--verbose`) no aparece
  ni el token ni la cookie; nada en disco; `login --verify` valida antes de guardar; cookies con
  CR/LF rechazadas.
- **Sesión caducada (servidor real):** cada comando responde `auth` en menos de un segundo, sin
  restos locales; `--watch` se detiene y deja un trabajo `needs_session`; la consola web
  distingue «caducada»; WebDAV no la confunde con su propia contraseña.
- **Sync (guardas locales):** manifiesto corrupto en cuarentena sin sobrescribir; unidad
  desmontada, cambio de volumen y manifiesto de otro servidor se detienen; el lock entre
  procesos se recupera solo al morir el dueño.
- **MCP:** 17 herramientas por defecto, idénticas a la documentación; cada permiso desbloquea
  solo lo suyo; las desactivadas ni se anuncian ni se pueden invocar; rutas externas, `..` y
  enlaces simbólicos rechazados; `confirm` obligatorio; línea de más de 1 MiB rechazada.
- **Consola web:** CSP con nonce por respuesta y sin `unsafe-inline`, sin `innerHTML`, `Host` /
  `Origin` / `Sec-Fetch-Site` estrictos, token obligatorio, `--read-only` bloquea todas las
  mutaciones.
- **WebDAV:** validación de `Host`, límites de cuerpo y XML, nombres peligrosos, autenticación
  antes de leer el cuerpo, `--read-only`, contraseña nunca registrada.
- **Config y perfiles:** inyección TOML neutralizada, permisos `0600`, perfiles aislados,
  nombres de perfil con *traversal* rechazados en todos los comandos offline.

## 7. Pendiente de verificar en vivo

Hipótesis con prueba ya escrita en `qa/test_21`–`test_23`, a la espera de sesión:

| Hipótesis | Por qué importa |
| --- | --- |
| Editar un fichero y volver a sincronizar deja dos ficheros homónimos (`sync` sube con `FORCE` sin retirar el anterior) | La ruta quedaría «ambigua» para siempre y los borrados bloqueados. |
| Una segunda pasada de `sync` no es un no-op (la firma guardada tras subir difiere de la que devuelve el servidor) | Ping-pong de transferencias. |
| `mkdir` repetido, `upload --force`, `mv --force` y `cp --force` duplican en vez de reemplazar | Mismo efecto de ruta ambigua. |
| `trash restore` y `share revoke` de un id inexistente responden éxito | Falso positivo para scripts. |
| `search` coincide por identificador interno, y no ve nombres NFC/NFD equivalentes | Resultados ajenos; ficheros «invisibles» subidos desde macOS. |
| `cp` de imágenes y audio usa la ruta de «file» | La API solo documenta `copy` para ficheros genéricos. |
| WebDAV: una subida troceada crea un fichero vacío; una subida cortada se guarda incompleta | Corrupción silenciosa de copias. |
| Subida de más de 50 MiB (vía asíncrona) y reanudación | Es el caso de cualquier vídeo. |

Hipótesis de lectura de código **sin prueba todavía** (requieren sesión o terminal real):
`jobs retry`/`resolve` y los trabajos de copia de la consola web solo cambian etiquetas (no hay
ejecutor); el demonio no sincroniza por sí solo; `share_list` de MCP devuelve las URL públicas
en modo solo lectura; en la TUI, una papelera en curso puede cambiar el elemento que se confirma;
la descarga individual y `sync` aplican además el límite de 248 caracteres de ruta de Windows.

No se ha probado, por decisión explícita: `share create` (publicaría contenido) y
`trash empty` (vaciaría la papelera real).

## 8. Primera ejecución en vivo (9 de diciembre de 2026, 14:00–14:30)

Sesión real válida, estado y configuración aislados, datos sintéticos, todo dentro de carpetas
`/_qa_o2cloud_*` creadas y borradas por la propia batería. Al terminar no quedaba ninguna en la
raíz y la papelera seguía vacía.

| Tanda | Resultado |
| --- | --- |
| `test_20_live_lectura` (solo lectura, 15) | 14 pasan, 1 falla (`F-032`) |
| `test_21_live_ficheros` (59, sin la subida de 60 MiB) | 11 pasan; 29 fallan y 18 errores, casi todos por `F-034`/`F-033`; 8 de los errores eran un defecto de la propia batería, ya corregido (el nombre de la subcarpeta de cada prueba contenía `\`) |
| `test_22_live_sync`, `test_23_live_interfaces` | no ejecutadas: dependen de poder subir |

### Hallazgos nuevos

| ID | Severidad | Defecto | Evidencia |
| --- | --- | --- | --- |
| `F-034` | **Crítico si se confirma · causa sin determinar** | La cuenta deja de aceptar subidas con contenido durante horas, portal oficial incluido | El servidor de subidas responde HTTP 200 con `MED-1048 "Multipart upload request without valid binary"`. Solo se acepta el fichero de 0 bytes. En la primera tanda entraron 4 de unas 50 subidas (70.000, 1.000, 3.000 y 3.000 bytes; el mismo contenido de 1.000 bytes falló en otras dos pruebas); después, 0 de 47 en cuatro diagnósticos que variaron nombre, tamaño (1 byte–70 KB), pausa (20 s y 15 min), conexión nueva por intento, fichero como bytes o como descriptor, `User-Agent` e identificador de dispositivo. Con la parte `file` antes que `data` el error cambia a `COM-1013`, lo que indica que el servidor sí interpreta el multipart. La cuota no es la causa (0,2 % usado). |
| `F-033` | Alto · **corregido** | Una subida aceptada termina en traza | La respuesta real es `{"success": "Media uploaded successfully", "status": "V", …}`; `UploadResult.success` está declarado como booleano y la validación falla. El fichero queda subido, pero la CLI sale sin sobre JSON y sin devolver el `id`. Además `"V"` no está entre los estados que `MediaApi.upload` considera validados. |
| `F-032` | Alto · **corregido** | `whoami` y `account` devuelven la identidad vacía | `GET /sapi/profile` anida los datos en `user.generic` (`userid`, `useremail`, `firstname`, `lastname`, `active`) y los teléfonos en `user.phones`; el modelo `Account` los busca en el primer nivel. Como `login --verify` no obtiene `account_id`, el aislamiento por cuenta de `SEC-03` no llega a activarse (el `session.json` real no lo contiene). |
| `F-035` | Bajo | `share revoke` de un identificador inexistente responde éxito | Confirmado en vivo con un id que no existe. |
| `F-036` | Medio · **corregido** | `logout` solo borraba las credenciales locales; la sesión seguía viva horas en O2 | El código y `SECURITY.md` decían que no había llamada de cierre confirmada. Se confirmó en vivo que `POST /sapi/login?action=logout` invalida la sesión (401 justo después). `logout` ahora la usa antes de limpiar lo local; `--local-only` conserva el comportamiento anterior. 22 pruebas nuevas en `tests/` y 3 de caja negra en `qa/` (suite del proyecto: 418). Revisado dos veces con Codex: sin hallazgos graves. Resueltas sus observaciones de prioridad media (el resultado lo decide una comprobación posterior en conexión nueva, limpieza local garantizada, credenciales fijadas durante los reintentos, credenciales incompletas no se envían). Quedan anotadas dos: un `login` simultáneo al `logout` del mismo perfil puede perder sus credenciales recién guardadas (ya ocurría antes), y una pasarela que responda 404 con JSON a la comprobación se informa como «no cerrada» en vez de «sin confirmar». Pendiente: validar el comando completo contra O2 real (solo se confirmó en vivo la llamada). |

**`F-034`: lo que se sabe y lo que no.** Cronología del 9 de diciembre:

| Hora | `o2cloud` | Portal web oficial |
| --- | --- | --- |
| 14:04–14:28 | ~100 intentos de subida; entran 4 al principio y después ninguno | — |
| 14:40–15:00 | 1 intento, rechazado | rechaza (Chrome, Safari, ventana privada, con y sin VPN), mismo `MED-1048` |
| 15:00–18:25 | sin actividad; la sesión caduca | hacia las 18:25 vuelve a aceptar subidas |
| 18:55–19:01 | sesión nueva; 14 intentos espaciados, entran 2 | vuelve a rechazar |
| 19:10 en adelante | sesión cerrada en el servidor; sin actividad | sigue rechazando con sesión propia recién abierta |

- **Descartado con pruebas:** la cuota (0,2 % usado); la forma de la petición (es la que el
  proyecto capturó del portal, y el mismo fichero entra una vez y se rechaza la siguiente);
  nombre, tamaño (1 byte–70 KB), `User-Agent`, identificador de dispositivo y conexión nueva
  por intento; y que dos sesiones de la misma cuenta se estorben (sin ninguna sesión de
  `o2cloud` viva, el portal seguía rechazando).
- **Hipótesis principal, sin confirmar:** las subidas de `o2cloud` disparan un límite o un
  filtro antiabuso de O2 **por cuenta** que bloquea todas las subidas durante horas. El portal
  solo se recuperó tras tres horas y media sin actividad de la CLI y volvió a fallar tras 14
  intentos nuevos.
- **Alternativa no descartada:** una avería intermitente del servicio de O2 ese día y
  coincidencia de horas.

Protocolo para separarlas con una sola subida de `o2cloud`, cuando el portal vuelva a
funcionar: (0) cinco ficheros por el portal sin sesión de la CLI; (1) `o2cloud login` y solo
lecturas, y otros cinco por el portal; (2) una subida con `o2cloud` y otros cinco por el portal.

Mejorable en el producto en cualquier caso: `MED-1048` llega como un `server_error` genérico
(salida 1), sin indicar que el rechazo viene del servidor ni si conviene reintentar.

### Hipótesis resueltas

- **Descartada:** `mkdir` sobre una carpeta existente no la duplica.
- **Descartada:** `trash restore` de un identificador inexistente devuelve `not_found`.
- **Correcto en vivo:** `mkdir -p` anidado e idempotente, `mkdir` sin padre (`not_found`),
  `--dry-run` de subida sin efectos, subida a carpeta inexistente, descarga de carpeta sin
  `-r` (`usage`), borrado de lo que no existe, paginación de la raíz completa y sin duplicados,
  `tree -L 1` equivalente a `ls`, y ausencia de URLs firmadas y de la clave de sesión en
  listados y en `--verbose`.

Esa misma tarde se corrigió `F-033` (`UploadResult` acepta `success` como texto) y se
añadieron a la batería una pausa entre llamadas en vivo (`O2CLOUD_QA_PACE`, 1,5 s por
defecto) y un cortacircuitos que detiene la tanda, con su limpieza, tras 4 rechazos
`MED-1048` seguidos. **La batería en vivo de ficheros, sincronización e interfaces no debe
ejecutarse hasta resolver `F-034`** con el protocolo anterior; el resto de §7 sigue pendiente.

