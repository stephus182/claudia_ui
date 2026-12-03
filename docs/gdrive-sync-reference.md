# GDrive Sync Reference

`claudia/gdrive_sync.py` — `GDriveSync` class, auto-enabled when `GOOGLE_DRIVE_FOLDER_ID` is
set. No new env vars required.

## What syncs

| File | Direction | When |
|---|---|---|
| `claudia.db` | Drive → local | Session start (first session per process, before DB opens). **Freshness guard:** skipped when the local DB (incl. `-wal` mtime) is newer than the Drive copy's `modifiedTime` — an older Drive copy never overwrites a newer local DB. Stale `-wal`/`-shm` sidecars are removed before the downloaded file lands. |
| `claudia.db` | local → Drive | Session stop (after `close_session`). Uploads a **WAL-consistent snapshot** made with `sqlite3.Connection.backup()` — never the live file, so commits still in `claudia.db-wal` are included and concurrent checkpoints can't tear the upload. |
| `context.md` | Drive → memory | Every session start (overrides local file if present on Drive) |
| `principles.md` | Drive → memory | Every session start (overrides local file if present on Drive) |

**Temporary copies, and the ones a dead process leaves (gap #90, 2026-10-01).** Both
transfers write a temporary copy of `claudia.db` beside it and remove it on the way out: the
download lands Drive's copy in `tmp….db.tmp` before it replaces the database, and the upload
sends the snapshot from `tmp….upload.tmp`. A process that dies mid-transfer cannot remove its
copy, so **each transfer first removes the copies an earlier process left** — and any SQLite
`-journal`, `-wal` or `-shm` beside one — logging a WARNING that names them. Only a copy older
than the running process goes: two sessions can close at once, so a newer one may be a
transfer in flight. Never raises; a copy that cannot be removed is logged and the transfer
goes on. Six such copies, written 2026-08-10 → 09-25, were found in `data/` on 2026-09-30;
every content row in them was already in `claudia.db` (read-only comparison, 2026-10-01 — only
the full-text index's internal segments differed). The core's
`GDriveCache.upload_account_sqlite` writes the same kind of snapshot beside `store.db`; it sweeps
by the same rule since core 2.2.0.

**Shared credentials, independent implementations:** `GDriveSync` (this file's module) and
`ibkr_core_mcp`'s `GDriveCache` both read `GDRIVE_TOKEN_FILE`/`GDRIVE_CREDENTIALS_FILE` from
the same `Config`/env vars — one Drive OAuth client, shared because both run in the same
process (claudia_ui imports ibkr_core_mcp directly). They are not in a service/client
relationship: each builds its own `googleapiclient.discovery.build("drive", "v3", ...)`
service object. As of 2026-07-10 both delegate the actual credential load/refresh/persist
logic to the shared `ibkr_core_mcp.gdrive_auth` module (see
`docs/plans/archive/gdrive/2026-07-10-gdrive-auth-dedup-design.md`). Since core 2.2.0 neither
class signs in: with no usable token each raises, naming the core's sign-in command,
`python -m ibkr_core_mcp.gdrive_auth`, which the operator runs once in a terminal (opening a
browser) — `GDriveSync`'s message adds `--env-file` with ClaudIA's `.env`
(`gdrive_sync.sign_in_instruction()`), so the command reads ClaudIA's settings whatever the
install. Without it the command looks for a `.env` upward from the core's own folder, which
reaches ClaudIA's only when the core is installed inside ClaudIA's `.venv`. The instruction is
built on the core's `SIGN_IN_COMMAND`, with the path quoted for the shell, and
`tests/test_gdrive_sync.py` runs the core's own `main` on it, split as a shell splits it, to
check that it asks for the token file, and the scope, that `GDriveSync` asks for (2026-12-02;
for settings held in `.env` as absolute paths and absent from the environment, which would
win over the file for both).

## Drive folder layout

```
<GOOGLE_DRIVE_FOLDER_ID>/              ← root ClaudIA folder
  context.md                           ← ClaudIA persona (optional, upload manually)
  principles.md                        ← trading rules (optional, upload manually)
  db/                                  ← GDRIVE_DB_FOLDER_ID (auto-created by GDriveSync)
    claudia.db                         ← conversation history
  market_data/                         ← GDRIVE_CACHE_FOLDER_ID (auto-created by GDriveCache)
    manifest.json                      ← market data index
    AAPL_1D_1Y_2026-01-01.parquet      ← OHLCV cache
    ...
  account_data/                        ← GDRIVE_ACCOUNT_FOLDER_ID (auto-created; ibkr_core_mcp Flex sync)
    ClaudIA_Full_Activity_*.xml        ← manual Flex archive
    flex_U*.xml                        ← auto-synced Flex archive
    store.db                           ← ibkr_core_mcp trade store backup
  web_docs/                            ← GDRIVE_WEB_DOCS_FOLDER_ID (auto-created; firecrawl_crawl/search)
    ...
```

All four subfolders are auto-created on first use. Set `GDRIVE_DB_FOLDER_ID`,
`GDRIVE_CACHE_FOLDER_ID`, `GDRIVE_ACCOUNT_FOLDER_ID`, or `GDRIVE_WEB_DOCS_FOLDER_ID`
explicitly to point to pre-existing folders instead.

## First-time setup on a new machine

1. Create (or reuse) a Google Drive folder for ClaudIA. Get its ID from the URL:
   `drive.google.com/drive/folders/<FOLDER_ID>`
2. Set `GOOGLE_DRIVE_FOLDER_ID=<FOLDER_ID>` in `.env`
3. Start ClaudIA — it downloads `claudia.db` (from the `db/` subfolder) on session start.
   Both `db/` and `market_data/` subfolders are auto-created on first use.
4. To enable Drive context/principles: upload `docs/context.md` and `docs/principles.md`
   to the **root** folder via the Drive web UI (not inside `db/`)

## Hot-reload behavior

Drive texts are fetched once per session start. The watchdog still watches local files —
editing `docs/context.md` while a session runs clears the Drive override and uses the local
file from the next message.

## Error handling

All Drive operations are non-fatal. On any failure (no token, network error, tampered file):

| Operation | On failure |
|---|---|
| `download_db` at start | Log warning; use existing local `claudia.db` |
| `download_db` sees older Drive copy | Log warning; keep newer local DB (freshness guard); it syncs to Drive at session end |
| `upload_db` at stop | Log warning; local copy preserved; syncs next session (freshness guard protects it across a process restart) |
| `read_text` for context/principles | Log warning; fall back to local `docs/` files |
| `ping()` (connectivity poll) | Returns `False`; status light turns red; no exception raised |

**Thread safety (gap #61, 2026-09-24): one `httplib2.Http` per request, Google's documented
pattern.** httplib2 is not thread-safe, and the client library's own guidance is that "each
thread that you are making requests from must have its own instance of `httplib2.Http()`"
([Thread Safety](https://googleapis.github.io/google-api-python-client/docs/thread_safety.html),
scraped 2026-09-24, page last changed 2021-10-21). `GDriveSync._get_service()` builds the
service exactly as that page shows: `build(..., requestBuilder=build_request,
http=authorized_http)`, where `build_request` wraps each request in a new `AuthorizedHttp`
over a fresh `httplib2.Http()`. Chunked downloads and resumable uploads reuse their own
request's `.http` (verified in the installed google-api-python-client 2.198.0), so they are
covered without any change at their call sites. Callers need no lock, and a new call site adds
no hazard. `tests/test_gdrive_sync.py::test_every_request_gets_its_own_http` pins it against
the real `build()`.

Why it matters: until that change the service bound one connection shared by every
`.execute()`. On 2026-09-23 the status checker's Drive ping and another Drive read, most likely
a second browser session's init (another Chrome tab was open), ran on it at the same instant.
The result was a `SIGABRT`: a double free inside OpenSSL killed the whole process. A lock would
only have protected the callers that remembered to take it, which is how `_init_lock` failed.
Do not replace the vendor pattern with a lock.

Reproduced on demand on 2026-09-24 against real Drive, with 8 threads sharing one `GDriveSync`:

- **Old code:** 2 of 3 runs crashed in OpenSSL (SIGSEGV; a double free), and the run that
  survived failed 90 of 120 calls.
- **With the pattern:** 3 of 3 runs completed, 360 of 360 calls succeeded, and there were no crashes.

Since core 2.2.0 the core's `GDriveCache` (`ibkr_core_mcp/cache.py`) and the web scraper's Drive
client build through one function with the same pattern (register F17); until then the cache
shared one connection.

**Upload lock:** `upload_db` uses `threading.RLock` (reentrant) because `_find_file`
calls `_get_service()`, which also acquires the same lock. A plain `Lock` would deadlock
when `upload_db` is called while a session is active.
