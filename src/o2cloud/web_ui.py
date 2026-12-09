# ruff: noqa: E501
"""Self-contained WCAG 2.2 AA local Web Console HTML/CSS/JS for ``o2cloud serve web`` (P2-02).

Renders all 6 product views (Conectar, Archivos, Almacenamiento, Trabajos y conflictos,
Compartidos y papelera, Preferencias y diagnóstico) over the versioned local Product
HTTP API (``/api/v1/...``) without loading external assets or exposing O2 credentials.
"""

from __future__ import annotations

import html
import json
import secrets


def _safe_json_for_html(data: dict[str, object]) -> str:
    """Serialize JSON safely for embedding inside an HTML ``<script>`` element."""
    raw = json.dumps(data, ensure_ascii=False)
    return (
        raw.replace("&", "\\u0026")
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def render_web_console_html(
    *,
    session_token: str,
    profile: str,
    version: str,
    lang: str = "es",
    read_only: bool = False,
    csp_nonce: str | None = None,
) -> str:
    """Render the complete single-page local web console HTML document."""
    safe_lang = "es" if lang.lower().startswith("es") else "en"
    boot = _safe_json_for_html(
        {
            "token": session_token,
            "profile": profile,
            "version": version,
            "lang": safe_lang,
            "readOnly": read_only,
        }
    )
    esc_profile = html.escape(profile, quote=True)
    esc_version = html.escape(version, quote=True)
    esc_nonce = html.escape(csp_nonce or secrets.token_urlsafe(16), quote=True)
    mode_badge = "Solo lectura" if read_only else "Lectura y escritura"

    return f"""<!DOCTYPE html>
<html lang="{safe_lang}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>o2cloud — Consola local ({esc_profile})</title>
  <style nonce="{esc_nonce}">
    :root {{
      --bg: #ffffff;
      --surface: #f4f6f9;
      --border: #cbd5e1;
      --text: #0f172a;
      --muted: #475569;
      --primary: #0b5cab;
      --primary-text: #ffffff;
      --danger: #b91c1c;
      --warn: #92400e;
      --ok: #166534;
      --focus: #2563eb;
    }}
    @media (prefers-color-scheme: dark) {{
      :root {{
        --bg: #0f172a;
        --surface: #1e293b;
        --border: #475569;
        --text: #f8fafc;
        --muted: #cbd5e1;
        --primary: #60a5fa;
        --primary-text: #0f172a;
        --danger: #fca5a5;
        --warn: #fcd34d;
        --ok: #86efac;
        --focus: #93c5fd;
      }}
    }}
    @media (prefers-contrast: more) {{
      :root {{
        --border: currentColor;
        --focus: #ff00ff;
      }}
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      line-height: 1.5;
      font-size: 1rem;
    }}
    .skip-link {{
      position: absolute;
      left: -9999px;
      top: 0;
      background: var(--primary);
      color: var(--primary-text);
      padding: 0.75rem 1rem;
      z-index: 1000;
      font-weight: 700;
    }}
    .skip-link:focus {{ left: 0.5rem; top: 0.5rem; }}
    :focus-visible {{
      outline: 3px solid var(--focus);
      outline-offset: 2px;
    }}
    header {{
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 0.75rem 1rem;
      display: flex;
      flex-wrap: wrap;
      gap: 0.5rem 1rem;
      align-items: center;
      justify-content: space-between;
    }}
    .brand {{ font-weight: 700; font-size: 1.125rem; }}
    .badge {{
      display: inline-block;
      padding: 0.15rem 0.5rem;
      border: 1px solid var(--border);
      border-radius: 0.25rem;
      font-size: 0.85rem;
      font-weight: 600;
    }}
    .badge-ok {{ color: var(--ok); border-color: var(--ok); }}
    .badge-warn {{ color: var(--warn); border-color: var(--warn); }}
    .badge-err {{ color: var(--danger); border-color: var(--danger); }}
    nav.primary-nav {{
      background: var(--surface);
      border-bottom: 1px solid var(--border);
      padding: 0.5rem 1rem;
      display: flex;
      flex-wrap: wrap;
      gap: 0.4rem;
    }}
    nav.primary-nav button {{
      background: transparent;
      color: var(--text);
      border: 1px solid var(--border);
      padding: 0.45rem 0.75rem;
      border-radius: 0.35rem;
      cursor: pointer;
      font-size: 0.95rem;
    }}
    nav.primary-nav button[aria-current="page"] {{
      background: var(--primary);
      color: var(--primary-text);
      border-color: var(--primary);
      font-weight: 700;
    }}
    main {{
      max-width: 72rem;
      margin: 0 auto;
      padding: 1rem;
    }}
    .status-region {{
      padding: 0.6rem 0.9rem;
      border: 1px solid var(--border);
      background: var(--surface);
      border-radius: 0.35rem;
      margin-bottom: 1rem;
      min-height: 2.5rem;
    }}
    .alert-region {{
      padding: 0.6rem 0.9rem;
      border: 2px solid var(--danger);
      color: var(--danger);
      border-radius: 0.35rem;
      margin-bottom: 1rem;
      display: none;
    }}
    .alert-region.visible {{ display: block; }}
    .panel {{
      background: var(--surface);
      border: 1px solid var(--border);
      border-radius: 0.4rem;
      padding: 1rem;
      margin-bottom: 1rem;
    }}
    .toolbar {{
      display: flex;
      flex-wrap: wrap;
      gap: 0.5rem;
      align-items: center;
      margin-bottom: 0.75rem;
    }}
    .toolbar-top-space {{ margin-top: 0.75rem; }}
    .breadcrumbs ol {{
      list-style: none;
      margin: 0 0 0.75rem 0;
      padding: 0;
      display: flex;
      flex-wrap: wrap;
      gap: 0.35rem;
    }}
    .breadcrumbs li::after {{ content: "/"; margin-left: 0.35rem; color: var(--muted); }}
    .breadcrumbs li:last-child::after {{ content: ""; }}
    button.btn {{
      background: var(--primary);
      color: var(--primary-text);
      border: 1px solid var(--primary);
      padding: 0.45rem 0.8rem;
      border-radius: 0.35rem;
      cursor: pointer;
      font-size: 0.95rem;
      min-height: 2.25rem;
    }}
    button.btn-secondary {{
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
    }}
    button.btn-danger {{
      background: var(--danger);
      color: #ffffff;
      border-color: var(--danger);
    }}
    input, select, textarea {{
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      padding: 0.45rem 0.6rem;
      border-radius: 0.3rem;
      font-size: 0.95rem;
      max-width: 100%;
    }}
    .table-wrap {{ overflow-x: auto; }}
    table {{
      width: 100%;
      border-collapse: collapse;
    }}
    th, td {{
      text-align: left;
      padding: 0.5rem;
      border-bottom: 1px solid var(--border);
      word-break: break-word;
    }}
    .view {{ display: none; }}
    .view.active {{ display: block; }}
    .sr-only {{
      position: absolute;
      width: 1px;
      height: 1px;
      padding: 0;
      margin: -1px;
      overflow: hidden;
      clip: rect(0, 0, 0, 0);
      white-space: nowrap;
      border: 0;
    }}
    footer {{
      border-top: 1px solid var(--border);
      padding: 0.75rem 1rem;
      font-size: 0.85rem;
      color: var(--muted);
      text-align: center;
    }}
    @media (max-width: 640px) {{
      header, main {{ padding: 0.65rem; }}
      th.col-hide-sm, td.col-hide-sm {{ display: none; }}
    }}
    @media (max-width: 360px) {{
      body {{ font-size: 0.9375rem; }}
      nav.primary-nav button {{ flex: 1 1 45%; text-align: center; }}
      .toolbar {{ flex-direction: column; align-items: stretch; }}
      .toolbar > * {{ width: 100%; }}
    }}
  </style>
</head>
<body>
  <a class="skip-link" href="#main-content">Saltar al contenido principal</a>

  <header>
    <div>
      <span class="brand">o2cloud</span>
      <span class="badge" id="hdr-profile">Perfil: {esc_profile}</span>
      <span class="badge" id="hdr-mode">{mode_badge}</span>
      <span class="badge badge-warn" id="hdr-session">Estado: comprobando...</span>
    </div>
    <div>
      <label for="lang-select" class="sr-only">Idioma</label>
      <select id="lang-select" aria-label="Idioma">
        <option value="es">Español</option>
        <option value="en">English</option>
      </select>
    </div>
  </header>

  <nav class="primary-nav" aria-label="Navegación principal">
    <button type="button" data-view="connect" aria-current="page">Conectar</button>
    <button type="button" data-view="files">Archivos</button>
    <button type="button" data-view="storage">Almacenamiento</button>
    <button type="button" data-view="jobs">Trabajos y conflictos</button>
    <button type="button" data-view="shares">Compartidos y papelera</button>
    <button type="button" data-view="prefs">Preferencias y diagnóstico</button>
  </nav>

  <main id="main-content" tabindex="-1">
    <div id="live-status" class="status-region" role="status" aria-live="polite">
      Listo — consola local loopback (credenciales protegidas en el backend del dispositivo).
    </div>
    <div id="alert-box" class="alert-region" role="alert" aria-live="assertive"></div>

    <!-- 1. CONECTAR -->
    <section id="view-connect" class="view active" aria-labelledby="h-connect">
      <h1 id="h-connect">Conectar cuenta de O2 Cloud</h1>
      <div class="panel" id="session-summary">
        <p>Cargando estado de sesión y proveedor...</p>
      </div>
      <div class="panel">
        <h2>Reconectar / importar sesión (sin perder trabajos ni perfil)</h2>
        <p>
          Pega el encabezado <code>Cookie</code> o el token <code>validationKey</code> (32 hex).
          Se verifica contra el proveedor antes de guardar en el llavero del sistema.
        </p>
        <form id="form-reconnect">
          <div class="toolbar">
            <label for="reconnect-mode">Modo:</label>
            <select id="reconnect-mode">
              <option value="token">Token (validationKey)</option>
              <option value="cookie">Cookie header</option>
            </select>
          </div>
          <div class="toolbar">
            <label for="reconnect-secret">Credencial temporal:</label>
            <input id="reconnect-secret" type="password" autocomplete="off" required
                   aria-describedby="reconnect-help">
            <button type="submit" class="btn">Verificar y reconectar</button>
          </div>
          <p id="reconnect-help">
            Tras reconectar podrás retomar los trabajos pendientes desde «Trabajos y conflictos».
          </p>
        </form>
      </div>
    </section>

    <!-- 2. ARCHIVOS -->
    <section id="view-files" class="view" aria-labelledby="h-files">
      <h1 id="h-files">Archivos</h1>
      <nav class="breadcrumbs" aria-label="Breadcrumb">
        <ol id="file-breadcrumbs"><li><button type="button" class="btn-secondary" data-path="/">/</button></li></ol>
      </nav>
      <div class="panel">
        <div class="toolbar">
          <label for="file-search">Buscar:</label>
          <input id="file-search" type="search" placeholder="Nombre o *.pdf">
          <label for="file-type">Tipo:</label>
          <select id="file-type">
            <option value="">Todos</option>
            <option value="folder">Carpeta</option>
            <option value="file">Archivo</option>
            <option value="picture">Foto</option>
            <option value="video">Vídeo</option>
            <option value="audio">Audio</option>
          </select>
          <label for="file-sort">Orden:</label>
          <select id="file-sort">
            <option value="name">Nombre</option>
            <option value="size">Tamaño</option>
            <option value="date">Fecha</option>
          </select>
          <button type="button" class="btn" id="btn-files-load">Filtrar</button>
          <button type="button" class="btn-secondary" id="btn-files-clear">Limpiar filtros</button>
          <button type="button" class="btn-secondary" id="btn-cache-refresh">Refrescar caché</button>
          <span class="badge" id="cache-badge">Caché: -</span>
        </div>
        <div class="toolbar">
          <label for="upload-picker">Subir archivo (teclado o arrastrar):</label>
          <input id="upload-picker" type="file">
          <button type="button" class="btn" id="btn-upload">Subir aquí</button>
          <label for="copy-dest">Copiar selección a:</label>
          <input id="copy-dest" type="text" value="/Copias" aria-label="Carpeta destino para copia">
          <button type="button" class="btn-secondary" id="btn-launch-copy">Lanzar copia</button>
        </div>
        <div class="table-wrap">
          <table aria-label="Listado de archivos">
            <thead>
              <tr>
                <th scope="col"><span class="sr-only">Seleccionar</span></th>
                <th scope="col">Nombre</th>
                <th scope="col">Tipo</th>
                <th scope="col">Tamaño</th>
                <th scope="col" class="col-hide-sm">ID</th>
              </tr>
            </thead>
            <tbody id="files-tbody">
              <tr><td colspan="5">Usa «Archivos» para cargar el listado paginado.</td></tr>
            </tbody>
          </table>
        </div>
        <div class="toolbar toolbar-top-space">
          <button type="button" class="btn-secondary" id="btn-files-next" disabled>Siguiente página</button>
        </div>
      </div>
      <aside class="panel" id="file-inspector" aria-label="Detalle del elemento">
        <h2>Detalle por ID</h2>
        <p>Selecciona un elemento para inspeccionar sus metadatos públicos (sin URL firmadas expuestas).</p>
      </aside>
    </section>

    <!-- 3. ALMACENAMIENTO -->
    <section id="view-storage" class="view" aria-labelledby="h-storage">
      <h1 id="h-storage">Almacenamiento y duplicados</h1>
      <div class="panel" id="storage-quota"><p>Cargando cuota y uso por carpeta...</p></div>
      <div class="panel">
        <h2>Candidatos duplicados (heurística — requieren prueba de integridad antes de borrar)</h2>
        <div id="storage-dedupe"><p>Sin analizar aún.</p></div>
      </div>
    </section>

    <!-- 4. TRABAJOS Y CONFLICTOS -->
    <section id="view-jobs" class="view" aria-labelledby="h-jobs">
      <h1 id="h-jobs">Trabajos y conflictos</h1>
      <div class="toolbar">
        <button type="button" class="btn" id="btn-jobs-refresh">Actualizar trabajos</button>
      </div>
      <div class="panel" id="jobs-list"><p>Cargando trabajos persistentes...</p></div>
      <div class="panel" id="job-detail"><h2>Detalle y resolución de conflictos</h2><p>Selecciona un trabajo.</p></div>
    </section>

    <!-- 5. COMPARTIDOS Y PAPELERA -->
    <section id="view-shares" class="view" aria-labelledby="h-shares">
      <h1 id="h-shares">Compartidos y papelera</h1>
      <div class="panel">
        <h2>Enlaces gestionados (distintos de URL de descarga firmada)</h2>
        <div id="shares-list"><p>Cargando enlaces...</p></div>
      </div>
      <div class="panel">
        <h2>Papelera</h2>
        <div class="toolbar">
          <button type="button" class="btn-secondary" id="btn-trash-refresh">Actualizar papelera</button>
          <button type="button" class="btn-danger" id="btn-trash-empty">Vaciar papelera (permanente)</button>
        </div>
        <div id="trash-list"><p>Cargando papelera...</p></div>
      </div>
    </section>

    <!-- 6. PREFERENCIAS Y DIAGNÓSTICO -->
    <section id="view-prefs" class="view" aria-labelledby="h-prefs">
      <h1 id="h-prefs">Preferencias y diagnóstico</h1>
      <div class="panel" id="prefs-summary">
        <p>Perfil: <strong>{esc_profile}</strong> · Versión: <strong>{esc_version}</strong></p>
        <p>Equivalente CLI: <code>o2cloud doctor --profile {esc_profile}</code></p>
        <div class="toolbar">
          <button type="button" class="btn" id="btn-doctor-run">Ejecutar diagnóstico</button>
          <button type="button" class="btn-secondary" id="btn-doctor-export">Exportar JSON redactado</button>
        </div>
        <pre id="doctor-output" aria-label="Resultado del diagnóstico"></pre>
      </div>
    </section>
  </main>

  <footer>
    o2cloud {esc_version} · API de producto v1 (<a href="/api/v1/openapi.json">OpenAPI JSON</a>) · Loopback local
  </footer>

  <script id="o2cloud-boot" type="application/json">{boot}</script>
  <script nonce="{esc_nonce}">
    (() => {{
    const BOOT = JSON.parse(document.getElementById("o2cloud-boot").textContent || "{{}}");
    let currentPath = "/";
    let nextCursor = null;
    let selectedItems = new Set();

    function el(tag, props = null, children = []) {{
      const node = document.createElement(tag);
      if (props) {{
        for (const [k, v] of Object.entries(props)) {{
          if (k === "textContent") node.textContent = v;
          else if (k === "className") node.className = v;
          else if (k === "colSpan") node.colSpan = v;
          else node.setAttribute(k, String(v));
        }}
      }}
      for (const child of children) {{
        if (child == null) continue;
        node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
      }}
      return node;
    }}

    async function apiFetch(path, opts = {{}}) {{
      const headers = Object.assign(
        {{ "X-O2Cloud-Token": BOOT.token, "Accept": "application/json" }},
        opts.headers || {{}}
      );
      const resp = await fetch(path, Object.assign({{}}, opts, {{ headers }}));
      const data = await resp.json().catch(() => ({{ ok: false, error: {{ message: resp.statusText }} }}));
      if (!resp.ok) {{
        const msg = (data && data.error && data.error.message) || ("HTTP " + resp.status);
        showAlert(msg);
        throw new Error(msg);
      }}
      clearAlert();
      return data;
    }}

    function setStatus(msg) {{
      document.getElementById("live-status").textContent = msg;
    }}
    function showAlert(msg) {{
      const box = document.getElementById("alert-box");
      box.textContent = "Error: " + msg;
      box.classList.add("visible");
    }}
    function clearAlert() {{
      const box = document.getElementById("alert-box");
      box.textContent = "";
      box.classList.remove("visible");
    }}

    function switchView(name) {{
      document.querySelectorAll(".view").forEach(v => v.classList.remove("active"));
      const target = document.getElementById("view-" + name);
      if (target) target.classList.add("active");
      document.querySelectorAll("nav.primary-nav button").forEach(b => {{
        if (b.dataset.view === name) b.setAttribute("aria-current", "page");
        else b.removeAttribute("aria-current");
      }});
      if (name === "connect") loadSession();
      if (name === "files") loadFiles(currentPath, null);
      if (name === "storage") loadStorage();
      if (name === "jobs") loadJobs();
      if (name === "shares") {{ loadShares(); loadTrash(); }}
      if (name === "prefs") loadDoctor();
    }}

    document.querySelectorAll("nav.primary-nav button").forEach(btn => {{
      btn.addEventListener("click", () => switchView(btn.dataset.view));
    }});

    async function loadSession() {{
      try {{
        const res = await apiFetch("/api/v1/session");
        const s = res.data;
        const badge = document.getElementById("hdr-session");
        badge.textContent = "Sesión: " + String(s.state ?? "");
        badge.className = "badge " + (s.state === "authenticated" ? "badge-ok" : "badge-err");
        const summary = document.getElementById("session-summary");
        const rows = [
          el("p", null, [el("strong", {{ textContent: "Estado:" }}), " " + String(s.state ?? "")]),
          el("p", null, [
            el("strong", {{ textContent: "Perfil:" }}),
            " " + String(s.profile ?? "") + " · ",
            el("strong", {{ textContent: "Origen:" }}),
            " " + String(s.base_url ?? ""),
          ]),
        ];
        if (s.account) {{
          const acctLabel = s.account.username || s.account.email || "-";
          rows.push(el("p", null, [el("strong", {{ textContent: "Cuenta:" }}), " " + String(acctLabel)]));
        }}
        if (s.next_action) {{
          rows.push(el("p", null, [el("strong", {{ textContent: "Siguiente acción:" }}), " " + String(s.next_action)]));
        }}
        summary.replaceChildren(...rows);
        setStatus("Sesión comprobada: " + String(s.state ?? ""));
      }} catch (_e) {{}}
    }}

    document.getElementById("form-reconnect").addEventListener("submit", async (ev) => {{
      ev.preventDefault();
      const mode = document.getElementById("reconnect-mode").value;
      const value = document.getElementById("reconnect-secret").value;
      try {{
        await apiFetch("/api/v1/session/import", {{
          method: "POST",
          headers: {{ "Content-Type": "application/json" }},
          body: JSON.stringify({{ mode, value, verify: true }})
        }});
        document.getElementById("reconnect-secret").value = "";
        setStatus("Sesión verificada y guardada. Puedes retomar tus trabajos pendientes.");
        await loadSession();
      }} catch (_e) {{}}
    }});

    async function loadFiles(path, cursor) {{
      currentPath = path || "/";
      const q = document.getElementById("file-search").value.trim();
      const t = document.getElementById("file-type").value;
      const s = document.getElementById("file-sort").value;
      const params = new URLSearchParams({{ remote: currentPath, limit: "50", sort: s }});
      if (q) params.set("q", q);
      if (t) params.set("type", t);
      if (cursor) params.set("cursor", cursor);
      try {{
        const res = await apiFetch("/api/v1/items?" + params.toString());
        const page = res.data;
        nextCursor = page.next_cursor || null;
        document.getElementById("btn-files-next").disabled = !nextCursor;
        document.getElementById("cache-badge").textContent = "Estado: " + (page.coverage_state || "live");
        const tbody = document.getElementById("files-tbody");
        tbody.replaceChildren();
        if (!page.items.length) {{
          const msg = q ? "Sin coincidencias para el filtro. Usa «Limpiar filtros»." : "Carpeta vacía. Sube tu primer archivo arriba.";
          tbody.appendChild(el("tr", null, [el("td", {{ colSpan: 5, textContent: msg }})]));
          return;
        }}
        page.items.forEach(item => {{
          const displayName = String(item.name || item.id || "");
          const itemPath = item.path || (currentPath.replace(/\\/$/, "") + "/" + displayName);
          const checkbox = el("input", {{
            type: "checkbox",
            "aria-label": "Seleccionar " + displayName,
          }});
          checkbox.addEventListener("change", (e) => {{
            if (e.target.checked) selectedItems.add(itemPath);
            else selectedItems.delete(itemPath);
          }});
          const openBtn = el("button", {{
            type: "button",
            className: "btn-secondary",
            textContent: displayName + (item.mediatype === "folder" ? "/" : ""),
          }});
          openBtn.addEventListener("click", () => {{
            if (item.mediatype === "folder") loadFiles(itemPath, null);
            else {{
              const inspector = document.getElementById("file-inspector");
              inspector.replaceChildren(
                el("h2", {{ textContent: "Detalle por ID" }}),
                el("pre", {{ textContent: JSON.stringify(item, null, 2) }})
              );
            }}
          }});
          const tr = el("tr", null, [
            el("td", null, [checkbox]),
            el("td", null, [openBtn]),
            el("td", {{ textContent: String(item.mediatype ?? "") }}),
            el("td", {{ textContent: item.size == null ? "-" : String(item.size) }}),
            el("td", {{ className: "col-hide-sm", textContent: String(item.id ?? "") }}),
          ]);
          tbody.appendChild(tr);
        }});
        setStatus(`Mostrando ${{page.items.length}} elemento(s) en ${{currentPath}}`);
      }} catch (_e) {{}}
    }}

    document.getElementById("btn-files-load").addEventListener("click", () => loadFiles(currentPath, null));
    document.getElementById("btn-files-clear").addEventListener("click", () => {{
      document.getElementById("file-search").value = "";
      document.getElementById("file-type").value = "";
      loadFiles(currentPath, null);
    }});
    document.getElementById("btn-files-next").addEventListener("click", () => loadFiles(currentPath, nextCursor));
    document.getElementById("btn-cache-refresh").addEventListener("click", async () => {{
      await apiFetch("/api/v1/index/refresh", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ remote: currentPath }})
      }});
      setStatus("Caché refrescada.");
      loadFiles(currentPath, null);
    }});
    document.getElementById("btn-launch-copy").addEventListener("click", async () => {{
      const sources = Array.from(selectedItems);
      const dest = document.getElementById("copy-dest").value.trim() || "/Copias";
      if (!sources.length) {{ showAlert("Selecciona al menos un archivo para copiar."); return; }}
      const res = await apiFetch("/api/v1/items/copy", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ sources, destination: dest }})
      }});
      setStatus("Trabajo de copia creado: " + res.data.job_id);
      switchView("jobs");
    }});

    async function loadStorage() {{
      try {{
        const res = await apiFetch("/api/v1/storage");
        const d = res.data;
        document.getElementById("storage-quota").replaceChildren(
          el("p", null, [
            "Usado: ",
            el("strong", {{ textContent: String(d.quota.used) }}),
            " / Total: ",
            el("strong", {{ textContent: String(d.quota.total) }}),
            " · Libre: ",
            el("strong", {{ textContent: String(d.quota.free) }}),
          ])
        );
        const groupsCount = d.dedupe ? d.dedupe.groups_count : 0;
        document.getElementById("storage-dedupe").replaceChildren(
          el("p", {{ textContent: "Grupos candidatos: " + String(groupsCount) + " (base: candidate_heuristic)" }})
        );
      }} catch (_e) {{}}
    }}

    async function loadJobs() {{
      try {{
        const res = await apiFetch("/api/v1/jobs");
        const items = res.data.items || [];
        const box = document.getElementById("jobs-list");
        if (!items.length) {{
          box.replaceChildren(el("p", {{ textContent: "No hay trabajos registrados." }}));
          return;
        }}
        const panels = items.map(j => {{
          const btnInspect = el("button", {{
            type: "button",
            className: "btn-secondary",
            textContent: "Inspeccionar",
          }});
          btnInspect.addEventListener("click", () => showJob(j.job_id));
          const btnRetry = el("button", {{
            type: "button",
            className: "btn",
            textContent: "Reintentar pendientes",
          }});
          btnRetry.addEventListener("click", () => retryJob(j.job_id));
          return el("div", {{ className: "panel" }}, [
            el("strong", {{ textContent: String(j.job_id ?? "") }}),
            ` [${{String(j.state ?? "")}}] (${{String(j.kind ?? "")}}) ${{String(j.progress.done)}}/${{String(j.progress.total)}} ok `,
            btnInspect,
            " ",
            btnRetry,
          ]);
        }});
        box.replaceChildren(...panels);
      }} catch (_e) {{}}
    }}

    async function showJob(id) {{
      const res = await apiFetch("/api/v1/jobs/" + encodeURIComponent(id));
      document.getElementById("job-detail").replaceChildren(
        el("h2", {{ textContent: "Trabajo " + String(id) }}),
        el("pre", {{ textContent: JSON.stringify(res.data, null, 2) }})
      );
    }}
    async function retryJob(id) {{
      await apiFetch("/api/v1/jobs/" + encodeURIComponent(id) + "/retry", {{ method: "POST" }});
      setStatus("Pendientes reencolados para " + id);
      loadJobs();
    }}
    document.getElementById("btn-jobs-refresh").addEventListener("click", loadJobs);

    async function loadShares() {{
      try {{
        const res = await apiFetch("/api/v1/shares");
        document.getElementById("shares-list").replaceChildren(
          el("pre", {{ textContent: JSON.stringify(res.data, null, 2) }})
        );
      }} catch (_e) {{}}
    }}
    async function loadTrash() {{
      try {{
        const res = await apiFetch("/api/v1/trash");
        document.getElementById("trash-list").replaceChildren(
          el("pre", {{ textContent: JSON.stringify(res.data, null, 2) }})
        );
      }} catch (_e) {{}}
    }}
    document.getElementById("btn-trash-refresh").addEventListener("click", loadTrash);
    document.getElementById("btn-trash-empty").addEventListener("click", async () => {{
      if (!window.confirm("¿Vaciar permanentemente toda la papelera de este perfil?")) return;
      await apiFetch("/api/v1/trash/empty", {{
        method: "POST",
        headers: {{ "Content-Type": "application/json" }},
        body: JSON.stringify({{ confirm: true }})
      }});
      setStatus("Papelera vaciada.");
      loadTrash();
    }});

    async function loadDoctor() {{
      try {{
        const res = await apiFetch("/api/v1/doctor?online=0");
        document.getElementById("doctor-output").textContent = JSON.stringify(res.data, null, 2);
      }} catch (_e) {{}}
    }}
    document.getElementById("btn-doctor-run").addEventListener("click", loadDoctor);
    document.getElementById("btn-doctor-export").addEventListener("click", () => {{
      const blob = new Blob([document.getElementById("doctor-output").textContent], {{ type: "application/json" }});
      const a = document.createElement("a");
      a.href = URL.createObjectURL(blob);
      a.download = "o2cloud-doctor.json";
      a.click();
    }});

    loadSession();
    }})();
  </script>
</body>
</html>
"""


__all__ = ["render_web_console_html"]
