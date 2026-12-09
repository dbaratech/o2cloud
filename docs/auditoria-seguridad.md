# Auditoría de Seguridad del Código — `o2cloud`

**Fecha:** 8 de diciembre de 2026  
**Estado:** **REMEDIADO AL 100 % (22/22 hallazgos)** — ver Sección 8 y suite de regresión en `tests/test_security_audit.py`  
**Versión auditada:** `0.6.0` (estado `[Unreleased]` hacia `0.7.0`, incluyendo `P0`–`P12` y `P0-01`–`P2-03`)  
**Alcance:** Revisión estática y de arquitectura al 100 % sobre `src/o2cloud/` (48 módulos Python, ~21.5k LOC), documentación en `docs/`, `README.md`, `SECURITY.md`, `pyproject.toml`, `uv.lock`, `.env.example`, `.gitignore` y workflows CI/CD (`.github/workflows/ci.yml`, `.github/workflows/publish.yml`).  
**Metodología:** Modelado de amenazas por superficie de ataque, trazado de flujo de datos desde entradas no confiables (respuestas SAPI, nombres de archivo remotos, peticiones HTTP/WebDAV/IPC/MCP, variables de entorno y argumentos CLI) hasta sumideros sensibles (DOM/HTML, sistema de archivos, cabeceras HTTP, llavero, logs, descriptores de autostart y sockets).

---

## 1. Resumen Ejecutivo

`o2cloud` presenta una base de ingeniería sólida en varios controles fundamentales: no utiliza `eval`, `exec`, `pickle`, `yaml.load` ni `subprocess(..., shell=True)`; parametriza el 100 % de las consultas SQLite con escape de wildcards `LIKE`; implementa locks interproceso sobre primitivas del kernel (`fcntl.flock` / `msvcrt.locking`) con verificación de inodo; utiliza `secrets` y `hmac.compare_digest` para tokens; y aplica DTOs allow-listed en `MediaItem.to_public_dict()`.

No obstante, se identificaron **22 hallazgos verificados** (**2 Críticos**, **9 Altos**, **7 Medios**, **3 Bajos**, **1 Informativo**) agrupados en tres fallos sistémicos principales:

1. **Superficie HTTP local explotable desde el navegador (`SEC-01`, `SEC-02`, `SEC-11`):** la consola web (`o2cloud serve web`) presenta XSS DOM persistente generalizado combinado con `script-src 'unsafe-inline'`, exposición sin autenticar de `X-O2Cloud-Token` en `GET /` y ausencia total de validación de cabecera `Host` (DNS Rebinding). El servidor WebDAV (`o2cloud serve webdav`) tampoco valida `Host`, corre sin autenticación y en escritura por defecto, sirve archivos HTML/SVG sin sandbox ni `nosniff`, y permite inyección de cabeceras HTTP.
2. **Controles de seguridad implementados pero desconectados en producción (`SEC-03`, `SEC-04`):** las defensas `P0-05` de aislamiento por origen/cuenta (`verify_session_scope`, `SecretStore(origin=...)`, `MetadataIndex(base_url=...)`, `manifest_path(base_url=...)`) existen y pasan tests unitarios aislados, pero **no están cableadas en los puntos de entrada de producción**. De forma análoga, `normalize_profile()` solo se ejecuta perezosamente al acceder a `state.config`, dejando comandos offline (`config`, `daemon`, `index`, `jobs`, `sync --status`) expuestos a inyección de código en autostart (VBScript/systemd/plist), inyección TOML y path traversal.
3. **Brechas en confidencialidad, SSRF, DoS y confinamiento de archivos (`SEC-05`–`SEC-10`):** `logging.redact()` falla con valores entrecomillados/JSON, `Authorization: Basic`, firmas `k=` de URLs de descarga y argumentos no-string, además de existir múltiples rutas de error que omiten `redact()`; `SapiClient` sigue URLs absolutas y redirecciones sin validar esquema HTTPS ni origen; WebDAV y `read_text` (MCP/SDK) sufren agotamiento de memoria/disco; y MCP permite lectura local no confinada por defecto y bypass de `--allow-local-root` por symlinks.

### Mapa de Superficies de Ataque y Resumen de Severidades

| Superficie | Frontera de confianza | Crítica | Alta | Media | Baja / Info | Hallazgos |
| :--- | :--- | :---: | :---: | :---: | :---: | :--- |
| Consola Web + Product API v1 | Navegador ↔ `127.0.0.1:8765` | 2 | 2 | 2 | 1 | `SEC-01`, `SEC-02`, `SEC-08`, `SEC-10`, `SEC-14`, `SEC-17`, `SEC-22` |
| Puente WebDAV (RFC 4918) | Clientes DAV / Navegador ↔ HTTP | —* | 3 | 1 | 1 | `SEC-02`, `SEC-08`, `SEC-10`, `SEC-11`, `SEC-16`, `SEC-21` |
| Auth, Secretos, Sesiones y Config | Keyring / Env / TOML ↔ SAPI | — | 2 | 2 | 1 | `SEC-03`, `SEC-04`, `SEC-12`, `SEC-14`, `SEC-16`, `SEC-19` |
| Cliente HTTP SAPI y Redacción | Respuestas SAPI no confiables ↔ Cliente | — | 2 | — | 1 | `SEC-05`, `SEC-07`, `SEC-11`, `SEC-20` |
| Servidor MCP (`stdio`) y SDK | Agentes IA / Prompt Injection ↔ Disco/SAPI | — | 2 | 1 | — | `SEC-08`, `SEC-09`, `SEC-17` |
| Daemon IPC, Autostart y Desktop | Procesos locales multiusuario ↔ SO | — | 2 | 1 | — | `SEC-04`, `SEC-06`, `SEC-08`, `SEC-14` |
| Sync, Transfers, FS y SQLite | Nube ↔ Sistema de archivos local | — | 2 | 3 | — | `SEC-03`, `SEC-09`, `SEC-10`, `SEC-12`, `SEC-13`, `SEC-17` |
| CLI, TUI y CI/CD | Terminal / Cadena de suministro | — | — | 2 | — | `SEC-15`, `SEC-18` |

*\*`SEC-02` cubre tanto Web Console como WebDAV en su vector crítico de DNS Rebinding / falta de validación `Host`.*

### Índice Maestro de Hallazgos

| ID | Severidad | CWE | Título resumido | Fase |
| :--- | :--- | :--- | :--- | :---: |
| `SEC-01` | **CRÍTICA** | CWE-79, CWE-693 | Stored DOM-based XSS en Web Console + CSP `'unsafe-inline'` + breakout de `BOOT` | P0 |
| `SEC-02` | **CRÍTICA** | CWE-350, CWE-306, CWE-79 | DNS Rebinding sin validación de `Host` + token expuesto en `GET /` + WebDAV sin auth/sandbox | P0 |
| `SEC-03` | **ALTA** | CWE-287, CWE-345 | Controles `P0-05` de aislamiento por origen/cuenta desconectados en producción | P0 |
| `SEC-04` | **ALTA** | CWE-78, CWE-94, CWE-22 | Inyección en Autostart (VBS/systemd/plist), TOML Injection y traversal por `--profile` | P0 |
| `SEC-05` | **ALTA** | CWE-918, CWE-601, CWE-319 | SSRF, `follow_redirects=True` sin control y degradación HTTPS→HTTP en `SapiClient` | P1 |
| `SEC-06` | **ALTA** | CWE-377, CWE-362, CWE-59 | Secuestro de `/tmp/o2cloud-<uid>` predecible y TOCTOU de permisos en socket IPC | P1 |
| `SEC-07` | **ALTA** | CWE-532, CWE-200 | Fallos de `logging.redact()` (JSON, Basic, `k=`, non-str) y rutas de error sin redactar | P1 |
| `SEC-08` | **ALTA** | CWE-400, CWE-770 | DoS pre-auth en WebDAV, OOM en `read_text` (MCP/SDK) y falta de timeouts/límites | P1 |
| `SEC-09` | **ALTA** | CWE-269, CWE-22, CWE-59 | Confinamiento local nulo por defecto en MCP, bypass por symlinks y escalada de scopes | P1 |
| `SEC-10` | **ALTA** | CWE-22, CWE-73, CWE-59 | Validación local incompleta (`_download_one`, upload Web, PUT DAV, `.part`, `//`) | P1 |
| `SEC-11` | **ALTA** | CWE-113, CWE-74 | HTTP Response Splitting / inyección de cabeceras en WebDAV y CRLF en cookies | P1 |
| `SEC-12` | **MEDIA** | CWE-732 | Permisos laxos (`0644`/`0755`) en manifiestos/journals/trash de sync y `config.toml` | P2 |
| `SEC-13` | **MEDIA** | CWE-1333 | ReDoS por backtracking catastrófico en `_compile_glob()` de `sync.py` | P2 |
| `SEC-14` | **MEDIA** | CWE-78, CWE-284 | Ejecución de archivos en `open_local_folder()`, browser `--verify` y `/session/import` en RO | P2 |
| `SEC-15` | **MEDIA** | CWE-150, CWE-74 | Inyección de secuencias ANSI/OSC/BiDi y Rich Markup desde nombres remotos | P2 |
| `SEC-16` | **MEDIA** | CWE-214, CWE-319 | Secretos en `argv` (`--auth-password`, `--import-cookie`) y WebDAV remoto sin TLS | P2 |
| `SEC-17` | **MEDIA** | CWE-20, CWE-755 | Errores no controlados (`ValueError` 500, SQLite `OverflowError`), `_events_path` y MCP `null` | P2 |
| `SEC-18` | **MEDIA** | CWE-829, CWE-1395 | GitHub Actions sin commit SHA, `uv sync` sin `--frozen`, Ruff `S` desactivado y sin SCA | P2 |
| `SEC-19` | **BAJA** | CWE-208, CWE-613 | Logout solo local, `!=` no constante en `state` OIDC y dominio case-sensitive en browser | P2 |
| `SEC-20` | **BAJA** | CWE-200 | `extra="allow"` sin allow-list DTO en `Account`, `TrashItem`, `ShareLink` y `Label` | P2 |
| `SEC-21` | **BAJA** | CWE-400, CWE-20 | Caché de directorios WebDAV sin tope y `Destination` aceptado sin `Host` | P2 |
| `SEC-22` | **INFO** | CWE-693 | Cabeceras HTTP de endurecimiento faltantes en `GET /` de la Web Console | P2 |

