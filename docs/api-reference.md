# O2 Cloud — Observed API Reference

> Reverse-engineered reference for the `o2cloud` client, compiled from direct observation of the web
> portal `cloud.o2online.es` against a live authenticated session, plus static analysis of the Android
> app. There is no official, published API. No secrets are recorded here.
>
> Coverage: the read API and the core mutations (upload, download, delete, folder operations) are
> confirmed against live traffic. A few areas (labels/albums, search, share links, trash restore)
> remain best-effort and are marked where relevant.

## Endpoint verification summary

| Area | Endpoint / Action | Status |
| --- | --- | --- |
| Auth (session) | `JSESSIONID` cookie + `validationKey` (cookie + `?validationkey=`) | Confirmed live |
| Quota | `GET /sapi/media?action=get-storage-space&softdeleted=true` | Confirmed live |
| Account / Profile | `GET /sapi/profile?action=get` | Confirmed live |
| Logout (end session) | `POST /sapi/login?action=logout` → `data: {}`; session then answers 401 | Confirmed live |
| Plan | `GET /sapi/subscription/plan?action=get` | Confirmed live |
| Root folder | `GET /sapi/media/folder/root?action=get` → `data.folders[0]` | Confirmed live |
| Child folders | `GET /sapi/media/folder?action=list&parentid=<id>` → `data.folders[]` | Confirmed live |
| All folders (flat) | `POST /sapi/media/folder?action=get` → `data.folders[]` (with `parentid`) | Confirmed live |
| Media list (sparse) | `GET /sapi/media?action=get&limit=N&offset=M&folderid=<id>` | Confirmed live |
| Media count | `GET /sapi/media/<type>?action=count` → `{count}` | Confirmed live |
| Media detail / batch | `POST /sapi/media/<type>?action=get {data:{ids:[id,…]}}` → `data.<plural>[]` | Confirmed live (all 4 types) |
| Direct download | `GET <base_url><detail.url>` (self-authenticated `k=`) | Confirmed live |
| Upload + validation | `POST upload.cloud.o2online.es/sapi/upload?action=save` (`folderid`, `X-deviceid: web-…`) + `get-validation-status` | Confirmed live |
| Rename / Move item | `POST /sapi/upload/<type>?action=save-metadata` (`data=<urlencoded JSON>`) | Confirmed (web bundle) |
| Copy (server-side) | `POST /sapi/media/file?action=copy {data:{id,parentid,name?}}` | Confirmed (web bundle) |
| Soft-delete media | `POST /sapi/media/<type>?action=delete&softdelete=true {data:{<plural>:[id]}}` | Confirmed (web bundle) |
| Hard-delete media | `POST /sapi/media?action=delete {data:{ids:[id]}}` | Confirmed live |
| Folder save / rename | `POST /sapi/media/folder?action=save {data:{name,parentid,id?,magic,offline}}` → `data.folder` | Confirmed live |
| Folder soft / hard delete | `action=softdelete {data:{ids:[id]}}` · `action=delete {data:{folders:[id]}}` (empty 200) | Confirmed (bundle + live) |
| Folder item links | `POST /sapi/media/folder?action=add-item\|remove-item {data:{items,folderid}}` | Confirmed (web bundle) |
| Share (folders) | `POST /sapi/link/folder?action=save` · `POST /sapi/link?action=get` · `POST /sapi/link?action=delete` | Confirmed live |
| Share (media sets) | `GET /sapi/media/set?action=list-media-sets` · `action=save\|update\|delete` | Confirmed (live list + web bundle) |
| Trash list / restore / empty | `POST /sapi/media/trash?action=get\|empty` · `POST /sapi/media?action=restore` · `POST /sapi/trash/folder?action=restore` | Confirmed (live list + web bundle) |
| Labels / Albums | `POST /sapi/label?action=get&limit=N&shared_items=true {data:{}}` → `data.labels[]` | Confirmed live |
| Search | Client-side filter over enriched media listing | Confirmed (no server search endpoint) |

See [`roadmap.md`](roadmap.md) (`P3`) for the prioritized list of pending live captures.

## Backend platform: Funambol OneMediaHub (SAPI)

