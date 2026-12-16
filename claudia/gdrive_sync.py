"""GDrive sync for claudia.db, context.md, and principles.md.

Downloads claudia.db from Drive at session start; uploads at stop.
Reads context.md / principles.md from Drive if present (fallback: local files).

Enabled automatically when GOOGLE_DRIVE_FOLDER_ID is set.
Never signs in: it needs a usable token, which the core's sign-in command makes
(`sign_in_instruction()`). Since core 2.2.0 nothing signs in by itself, `GDriveCache` included.
"""

from __future__ import annotations

import io
import logging
import re
import shlex
import shutil
import sqlite3
import stat
import tempfile
import threading
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httplib2
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.http import HttpRequest, MediaFileUpload, MediaIoBaseDownload
from ibkr_core_mcp.config import Config
from ibkr_core_mcp.gdrive_auth import SIGN_IN_COMMAND, load_or_refresh_credentials

from claudia import env_file

log = logging.getLogger(__name__)

_SCOPES = ["https://www.googleapis.com/auth/drive"]
_DB_FILENAME = "claudia.db"
# "The WAL header is 32 bytes in size", and "each frame consists of a 24-byte frame-header
# followed by a page-size bytes of page data" — https://www.sqlite.org/fileformat2.html#walformat
# (read 2026-09-29). A -wal of at most this size holds no frame, so no data.
_WAL_HEADER_BYTES = 32

# The temporary copies of claudia.db this module writes beside it: `download_db` lands Drive's
# copy in one before it replaces the database, `upload_db` uploads a consistent snapshot from
# another. One definition for writing them and for sweeping them (`_sweep_stranded_copies`).
_TEMP_PREFIX = "tmp"
_DOWNLOAD_SUFFIX = ".db.tmp"
_UPLOAD_SUFFIX = ".upload.tmp"
# Such a copy, or a sidecar SQLite left beside one: the prefix, `tempfile`'s random part
# (lower-case letters, digits, `_` — `tempfile._RandomNameSequence`), one of the two suffixes,
# then at most one of SQLite's own.
_TEMP_COPY = re.compile(
    rf"{re.escape(_TEMP_PREFIX)}[a-z0-9_]+"
    rf"(?:{re.escape(_DOWNLOAD_SUFFIX)}|{re.escape(_UPLOAD_SUFFIX)})(?:-journal|-wal|-shm)?"
)
# When this module was imported. Every copy this process writes is newer; every copy an
# earlier process left is older.
_STARTED = time.time()


def sign_in_instruction() -> str:
    """How the operator signs in to Google Drive: the core's command, with ClaudIA's `.env`.

    The command is the core's `SIGN_IN_COMMAND`, so the text cannot drift from it (operator,
    2026-12-02: "use the core def and keep it consistent"). `--env-file` makes it read
    `GDRIVE_TOKEN_FILE` and `GDRIVE_CREDENTIALS_FILE` from ClaudIA's `.env` whatever the
    install, as the core's consumers guide asks of a host that keeps them there; a value set in
    the environment still wins, for the command as for ClaudIA. Without it the command looks
    for a `.env` upward from the core's own folder, which reaches ClaudIA's only when the core
    is installed inside ClaudIA's `.venv` — with the developer override it finds the core
    checkout's, or none, and then uses `~/.ibkr_core/token.json`. The path is quoted for a
    POSIX shell, so a folder name with a space pastes as one argument (a Windows port adds its
    own quoting), and read at call time, so the suite's stand-in is the one a test sees. One
    text, for the token error in `_get_service` and the Drive button's failure line
    (`panel_app`).
    """
    return (
        "in a terminal with ClaudIA's .venv active, run "
        f"{SIGN_IN_COMMAND} --env-file {shlex.quote(str(env_file.ENV_FILE))}"
    )