---

## 2. Detalle Técnico de Hallazgos — Críticos

### SEC-01 — Stored DOM-based XSS generalizado en Local Web Console + CSP debilitada (`'unsafe-inline'`) + breakout de `BOOT`

- **Severidad:** Crítica | **CWE:** CWE-79 (XSS), CWE-693 (Protection Mechanism Failure)
- **Archivos afectados:**
  - `src/o2cloud/web_ui.py` (líneas 25–34, 455, 517–521, 567–580, 634–646, 658–666)
  - `src/o2cloud/web_api.py` (líneas 248–268)
- **Evidencia en el código:**
  - `web_ui.py:567–572` (`loadFiles`): inserta `item.name`, `item.id`, `item.mediatype` y `item.size` directamente en `tr.innerHTML` sin escape HTML.
  - `web_ui.py:579–580` (`file-inspector`): asigna `innerHTML = '<h2>Detalle por ID</h2><pre>' + JSON.stringify(item, null, 2) + '</pre>'`.
  - `web_ui.py:517–521` (`loadSession`): inserta `s.state`, `s.profile`, `s.base_url`, `s.account.username/email`, `s.next_action` en `innerHTML`.
  - `web_ui.py:634–639` (`loadJobs`): inserta `j.job_id`, `j.state`, `j.kind` en `innerHTML` e interpola `j.job_id` dentro de un manejador inline `onclick="showJob('${j.job_id}')"`.
  - `web_ui.py:645–646` (`showJob`), `658–659` (`loadShares`), `665–666` (`loadTrash`): vuelcan `JSON.stringify(res.data, null, 2)` en `innerHTML`.
  - `web_ui.py:25–34, 455`: `const BOOT = {boot};` usa `json.dumps(..., ensure_ascii=False)` sin escapar `</script>`, `<!--`, `\u2028` ni `\u2029`.
  - `web_api.py:262–265`: la cabecera `Content-Security-Policy` incluye `script-src 'unsafe-inline'` y omite `form-action 'self'`, `base-uri 'none'`, `object-src 'none'` y `frame-ancestors 'none'`.
- **Mecánica e impacto:**
  - Cualquier nombre de archivo/carpeta remota, archivo recibido en una carpeta compartida, descripción de share, entrada de papelera o metadato devuelto por SAPI que contenga marcado HTML/atributos de evento ejecuta JavaScript en el origen de la consola local al renderizarse.
  - Al coexistir `script-src 'unsafe-inline'` con `const BOOT` accesible en el scope del script, el código inyectado obtiene el token de capacidad `X-O2Cloud-Token` y puede ejecutar cualquier operación de la API v1: generar un enlace público sobre `/` (`POST /api/v1/shares`), vaciar la papelera de forma permanente (`POST /api/v1/trash/empty`), subir contenido (`POST /api/v1/items/upload`) o reemplazar las credenciales almacenadas en el llavero (`POST /api/v1/session/import`). Además, `form-action` no hereda de `default-src`, permitiendo exfiltración de resultados vía envío de formulario o navegación top-level.
- **Remediación requerida:**
  1. Eliminar **todos** los usos de `innerHTML` con datos dinámicos en `web_ui.py`. Construir nodos con `document.createElement()`, asignar texto exclusivamente con `textContent` / `setAttribute()` y registrar manejadores con `addEventListener()` (eliminar cualquier `onclick="..."`). Preservar todos los `id`, roles ARIA, `<th scope="col">`, landmarks y media queries exigidos por WCAG 2.2 AA y `tests/test_p2_web_and_desktop.py`.
  2. Extraer el JavaScript y CSS de la consola a rutas estáticas servidas por `LocalWebApp` (p. ej. `GET /assets/app.js` y `GET /assets/app.css` con `Cache-Control: no-store` y `X-Content-Type-Options: nosniff`) **o** generar un nonce criptográfico por respuesta (`secrets.token_urlsafe(16)`) aplicado a `<script nonce="...">` y `<style nonce="...">`.
  3. Eliminar `'unsafe-inline'` de `script-src` y endurecer la CSP a:
     `default-src 'none'; script-src 'self' 'nonce-<n>'; style-src 'self' 'nonce-<n>'; connect-src 'self'; img-src 'self'; form-action 'self'; base-uri 'none'; frame-ancestors 'none'; object-src 'none'` (o solo `'self'` si JS/CSS se sirven en rutas separadas).
  4. Serializar `BOOT` de forma segura contra ruptura de etiquetas (`<` → `\u003c`, `>` → `\u003e`, `&` → `\u0026`, `\u2028` → `\\u2028`, `\u2029` → `\\u2029`) dentro de `<script id="o2cloud-boot" type="application/json">` y leerlo vía `JSON.parse(document.getElementById("o2cloud-boot").textContent)`.
- **Criterios de aceptación y tests:**
  - Verificar que la CSP resultante NO contiene `'unsafe-inline'` en `script-src` e incluye `form-action 'self'`, `base-uri 'none'`, `frame-ancestors 'none'`, `object-src 'none'`.
  - Verificar que el código JS en `web_ui.py` no usa `.innerHTML` con datos dinámicos ni atributos `onclick=`.
  - Test de `render_web_console_html()` confirmando que caracteres `<`, `>`, `</script>` en `profile`/`version` quedan escapados en el bloque de arranque y en HTML, manteniendo intactos todos los checks WCAG existentes.

---

### SEC-02 — Ausencia de validación de cabecera `Host` (DNS Rebinding), exposición sin autenticar de `X-O2Cloud-Token` en `GET /` y WebDAV local sin autenticación ni sandbox

- **Severidad:** Crítica | **CWE:** CWE-350 (Reliance on Reverse DNS Resolution / DNS Rebinding), CWE-306 (Missing Authentication for Critical Function), CWE-79
- **Archivos afectados:**
  - `src/o2cloud/web_api.py` (líneas 175–282, 732–783)
  - `src/o2cloud/webdav.py` (líneas 282–427, 507–536, 779–886)
  - `src/o2cloud/commands/serve_cmd.py` (líneas 30–237)
- **Evidencia en el código:**
  - `web_api.py:248–268`: `GET /` devuelve el HTML con `session_token` embebido sin comprobar la cabecera `Host` ni exigir autenticación previa.
  - `web_api.py:196–207`: `_check_token()` solo verifica `Origin` si está presente y únicamente valida `parsed.hostname in ("127.0.0.1", "localhost", "::1")` sin verificar esquema (`http`) ni puerto exacto. En peticiones `GET` same-origin durante un ataque de DNS Rebinding, los navegadores omiten `Origin`, dejando expuestos todos los endpoints `GET /api/v1/*`.
  - `webdav.py:358–401`: en el modo por defecto (`o2cloud serve webdav`, sin `--auth-user` ni `--read-only`), todas las operaciones `PROPFIND`, `GET`, `PUT`, `DELETE`, `MKCOL`, `MOVE`, `COPY` se ejecutan sin autenticación y sin comprobar `Host`.
  - `webdav.py:507–521`: `GET` sirve archivos con su `Content-Type` (`text/html`, `image/svg+xml`, etc.) sin `X-Content-Type-Options: nosniff` ni `Content-Security-Policy: sandbox`.
  - `webdav.py:878–885`: `create_webdav_server()` no replica la guarda de no-loopback que solo existe en `serve_cmd.py:116–129`.
- **Mecánica e impacto:**
  1. **DNS Rebinding en `serve web` (puerto fijo 8765):** un dominio controlado por un atacante que re-resuelve a `127.0.0.1` lee `GET /`, extrae `session_token` y realiza llamadas `GET` (sin cabecera `Origin`) a `/api/v1/session`, `/api/v1/items`, `/api/v1/storage`, `/api/v1/shares`, `/api/v1/trash`, `/api/v1/jobs` y `/api/v1/doctor`, exfiltrando el inventario, perfil de usuario y enlaces compartidos.
  2. **DNS Rebinding en `serve webdav` (puerto fijo 8080):** un dominio re-resuelto a `127.0.0.1` obtiene acceso completo de lectura, escritura y borrado (`PROPFIND`/`GET`/`PUT`/`DELETE`/`MOVE`/`COPY`) sobre toda la nube del usuario.
  3. **XSS en WebDAV:** abrir cualquier archivo `.html` o `.svg` almacenado en la nube desde `http://127.0.0.1:8080/...` ejecuta JavaScript en el mismo origen que el servidor WebDAV sin autenticación.