The OAuth `redirect_uri` is **`https://cloud.o2online.es/sapi/login/oauth`**. The `/sapi/` path is the
Funambol **SAPI** (Server API) namespace, so the backend is **Funambol OneMediaHub**, consistent with
Telefónica's long-standing Funambol relationship (Movistar Cloud). The client is built around the SAPI
resource model.

## Authentication: federated OpenID Connect (not a plain SAPI password POST)

Clicking "Acceder" on `cloud.o2online.es/login` redirects to O2's identity provider. Authentication is
an **OIDC / OAuth2 Authorization-Code flow**, followed by a code-to-session exchange at SAPI:

| Parameter | Observed value |
| --- | --- |
| Authorization server | `https://t3.o2online.es/acceso/` (Mi O2 identity — "Login App O2") |
| Login UI route | `#/accessUserPassO2` (a username/password path exists) — **default screen is phone number + SMS code** |
| `client_name` | `O2CLOUD_WEB` |
| `client_id` | `7f8afae4-30e7-4591-b4a8-4fc08d545d1d` (public web-client id) |
| `scope` | `openid` |
| `acr_values` | `2` (strong auth / step-up → **SMS OTP**) |
| `prompt` | `login+consent` |
| `display` | `page` |
| `response` handling | the IdP redirects to `redirect_uri` with an auth `code` + `state` |
| `redirect_uri` | `https://cloud.o2online.es/sapi/login/oauth` |
| `nonce`, `state` | per-session random (CSRF / replay protection) |
| custom | `vip_conf_mode=app` |

**Flow (observed):**

```
1. GET  cloud.o2online.es/login                     -> landing ("Acceder")
2. ->   t3.o2online.es/acceso/#/accessUserPassO2?... -> OIDC authorize (client_id=O2CLOUD_WEB, scope=openid, acr_values=2)
3. User authenticates at the Mi O2 IdP:
        phone number -> SMS one-time code   (default),  OR  username (DNI) / password  (with SMS step-up)
4. IdP -> 302 -> cloud.o2online.es/sapi/login/oauth?code=<authcode>&state=<state>
5. SAPI exchanges the code and establishes a SAPI session (cookie)
6. The web app calls /sapi/* with that session
```

Because `acr_values=2` forces an **SMS OTP**, a CLI cannot log in non-interactively with DNI +
password; the SMS one-time code is mandatory.

## Token mechanism (confirmed live)

- **Two credentials are required together:**
  1. **`JSESSIONID`** — the servlet **session cookie** (httpOnly), set at OIDC login. This is the
     primary session credential. It is **invisible to JavaScript** (`document.cookie` cannot read it)
     and to the CLI unless captured from the browser's request `Cookie` header.
  2. **`validationKey`** — a 32-hex token, sent both as a cookie **and** as `?validationkey=` on every
     call (an anti-CSRF / secondary token).
- **Proven:** `validationKey` alone (cookie + query) returns **HTTP 401** from curl/CLI but **200**
  in-browser; `JSESSIONID + validationKey` (cookie) returns **200** from curl/CLI. Token-only replay
  does not work.
- Client state is cached in `localStorage['omhls']` (plus `omhls.fingerprintKey`) — "OMH" =
  OneMediaHub.
- **CLI auth:** `o2cloud login --import-cookie - --verify` (piped via `stdin`; passing a literal
  cookie via `argv` emits a `stderr` warning) accepts a SAPI session captured from a logged-in
  `/sapi/*` request in DevTools (the `-b '…'` of "Copy as cURL"), which must contain `JSESSIONID` +
  `validationKey`. The full cookie header is stored in the OS keyring (scoped by profile, origin,
  and account) and replayed over HTTPS with `secure=True` cookies; `validationkey` is also sent as
  the query parameter. Re-run `login` when a request returns 401 (session expiry). The
  browser-assisted `o2cloud login` automates this capture. `o2cloud logout` ends the session
  with `POST /sapi/login?action=logout` (confirmed live 2026-12-09: empty `data`, and the same
  session answers HTTP 401 afterwards; other sessions of the account are unaffected) and then
  clears local credentials.

## Envelopes (confirmed)

- **Success:** `{ "data": { … }, "responsetime": <epoch-ms> }`
- **Error:** `{ "error": { "code": "…", "message": "…", "parameters": [], "cause": "…" }, "responsetime": <epoch-ms> }`
  (the HTTP status may still be `200` with an `error` body — the client must branch on `data` vs
  `error`.)