def _sweep_stranded_copies(directory: Path) -> None:
    """Remove the temporary copies of claudia.db an earlier process left in `directory`.

    **Never raises** — this is housekeeping before a transfer, never a reason to fail one.

    Both transfers write a copy beside the database and remove it on the way out, in a
    `finally` (upload) or an `except` (download). A process that dies mid-transfer runs
    neither, so the copy stays: six were found in `data/` on 2026-09-30, written between
    2026-08-10 and 09-25 (gap #90) — private data accumulating where nothing reads it. SQLite
    opens both copies, so a death can strand a `-journal`, `-wal` or `-shm` beside one too.

    **Only a copy older than this process is removed.** Two sessions can close at once and
    the upload lock covers only the Drive call, so a copy written since this process started
    may be another transfer in flight; an earlier process's copy predates this one. Ownership
    by process id would need a liveness check, and `os.kill(pid, 0)` terminates the process
    on Windows. Not covered: a second ClaudIA process on the same `data/`, which is not a
    supported setup — its copy in flight could predate this process.
    """
    try:
        candidates = [p for p in directory.iterdir() if _TEMP_COPY.fullmatch(p.name)]
    except FileNotFoundError:
        return
    except OSError as exc:
        log.warning("Could not list %s for leftover copies of claudia.db: %s", directory, exc)
        return
    removed: list[str] = []
    for path in candidates:
        try:
            st = path.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_mtime >= _STARTED:
                continue
            path.unlink()
        except OSError as exc:
            log.warning("Could not remove %s, a leftover copy of claudia.db: %s", path.name, exc)
            continue
        removed.append(path.name)
    if removed:
        log.warning(
            "Removed %d leftover temporary file(s) of claudia.db transfers from %s — an "
            "earlier process stopped mid-transfer: %s",
            len(removed),
            directory,
            ", ".join(sorted(removed)),
        )