- **Remediación requerida:**
  1. **Validación estricta de `Host` en `LocalWebApp` y `WebDavApp`:**
     - Guardar `bound_host` / `bound_port` (o un conjunto `allowed_hosts`) en `LocalWebApp` y `WebDavApp` (y actualizarlo en `create_web_server()` / `create_webdav_server()` tras conocer `server.server_port`, soportando puerto efímero `0`).
     - En `_WebHandler._dispatch` y `_RequestHandler._dispatch`, exigir presencia de cabecera `Host` en toda petición sobre socket. En `handle()`, rechazar cualquier `Host` presente cuyo hostname no esté en el conjunto permitido (y puerto coincidente cuando se conozca el puerto enlazado) con `403` o `421`.
  2. **Validación estricta de `Origin` y protección del token en `LocalWebApp`:**
     - En `_check_token()`, validar `Origin` contra esquema `http`, hostname loopback y puerto exacto (cuando se conozca). También rechazar `Sec-Fetch-Site: cross-site` si está presente.
     - En `serve web` (arranque HTTP real), soportar un flujo de arranque con código/token efímero de sesión (p. ej. `?boot=<one_time_code>` al abrir con `--open` o mostrado por `stderr` que canjea a cookie `HttpOnly; SameSite=Strict` + CSRF token) o exigir `Host` loopback exacto + `Fetch Metadata` (`Sec-Fetch-Site` no `cross-site`) para `GET /`.
  3. **Endurecimiento de `WebDavApp`:**
     - En respuestas `GET`/`HEAD` de archivos (`_do_get`), añadir siempre `X-Content-Type-Options: nosniff` y `Content-Security-Policy: default-src 'none'; sandbox`.
     - Mover la guarda de no-loopback (`not is_loopback and (not allow_remote or not auth_user or not auth_password)`) al propio `create_webdav_server()` además de `serve_cmd.py`.
- **Criterios de aceptación y tests:**
  - `LocalWebApp.handle("GET", "/", {"Host": "attacker.example:8765"})` → `403`/`421` (y no contiene `session_token`).
  - `LocalWebApp.handle("GET", "/api/v1/items", {"Host": "attacker.example:8765", "X-O2Cloud-Token": tok})` → `403`/`421`.
  - `LocalWebApp.handle("GET", "/api/v1/items", {"Origin": "http://127.0.0.1:9999", "X-O2Cloud-Token": tok})` (puerto distinto cuando `bound_port=8765`) → `403`.
  - `WebDavApp.handle("PROPFIND", "/", {"Host": "attacker.example:8080"})` → `403`/`421`.
  - `WebDavApp` respuesta `GET` sobre `.html`/`.svg` incluye `X-Content-Type-Options: nosniff` y `Content-Security-Policy` con `sandbox`.
  - `create_webdav_server(app, host="0.0.0.0")` sin `allow_remote=True` y auth lanza `UsageError`.

---

## 3. Detalle Técnico de Hallazgos — Altos

### SEC-03 — Controles de aislamiento por origen y cuenta (`P0-05`) desconectados en producción

- **Severidad:** Alta | **CWE:** CWE-287 (Improper Authentication), CWE-345 (Insufficient Verification of Data Authenticity)
- **Archivos afectados:**
  - `src/o2cloud/session.py` (líneas 85–120: `verify_session_scope` nunca llamada en `src/`)
  - `src/o2cloud/secrets.py` (líneas 80–121, 146–150)
  - `src/o2cloud/commands/_run.py` (línea 27)
  - `src/o2cloud/commands/auth_cmd.py` (líneas 88, 179)
  - `src/o2cloud/commands/doctor_cmd.py` (línea 345)
  - `src/o2cloud/sdk.py` (líneas 85, 162, 253, 271, 419–427)
  - `src/o2cloud/web_api.py` (líneas 190, 427, 569, 586)
  - `src/o2cloud/mcp_server.py` (líneas 776, 804, 1058, 1066)
  - `src/o2cloud/daemon.py` (línea 210), `src/o2cloud/desktop.py` (línea 107)
  - `src/o2cloud/commands/files_cmd.py` (líneas 109, 656, 739, 821), `index_cmd.py` (líneas 43, 65, 86, 121, 133, 162, 189, 211), `tui_cmd.py` (línea 108)
  - `src/o2cloud/sync.py` (líneas 94–117, 903, 938, 991–1003, 1316, 1364, 1441–1445)
- **Evidencia en el código:**
  - Búsqueda en `src/` confirma **0 llamadas** de producción a `verify_session_scope()`.
  - El 100 % de las instanciaciones de `SecretStore` en producción omiten `origin` y `account_id`, almacenando y leyendo siempre la clave legacy `o2cloud:<profile>`.
  - Incluso cuando se instancia `SecretStore(profile, origin=...)`, `SecretStore.get()` (líneas 108–110) cae silenciosamente a `keyring.get_password(service_name(self.profile), key)` sin verificar que la sesión heredada pertenezca al mismo origen.
  - `logout` (`auth_cmd.py:179`) solo llama a `SecretStore(state.profile).clear()`, sin eliminar claves scoped por origen/cuenta.
  - El 100 % de las instanciaciones de `MetadataIndex` en producción omiten `base_url` y `account_id`, desactivando de facto `_verify_origin_scope()` en lecturas.
  - `SyncEngine.run()` / `plan()` llaman a `manifest_path()` sin `base_url`/`account_id` y nunca escriben ni verifican `manifest.account_id`.
- **Impacto:**
  - Modificar `base_url` (vía `config set base_url` o `O2CLOUD_BASE_URL`) bajo el mismo perfil provoca el reenvío silencioso de `JSESSIONID` y `validationKey` al nuevo origen.
  - Cambiar de cuenta O2 bajo el mismo `base_url` reutiliza el índice SQLite y el manifiesto de `sync` de la cuenta anterior, con riesgo de borrado masivo de archivos si se ejecuta `sync --delete`.
- **Remediación requerida:**
  1. Crear una factoría única (p. ej. `build_secret_store(profile, config)` y `build_metadata_index(profile, config)`) que siempre pase `origin=config.base_url` / `base_url=config.base_url` y el `account_id` de `load_session(profile)` cuando exista.
  2. Invocar `verify_session_scope(load_session(profile), expected_base_url=config.base_url)` en `build_service()`, `O2CloudClient.__init__()`, `LocalWebApp`, `UserDaemon._make_service()` y `DesktopController._make_service()` siempre que no haya credenciales inyectadas exclusivamente por entorno (`not store.is_env_injected`).
  3. En `SecretStore.get()` (líneas 108–110): solo permitir el fallback a `service_name(self.profile)` cuando `session.json` no exista o confirme `meta.base_url == self.origin` (nunca cruzar orígenes distintos).
  4. En `logout` (`auth_cmd.py:179`): limpiar tanto `SecretStore(state.profile, origin=state.config.base_url)` (y con `account_id` si existe en `session.json`) como el servicio legacy `SecretStore(state.profile)`.
  5. En `SyncEngine`: propagar `base_url=self.service.config.base_url` y `account_id` (desde `load_session(self.profile)` si disponible) al manifiesto, verificar tanto `manifest.base_url` como `manifest.account_id` en `_validate_local_root()`, y registrar `manifest.account_id` en `run()`.
- **Criterios de aceptación y tests:**
  - Guardar sesión para `https://cloud.o2online.es` en perfil `default`, cambiar `O2CLOUD_BASE_URL=https://other.example.test`, ejecutar `o2cloud ls / --json` → debe fallar con `AuthError` (exit `2`) sin realizar ninguna petición HTTP ni enviar cookies al segundo origen.
  - Ejecutar `o2cloud index status` o `o2cloud ls / --cache` tras cambiar `base_url` en el mismo perfil → debe fallar con `ConflictError` (exit `4`).
  - `o2cloud logout` elimina tanto la entrada scoped por origen como la legacy.
  - `SyncEngine` rechaza un manifiesto cuyo `account_id` difiere del `account_id` activo en sesión.

---

### SEC-04 — Inyección de código en Autostart (VBScript / systemd / plist XML), Inyección TOML y Path Traversal por `--profile` no normalizado

- **Severidad:** Alta | **CWE:** CWE-78 (OS Command Injection), CWE-94 (Code Injection), CWE-22 (Path Traversal)
- **Archivos afectados:**
  - `src/o2cloud/commands/_options.py` (líneas 29–47) y `src/o2cloud/state.py` (líneas 25–46)
  - `src/o2cloud/daemon.py` (líneas 41–58, 188, 525–617)
  - `src/o2cloud/commands/daemon_cmd.py` (líneas 83–94, 127–135, 207–213)
  - `src/o2cloud/config.py` (líneas 53–55, 159–182, 200–261) y `src/o2cloud/commands/config_cmd.py` (líneas 29–91)
  - `src/o2cloud/index.py` (línea 150), `src/o2cloud/jobs.py` (líneas 289, 623), `src/o2cloud/web_api.py` (línea 188), `src/o2cloud/mcp_server.py` (línea 590)
- **Evidencia en el código:**
  - `resolve_state()` guarda `profile` sin llamar a `normalize_profile()`. La validación solo ocurre al acceder a la propiedad perezosa `state.config`.
  - `config.py:53–55`: `state_dir(profile)` devuelve `state_root() / profile` sin validar `profile`.
  - `config.py:165, 178`: `_dump_toml()` escribe `[profiles.{profile}]` sin validar `profile` y `_toml_scalar()` solo escapa `\` y `"`, omitiendo `\n`, `\r` y caracteres de control.
  - `daemon.py:525–590` (`generate_autostart_descriptor`):
    - **Windows (L556–560):** interpola `exe` y `profile` directamente dentro de código VBScript (`WshShell.Run """{exe}"" daemon start --profile {profile}", 0, False`) y usa `profile` en `filename = f"o2cloud-daemon-{profile}.vbs"`.
    - **Linux (L574–584):** interpola `exe` y `profile` sin escapar/entrecomillar en la unidad `systemd` (`ExecStart=...`) y en `filename`.
    - **macOS (L534–549):** interpola `label`, `exe` y `profile` sin escape XML en `.plist` y en `filename`.
    - **Binario relativo (L533):** `exe = executable or "o2cloud"` queda expuesto a resolución insegura de `PATH`/CWD al arrancar el servicio.