## Read endpoints (confirmed against a live session)

- **Quota / storage** — `GET /sapi/media?action=get-storage-space&softdeleted=true`
  → `data:{ quota, free, used, softdeleted, nolimit(bool), individual:{used,softdeleted} }` (bytes).
- **Account / profile** — `GET /sapi/profile?action=get`; extras: `POST /sapi/profile/properties?action=get`,
  `GET /sapi/profile/fields?action=list`, polling `GET /sapi/profile/changes?action=get`.
- **Subscription** — `GET /sapi/subscription?action=get`; **plan** `GET /sapi/subscription/plan?action=get`
  → `data.plans[]{ name, price, currency, period, quota, nolimit }`; `GET /sapi/subscription/history?action=get`.
- **Root folder** — `GET /sapi/media/folder/root?action=get` → `data.folders[0]` (`id`, `name: "/"`, `magic: true`).
- **Child folder listing (hierarchical)** — `GET /sapi/media/folder?action=list&parentid=<id>` → `data.folders[]{ name, id(number), parentid(number), status, magic(bool), offline(bool), creationdate, modificationdate, date(epoch-ms) }`.
- **All folders (flat)** — `POST /sapi/media/folder?action=get` → `data.folders[]` (returns every folder in the account; ignores `parent` in body).
- **Media/file listing** — `GET /sapi/media?action=get&limit=N&offset=M&folderid=<id>` → `data:{ media[], more(bool) }` (`offset` paginates; `folderid` scopes to a single folder).
- **Counts** — `GET /sapi/media/<file|picture|video|audio>?action=count` → `data:{ count }`.
- **Media sets & folder links** — `GET /sapi/media/set?action=list-media-sets` → `data.links[]`; `POST /sapi/link?action=get {data:{}}` → `data.links[]` (shared folders).
- **Labels / albums** — `POST /sapi/label?action=get&limit=100&shared_items=true` with JSON body `{"data":{}}` → `data:{ labels[], more(bool) }`.
- Miscellaneous: `GET /sapi/features`, `GET /sapi/system/information?action=get`,
  `GET /sapi/system/country?action=get`, `POST /sapi/family?action=get`,
  `GET /sapi/externalservice?action=get`, `POST /sapi/link?action=get`,
  `GET /sapi/media/picoftheday?action=get`.

## Media item schema (confirmed)

- **Listing** `/sapi/media?action=get&limit=N` returns **sparse** items: `{ id, date(epoch-ms),
  mediatype("file"|"picture"|"video"|"audio"), status("U"=uploaded/valid), userid }`.
- **Detail (confirmed live across all 4 types)** — `POST /sapi/media/<type>?action=get` with
  `{"data":{"ids":[<id>,…]}}` → `data.<plural>[]` (`files` / `pictures` / `videos` / `audios`),
  each with `{ id, url, date, creationdate, modificationdate, uploaded, size, name, mediatype,
  status, etag, folder(int), softdeleted }`. (Sending `files:[{id}]` to `/media/picture` is ignored
  and returns all pictures; `POST /sapi/media?action=get {data:{ids:[{id}]}}` returns `MED-1000`.)
- **Download (confirmed live)** — the detail **`url`** is a **host-relative signed path**:
  `/sapi/download/file?action=get&k=<signature>&node=<n>`. The `k=` token **self-authenticates**. Make
  it **absolute** (`https://cloud.o2online.es` + path) and GET it → 200, file bytes,
  `Content-Disposition`. **Client hardening:** `o2cloud` requires `https://`, blocks private,
  loopback, link-local, and off-origin download URLs (SSRF defense), and caps redirects at 3 hops
  without HTTP downgrade or cross-host `Cookie` forwarding. **Gotcha:** never fetch the relative
  `/sapi/…` path via an httpx client whose `base_url` ends in `/sapi` — it becomes
  `/sapi/sapi/download/file`, and the server returns the SPA HTML shell (200), not the file.
  (`action=export` is a share/zip-link generator, not a direct download.)

## Mutations (captured via a controlled test upload/delete)

- **Gotcha (`X-deviceid`):** do **not** send `X-deviceid` on regular `cloud.o2online.es/sapi/*`
  requests — O2 rejects it with **HTTP 403 Forbidden**. Send `X-deviceid: web-<id>` only on
  `upload.cloud.o2online.es/sapi/upload?action=save`.