class GDriveSync:
    """Sync claudia.db (and optionally context/principles) to Google Drive.

    **Thread-safe by construction since gap #61 (2026-09-24), the way Google documents.**
    httplib2 is not thread-safe, and Google's answer is that "each thread that you are
    making requests from must have its own instance of `httplib2.Http()`"
    (https://googleapis.github.io/google-api-python-client/docs/thread_safety.html).
    `_get_service()` builds the service with that page's `requestBuilder`, so every request
    runs on its own `AuthorizedHttp` over a fresh `httplib2.Http` (a media transfer's chunks
    reuse their own request's, in sequence on one thread). No caller needs to know about a lock, and a new call site adds no
    hazard. The cost is one TLS handshake per request, negligible at this module's rate
    (a status ping every 60 s, a few calls per session start and stop).

    Before the fix the cached service bound ONE connection shared by every `.execute()`,
    and on 2026-09-23 two threads reading it at once aborted the process (`SIGABRT`, a
    double free in OpenSSL's TLS read buffer). Keep to the vendor pattern above: do not
    replace it with a lock, and do not build a service with `credentials=` alone.

    `_lock` guards the construction of `self._service`, and `upload_db` holds it across
    find + create/update so two closing sessions cannot create two `claudia.db` files.
    """

    def __init__(self, config: Config) -> None:
        """Initialise sync state. Call download_db() / upload_db() to trigger actual I/O.

        _resolved_db_folder is an empty string until the first call that needs the folder
        (lazy resolution via _resolve_db_folder). RLock is reentrant because upload_db()
        calls _find_file() which calls _get_service() — all three acquire the same lock.
        """
        self._config = config
        self._service: Any = None
        self._resolved_db_folder: str = ""
        self._lock = threading.RLock()

    def _get_service(self) -> Any:
        """Return an authenticated Drive API v3 service object (cached per instance).

        Delegates token loading and refresh to the core's
        `gdrive_auth.load_or_refresh_credentials`, the function behind the core's own Drive
        classes (`require_credentials`). It never signs in — since core 2.2.0 nothing does by
        itself: with no usable token it raises, and the message says how to sign in
        (`sign_in_instruction()`).

        Source (Drive API v3 service): https://developers.google.com/drive/api/reference/rest/v3
        """
        with self._lock:
            if self._service:
                return self._service
            creds = load_or_refresh_credentials(self._config.gdrive_token_file, _SCOPES)
            if creds is None:
                raise RuntimeError(
                    "Google Drive is not signed in: no usable token at "
                    f"{self._config.gdrive_token_file}. To sign in once, {sign_in_instruction()}"
                )

            # Google's documented pattern, verbatim in shape: a `requestBuilder` that gives
            # every request its own `AuthorizedHttp` over a fresh `httplib2.Http`, because
            # httplib2 is not thread-safe (gap #61). Media transfers are covered too:
            # `MediaIoBaseDownload` and resumable `next_chunk` use the request's own `.http`.
            # Source: https://googleapis.github.io/google-api-python-client/docs/thread_safety.html
            def build_request(http: Any, *args: Any, **kwargs: Any) -> HttpRequest:
                """Return an HttpRequest on its own new AuthorizedHttp; `http` is unused."""
                new_http = AuthorizedHttp(creds, http=httplib2.Http())
                return HttpRequest(new_http, *args, **kwargs)

            authorized_http = AuthorizedHttp(creds, http=httplib2.Http())
            self._service = build("drive", "v3", requestBuilder=build_request, http=authorized_http)
            return self._service

    def _resolve_db_folder(self) -> str:
        """Return the Drive folder ID for claudia.db, auto-creating 'db/' if needed.

        Uses files().list() to search by name within the root folder (not a recursive
        search — parent constraint scopes it). On first run the 'db/' subfolder does not
        exist, so files().create() with mimeType=application/vnd.google-apps.folder creates
        it. Result is cached in _resolved_db_folder for the process lifetime.

        Source: https://developers.google.com/drive/api/reference/rest/v3/files/list
        Source: https://developers.google.com/drive/api/reference/rest/v3/files/create
        """
        if self._config.gdrive_db_folder_id:
            return self._config.gdrive_db_folder_id
        if self._resolved_db_folder:
            return self._resolved_db_folder
        svc = self._get_service()
        parent = self._config.gdrive_folder_id
        results = (
            svc.files()
            .list(
                q=(
                    f"name='db' and '{parent}' in parents "
                    "and mimeType='application/vnd.google-apps.folder' and trashed=false"
                ),
                fields="files(id)",
            )
            .execute()
        )
        files = results.get("files", [])
        if files:
            self._resolved_db_folder = str(files[0]["id"])
        else:
            meta = {
                "name": "db",
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent],
            }
            f = svc.files().create(body=meta, fields="id").execute()
            self._resolved_db_folder = str(f["id"])
            log.info("Created 'db/' subfolder in Drive for claudia.db")
        return self._resolved_db_folder

    @staticmethod
    def _download_chunked(downloader: MediaIoBaseDownload) -> None:
        """Pump a Drive download to completion, one chunk per iteration."""
        done = False
        while not done:
            _, done = downloader.next_chunk()

    def _find_file(self, name: str, folder_id: str | None = None) -> str | None:
        """Return Drive file ID for name in folder_id (default: root folder), or None.

        The `trashed=false` clause is required — Drive search includes trashed files by
        default, and a recently-deleted claudia.db would be returned without it.

        Source: https://developers.google.com/drive/api/reference/rest/v3/files/list
        """
        svc = self._get_service()
        fid = folder_id if folder_id is not None else self._config.gdrive_folder_id
        # name is always a hardcoded constant ("claudia.db", "context.md", "principles.md")
        # fid is a Drive folder ID from config or a previous files().create() response.
        # Neither is user-controlled — do not add a parameter that accepts external input here
        # without sanitizing the value first (single quote in name breaks the query).
        results = (
            svc.files()
            .list(
                q=f"name='{name}' and '{fid}' in parents and trashed=false",
                fields="files(id)",
            )
            .execute()
        )
        files = results.get("files", [])
        return files[0]["id"] if files else None

    def ping(self) -> bool:
        """Return True if Drive API is reachable and credentials are valid.

        Source: https://developers.google.com/drive/api/reference/rest/v3/files/list
        """
        try:
            svc = self._get_service()
            svc.files().list(pageSize=1, fields="files(id)").execute()
            return True
        except Exception:
            return False

    def reconnect(self) -> bool:
        """Drop the cached service, re-authenticate, and return `ping()`'s verdict.

        The Drive button's click (panel_action_bar) — a reconnect, not a check: the cached
        service is exactly what a stale or revoked token lives in, so `ping()` alone would
        keep failing for the same reason. `load_or_refresh_credentials` refreshes an
        expired token in place; it never opens a browser (see `_get_service`).
        """
        with self._lock:
            self._service = None
        return self.ping()

    def download_db(self, local_path: Path) -> bool:
        """Download claudia.db from Drive to local_path.

        Returns True if found and downloaded; False if not on Drive (first run).
        On error: logs warning, returns False — caller continues with local/empty DB.

        Download uses MediaIoBaseDownload with next_chunk() for streaming — same chunked
        approach as the Google Drive Python client docs recommend for binary files.
        A temp file is used so a failed download never overwrites a good local copy.
        PRAGMA integrity_check validates the downloaded file before it replaces local.

        Copies an earlier process left beside the database are swept first, before any early
        return (`_sweep_stranded_copies`, gap #90).

        Source (files.get_media): https://developers.google.com/drive/api/reference/rest/v3/files/get
        Source (MediaIoBaseDownload): https://developers.google.com/drive/api/guides/manage-downloads
        """
        _sweep_stranded_copies(local_path.parent)
        try:
            svc = self._get_service()
            db_folder = self._resolve_db_folder()
            file_id = self._find_file(_DB_FILENAME, db_folder)
            if file_id is None:
                log.info("claudia.db not found on Drive (first run or not yet uploaded)")
                return False

            # Freshness guard: if the previous end-session upload failed and the
            # process restarted, the Drive copy is OLDER than the local DB —
            # replacing it would silently lose the last session. Compare Drive
            # modifiedTime (RFC 3339) against the local mtime (including the -wal
            # sidecar: in WAL mode the main file's mtime does not advance on writes).
            # Source: https://developers.google.com/drive/api/reference/rest/v3/files
            #
            # Only a -wal that holds a frame counts. A read-only open creates the sidecar
            # when it is missing (SQLite >= 3.22.0, https://www.sqlite.org/wal.html,
            # "Read-Only Databases"), and on 2026-09-29 a 0-byte -wal left by a read-only
            # query made this guard report Drive as "older than local" over a database
            # nobody had written — had Drive really been newer, its copy would have been
            # skipped here and overwritten at session end.
            if local_path.exists():
                meta = svc.files().get(fileId=file_id, fields="modifiedTime").execute()
                drive_mtime = datetime.fromisoformat(meta["modifiedTime"])
                local_ts = local_path.stat().st_mtime
                wal = Path(str(local_path) + "-wal")
                if wal.exists() and wal.stat().st_size > _WAL_HEADER_BYTES:
                    local_ts = max(local_ts, wal.stat().st_mtime)
                local_mtime = datetime.fromtimestamp(local_ts, tz=UTC)
                if local_mtime > drive_mtime:
                    log.warning(
                        "claudia.db on Drive (%s) is older than local (%s) — keeping "
                        "local; it will sync to Drive at session end",
                        drive_mtime.isoformat(),
                        local_mtime.isoformat(),
                    )
                    return False

            local_path.parent.mkdir(parents=True, exist_ok=True)
            # delete=False + explicit close() below is deliberate: the path is reused after
            # closing (sqlite3.connect, then shutil.move) — a `with` block would keep the fd
            # open across that. try/except below unlinks it on any failure.
            tmp_fd = tempfile.NamedTemporaryFile(  # noqa: SIM115
                dir=local_path.parent, prefix=_TEMP_PREFIX, suffix=_DOWNLOAD_SUFFIX, delete=False
            )
            tmp_path = Path(tmp_fd.name)
            try:
                downloader = MediaIoBaseDownload(tmp_fd, svc.files().get_media(fileId=file_id))
                self._download_chunked(downloader)
                tmp_fd.flush()
                tmp_fd.close()

                conn = sqlite3.connect(str(tmp_path))
                try:
                    row = conn.execute("PRAGMA integrity_check").fetchone()
                    if row[0] != "ok":
                        log.warning(
                            "claudia.db from Drive failed integrity_check (%s) — ignoring",
                            row[0],
                        )
                        tmp_path.unlink(missing_ok=True)
                        return False
                except sqlite3.DatabaseError as exc:
                    log.warning("claudia.db from Drive is corrupt (%s) — ignoring", exc)
                    tmp_path.unlink(missing_ok=True)
                    return False
                finally:
                    conn.close()

                # Remove stale WAL/SHM sidecars from a crashed prior run BEFORE the
                # new file lands — SQLite would otherwise replay old WAL frames into
                # the freshly downloaded database on first open.
                Path(str(local_path) + "-wal").unlink(missing_ok=True)
                Path(str(local_path) + "-shm").unlink(missing_ok=True)
                shutil.move(str(tmp_path), local_path)
                log.info("Downloaded claudia.db from Drive to %s", local_path)
                return True
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
        except Exception as exc:
            log.warning("GDriveSync.download_db failed: %s — continuing with local DB", exc)
            return False

    def upload_db(self, local_path: Path) -> bool:
        """Upload local_path as claudia.db to Drive (create or update in-place).

        Returns True when the bytes reached Drive; False when there was nothing to
        upload or the attempt failed. On error: logs warning and returns False — local
        copy is preserved, data not lost, and the failure is never raised into a
        cleanup path.

        **The return value is the point (gap #5).** This used to return None and catch
        everything internally, which made the caller's `except` unreachable — so a
        session could render "claudia.db → Drive ✅" when nothing had been uploaded.
        `download_db` has always returned bool; the asymmetry was the defect.

        files().update() patches an existing file's content without changing metadata or
        sharing settings. files().create() is only called when no file exists yet (first
        upload). The lock prevents a duplicate-file race when two sessions close concurrently.

        Source (files.update): https://developers.google.com/drive/api/reference/rest/v3/files/update
        Source (files.create): https://developers.google.com/drive/api/reference/rest/v3/files/create
        Copies an earlier process left beside the database are swept first, even when there
        is nothing to upload (`_sweep_stranded_copies`, gap #90): this `finally` cannot run in a
        process that dies mid-upload.

        Source (MediaFileUpload): https://developers.google.com/drive/api/guides/manage-uploads
        """
        _sweep_stranded_copies(local_path.parent)
        if not local_path.exists():
            log.warning("GDriveSync.upload_db: %s not found — nothing to upload", local_path)
            return False
        snapshot: Path | None = None
        try:
            svc = self._get_service()
            db_folder = self._resolve_db_folder()
            # The DB runs in WAL mode: recent commits live in claudia.db-wal, not the
            # main file, and uploading the raw file while another connection checkpoints
            # risks a torn read. sqlite3's online backup API copies a consistent
            # snapshot (main file + committed WAL pages) even while other connections
            # are active — upload that snapshot, never the live file.
            # Source: https://docs.python.org/3/library/sqlite3.html#sqlite3.Connection.backup
            # delete=False + explicit close() below is deliberate — same reused-path pattern
            # as download_db(); the outer finally unlinks the snapshot unconditionally.
            tmp_fd = tempfile.NamedTemporaryFile(  # noqa: SIM115
                dir=local_path.parent, prefix=_TEMP_PREFIX, suffix=_UPLOAD_SUFFIX, delete=False
            )
            tmp_fd.close()
            snapshot = Path(tmp_fd.name)
            src = sqlite3.connect(str(local_path))
            try:
                dst = sqlite3.connect(str(snapshot))
                try:
                    src.backup(dst)
                finally:
                    dst.close()
            finally:
                src.close()
            media = MediaFileUpload(str(snapshot), mimetype="application/x-sqlite3")
            # Lock around find+create/update to prevent duplicate-file race when two
            # sessions close concurrently and both observe file_id=None simultaneously.
            with self._lock:
                file_id = self._find_file(_DB_FILENAME, db_folder)
                if file_id:
                    svc.files().update(fileId=file_id, media_body=media).execute()
                else:
                    metadata = {"name": _DB_FILENAME, "parents": [db_folder]}
                    svc.files().create(body=metadata, media_body=media, fields="id").execute()
            log.info("Uploaded claudia.db to Drive")
            return True
        except Exception as exc:
            log.warning("GDriveSync.upload_db failed: %s — local copy preserved", exc)
            return False
        finally:
            if snapshot is not None:
                snapshot.unlink(missing_ok=True)

    _MAX_TEXT_BYTES = 1 * 1024 * 1024  # 1 MB — generous for context/principles docs

    def read_text(self, filename: str, local_path: Path | None = None) -> str | None:
        """Download a text file (e.g. "context.md") from Drive.

        Returns content string, or None if not found, if Drive's copy is not newer than
        the local file (freshness guard), or on any error.

        Freshness guard: if local_path is given and exists, Drive's copy is skipped when
        its modifiedTime is not newer than the local file's mtime — mirrors download_db's
        identical guard for claudia.db. Closes a gap found live 2026-07-10: with no guard,
        a stale Drive copy could silently overwrite a newer local context.md/principles.md
        edit that was never re-uploaded, reverting ClaudIA's persona without warning.

        files().get(fields="size,modifiedTime") fetches only file metadata — avoids
        downloading the content twice. The 1 MB guard prevents a runaway context.md from
        bloating the system prompt.

        Source (files.get): https://developers.google.com/drive/api/reference/rest/v3/files/get
        Source (files.get_media): https://developers.google.com/drive/api/reference/rest/v3/files/get
        """
        try:
            svc = self._get_service()
            file_id = self._find_file(filename)
            if file_id is None:
                return None
            meta = svc.files().get(fileId=file_id, fields="size,modifiedTime").execute()
            if local_path is not None and local_path.exists():
                drive_mtime = datetime.fromisoformat(meta["modifiedTime"])
                local_mtime = datetime.fromtimestamp(local_path.stat().st_mtime, tz=UTC)
                # >= (tie-inclusive), unlike download_db's strict >: context.md/principles.md
                # are hand-edited at human cadence, so an exact mtime tie means "no local
                # edit since last sync" far more often than a real race — skip is the safer
                # default here. download_db stays strict because DB writes are frequent and
                # machine-generated, where a tie is genuinely ambiguous. Do not "unify" these.
                if local_mtime >= drive_mtime:
                    log.warning(
                        "GDriveSync.read_text(%r): Drive copy (%s) is not newer than local "
                        "(%s) — keeping local",
                        filename,
                        drive_mtime.isoformat(),
                        local_mtime.isoformat(),
                    )
                    return None
            size = int(meta.get("size", 0))
            if size > self._MAX_TEXT_BYTES:
                log.warning(
                    "GDriveSync.read_text(%r): file is %d bytes (limit %d) — skipping",
                    filename,
                    size,
                    self._MAX_TEXT_BYTES,
                )
                return None
            buf = io.BytesIO()
            downloader = MediaIoBaseDownload(buf, svc.files().get_media(fileId=file_id))
            self._download_chunked(downloader)
            return buf.getvalue().decode("utf-8", errors="replace")
        except Exception as exc:
            log.warning("GDriveSync.read_text(%r) failed: %s — using local fallback", filename, exc)
            return None