- **Mecánica e impacto:**
  - Un valor de `--profile` no validado en comandos offline (`config set`, `daemon autostart`, `daemon status`, `index clear`, `jobs *`, `sync --status/--reset-baseline`) permite escapar de `state_root()` o `default_dir` mediante `../`, inyectar secciones `[profiles.default]` en `config.toml` (alterando `base_url` de `default`), o inyectar código VBScript / directivas `systemd` / XML en descriptores de inicio automático.
  - Un `executable` con comillas, saltos de línea o espacios (común en Windows: `C:\Program Files\...`) rompe o permite inyección en los descriptores autostart.
- **Remediación requerida:**
  1. Llamar a `normalize_profile(profile)` en:
     - `resolve_state()` (emitiendo `emit_fail` / `UsageError` de forma limpia si falla),
     - `config.state_dir()`, `config.set_value()`, `config.unset_value()`, `config.get_value()`,
     - `UserDaemon.__post_init__()`, `generate_autostart_descriptor()`, `set_autostart_enabled()`,
     - `MetadataIndex.__init__()`, `JobStore.__init__()`, `PlanStore.__init__()`, `LocalWebApp.__init__()`, `McpServer.__init__()`.
  2. En `config.py:_toml_scalar()`: escapar `\b`, `\t`, `\n`, `\f`, `\r` y caracteres de control `< 0x20` (`\uXXXX`), y rechazar `nan`/`inf` si aplica.
  3. En `daemon.py:generate_autostart_descriptor()`:
     - Validar `profile = normalize_profile(profile)`.
     - Resolver `exe` con `shutil.which("o2cloud")` si `executable is None` (con fallback a `sys.executable` + `-m o2cloud` si no se encuentra), y rechazar `\r`, `\n`, `\x00` o `"` en `exe`.
     - **macOS:** generar el plist con `plistlib.dumps(...)` de la stdlib (nunca concatenación XML manual).
     - **Linux (systemd):** entrecomillar `exe` conforme a systemd (`ExecStart="/abs/path/o2cloud" daemon start --profile <norm_profile>`) escapando `\` y `"`.
     - **Windows:** validar estrictamente `exe` (sin `"`, `\r`, `\n`, `&`, `|`, `%`, `;`) y escapar adecuadamente (duplicar `"` en VBScript y usar ruta absoluta) o generar un acceso directo/comando validado. Verificar que `target.resolve().parent == base_dir.resolve()` antes de escribir/borrar en `set_autostart_enabled()`.
- **Criterios de aceptación y tests:**
  - Todos los comandos offline (`config set/get/unset`, `daemon status/autostart`, `index status/clear`, `jobs list`, `sync --status`) rechazan `--profile "../evil"` y `--profile "a]\n[profiles.default"` con exit `1` (`UsageError`).
  - `config.set_value("default", "user_agent", "foo\nbase_url = \"http://evil\"")` produce un `config.toml` sintácticamente válido que `tomllib.load` lee como un único valor `user_agent` sin alterar `base_url`.
  - `generate_autostart_descriptor()` rechaza `profile` inválido y `executable` con `\n` o `"`, y genera plist válido parseable con `plistlib.loads()`.

---

### SEC-05 — SSRF, redirecciones sin restricciones y degradación HTTPS→HTTP en `SapiClient` y `browser_login`

- **Severidad:** Alta | **CWE:** CWE-918 (SSRF), CWE-601 (Open Redirect), CWE-319 (Cleartext Transmission)
- **Archivos afectados:**
  - `src/o2cloud/api/client.py` (líneas 311–312, 406–415, 648–652, 689, 726, 758, 796, 859, 999)
  - `src/o2cloud/config.py` (líneas 76–99)
  - `src/o2cloud/auth/browser.py` (líneas 122–135)
- **Evidencia en el código:**
  - `client.py:648–652`: `_resolve_download_url(url)` retorna sin validar cualquier URL absoluta (p. ej. `http://169.254.169.254/...`, `http://127.0.0.1:8765/...`, `https://attacker.example/...`) proveniente del campo `detail.url` de SAPI.
  - `client.py:689, 726, 758, 796, 859, 999`: todas las operaciones de descarga usan `follow_redirects=True` sin validar el esquema ni el host de destino de las respuestas `3xx`.
  - `client.py:406–415`: `client.cookies.set(name, value, domain=domain)` no establece el flag `secure=True`, ni `SapiClient`/`AppConfig` prohíben `http://` en `base_url` / `upload_base_url`.
  - `browser.py:135`: `session.goto(config.base_url.rstrip("/") + "/login")` no valida que el esquema sea `https`.
- **Mecánica e impacto:**
  - Una respuesta SAPI manipulada (o un endpoint comprometido/MITM) puede devolver una `detail.url` o `302 Location` apuntando a servicios internos (`127.0.0.1`, metadata endpoints cloud, intranet), convirtiendo a `o2cloud` (y especialmente a `o2cloud_read_text` en MCP o WebDAV `GET`) en un proxy SSRF.
  - Una redirección `302` a `http://cloud.o2online.es/...` o una configuración `http://` transmite `JSESSIONID` y `validationKey` en texto claro.
- **Remediación requerida:**
  1. Validar en `AppConfig` / `SapiClient.__init__()` y `browser_login()` que `base_url`, `upload_base_url`, `oidc_authorize_base` y `oidc_redirect_uri` usen esquema `https://` (rechazando `http://`, `file://`, `javascript:`, etc., con un parámetro explícito solo para tests locales si se necesita).
  2. Marcar las cookies de sesión en `_apply_session_cookies()` con `secure=True` (via `http.cookiejar.Cookie` o cuando `base_url` es `https://`).
  3. Crear un validador `_validate_download_url(url: str) -> str`:
     - Exigir esquema `https`.
     - Restringir el host al hostname de `config.base_url` (o su dominio registrable padre, p. ej. `*.o2online.es`, configurable vía allow-list explícita).
     - Rechazar direcciones IP literales privadas/loopback/link-local/reservadas (`ipaddress.ip_address(...).is_private | is_loopback | is_link_local | is_reserved`).
  4. Desactivar `follow_redirects=True` en las descargas y seguir redirecciones manualmente (máx. 3 saltos) aplicando `_validate_download_url()` a cada `Location` antes de abrir la siguiente conexión y sin adjuntar cookies de sesión si cambia el host.
- **Criterios de aceptación y tests:**
  - `SapiClient` rechaza `base_url="http://cloud.o2online.es"` y `detail.url="http://127.0.0.1:8765/..."` o `"https://evil.example/file"` con `UsageError`/`NetworkError` antes de abrir conexión.
  - Una respuesta `302 Location: http://cloud.o2online.es/leak` o `302 Location: http://169.254.169.254/...` durante descarga es bloqueada.
  - `browser_login` rechaza `base_url` no-HTTPS (p. ej. `file:///etc/passwd`).

---

### SEC-06 — Secuestro de directorio predecible `/tmp/o2cloud-<uid>` y race condition de permisos en Unix Socket IPC

- **Severidad:** Alta | **CWE:** CWE-377 (Insecure Temporary File), CWE-362 (TOCTOU Race Condition), CWE-59 (Improper Link Resolution)
- **Archivos afectados:**
  - `src/o2cloud/daemon.py` (líneas 49–58, 250–279, 484–511)
- **Evidencia en el código:**
  - `daemon.py:54–57, 254–267`: ante rutas >96 bytes, crea `Path(tempfile.gettempdir()) / f"o2cloud-{uid}" / f"{digest}.sock"`. Ejecuta `mkdir(exist_ok=True)` sin verificar propietario ni symlink, silencia `chmod(0o700)` con `contextlib.suppress(OSError)`, ejecuta `sock_path.unlink()` sin verificar tipo/propiedad, y llama a `srv.bind()` antes de `os.chmod(sock_path, 0o600)`.
- **Mecánica e impacto:**
  - En hosts POSIX multiusuario con `/tmp` compartido (`1777`), un usuario local puede pre-crear `/tmp/o2cloud-<victim_uid>` bajo su propiedad. El demonio de la víctima no detecta la propiedad ajena, enlaza allí su socket y el atacante puede reemplazar el socket por uno propio para capturar el `ipc_token` cuando la víctima ejecute `o2cloud daemon status/pause/stop` (`send_daemon_ipc`), o inducir un `unlink()` arbitrario vía symlink.
- **Remediación requerida:**
  1. En `daemon_socket_path()`: priorizar `os.environ.get("XDG_RUNTIME_DIR")` (Linux, ya `0700` por usuario) antes de recurrir a `tempfile.gettempdir()`.
  2. Crear una función `_ensure_private_dir(path: Path)` que:
     - cree el directorio con `os.makedirs(path, mode=0o700, exist_ok=True)`,
     - inspeccione con `os.lstat(path)` que es un directorio real (NO symlink: `stat.S_ISDIR(st.st_mode)`), que `st.st_uid == os.getuid()` y que no tiene permisos de grupo/otros (`(st.st_mode & 0o077) == 0`; si los tiene, `os.chmod(path, 0o700)` sin `suppress` y re-verificar), lanzando `O2CloudError` si falla cualquier comprobación.
  3. Antes de `unlink()` en `sock_path`, verificar con `os.lstat(sock_path)` que es `S_ISSOCK` y propiedad del usuario actual.
  4. En `srv.bind()`, reducir la ventana TOCTOU asegurando que el directorio padre es `0700` verificado y aplicando `os.chmod(sock_path, 0o600)` inmediatamente (o `umask(0o077)` bajo lock). En `send_daemon_ipc()`, comprobar con `os.lstat(socket_path)` que el socket pertenece al UID actual antes de enviar `ipc_token`.
- **Criterios de aceptación y tests:**
  - Test POSIX verificando que `_ensure_private_dir` rechaza un directorio que es symlink o tiene permisos `0o755` no corregibles / UID ajeno.
  - Test verificando que `sock_path` nunca desvincula un archivo regular ni un symlink previo.

---