- **Upload (confirmed live)** — `POST https://upload.cloud.o2online.es/sapi/upload?action=save`
  (**dedicated upload host**), body **multipart `FormData`** with **two parts**: `data` = JSON
  `{"data":{name,size,modificationdate,creationdate,folderid?}}` and `file` = the raw bytes. Headers:
  **`X-deviceid: web-<id>`**, `Origin`/`Referer: https://cloud.o2online.es` (do not send
  `x-funambol-file-size` on `/sapi/upload?action=save`). **Date format:** `modificationdate`/`creationdate`
  MUST be the compact UTC string **`YYYYMMDDThhmmssZ`** — epoch-ms is rejected with `COM-1008`.
  **Response JSON:** `{ success, id, etag, status, type }`. Single-file limit reported by
  `GET /sapi/system/information` is `4096 MiB` (`sapi.upload.max-size-in-mb`); for large files
  (>50 MiB) the web uploader appends `&acceptasynchronous=true`. **Eventual consistency:** after
  upload the item may take a few seconds to appear in listings; poll
  `POST /sapi/media?action=get-validation-status`.
- **Rename / move media item** — `POST /sapi/upload/<type>?action=save-metadata` with
  `application/x-www-form-urlencoded` field `data={"data":{"id":<id>,"name"?:<name>,"folderid"?:<int>}}`.
- **Delete (permanent)** — `POST /sapi/media?action=delete` body `{"data":{"ids":[<id>,…]}}` (works
  across all media types). **Soft-delete (trash)** — `POST /sapi/media/<type>?action=delete&softdelete=true`
  body `{"data":{"<plural>":[<id>,…]}}`.
- **Download (confirmed)** — get item detail (`POST /sapi/media/<type>?action=get {data:{ids:[id]}}`),
  then GET its **`url`** field (made absolute against `https://cloud.o2online.es`) → file bytes +
  `Content-Disposition`. `action=export` is an email-share endpoint, not a direct download.
- **mkdir / rename folder (confirmed live)** — `POST /sapi/media/folder?action=save` body
  `{"data":{"magic":false,"offline":false,"name":<name>,"parentid":<int>,"id"?:<int>}}` →
  `data.folder{id,name,lastupdate}`.
- **Delete folder** — permanent: `POST /sapi/media/folder?action=delete {data:{folders:[<int>]}}`
  (returns **HTTP 200 with empty body**); soft-delete: `POST /sapi/media/folder?action=softdelete {data:{ids:[<int>]}}`.
- **Folder item membership** — `POST /sapi/media/folder?action=add-item|remove-item` body
  `{"data":{"items":[<id>],"folderid":<int>}}`.
- **Copy (server-side)** — `POST /sapi/media/file?action=copy` body `{"data":{"id":<id>,"parentid":<int>,"name"?:<name>}}`.
- **File versioning** — `/sapi/media/revision?action=get` / `action=restore`.
- **Trash** — list: `POST /sapi/media/trash?action=get {data:{"max-page-size":200}}` (cursor pagination
  via `{data:{cursor}}`) → `data.entries[]` (`type: "media" | "folder"`); empty:
  `POST /sapi/media/trash?action=empty`; restore media: `POST /sapi/media?action=restore {data:{<plural>:[id]}}`;
  restore folder: `POST /sapi/trash/folder?action=restore {data:{id:<int>}}`.
- **Shares** — media set: `POST /sapi/media/set?action=save {data:{set:{items:[<int>],description:""}}}`,
  update expiry/password: `action=update`, revoke: `action=delete {data:{ids:[<int>]}}`;
  folder link (confirmed live): `POST /sapi/link/folder?action=save {data:{folderid:<int>}}`,
  list: `POST /sapi/link?action=get {data:{}}`, revoke: `POST /sapi/link?action=delete {data:{ids:[<int>]}}`.
- **Search** — confirmed via web bundle: there is no server-side media search endpoint; the web
  portal and CLI filter client-side over enriched listings.

## Full action map (from the app bundle — resources × actions)

`media/file`: get, count, delete, copy, export · `media/picture|video|audio`: get, count, delete, export ·
`media/folder`: get, save, list, delete, softdelete, add-item, remove-item, zip · `media/folder/root`: get ·
`media/revision`: get, restore · `media/set`: get, save, delete, list-media-sets · `media/trash`, `trash/folder` ·
`download/thumbnail`: get · plus profile / subscription / system / link / contact / features (read).