### SEC-07 — Fallos de diseño en `logging.redact()` y rutas de error sin redactar

- **Severidad:** Alta | **CWE:** CWE-532 (Insertion of Sensitive Information into Log File), CWE-200 (Exposure of Sensitive Information)
- **Archivos afectados:**
  - `src/o2cloud/logging.py` (líneas 22–62)
  - `src/o2cloud/errors.py` (líneas 50–80)
  - `src/o2cloud/output.py` (líneas 100–125, 246–252)
  - `src/o2cloud/api/client.py` (líneas 521, 634, 692, 737, 777, 811, 894, 1095)
  - `src/o2cloud/web_api.py` (líneas 347, 356, 509–521), `webdav.py` (líneas 449–462), `mcp_server.py` (líneas 708, 755), `daemon.py` (líneas 320, 465, 472), `desktop.py` (líneas 140–142), `sync.py` (línea 1682), `tui.py` (línea 386), `jobs.py` (líneas 482, 486)
- **Evidencia en el código:**
  - `logging.py:22–28`: `_SECRET_KEY_RE` falla ante:
    - Valores entrecomillados (`password="miClave"`, `token='abc'`).
    - Pares JSON (`{"token": "miToken", "cookie": "...", "password": "pw"}`).
    - Cabeceras `Authorization: Basic <base64>` (solo redacta `Basic`, deja intacto `<base64>`).
    - Parámetro firmado de descarga `k=<signature>` en URLs `/sapi/download/file?action=get&k=...`.
    - Múltiples pares en `Cookie:` / `Set-Cookie:` fuera de los nombres explícitamente listados.
  - `logging.py:59–61`: `RedactingFilter._scrub()` solo redacta `isinstance(value, str)`, ignorando objetos `Exception`, `httpx.URL` o `dict` en `record.args`, y no redacta `record.exc_info`/`exc_text`.
  - `errors.py:70–80`: `_redact_detail()` no redacta valores cuya clave de diccionario es sensible (`{"token": "rawvalue"}` queda intacto).
  - `output.py:250`: `emit_error()` en modo humano escribe `error.message` sin `redact()`.
  - `output.py:100–125`: `BatchItem.failed()` / `to_dict()` nunca pasan `message` ni `detail` por `redact()`.
  - `client.py`: al envolver `httpx.TransportError` (`f"transport error...: {exc}"`), el texto de excepción de `httpx` puede contener `?validationkey=` o `?k=`, que se propaga sin redactar hacia `output.py` (humano/batch), Web API, WebDAV, Daemon, Jobs y TUI.
- **Remediación requerida:**
  1. Reescribir `redact()` en `src/o2cloud/logging.py` para cubrir:
     - Claves sensibles opcionalmente entrecomilladas (`["']?\b(authorization|cookie|set-cookie|token|access_token|refresh_token|id_token|password|passwd|pwd|secret|validationkey|api[_-]?key|jsessionid|x-o2cloud-token|ipc_token)\b["']?\s*[:=]\s*["']?`), preservando comillas de apertura/cierre y redactando el valor completo.
     - Esquemas `Authorization` completos (`Basic`, `Bearer`, `OAuth`, `Digest`): redactar toda la credencial tras el esquema.
     - Cabeceras `Cookie:` / `Set-Cookie:` completas hasta fin de línea (`\r\n`).
     - Parámetros de query firmados `([?&]k=)([^&\s"'<>]+)` → `\1***REDACTED***`.
  2. En `RedactingFilter.filter()`: formatear el mensaje completo (`record.msg = redact(record.getMessage()); record.args = None`) y, si existe `record.exc_info`, redactar el texto de excepción (`record.exc_text = redact(...)`).
  3. En `errors.py`:
     - En `_redact_detail()`, si una clave de `dict` coincide con un conjunto sensible (`token`, `cookie`, `password`, `secret`, `authorization`, `validationkey`, `ipc_token`, `k`), reemplazar su valor directamente por `***REDACTED***`.
     - Redactar `self.message` (o exponer `redacted_message`) y aplicarlo en `O2CloudError.__init__` o centralizadamente en `emit_error()`, `BatchItem.failed()`, `BatchItem.to_dict()`, `web_api.py`, `webdav.py`, `mcp_server.py`, `daemon.py`, `desktop.py`, `sync.py`, `tui.py` y `jobs.py`.
- **Criterios de aceptación y tests:**
  - Tests unitarios para `redact()` verificando redacción en: `password="s3cr3t"`, `{"token": "abc123", "password": "pw"}`, `Authorization: Basic dXNlcjpwYXNz`, `Cookie: AWSALB=xyz; JSESSIONID=123; custom=456`, `https://cloud.o2online.es/sapi/download/file?action=get&k=SIGNED_SECRET&node=1`.
  - Test de `RedactingFilter` con `logger.error("fail: %s", ValueError("k=SECRET"))` y `exc_info=True`.
  - Tests verificando que `emit_error(..., json_mode=False)`, `BatchItem.failed(...).to_dict()` y `_redact_detail({"token": "raw_secret"})` redactan el secreto.

---

### SEC-08 — DoS pre-autenticación en WebDAV, OOM en `read_text` (MCP/SDK) y falta de timeouts/límites de concurrencia

- **Severidad:** Alta | **CWE:** CWE-400 (Uncontrolled Resource Consumption), CWE-770 (Allocation of Resources Without Limits)
- **Archivos afectados:**
  - `src/o2cloud/webdav.py` (líneas 166–185, 250–258, 626–628, 782–885)
  - `src/o2cloud/mcp_server.py` (líneas 990–1012, 1182)
  - `src/o2cloud/sdk.py` (líneas 294–312)
  - `src/o2cloud/web_api.py` (líneas 732–783)
  - `src/o2cloud/daemon.py` (líneas 305–333)
- **Evidencia en el código:**
  - `webdav.py:788–832`: en `_RequestHandler._dispatch()`, el límite `max_body_bytes` solo se aplica a `verb == "PUT"`. Para `PROPFIND`, `OPTIONS`, `DELETE`, etc., `self.rfile.read(content_len)` lee sin cota superior. Además, `_check_auth()` se ejecuta **después** de haber leído/spooled el cuerpo completo (y antes de `_transfer_sem`).
  - `webdav.py:174, 250–258`: `_parse_propfind_body()` no acota el tamaño XML ni el número de propiedades solicitadas (amplificación $O(\text{props} \times \text{entries})$).
  - `webdav.py:626–628`: `Range` sin `Content-Length` hace `b"".join(up_chunks)` (hasta 4 GiB en RAM).
  - `mcp_server.py:999–1002` y `sdk.py:307–312`: `o2cloud_read_text` / `O2CloudClient.read_text` descargan el archivo completo en `io.BytesIO()` antes de cortar `raw[:max_bytes]`.
  - `web_api.py:735–782`, `webdav.py:782–885`, `daemon.py:305–333`: sin `settimeout()` en sockets entrantes; `ThreadingHTTPServer` sin cota de hilos; `mcp_server.py:1182` lee líneas sin límite de tamaño.
- **Remediación requerida:**
  1. En `webdav.py:_RequestHandler._dispatch()`:
     - Validar `_check_auth()` (y `Host`) **antes** de leer cualquier byte del cuerpo.
     - Aplicar un límite pequeño (p. ej. `MAX_PROPFIND_BODY_BYTES = 64 * 1024`) a todos los métodos distintos de `PUT`, devolviendo `413` inmediatamente si `content_len` lo supera.
     - Adquirir el semáforo de concurrencia antes de volcar cuerpos `PUT` a disco (o transmitir directamente sin doble copia en disco).
     - Limitar el número máximo de propiedades en `<D:prop>` (p. ej. 64) y acotar el fallback de `Range` sin `Content-Length` (p. ej. `max_body_bytes` o devolver `501`/`200` streaming).
  2. En `mcp_server.py` (`o2cloud_read_text`) y `sdk.py` (`read_text`): usar `svc._client.open_download_stream(url, range_header=f"bytes=0-{max_bytes}")` leyendo chunk a chunk y deteniendo la lectura al acumular `max_bytes + 1` bytes (nunca descargar el archivo completo en RAM).
  3. Configurar `request.settimeout(30.0)` en `_WebHandler.setup()` y `_RequestHandler.setup()`, `conn.settimeout(5.0)` en `UserDaemon._handle_ipc_connection()`, limitar hilos concurrentes en servidores HTTP (semáforo o `ThreadPoolExecutor` acotado), y acotar el tamaño máximo de línea JSON-RPC en `McpServer.serve_stdio()` (p. ej. 1 MiB con `readline(MAX_LINE_BYTES + 1)`).
- **Criterios de aceptación y tests:**
  - `PROPFIND` con `Content-Length > 64 KiB` o `PUT` sin credenciales válidas es rechazado (`401`/`413`) sin leer ni volcar el cuerpo.
  - `o2cloud_read_text` y `O2CloudClient.read_text` sobre un stream de 10 MiB con `max_bytes=128` leen únicamente ~129 bytes / envían `Range: bytes=0-128` sin consumir memoria proporcional al archivo total.
  - `PROPFIND` con >64 propiedades devuelve `400`.

---

### SEC-09 — Brechas de privilegios y bypass de `--allow-local-root` en MCP y `O2CloudService`

- **Severidad:** Alta | **CWE:** CWE-269 (Improper Privilege Management), CWE-22, CWE-59
- **Archivos afectados:**
  - `src/o2cloud/mcp_server.py` (líneas 279–284, 449–460, 593–632, 729–739, 988–989, 1151–1155)
  - `src/o2cloud/commands/mcp_cmd.py` (líneas 15–50)
  - `src/o2cloud/service.py` (líneas 1623–1643, 2290–2295)
  - `src/o2cloud/sync.py` (líneas 1538–1545, 1615–1652)
- **Evidencia en el código:**
  - `mcp_server.py:593–600`: en `o2cloud mcp` por defecto, `allowed_local_roots=None` y `allow_local_read=True`, permitiendo que `o2cloud_verify`, `o2cloud_sync_plan` y `o2cloud_sync_status` accedan a cualquier ruta del disco local.
  - `mcp_cmd.py:15–50`: no expone `--allow-share`, `--allow-local-read`, `--allow-local-write` ni `--allow-signed-urls`; `--allow-write` activa automáticamente `o2cloud_share_create` (exposición pública en internet). `o2cloud_url` está activa en modo solo lectura exponiendo URLs bearer auto-autenticadas (`k=`). `o2cloud_rm` permite `permanent: true` sin confirmación explícita (`confirm: true`).
  - `service.py:2290–2295`: `verify()` usa `local.rglob("*")` + `path.is_file()` + `file_sha256()` **siguiendo symlinks** fuera de `local` (bypasseando `--allow-local-root`).
  - `service.py:1623–1643`: `_download_dir()` hace `target_root = local_dest / folder_name` y `target_root.mkdir()` sin verificar `target_root.resolve().is_relative_to(local_dest.resolve())`, escapando si existe un symlink previo.
  - `sync.py:1538, 1617`: `SyncEngine._apply()` no comprueba `classify_local_entry() == "file"` antes de subir o borrar localmente (TOCTOU symlink).
- **Remediación requerida:**
  1. En `mcp_cmd.py` / `McpServer`:
     - Exponer flags explícitos `--allow-share` (default `False`), `--allow-signed-urls` (default `False` para `o2cloud_url` — nota: revisar y ajustar tests de MCP que asuman `o2cloud_url` por defecto, o documentar la separación explícita), `--allow-local-read` y `--allow-local-write`.
     - Por defecto en CLI `o2cloud mcp`, si no se pasa `--allow-local-root`, deshabilitar herramientas con acceso al sistema de archivos local (`o2cloud_verify`, `o2cloud_sync_status`, `o2cloud_sync_plan`, `o2cloud_upload`, `o2cloud_download`) o exigir `--allow-local-root` explícito.
     - Exigir `confirm: true` en `o2cloud_rm` cuando `permanent=True` (igual que `o2cloud_trash_empty`).
     - Corregir el mensaje de error en `mcp_server.py:730` para indicar el flag real faltante según `tool_name`.
  2. En `service.py:verify()`: sustituir `local.rglob("*")` por recorrido explícito usando `classify_local_entry(p)` (omitiendo `symlink`, `reparse_point`, `special`), igual que `_prepare_upload_dir` y `_scan_local`.
  3. En `service.py:_download_dir()`: verificar `classify_local_entry(target_root) != "symlink"` y `target_root.resolve().is_relative_to(local_dest.resolve())` **antes** de `target_root.mkdir()`.
  4. En `sync.py:_apply()`: en `upload` y `delete_local`, comprobar `classify_local_entry(raw_target) == "file"` y que el archivo real (sin seguir symlinks) está dentro de `local_root.resolve()`.
- **Criterios de aceptación y tests:**
  - Symlink dentro de `allowed_dir` apuntando a un archivo externo es ignorado por `svc.verify()`, `svc.upload()`, `SyncEngine._apply()` y no puede ser leído ni sobrescrito por `_download_dir()`.
  - `o2cloud_rm` con `permanent=True` sin `confirm=True` devuelve error `UsageError`.
  - `McpServer(..., allow_write=True)` sin `allow_share=True` bloquea `o2cloud_share_create`.

---

### SEC-10 — Validación incompleta de nombres locales en `_download_one`, Web API `upload`, WebDAV `PUT`, `_stream_resumable` y `normalize_remote`

- **Severidad:** Alta | **CWE:** CWE-22, CWE-73, CWE-59
- **Archivos afectados:**
  - `src/o2cloud/paths.py` (líneas 23–35)
  - `src/o2cloud/service.py` (líneas 1919–1931)
  - `src/o2cloud/web_api.py` (líneas 534–549)
  - `src/o2cloud/webdav.py` (líneas 703–724)
  - `src/o2cloud/sync.py` (líneas 1577–1586)
  - `src/o2cloud/api/client.py` (líneas 207–210, 916–918, 1061)
- **Evidencia en el código:**
  - `paths.py:34`: `posixpath.normpath("//foo/bar")` devuelve `"//foo/bar"` (estándar POSIX), rompiendo el invariante de barra única inicial y exponiendo rutas UNC en Windows si llegan a `Path`.
  - `service.py:1919–1931` (`_download_one`), `web_api.py:534–549` (`POST /api/v1/items/upload`), `webdav.py:703–724` (`PUT`) y `sync.py:1577–1586` (`download`) no pasan los componentes por `validate_local_component()` / `preflight_local_path()`, permitiendo nombres reservados de Windows (`CON`, `NUL`, `AUX`), Alternate Data Streams (`file.txt:ads`), rutas relativas a unidad en Windows (`D:evil.txt`), `..` o `\x00`.
  - `client.py:207–210, 916–918, 1061`: `_stream_resumable()` escribe en `.{dest.name}.o2cloud.part` y `.meta.json.tmp` sin comprobar si son symlinks ni usar `O_NOFOLLOW` / `mkstemp`.
- **Remediación requerida:**
  1. En `paths.py:normalize_remote()`: colapsar barras iniciales múltiples (`if collapsed.startswith("//"): collapsed = "/" + collapsed.lstrip("/")`).
  2. Pasar el nombre/ruta local por `preflight_local_path()` / `validate_local_component()` en `_download_one()`, `POST /api/v1/items/upload`, WebDAV `_do_put()` y `SyncEngine._apply("download")`, rechazando `..`, `.`, `\x00`, `:`, nombres reservados y escape del directorio temporal/destino.
  3. En `client.py`: usar `tempfile.mkstemp()` en `_write_part_meta()`; en `_stream_resumable()`, rechazar si `part_path.is_symlink()` o `meta_path.is_symlink()`, y abrir `part_path` con `os.O_NOFOLLOW` en POSIX (`os.open(..., os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW, 0o600)`).
- **Criterios de aceptación y tests:**
  - `normalize_remote("//host/share/file")` y `normalize_remote("\\\\host\\share\\file")` devuelven `"/host/share/file"`.
  - `POST /api/v1/items/upload` y WebDAV `PUT` rechazan `".."`, `"."`, `"a\x00b"`, `"C:evil.txt"` y `"CON.txt"` con `400`.
  - `_stream_resumable()` rechaza escribir sobre un `.o2cloud.part` que sea symlink.

---

### SEC-11 — Inyección de cabeceras HTTP (Response Splitting) en `WebDavApp` y entrada de cookies con CRLF

- **Severidad:** Alta | **CWE:** CWE-113 (HTTP Response Splitting), CWE-74
- **Archivos afectados:**
  - `src/o2cloud/webdav.py` (líneas 507–520, 585–588, 836–837)
  - `src/o2cloud/web_api.py` (líneas 752–753)
  - `src/o2cloud/auth/oidc.py` (líneas 167–194)
- **Evidencia en el código:**
  - `http.server.BaseHTTPRequestHandler.send_header()` no prohíbe `\r` ni `\n` en valores de cabecera. `webdav.py` envía `item.contenttype`, `item.etag` (de SAPI no confiable) y cabeceras upstream sin saneado.
  - `extract_cookie_header()` no valida ausencia de `\r`/`\n` en cadenas sin prefijo `Cookie:`.
- **Remediación requerida:**
  1. Crear una función `_sanitize_header_value(val: str) -> str` (o rechazar con error si contiene `\r`, `\n`, `\x00`) y aplicarla a toda cabecera emitida en `webdav.py` y `web_api.py`.
  2. En `oidc.py:extract_cookie_header()`: rechazar cualquier valor resultante que contenga `\r`, `\n` o `\x00` lanzando `AuthError`.
- **Criterios de aceptación y tests:**
  - Un `MediaItem` con `contenttype="text/plain\r\nSet-Cookie: evil=1"` o `etag='abc"\r\nX-Injected: 1'` no inyecta cabeceras adicionales en la respuesta HTTP de WebDAV.
  - `extract_cookie_header("JSESSIONID=a; validationKey=<32hex>\r\nX-Evil: 1")` lanza `AuthError`.

---

## 4. Detalle Técnico de Hallazgos — Medios

### SEC-12 — Permisos laxos en archivos de estado (`sync`, `config.toml`, creación inicial de `index.db`)
- **Severidad:** Media | **CWE:** CWE-732
- **Ubicaciones:** `src/o2cloud/sync.py` (líneas 251, 658, 767–769, 804–814, 1638), `src/o2cloud/config.py` (líneas 230–231, 260), `src/o2cloud/index.py` (líneas 174–183).
- **Remediación:** Crear un módulo/helper compartido de escritura atómica privada (`0700` en directorios padres antes de escribir, `mkstemp` con `0600` + `fsync` + `os.replace`, `os.open(..., 0o600)` para journals append-only, y `chmod(0o700)` en `sync/trash/` y `config_dir()`). En `index.py`, pre-crear el archivo con `os.open(path, os.O_CREAT | os.O_RDWR, 0o600)` antes de `sqlite3.connect()`.
- **Tests:** Verificar modo `0o700` en directorios y `0o600` en manifiestos, journals, `config.toml` y `index.db` en POSIX.

### SEC-13 — ReDoS en `_compile_glob()` de `sync.py`
- **Severidad:** Media | **CWE:** CWE-1333
- **Ubicaciones:** `src/o2cloud/sync.py` (líneas 837–863).
- **Remediación:** Colapsar secuencias repetidas de `*` y `**/` antes de compilar, limitar la longitud y cantidad máxima de patrones (p. ej. 256 chars / 500 patrones) y reemplazar la regex backtracking por matching iterativo de segmentos (o `pathspec` / DP lineal) garantizando complejidad $O(N \cdot M)$.
- **Tests:** Test de rendimiento verificando que un patrón adversario tipo `**/**/**/**/**/a*a*a*a*a*a*b` frente a una ruta larga completa en < 50 ms.