## Client auth strategy

A CLI cannot authenticate with DNI + password non-interactively, because the IdP requires an **SMS
OTP** (`acr_values=2`). Options, best first:

1. **Browser-assisted login with session reuse (recommended).** `o2cloud login` opens the real Mi O2
   OIDC page; the user enters credentials + SMS code; the CLI captures the resulting SAPI session
   cookies (including the httpOnly `JSESSIONID`) and stores them in the OS keyring. This is the most
   robust path given SMS 2FA.
2. **Reuse the mobile app's long-lived token.** The mobile app persists a long-lived token after the
   first SMS login. Recovering that token/refresh mechanism is not feasible from a laptop CLI (see
   [`apk-analysis.md`](apk-analysis.md)).
3. **Manual token/cookie import.** `o2cloud login --import-cookie` accepts a SAPI session captured from
   a browser DevTools session — a pragmatic fallback that needs no Playwright.

## Fingerprints (for app-mimicking headers)

- IdP host `t3.o2online.es/acceso/`, assets under `/acceso/images`, font `OnAir-Regular.woff2`.
- SAPI host `cloud.o2online.es`, namespace `/sapi/`.

## SAPI capability status & pending capture evidence (`src/o2cloud/capabilities.py`)

`o2cloud` keeps a machine-readable capability registry (`src/o2cloud/capabilities.py`, also exposed
at `GET /api/v1/capabilities` in `o2cloud serve web`) separating confirmed endpoints from
bundle-observed actions awaiting sanitized live HAR evidence:

| Capability | Status | Notes / Required Evidence |
| --- | --- | --- |
| File CRUD, rename/move, server-side copy, soft/hard delete | `supported` | Confirmed live; 4 GiB upload limit enforced in dry-run & live; `get-validation-status` classified explicitly. |
| Folder same-parent rename | `supported` | Confirmed via `POST /sapi/media/folder?action=save`. |
| Cross-parent folder move (native SAPI) | `pending_capture` | Needs sanitized live HAR confirming `parentid` mutation & overwrite semantics. |
| Cross-parent folder move (`mv --copy-and-trash`) | `composed` | Safe 3-step `copy_detailed → verify_tree → soft-delete source` workflow gated on explicit flag. |
| Share media-set (single/multi-item) & folder links | `supported` | Verified server expiry (`expiry_confirmed`); partial expiry-update failure preserves `id` + `revoke_hint` (exit `8`). |
| Share passwords / recipient ACLs | `pending_capture` | Needs live capture proving payload fields & server enforcement. |
| Trash paginated list, batch restore & confirmed empty | `supported` | Ambiguous numeric IDs across folder/media raise `ConflictError` unless `--type` is provided. |
| Trash selective permanent delete / custom restore destination | `pending_capture` | Needs live capture proving selective purge / target-path payload. |
| Albums read (`labels`) | `supported` | `POST /sapi/label?action=get`. |
| Albums write & membership, file revisions, thumbnails, ZIP download, email export | `pending_capture` | Bundle-observed only; blocked from claiming support until sanitized live captures exist. Email export is an external action and will require separate opt-in permission. |

## Local Product HTTP API v1 (separate from SAPI and WebDAV)

`o2cloud serve web` exposes a versioned, loopback-only Product HTTP API under `/api/v1/...` with a
machine-readable OpenAPI 3.1 document at `GET /api/v1/openapi.json`. It is protected by a
per-session `X-O2Cloud-Token` header, strict `Host` + exact `Origin` + `Sec-Fetch-Site`
anti-DNS-rebinding/CSRF checks, per-response cryptographic CSP nonces (no `'unsafe-inline'`), and a
zero-`innerHTML` DOM; `POST /api/v1/session/import` requires `verify=true` (HTTP 403 in
`--read-only`, HTTP 400 in read-write). Responses emit allow-listed `to_public_dict()` DTOs
(`MediaItem`, `Account`, `Plan`, `ShareLink`, `TrashItem`, `Label`), and zero O2 credentials leave
the local backend. It is strictly separated from both raw O2 SAPI and the RFC 4918 WebDAV bridge
(`o2cloud serve webdav`).