### SEC-14 — Ejecución de archivos en `open_local_folder()`, sobrescritura en `login --verify` (browser) y `/api/v1/session/import` en modo `--read-only`
- **Severidad:** Media | **CWE:** CWE-78, CWE-428, CWE-284
- **Ubicaciones:** `src/o2cloud/desktop.py` (líneas 82–90, 302–314), `src/o2cloud/commands/auth_cmd.py` (líneas 130–147), `src/o2cloud/web_api.py` (líneas 283–287, 362–413).
- **Remediación:**
  1. En `desktop.py`: validar `classify_local_entry(target) == "dir"` antes de invocar `open`/`explorer`/`xdg-open` y pasar `--` (`["open", "--", target]`, `["xdg-open", "--", target]`).
  2. En `auth_cmd.py:130–147`: cuando `verify=True` en login por navegador, obtener las cookies mediante `browser.browser_login()`, validarlas en memoria con `_CandidateSecretStore` + `whoami()`, y solo entonces persistir en `SecretStore` y `session.json`.
  3. En `web_api.py`: bloquear `POST /api/v1/session/import` con `verify=False` (o exigir `verify=True` siempre cuando `read_only=True`).
- **Tests:** `open_local_folder(some_file)` lanza `UsageError`; `login --verify` con navegador fallido preserva credenciales previas; `/api/v1/session/import` con `verify: false` en modo `read_only` devuelve `403`.

### SEC-15 — Inyección de secuencias de control ANSI/OSC/BiDi y Rich Markup en terminal
- **Severidad:** Media | **CWE:** CWE-150, CWE-74
- **Ubicaciones:** `src/o2cloud/tui.py` (líneas 748–784, 842), `src/o2cloud/output.py` (líneas 370–602).
- **Remediación:** Crear `sanitize_terminal_text(text: str) -> str` eliminando/reemplazando caracteres de control C0/C1 (`\x00-\x1f`, `\x7f-\x9f`, incluyendo `ESC`/`\x1b`) y controles direccionales Unicode BiDi (`U+202A–U+202E`, `U+2066–U+2069`, `U+200E`, `U+200F`); en `tui.py`, usar `Text(sanitize_terminal_text(...))` en `table.add_row()` y `Panel(title=Text(...))` para desactivar interpretación de Rich markup en nombres remotos.
- **Tests:** Nombres con `[bold red]x[/bold red]`, `\x1b]52;c;...\x07` o `\u202e` se renderizan neutralizados sin secuencias ESC ni markup interpretado.

### SEC-16 — Exposición de secretos en `argv` y WebDAV remoto sobre HTTP plano
- **Severidad:** Media | **CWE:** CWE-214, CWE-319
- **Ubicaciones:** `src/o2cloud/commands/serve_cmd.py` (líneas 49–53, 123), `src/o2cloud/auth/browser.py` (línea 32), `src/o2cloud/cli.py` (línea 56).
- **Remediación:**
  1. Actualizar `INSTALL_HINT`, `cli.py --help` y avisos para recomendar siempre stdin (`--import-cookie -`) y `O2CLOUD_WEBDAV_PASSWORD`.
  2. Emitir advertencia en `stderr` si se pasa `--auth-password` o `--import-cookie <valor_literal>` en `argv`.
  3. Añadir `--tls-cert` y `--tls-key` en `serve webdav` (envolviendo `server.socket` con `ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)`) y exigir TLS o un flag explícito `--allow-insecure-http` cuando `--allow-remote` esté activo.

### SEC-17 — Validaciones faltantes en Web API, cursores SQLite, `JobStore._events_path` y MCP `null`
- **Severidad:** Media | **CWE:** CWE-20, CWE-755
- **Ubicaciones:** `src/o2cloud/web_api.py` (líneas 418, 593, 667), `src/o2cloud/pagination.py` (líneas 95–96), `src/o2cloud/jobs.py` (líneas 299–301), `src/o2cloud/mcp_server.py` (línea 538).
- **Remediación:**
  1. Parsear `limit` en `web_api.py` con helper `_parse_int_param(...)` que lance `UsageError` (HTTP 400) ante no-enteros.
  2. Acotar `offset <= 10_000_000` (o `2**31 - 1`) en `pagination.py:decode_cursor()` lanzando `UsageError`.
  3. En `jobs.py:_events_path()`, validar `if not safe or safe != job_id: raise UsageError(...)` exactamente igual que `_job_path()`.
  4. En `mcp_server.py:_validate_tool_arguments()`, rechazar valores `None` cuando una clave está presente en `arguments` (salvo si el esquema declara `nullable`).

### SEC-18 — Endurecimiento de CI/CD y cadena de suministro
- **Severidad:** Media | **CWE:** CWE-829, CWE-1395
- **Ubicaciones:** `.github/workflows/ci.yml`, `.github/workflows/publish.yml`, `pyproject.toml` (líneas 72–89).
- **Remediación:**
  1. Fijar todas las GitHub Actions a commit SHAs de 40 caracteres (con comentario de versión).
  2. Usar `uv sync --frozen` (o `--locked`) en `ci.yml` y `publish.yml`, y fijar `runs-on: ubuntu-24.04` en `publish.yml`.
  3. Activar `"S"` (`flake8-bandit`) en `[tool.ruff.lint] select` de `pyproject.toml` (corrigiendo o anotando justificadamente falsos positivos con `# noqa: S...`).
  4. Añadir un job de auditoría de dependencias (`pip-audit`) en `ci.yml` y `actions/attest-build-provenance` en `publish.yml`.

---

## 5. Detalle Técnico de Hallazgos — Bajos e Informativos

- **SEC-19 (Baja — CWE-208, CWE-613):**
  - `src/o2cloud/auth/oidc.py:110`: sustituir `returned_state != expected_state` por `not hmac.compare_digest(returned_state, expected_state)`.
  - `src/o2cloud/auth/browser.py:47`: normalizar `dom = str(cookie.get("domain", "")).lstrip(".").lower()`.
  - `src/o2cloud/api/auth.py:38–44` y `SECURITY.md`: documentar explícitamente que `logout` solo limpia credenciales locales y no invalida `JSESSIONID` en servidor (recomendar cerrar sesión en el portal web ante compromiso). **Actualización 2026-12-09:** superado; la auditoría de QA confirmó en vivo `POST /sapi/login?action=logout` y `logout` ya cierra la sesión en el servidor antes de limpiar lo local (`--local-only` para omitirlo). Cerrar sesión en el portal web **no** cierra la sesión de `o2cloud`.
- **SEC-20 (Baja — CWE-200):**
  - `src/o2cloud/api/models.py`: añadir métodos allow-listed `to_public_dict()` en `Account`, `TrashItem`, `ShareLink`, `Label` y `Plan` (evitando filtrar campos inesperados retenidos por `extra="allow"`) y usarlos en CLI, SDK, MCP y Web API.
- **SEC-21 (Baja — CWE-400, CWE-20):**
  - `src/o2cloud/webdav.py:310, 344–356`: acotar `_dir_cache` (ej. máx. 512 directorios con evicción de entradas expiradas / LRU).
  - `src/o2cloud/webdav.py:119–120`: en `_validate_same_authority()`, devolver `False` si `Destination` es absoluto y falta `host_header`.
- **SEC-22 (Info — CWE-693):**
  - `src/o2cloud/web_api.py:256–268`: añadir en `GET /` las cabeceras `X-Content-Type-Options: nosniff`, `Referrer-Policy: no-referrer`, `Cross-Origin-Resource-Policy: same-origin` y `Permissions-Policy: camera=(), microphone=(), geolocation=()`.

---

## 6. Controles Positivos Verificados

- Cero uso de `eval`, `exec`, `pickle`, `marshal`, `yaml.load` inseguro ni `subprocess(..., shell=True)`.
- Consultas SQLite 100 % parametrizadas (`?`) con escape `LIKE` (`ESCAPE '\\'`) y lista blanca en `ORDER BY`.
- Locks de sincronización y daemon sobre primitivas del kernel (`fcntl.flock`/`msvcrt.locking`) + verificación de inodo, sin `os.kill`.
- Tokens generados con `secrets`, validados con `hmac.compare_digest`, y deduplicación destructiva respaldada por verificación SHA-256 por streaming.
- Publicación en PyPI mediante Trusted Publishing (OIDC) sin secretos estáticos.

---

## 7. Hoja de Ruta de Remediación y Restricciones de Compatibilidad

### Orden de ejecución recomendado
1. **Fase P0 (Bloqueantes):** `SEC-01` → `SEC-02` → `SEC-04` → `SEC-03`
2. **Fase P1 (Hardening crítico):** `SEC-07` → `SEC-05` → `SEC-06` → `SEC-08` → `SEC-09` → `SEC-10` → `SEC-11`
3. **Fase P2 (Defensa en profundidad y CI/CD):** `SEC-12` → `SEC-13` → `SEC-14` → `SEC-15` → `SEC-16` → `SEC-17` → `SEC-18` → `SEC-19`–`SEC-22`

### Contratos que DEBEN preservarse
- **Envelopes `--json` y códigos de salida congelados (`0..8`)** definidos en `docs/agent-usage.md` y `src/o2cloud/errors.py`.
- **Accesibilidad WCAG 2.2 AA** y marcadores HTML/CSS de la consola web validados en `tests/test_p2_web_and_desktop.py`.
- **Compatibilidad de tests existentes:** toda la suite actual (`pytest`) más los nuevos tests de regresión de seguridad deben pasar en verde junto a `ruff check .`, `ruff format --check .` y `mypy src` (estricto).

---

## 8. Registro de Remediación y Trazabilidad (8 de diciembre de 2026)

Todos los **22 hallazgos (`SEC-01` – `SEC-22`)** fueron remediados en orden de prioridad (**P0 → P1 → P2**) y verificados con:
- `uv run --no-sync ruff check .` (incluyendo reglas Bandit `"S"`) → **OK**
- `uv run --no-sync ruff format --check .` → **OK**
- `uv run --no-sync mypy src` (`--strict`) → **OK (60 módulos)**
- `uv run --no-sync pytest -q` → **381 passed, 1 skipped** (incluyendo 31 tests nuevos en `tests/test_security_audit.py`)

### Resumen de cambios con impacto en documentación pública
Para mantener sincronizados `README.md`, `docs/ARCHITECTURE.md`, `docs/agent-usage.md`, `docs/testing.md`, `docs/roadmap.md`, `SECURITY.md` y ayudas:
1. **MCP (`o2cloud mcp`) — privilegio mínimo (`SEC-08`, `SEC-09`, `SEC-17`):**
   - Herramientas de disco local (`o2cloud_verify`, `o2cloud_sync_plan`, `o2cloud_upload`, `o2cloud_download`) deshabilitadas por defecto en CLI salvo que se pase `--allow-local-root <dir>`.
   - Nuevos flags independientes: `--allow-share` (default `False`), `--allow-signed-urls` (default `False`, controla `o2cloud_url`), `--allow-local-read/--no-allow-local-read`, `--allow-local-write/--no-allow-local-write` (exigen `--allow-local-root`).
   - `o2cloud_rm(permanent=True)` exige `confirm: true`.
   - `o2cloud_read_text` / `O2CloudClient.read_text` usan streaming acotado con HTTP `Range`; `serve_stdio()` limita líneas a 1 MiB; los argumentos `null` no nullable se rechazan con `UsageError`.
2. **WebDAV (`o2cloud serve webdav`) — TLS, Host y sandbox (`SEC-02`, `SEC-08`, `SEC-10`, `SEC-11`, `SEC-16`, `SEC-21`):**
   - Nuevos flags `--tls-cert`, `--tls-key` (TLS ≥ 1.2) y `--allow-insecure-http`. Con `--allow-remote` se exige TLS o `--allow-insecure-http` explícito (además de `--auth-user` y `O2CLOUD_WEBDAV_PASSWORD`).
   - Validación estricta de cabecera `Host` (anti-DNS-rebinding), cabeceras `X-Content-Type-Options: nosniff` y `Content-Security-Policy: default-src 'none'; sandbox` en `GET`, límite de 64 KiB para cuerpos no-PUT (HTTP 413), máx. 64 propiedades `<D:prop>` y rechazo de `DOCTYPE`/`ENTITY`, `_dir_cache` LRU acotado a 512 entradas y rechazo de `Destination` absoluto sin `Host`.
3. **Consola Web (`o2cloud serve web`) — CSP sin `'unsafe-inline'`, anti-rebinding y `/session/import` (`SEC-01`, `SEC-02`, `SEC-14`, `SEC-17`, `SEC-22`):**
   - DOM 100 % sin `innerHTML`/`onclick=`, `BOOT` escapado en `<script id="o2cloud-boot" type="application/json">`, CSP estricta con `nonce` criptográfico por respuesta + `X-Content-Type-Options`, `Referrer-Policy`, `Cross-Origin-Resource-Policy` y `Permissions-Policy`.
   - Validación estricta de `Host`, `Origin` (esquema+host+puerto exactos) y `Sec-Fetch-Site`.
   - `POST /api/v1/session/import` exige `verify=true` (HTTP 403 en `--read-only`, HTTP 400 en read-write). Parámetros `limit` no enteros devuelven HTTP 400.
4. **Aislamiento por origen/cuenta, HTTPS, permisos y secretos (`SEC-03`, `SEC-04`, `SEC-05`, `SEC-06`, `SEC-07`, `SEC-12`, `SEC-16`, `SEC-19`, `SEC-20`):**
   - `SecretStore`, `MetadataIndex`, `verify_session_scope()` y `SyncEngine` cableados por origen y `account_id` en producción; `logout` limpia entradas scoped y legacy y es solo local (documentado en `SECURITY.md`).
   - `https://` obligatorio en URLs configuradas y `browser_login()`, cookies con `secure=True`, protección SSRF y redirecciones controladas (máx. 3 saltos sin degradación HTTP ni reenvío cross-host de `Cookie`).
   - Nuevo módulo `src/o2cloud/_fs_private.py` (`0700`/`0600` atómico para `config.toml`, `session.json`, `index.db`, manifiestos, journals y `sync/trash`).
   - Advertencias en `stderr` al pasar credenciales en `argv`; recomendación constante de `--import-cookie -` y `O2CLOUD_WEBDAV_PASSWORD`.
   - DTOs allow-listed `to_public_dict()` en `Account`, `Plan`, `ShareLink`, `TrashItem` y `Label`.
   - Validación temprana de `--profile`, autostart endurecido (`plistlib`, quoting systemd, anti-symlink) y socket IPC POSIX endurecido (`XDG_RUNTIME_DIR`, `lstat`, `S_ISSOCK`, `umask(0o077)`).
5. **Sync, archivos, terminal y CI/CD (`SEC-10`, `SEC-13`, `SEC-14`, `SEC-15`, `SEC-17`, `SEC-18`):**
   - Matcher glob lineal $O(N \cdot M)$ (inmune a ReDoS, máx. 256 chars / 500 patrones), sanitización ANSI/OSC/BiDi y Rich markup en TUI/output, `open_folder_command()` con directorio real + `--`, validación de nombres Windows/NTFS y `O_NOFOLLOW` en descargas reanudables.
   - CI/CD con Actions fijadas a SHA-40, `uv sync --frozen`, `ubuntu-24.04`, Ruff `"S"`, job `pip-audit` y `actions/attest-build-provenance`.

### Matriz de cierre (`SEC-01` – `SEC-22`)

| ID | Estado | Módulos principales | Tests en `tests/test_security_audit.py` |
| :--- | :---: | :--- | :--- |
| `SEC-01` | ✅ Remediado | `web_ui.py`, `web_api.py` | `test_sec01_*` (2) |
| `SEC-02` | ✅ Remediado | `web_api.py`, `webdav.py`, `commands/serve_cmd.py` | `test_sec02_*` (2) |
| `SEC-03` | ✅ Remediado | `secrets.py`, `index.py`, `sync.py`, `sdk.py`, `web_api.py`, `mcp_server.py`, `daemon.py`, `desktop.py`, `commands/*` | `test_sec03_*` (1) |
| `SEC-04` | ✅ Remediado | `commands/_options.py`, `commands/daemon_cmd.py`, `state.py`, `config.py`, `daemon.py`, `index.py`, `jobs.py`, `web_api.py`, `mcp_server.py`, `desktop.py`, `sync.py` | `test_sec04_*` (6) |
| `SEC-05` | ✅ Remediado | `config.py`, `api/client.py`, `auth/browser.py` | `test_sec05_*` (2) |
| `SEC-06` | ✅ Remediado | `daemon.py` | `test_sec06_*` (1) |
| `SEC-07` | ✅ Remediado | `logging.py`, `errors.py`, `output.py`, `api/client.py`, consumidores | `test_sec07_*` (1) |
| `SEC-08` | ✅ Remediado | `webdav.py`, `web_api.py`, `sdk.py`, `mcp_server.py`, `daemon.py` | `test_sec08_*` (1) |
| `SEC-09` | ✅ Remediado | `mcp_server.py`, `commands/mcp_cmd.py`, `service.py`, `sync.py` | `test_sec09_*` (2) |
| `SEC-10` | ✅ Remediado | `paths.py`, `service.py`, `web_api.py`, `webdav.py`, `sync.py`, `api/client.py` | `test_sec10_*` (1) |
| `SEC-11` | ✅ Remediado | `webdav.py`, `web_api.py`, `auth/oidc.py` | `test_sec11_*` (1) |
| `SEC-12` | ✅ Remediado | `_fs_private.py`, `config.py`, `index.py`, `session.py`, `sync.py` | `test_sec12_*` (1) |
| `SEC-13` | ✅ Remediado | `sync.py` | `test_sec13_*` (1) |
| `SEC-14` | ✅ Remediado | `desktop.py`, `commands/auth_cmd.py`, `web_api.py` | `test_sec14_*` (1) |
| `SEC-15` | ✅ Remediado | `output.py`, `tui.py` | `test_sec15_*` (1) |
| `SEC-16` | ✅ Remediado | `commands/serve_cmd.py`, `commands/auth_cmd.py`, `auth/browser.py`, `cli.py` | `test_sec16_*` (1) |
| `SEC-17` | ✅ Remediado | `web_api.py`, `pagination.py`, `jobs.py`, `mcp_server.py` | `test_sec17_*` (1) |
| `SEC-18` | ✅ Remediado | `pyproject.toml`, `.github/workflows/ci.yml`, `.github/workflows/publish.yml` | `test_sec18_*` (1) |
| `SEC-19` | ✅ Remediado | `auth/oidc.py`, `auth/browser.py`, `api/auth.py`, `SECURITY.md` | `test_sec19_*` (1) |
| `SEC-20` | ✅ Remediado | `api/models.py`, `api/trash.py`, `commands/*`, `sdk.py`, `mcp_server.py`, `web_api.py`, `desktop.py` | `test_sec20_*` (1) |
| `SEC-21` | ✅ Remediado | `webdav.py` | `test_sec21_*` (1) |
| `SEC-22` | ✅ Remediado | `web_api.py` | `test_sec22_*` (1) |
