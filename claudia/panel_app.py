"""Panel entry point for ClaudIA — the sole entry point since the Phase 11 cutover
removed the Chainlit app (claudia/app.py) and the chainlit dependency.

Owns the whole session lifecycle: background init, Drive document download +
versioning, opening status, document hot-reload alerts, process-wide backend
singletons, per-session connectivity indicators and chat-alert delivery, the
TradingView bridge, the external candlestick chart pane, the live dashboard
(KPI strip + Positions/P&L tabs), screenshot upload, background Flex sync, and
session-end cleanup.

Also owns the app's single `pn.extension(...)` call and `pn.config` settings — see
the block below `env_file.load()`. That call is shared with the deferred restyle track,
so it is changed deliberately and in one place, never as a side effect.

Served by Panel's own first-class Tornado server via pn.serve(callable) — the
native-serving principle (2026-07-24): Panel-native serving, no workarounds.
pn.serve calls _build_session_root once per browser session; module-level
singletons stay process-wide.

**Bound to loopback only** (`address="127.0.0.1"` in main()). There is no auth layer,
so that bind is the security boundary — see SECURITY.md §8 before changing it.

Run with:  python -m claudia.panel_app
"""

import asyncio
import base64
import io
import logging
import os
import signal
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from functools import partial
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import panel as pn
from bokeh.settings import settings as bokeh_settings
from ibkr_core_mcp import (
    BrowserCookieAuth,
    ClaudeToolkit,
    GDriveCache,
    IBKRClient,
    SQLiteStore,
    set_dialog_icon,
)
from ibkr_core_mcp.gateway import GatewayManager, SessionPhase, get_session

from claudia import env_file
from claudia.agent import TRADES_WINDOW_SOURCE, ClaudIAAgent, warn_if_model_lacks_operator_channel
from claudia.briefing import (
    Unavailable,
    build_closures,
    build_expiries,
    positions_for_briefing,
    render_closures,
    render_expiries,
)
from claudia.context_loader import ContextLoader
from claudia.conversation_store import ConversationStore
from claudia.dashboard_poller import DashboardPoller
from claudia.execution_listener import (
    ExecutionListener,
    ExecutionReport,
    format_execution_report,
    new_fills_text,
    news_among,
    news_rule,
)
from claudia.flex_sync import (
    dataset_fingerprint,
    newest_statement_day,
    pull_due,
    statement_through,
    validate_dataset,
)
from claudia.gateway_warnings import warn_if_login_refused, warn_if_session_borrowed
from claudia.gdrive_sync import GDriveSync, sign_in_instruction
from claudia.install_check import warn_if_stale
from claudia.live_realised import fetch_fills
from claudia.opening_status import (
    PULL_RUNNING_NOTE,
    build_trade_lines,
    gather_session_state,
)
from claudia.panel_action_bar import SERVICE_LABELS, ActionBar
from claudia.panel_chart import build_chart_pane
from claudia.panel_dashboard import build_dashboard
from claudia.panel_markdown import escape_markup, safe_markdown
from claudia.panel_sink import PanelMessageSink
from claudia.panel_system_log import SystemLog
from claudia.panel_theme import (
    AVATAR_STYLESHEET,
    CLAUDIA_LOGO_PATH,
    apply_session_theme,
    intro_card,
    register_claudia_avatar,
    user_display_name,
)
from claudia.session_reporter import generate_session_report
from claudia.status import ConnectivityChecker, ServiceStatus
from claudia.tool_record import STARTUP_ORIGIN, record_and_execute
from claudia.tradingview import (
    _TV_CDP_WAIT_S,
    TradingViewBridge,
    check_cdp_running,
    launch_tradingview,
)

log = logging.getLogger(__name__)

env_file.load()

# The one and only pn.extension() call in this app, at import time so it runs before any
# session Document exists (Panel collects the extension's JS into the page template).
#
# `tabulator` is required — without it the dashboard's positions table renders as a blank
# rectangle. An unrecognised name does NOT raise: panel logs "<name> extension not
# recognized and will be skipped" via param.warning and carries on (panel/config.py), so
# a typo yields a silently non-functional table. tests/test_panel_app.py therefore
# asserts on `pn.extension._loaded_extensions`, never on the argument string.
#
# `notifications=True` is not cosmetic: it is what `pn.config.reconnect` needs in order
# to tell the user anything. Without it `pn.state.notifications` is None and a dropped
# socket reconnects — or fails to — in silence.
#
# `design=` is deliberately absent — still a deferred restyle decision
# (docs/panel/ui-design-reference.md §8.3). `theme=` is absent for a harder reason: a
# global theme silences the `?theme=` URL override (panel/config.py reads the global slot
# before the session args), so the theme is set per session in `_build_session_root` via
# panel_theme.apply_session_theme — CLAUDIA_THEME is the default, `?theme=` wins. Enforced
# by tests/test_panel_app.py::test_extension_call_does_not_pre_empt_the_restyle_track.
pn.extension("tabulator", notifications=True)

# ClaudIA's chat avatar: an in-place entry in ChatMessage.default_avatars, so every message
# authored "ClaudIA" carries it without any send site passing avatar=. Missing file → Panel's
# letter fallback plus one warning (docs/panel/ui-customisation-reference.md §2).
register_claudia_avatar()

# Automatic WebSocket reconnect with exponential backoff (1/2/4/8/16/32s). Requires
# panel >= 1.8 and bokeh >= 3.8, both floored in pyproject.toml. A trading session that
# silently loses its socket keeps showing the last numbers it received forever — the
# dashboard's staleness line covers the poller failing, but not the browser being
# disconnected from a poller that is still running happily.
pn.config.reconnect = True

_MODEL = os.environ.get("CLAUDIA_MODEL", "claude-opus-4-8")
_DOCS_PATH = Path(os.environ.get("CLAUDIA_DOCS_PATH", "docs"))
_VERSIONS_PATH = _DOCS_PATH / "versions"
_DB_PATH = Path(os.environ.get("CLAUDIA_DB_PATH", "data/claudia.db"))
_PANEL_PORT = int(os.environ.get("CLAUDIA_PANEL_PORT", "8001"))

_WEBSOCKET_ORIGINS = [f"localhost:{_PANEL_PORT}", f"127.0.0.1:{_PANEL_PORT}"]
"""The exact browser origins allowed to open a session websocket (CLA-SEC-011).

Declared once and used twice — as `pn.serve(websocket_origin=…)` and as the bokeh setting
`main()` pins over it — because bokeh consults the two in the *opposite* order to the one
this project intends. `bokeh/server/views/ws.py::check_origin` (read from bokeh 3.9.2)::

    allowed_hosts = self.application.websocket_origins
    if settings.allowed_ws_origin():
        allowed_hosts = set(settings.allowed_ws_origin())

so `BOKEH_ALLOW_WS_ORIGIN` does not widen what `pn.serve` was given — it *replaces* it, and
`check_allowlist` accepts `*`. `panel_app` loads `.env` at module scope (a setting reaches the
environment; a secret never does, gap #103), so one line in `.env` was enough, and nothing said so. Two copies of the list would be the same defect
one refactor later.
"""
# Floor on how soon the intro portrait may be settled, measured from the message's
# construction in the session factory — i.e. server-side, before the page has loaded, so
# on-screen time is this minus page-load latency (~0.5 s on localhost). An offline IBKR
# answers in about a second, which would otherwise reduce the intro to a flicker; init
# itself is never delayed — only the in-place settle of that one message is.
_INTRO_MIN_SECONDS = 3.0

# ── Module state & process-level singletons ───────────────────────────────────

_toolkit: ClaudeToolkit | None = None
_conv_store: ConversationStore | None = None
_gdrive_sync: GDriveSync | None = None
_connectivity_checker: ConnectivityChecker | None = None
_execution_listener: ExecutionListener | None = None
# Process-wide, exactly like the checker above: one 15s poll serves every browser
# session, and each session's 5s repaint reads its cache with no I/O at all.
_dashboard_poller: DashboardPoller | None = None

# Process-level TradingViewBridge singleton (Phase 9). Originally mirrored from the old
# claudia/app.py; app.py was removed in the Phase 11 cutover, so this is now the only copy.
_tv_bridge: TradingViewBridge | None = None
_tv_bridge_lock = asyncio.Lock()

# Strong references to destroy-hook cleanup tasks — the loop only weak-refs
# tasks, so a bare create_task could be GC'd mid-cleanup (ruff RUF006).
# Task[str]: _run_session_cleanup returns the status string, logged on the
# destroy path by the done callback.
_cleanup_tasks: set[asyncio.Task[str]] = set()

# Strong references to fire-and-forget background Flex-sync tasks — same
# GC-protection rationale as _cleanup_tasks (ruff RUF006).
_background_tasks: set[asyncio.Task[None]] = set()
# Sessions whose store row is still open, keyed by session id. The shutdown path finalises
# them because a dead server never sees a browser disconnect: measured 2026-09-10, SIGTERM
# left `sessions.ended_at` NULL and wrote no report (gap #41). Added when the row is
# created, removed by `_finalize_session` on every close path.
_open_sessions: dict[str, ConversationStore] = {}


def session_store(session_id: str) -> ConversationStore | None:
    """The conversation store of an open session, or None before its init has finished.

    The click-time counterpart of `_get_toolkit` for a surface built beside the chat from
    the same root (gap #21, 2026-09-25): the chart pane learns its `session_id` from
    `_build_session_root` and resolves the store here when a Load click happens, because
    the store is created by the background `_init_session` task and does not exist when the
    pane is composed. None means "no place to write yet", and `record_and_execute` then
    runs the tool without a row — the same contract the startup Flex calls rely on.
    """
    return _open_sessions.get(session_id)


# Serializes the check-download-first-store-open section of _init_session across
# concurrently-initializing sessions — see the comment at its acquire site.
_init_lock = asyncio.Lock()


def _get_toolkit() -> ClaudeToolkit:
    """Return the process-level ClaudeToolkit singleton, building it on first call.

    Shared by every session: one ClaudeToolkit, and therefore one IBKRClient, cache, and
    SQLiteStore, for the whole process. Session isolation covers UI state only — the IBKR
    account behind it is process-global, which is sound because ClaudIA is single-user by
    design (SECURITY.md §8).

    Originally duplicated from the old claudia/app.py; app.py was removed in the Phase 11
    cutover, so this is now the only copy.
    """
    global _toolkit
    if _toolkit is None:
        config = env_file.core_config()
        ibkr = IBKRClient(
            config=config,
            auth=BrowserCookieAuth(os.environ.get("IBKR_AUTH_BROWSER", "chrome")),
        )
        cache = GDriveCache(config)
        store = SQLiteStore(config)
        _toolkit = ClaudeToolkit(client=ibkr, cache=cache, store=store, config=config)
    return _toolkit


def _get_store() -> ConversationStore:
    """Return the process-level ConversationStore singleton, opening it on first call.

    Shared across sessions, like _get_toolkit's. The store opens a connection per
    operation, so concurrent sessions do not contend on a single handle.
    """
    global _conv_store
    if _conv_store is None:
        _conv_store = ConversationStore(_DB_PATH)
    return _conv_store


async def _get_tv_bridge() -> TradingViewBridge:
    """Return the process-level TradingViewBridge singleton, starting it on first call.

    _tv_bridge_lock prevents a double-start race when two sessions initialise
    concurrently. _tv_bridge is only assigned after start() succeeds, so a failed start
    leaves it None and the next caller will retry.

    Originally duplicated from the old claudia/app.py; app.py was removed in the Phase 11
    cutover, so this is now the only copy.
    """
    global _tv_bridge
    async with _tv_bridge_lock:
        if _tv_bridge is None:
            bridge = TradingViewBridge()
            await (
                bridge.start()
            )  # only assign if start() succeeds; keeps _tv_bridge None on failure
            _tv_bridge = bridge
    return _tv_bridge


# ── Init-flow helpers (in _init_session call order) ──────────────────────────


# The canonical doc-version snapshot writer (originally duplicated from the old
# claudia/app.py during the migration to keep panel_app independent; app.py was
# removed in the Phase 11 cutover, so this is now the only copy).
def _write_version_snapshot(version: str, context_text: str, principles_text: str) -> None:
    """Write a human-readable snapshot of the private docs to docs/versions/{version}/.

    No-op if the pair already exists — snapshots are immutable once written.

    Both files are chmod 0o600 after writing. Path.write_text() honours the process umask
    (0644 on a default macOS setup), and these snapshots hold the full verbatim content of
    context.md/principles.md — ClaudIA's persona and the user's trading rules. This mirrors
    the token-file reasoning in SECURITY.md §7: creation flags only set the mode on files
    that did not already exist, so the chmod must be unconditional and after every write.
    Without it, each new doc version silently re-created world-readable copies
    (security-audit-2026-07-25.md, M-2).

    Args:
        version: Version label from ConversationStore, e.g. "v3". Never user-supplied.
        context_text: Full effective context.md content for this version.
        principles_text: Full effective principles.md content for this version.

    Never raises — a snapshot failure is logged and swallowed so it cannot block session
    init; the version row in the DB is the authoritative record, the files are a convenience.
    """
    try:
        version_dir = _VERSIONS_PATH / version
        ctx_file = version_dir / "context.md"
        pri_file = version_dir / "principles.md"
        if ctx_file.exists() and pri_file.exists():
            return
        version_dir.mkdir(parents=True, exist_ok=True)
        ctx_file.write_text(context_text, encoding="utf-8")
        pri_file.write_text(principles_text, encoding="utf-8")
        ctx_file.chmod(0o600)
        pri_file.chmod(0o600)
        log.info("Written version snapshot: docs/versions/%s/", version)
    except Exception as exc:
        log.warning("Could not write version snapshot for %s: %s", version, exc)


async def _read_context_docs() -> tuple[str | None, str | None]:
    """Read context.md/principles.md via Drive (read_text falls back to the local
    file when Drive is unreachable or the file is absent) — parity with the removed app.py.

    Safe from any thread since gap #61 (2026-09-24): every Drive request gets its own
    `httplib2.Http`, Google's documented answer to httplib2 not being thread-safe (see
    `GDriveSync._get_service`). It still runs under `_init_lock` because that lock orders the
    session init as a whole (Drive download before the first store open), not to protect
    the connection. Before #61, it was the only protection, it covered session inits
    only, and a status poll landing inside these reads aborted the process on 2026-09-23."""
    if _gdrive_sync is None:
        return None, None
    drive_context = await asyncio.to_thread(
        _gdrive_sync.read_text,
        "context.md",
        local_path=_DOCS_PATH / "context.md",
    )
    drive_principles = await asyncio.to_thread(
        _gdrive_sync.read_text,
        "principles.md",
        local_path=_DOCS_PATH / "principles.md",
    )
    return drive_context, drive_principles


def _register_doc_version(
    store: ConversationStore, loader: ContextLoader
) -> tuple[str, str, str | None]:
    """Register the current doc version (idempotent), write the human-readable
    snapshot, and detect a hash change vs the previous session. Returns
    (current_hash, version_label, hash_change_warning_or_None) — UI-free by
    design: the caller decides how to surface the warning.

    ORDERING INVARIANT: get_last_context_hash reads the newest session row, so
    this helper must run BEFORE the session's own create_session — inserting the
    new row first would make it see its own hash and the security warning would
    never fire again."""
    context_text, principles_text = loader.get_effective_texts()
    current_hash = loader.compute_hash()
    version_label = store.register_doc_version_if_new(current_hash, context_text, principles_text)
    log.info("Active document version: %s", version_label)
    _write_version_snapshot(version_label, context_text, principles_text)

    warning: str | None = None
    prev_hash = store.get_last_context_hash()
    if prev_hash is not None and prev_hash != current_hash:
        prev_version = store.get_version_label(prev_hash) or f"unknown ({prev_hash[:8]})"
        warning = (
            f"**WARNING: context.md / principles.md changed: "
            f"{prev_version} → {version_label}.**\n"
            "Please verify the content before continuing."
        )
    return current_hash, version_label, warning


async def _connect_tradingview(agent: ClaudIAAgent) -> bool:
    """Connect the tradingview-mcp sidecar and merge its tools into this session's
    agent. Returns tv_offline (True → offer the "Launch TradingView" button).

    Computes tv_offline as the removed app.py did; the agent/checker wiring mirrors
    its constructor injection (ClaudIAAgent(tv_bridge=...),
    ConnectivityChecker.set_tv_bridge) — panel_app uses set_tv_bridge
    here because TV connects AFTER the agent is built. The status STRING is not
    ported (the Panel status block renders its own TV line via
    _send_opening_status). On success — sidecar up AND TradingView Desktop's CDP
    port (9222) open — wires the bridge into the agent (tool merge) and the
    ConnectivityChecker. Every other outcome (sidecar up but CDP down, no tools,
    or ANY exception) logs and returns tv_offline=True.

    TV is OPTIONAL: a TV failure must NEVER block init, so the whole body is
    wrapped — parity with app.py's try/except that degrades silently
    (project-tradingview-robustness memory)."""
    try:
        bridge = await _get_tv_bridge()
        tools = bridge.get_tools()
        # The sidecar can start without TradingView Desktop; CDP is the separate
        # liveness check that the Desktop app is actually reachable for live tools.
        cdp_up = check_cdp_running()
        if tools and cdp_up:
            agent.set_tv_bridge(bridge, tools)
            if _connectivity_checker is not None:
                _connectivity_checker.set_tv_bridge(bridge)
            return False
        if tools and not cdp_up:
            log.warning(
                "tradingview-mcp sidecar up but TradingView Desktop not running "
                "(CDP port 9222 closed)"
            )
            return True
        return True
    except Exception as exc:
        log.warning("tradingview-mcp sidecar not available: %s", exc)
        return True


def _build_briefing_text(toolkit: ClaudeToolkit) -> str:
    """The briefing part sent with the opening message — today's exchange closures — or ""
    when anything unanticipated goes wrong.

    Returning "" rather than raising is this function's contribution to hard rule 1
    (2026-09-15, NEVER BREAK STARTUP): it never lets a briefing failure propagate past
    itself; `_init_session`'s generic catch-all backstops the (very unlikely) case that the
    `log.warning` below itself raised.

    The two handlers are not interchangeable. The inner one turns an unreadable calendar into
    `mkt = None`, so `build_closures` reports `Unavailable` — a failed read is shown, not
    swallowed. The outer one is the last line of defence, and only it yields "".

    The positions part is NOT built here (2026-11-08): this runs a moment after the dashboard
    poller starts, before its first read of the book has landed, so every first tab after a
    start read "positions have not been polled yet". `_add_expiries_when_read` adds it once
    the book is read.

    No network call happens here. `get_market_calendar_context()` is called with no
    arguments, exactly as `opening_status` calls it, so a successful read is a hit on the
    process-wide `_market_calendar_cache` that `build_trade_lines` already populated; a
    failing read is deliberately not cached (verified 2026-09-15), at the cost of repeating
    the work while `exchange_calendars` is unhealthy — local, in a worker thread, caught.

    `escape` is `escape_markup` although `chat.send` already renders through `safe_markdown`
    — measured 2026-09-15 not to double-escape: defence in depth per
    `docs/security-architecture.md` §10.
    """
    try:
        try:
            mkt = toolkit.store.get_market_calendar_context()
        except Exception:
            mkt = None
        return render_closures(build_closures(mkt, today=date.today()), escape=escape_markup)
    except Exception as exc:
        log.warning("briefing skipped: %s: %s", type(exc).__name__, exc)
        return ""


_NOT_CONNECTED = "IBKR is not connected; connect to IBKR, then restart ClaudIA"
"""The positions part's reason when the first validated read found no live session
(operator 2026-11-08: "Message should be pls connect to IB" — and "Ask to connect only")."""


def _build_expiries_text(snapshot: Any, connected: bool) -> str:
    """The briefing's positions part from the first validated read of the book: every
    position with an expiry, or "" when there is none (operator 2026-11-08: "if no positions
    then no message; if there is a FUT position then check and message"). `connected` is the
    session owner's answer: not connected, the part asks to connect instead of reading.

    `snapshot` is the poller's, taken once its first poll has completed. `positions_for_
    briefing` keys on its `error`, so a failed read renders "⚠ could not be read" and the
    identities carried forward next to an error never label a withheld position. **Never
    returns "" on a failure**: silence is this part's "nothing", so an unanticipated failure
    renders the warning instead (hard rule 2: a failed read is never "nothing").
    """
    try:
        if not connected:
            return render_expiries(Unavailable(reason=_NOT_CONNECTED), escape=escape_markup)
        return render_expiries(
            build_expiries(
                positions_for_briefing(snapshot),
                today=date.today(),
                identities=snapshot.identities,
            ),
            escape=escape_markup,
        )
    except Exception as exc:
        log.warning("briefing positions part failed: %s: %s", type(exc).__name__, exc)
        return render_expiries(
            Unavailable(reason="the briefing could not be built"), escape=escape_markup
        )


@dataclass(frozen=True)
class FlexPullDecision:
    """Whether the startup Flex pull runs.

    Taken *before* the opening status is sent (gap #77), so the dataset line can say a
    pull is running, and handed to `_maybe_background_flex_sync` so the sync does not read
    the store a second time and reach a different verdict.
    """

    due: bool


@dataclass
class OpeningMessage:
    """The opening chat message, kept so one part of it can be rewritten in place.

    Gap #77 (2026-09-26): the dataset line is sent seconds before the background Flex pull
    lands, and used to stay stale for the whole session — "1375 trades → 2026-09-24" over a
    store that held 1377 through 2026-09-25 from 10:43:02. `replace_dataset_line` follows the
    `_settle_intro` shape: the same `ChatMessage`, its `object` reassigned, so no new chat
    line is sent and the routing rule (session events go to the System log) still holds.
    """

    message: Any
    parts: list[str]
    dataset_index: int | None
    pull: FlexPullDecision | None
    briefing_index: int | None = None
    """Where the briefing's closures line sits, or None when it was skipped."""

    def replace_dataset_line(self, text: str) -> None:
        """Swap the dataset part for `text` (italicised like the original) and repaint."""
        if self.dataset_index is None:
            return
        self.parts[self.dataset_index] = f"_{text}_"
        self.message.object = "\n\n".join(self.parts)

    def add_expiries(self, text: str) -> None:
        """Insert the positions part before the closures line (at the end when there is
        none) and repaint; nothing at all for "" — no position with an expiry."""
        if not text:
            return
        at = len(self.parts) if self.briefing_index is None else self.briefing_index
        self.parts.insert(at, text)
        self.message.object = "\n\n".join(self.parts)


async def _flex_pull_decision(toolkit: ClaudeToolkit, ibkr_offline: bool) -> FlexPullDecision:
    """Decide the startup Flex pull, and log the decision (operator rule 2026-09-28).

    1. Flex unconfigured, or IBKR offline (the sync resolves the account id through the
       gateway): not due, and the offline case is said in the log.
    2. Otherwise pull unless the store already holds the statement for the weekday before
       today (ET) — `flex_sync.statement_through` against `flex_sync.pull_due`. Nothing
       held, or unreadable, means pull: unknown is not "current".
    """
    cfg = toolkit.config
    if not (cfg and cfg.flex_token and cfg.flex_query_id):
        return FlexPullDecision(due=False)
    if ibkr_offline:
        log.info(
            "Startup Flex sync skipped — IBKR offline: the sync resolves the account id "
            "through the gateway. Reconnect and restart, or ask for sync_flex_trades once connected."
        )
        return FlexPullDecision(due=False)
    held = await asyncio.to_thread(statement_through, cfg.sqlite_path)
    now = _now_utc()
    if not pull_due(now, held):
        log.info(
            "Startup Flex sync skipped — the store already holds the statement through %s, "
            "the newest that can exist",
            held,
        )
        return FlexPullDecision(due=False)
    log.info(
        "Startup Flex sync due — the store holds statements through %s; the newest that can "
        "exist is through %s",
        held or "nothing",
        newest_statement_day(now),
    )
    return FlexPullDecision(due=True)


async def _refresh_opening_after_pull(
    opening: OpeningMessage,
    agent: Any,
    toolkit: ClaudeToolkit,
    ibkr_offline: bool,
) -> None:
    """Rebuild the dataset line and the model's trade context from a fresh store read.

    Runs inside the background sync task once the pull is over (gap #77), whatever it
    brought or if it failed: the rebuilt line names the statement held and when Flex was pulled, which says
    both cases truthfully (gap #79). Never raises: the session is already up.
    """
    try:
        status, context = await asyncio.to_thread(build_trade_lines, toolkit, ibkr_offline)
        opening.replace_dataset_line(status)
        agent._trade_context = context
    except Exception as exc:
        log.warning("Opening status refresh after the Flex pull failed: %s", exc)


async def _add_expiries_when_read(opening: OpeningMessage, poller: Any, session: Any) -> None:
    """Add the positions part to the opening message once the book is read (2026-11-08).

    Operator: "not check before connection validation, then check positions and logic".
    Waits for the dashboard poller's first validated poll (`polled()`: past the session's
    unread start), asks the session owner whether IBKR is connected, then inserts the part in
    place — the #77 mechanism, no new chat line. Once: a later connection is read at the next
    start ("Ask to connect only"). The opening message never waits for this (hard rule 1).
    Never raises: the session is already up.
    """
    try:
        snapshot = await poller.polled()
        connected = session.state().is_live
        text = _build_expiries_text(snapshot, connected=connected)
        opening.add_expiries(text)
        log.info(
            "Startup briefing: positions part %s",
            "added" if text else "not needed — the book holds no position with an expiry",
        )
    except Exception as exc:
        log.warning("briefing positions part not added: %s: %s", type(exc).__name__, exc)


async def _send_opening_status(
    chat: pn.chat.ChatInterface, toolkit: ClaudeToolkit, tv_offline: bool
) -> tuple[str | None, bool, OpeningMessage]:
    """Send the second chat message — what is *not* working, plus the local dataset and
    the startup briefing — and return (trade_context, ibkr_offline, opening): the
    trade/calendar context for the caller to stamp on agent._trade_context, the offline
    flag so _init_session can decide whether to offer the Start-Gateway button (Task
    5.3/5.6b — parity with the removed app.py), and the message handle with the startup
    pull decision, so the dataset line can be rewritten once the pull lands (gap #77).
    tv_offline (from _connect_tradingview) drives the TradingView status line. Effectively
    non-raising: both builders catch their own IBKR/store failures internally and degrade
    to offline/fallback text, and the briefing has its own two-layer failure handling
    (`_build_briefing_text`); an unexpected escape is caught by _init_session's generic
    handler.

    The IBKR half is a caveat, not a report: `gather_session_state` returns `""` when both
    halves of the gateway answer, and the empty part is dropped rather than sent as a
    leading blank line. Account figures and the order book live in the dashboard and are
    no longer echoed here (2026-08-05) — so on a healthy start this message is three
    `\n\n`-joined parts: the trade dataset, TradingView, and the briefing's closures line —
    omitted rather than sent blank when `_build_briefing_text` returns "". The positions
    part joins later, before the closures line, once the book is read
    (`_add_expiries_when_read`, 2026-11-08) — a `**Positions with an expiry:**` header plus
    one bullet per position, or nothing when no position has an expiry."""
    ibkr_caveat, ibkr_offline = await gather_session_state(toolkit)
    # The pull decision is taken here, before the line is built, so the line can say that
    # a pull is running (gap #77); the sync reuses this decision rather than deciding again.
    pull = await _flex_pull_decision(toolkit, ibkr_offline)
    trade_status, trade_context = await asyncio.to_thread(
        build_trade_lines, toolkit, ibkr_offline, pull_note=PULL_RUNNING_NOTE if pull.due else ""
    )
    tv_line = (
        "_TradingView: not connected — click Launch below._"
        if tv_offline
        else "_TradingView: connected._"
    )
    parts = ([ibkr_caveat] if ibkr_caveat else []) + [f"_{trade_status}_", tv_line]
    dataset_index = 1 if ibkr_caveat else 0
    briefing_text = await asyncio.to_thread(_build_briefing_text, toolkit)
    briefing_index = len(parts) if briefing_text else None
    if briefing_text:
        parts.append(briefing_text)
    message = chat.send("\n\n".join(parts), user="ClaudIA", respond=False)
    opening = OpeningMessage(
        message=message,
        parts=parts,
        dataset_index=dataset_index,
        pull=pull,
        briefing_index=briefing_index,
    )
    return trade_context, ibkr_offline, opening


def _detach_subscriptions(_session: dict[str, Any]) -> None:
    """Unsubscribe this session's alert and fill callbacks, once. Safe to call twice."""
    for key in ("unsubscribe", "unsubscribe_fills"):
        unsub = _session.get(key)
        if unsub is not None:
            unsub()
            _session[key] = None


def _make_alert_subscriber(syslog: SystemLog) -> Callable[[str], Awaitable[None]]:
    """Async subscriber for ConnectivityChecker alerts — texts arrive pre-formatted
    (_DISCONNECT_MESSAGES/_RECONNECT_MESSAGES). Runs inside the checker's poll task on
    the same process-wide loop as the session (V2/V3 probe basis), so a direct feed send
    is safe; a closed session's send is a harmless no-op (V4). Lands in the System log as
    a warning (entry + toast): a lost feed is worth one interruption (2026-09-03)."""

    async def _on_alert(text: str) -> None:
        """Deliver one connectivity alert into this session's System log."""
        syslog.say(text, "warning")

    return _on_alert


def _make_fill_subscriber(
    chat: pn.chat.ChatInterface,
    syslog: SystemLog,
    _session: dict[str, Any],
    session_id: str,
    store: ConversationStore | None,
) -> Callable[[ExecutionReport], Awaitable[None]]:
    """Async subscriber for `ExecutionListener` fills — the automatic execution report.

    Three surfaces, one event (2026-09-04, after the user's ES stop filled and nothing on
    screen said so until asked):

    - a chat message authored **IBKR** — the broker's record, not the assistant's claim, and
      the one documented exception to the "session events go to the System log" rule: a fill
      is the event a trader must not miss (`ui-customisation-reference.md` §2.6);
    - a warning line in the System log, which also raises the toast;
    - an operator note for the agent, so the next turn already knows — skipped when init has
      not produced an agent yet, never deferred (the screen is what matters first);
    - a decision row (`execution_reported`) in the session's store (`store`, which exists at
      subscription time — passed in rather than read from `_session`, where it is published
      only later in init), so the session report carries the fill.

    Runs inside the listener's task on the session's loop, like the connectivity alerts; a
    closed session's sends are harmless no-ops, and the listener logs a raising subscriber
    rather than dying.
    """

    async def _on_fill(report: ExecutionReport) -> None:
        """Show one fill on all three surfaces."""
        text = format_execution_report(report)
        headline = text.splitlines()[0].replace("**", "")
        chat.send(text, user="IBKR", respond=False)
        syslog.say(headline, "warning")
        agent = _session.get("agent")
        if agent is not None:
            agent.note_execution(text)
        _record_execution_reported(store, session_id, report, source="websocket")

    return _on_fill


def _record_execution_reported(
    store: ConversationStore | None, session_id: str, report: ExecutionReport, *, source: str
) -> None:
    """The `execution_reported` row, written by both inputs — the WebSocket's delivery and
    the start's catch-up (gap #99) — so `reported_execution_ids` reads one shape.

    `metadata.execution.execution_id` is what that query reads; `metadata.source` names the
    input (`"websocket"` / `"trades_window"`) for the record, and decides nothing. Never
    raises: the screen already has the fill, and a failed row is a logging loss, not a
    reason to raise inside a delivery loop.
    """
    if store is None:
        return
    try:
        store.add_decision(
            session_id=session_id,
            decision_type="execution_reported",
            summary_text=format_execution_report(report).splitlines()[0].replace("**", ""),
            symbol=report.symbol or None,
            metadata={"execution": report.as_dict(), "source": source},
        )
    except Exception:
        log.exception("Could not record execution %s (session %s)", report.execution_id, session_id)


def _make_fill_blocked_subscriber(syslog: SystemLog) -> Callable[[str], Awaitable[None]]:
    """Async subscriber for "fill reporting stopped" — an execution could not be checked.

    An **error** line in the System log, which raises the toast: it announces that fills are
    NOT being shown. Not a chat message — it is a session-level event, and the fill itself
    is the one documented exception to that routing (`ui-customisation-reference.md` §2.6).
    Nothing is recorded and the agent is not told: the listener reported nothing, so there
    is nothing to note (operator, 2026-10-02).
    """

    async def _on_blocked(text: str) -> None:
        """Say the listener's sentence as an error."""
        syslog.say(text.replace("**", ""), "error")

    return _on_blocked


async def _report_new_fills(
    chat: pn.chat.ChatInterface,
    syslog: SystemLog,
    agent: Any,
    session_id: str,
    store: ConversationStore | None,
    toolkit: ClaudeToolkit,
    ibkr_offline: bool,
    *,
    is_news: Callable[[str], bool],
) -> None:
    """Fills nobody was told of, found at start — one message, the Fills tab is the detail
    (gap #99, operator 2026-10-20). Never raises.

    The WebSocket is the listener's only input, and what IBKR replays on it at a start is
    measured as arbitrary (the core's behaviours reference, WebSocket `str`): ten fills of
    2026-10-08 reached the chat 22 hours late, and only because the replay beat the Flex pull by
    fourteen seconds. So this reads the same window the Fills tab reads — `fetch_fills`, IBKR's
    `/iserver/account/trades`, warm-up included — and asks the listener's own rule (`is_news`:
    not on a statement, not in an `execution_reported` row) of each execution. Run once the
    store is as settled as this start can make it (`_init_session`, after the Flex pull has
    landed, failed or been skipped), so yesterday's fills the statement settles are not news;
    today's are.

    One chat message authored IBKR with the count (silence when there is nothing — never
    "0 new fills"), one warning line (the toast), an operator note per fill with the
    trades-window clause, an `execution_reported` row per fill so each is reported once
    across restarts. When it cannot run — IBKR offline, the read failing, the rule unable to
    read a store — one ERROR line says so, nothing is reported and nothing recorded: unknown
    is not "no fills". The listener starts after this, whatever it did.
    """
    if ibkr_offline:
        syslog.say("New fills not checked — IBKR not connected. Nothing reported.", "error")
        return
    try:
        fills = await asyncio.to_thread(fetch_fills, toolkit.client)
        news = await asyncio.to_thread(news_among, fills, is_news)
    except Exception as exc:
        syslog.say(f"New fills could not be checked: {exc}. Nothing reported.", "error")
        return
    if not news:
        log.info("New fills at start: none (session %s)", session_id)
        return
    reports = [ExecutionReport.from_fill(fill) for fill in news]
    text = new_fills_text(len(reports))
    chat.send(text, user="IBKR", respond=False)
    syslog.say(text.replace("**", ""), "warning")
    for report in reports:
        if agent is not None:
            agent.note_execution(format_execution_report(report), source=TRADES_WINDOW_SOURCE)
        _record_execution_reported(store, session_id, report, source="trades_window")


def _build_action_bar(
    syslog: SystemLog,
    _session: dict[str, Any],
    session_id: str,
) -> ActionBar:
    """The reconnect coroutines behind the three service buttons, plus End Session.

    Built at chat-build time, before init, so `_build_session_root` can compose the bar;
    every handler reads the module singletons and `_session` at CLICK time, never at
    build. Progress and outcomes go to the System log, not the chat (2026-09-03). The
    buttons always exist — state lives in their colour (ActionBar.repaint), not in
    whether they were offered, which is what the old ibkr_offline/tv_offline gating did.
    """

    async def _end_session() -> None:
        """Save + report + upload once; idempotent with the destroy hook via `closed`
        (End Session then closing the tab cleans up exactly once)."""
        if _session["closed"]:
            return
        _detach_subscriptions(_session)
        _session["closed"] = True
        syslog.say("Saving session…")
        try:
            status = await _run_session_cleanup(
                session_id, _session["store"], _session["loader"], ended_by="user"
            )
        except Exception as exc:
            # `closed` is already True (the destroy hook must not run cleanup twice), so
            # this line is the only trace the user gets — say it (review 2026-09-04).
            log.exception("End Session cleanup failed (session %s)", session_id)
            syslog.say(f"✕ Session cleanup failed: {exc} — check the server log.", "error")
            return
        syslog.say(f"**Session ended.** {status}\n\nSafe to close this tab.")

    async def _reconnect_gateway() -> None:
        """Reconnect IBKR via the one shared session owner.

        Presentation only. Every decision — whether to start a container, whether the
        session may be logged into, whether it is usable — belongs to the core's
        `get_session()`, which `start-claudia.sh` and the CLI also call. The
        owner runs the read-only pre-flight FIRST: a session that already works is left
        alone (re-authenticating it is the harm), and the blocking work runs on a worker
        thread with its progress lines streamed into the System log.
        """
        # `establish` calls `emit` from the worker thread; hop each line back onto the
        # session's loop rather than touching Panel objects off-loop (review 2026-09-04).
        loop = asyncio.get_running_loop()
        result = await asyncio.to_thread(
            get_session().establish,
            GatewayManager(),
            emit=lambda line: loop.call_soon_threadsafe(syslog.say, line),
            url=env_file.gateway_url(),
        )
        if result.phase is SessionPhase.LIVE:
            if _connectivity_checker is not None:
                await _connectivity_checker._run_checks()
            syslog.say(f"✅ **Session is live** — {result.detail}")
        elif result.phase is SessionPhase.DOWN:
            syslog.say(f"✕ **Gateway is not answering** — {result.detail}", "error")
        else:
            syslog.say(f"⚠️ **{result.phase.value.upper()}** — {result.detail}", "warning")

    async def _reconnect_tradingview() -> None:
        """Launch TradingView Desktop with CDP debugging, then rebuild the sidecar bridge
        and merge its tools into this session's agent. A launch that does not open its
        debug port is an honest log line; anything that raises is reported by the bar
        (project-tradingview-robustness memory: never a crash)."""
        global _tv_bridge
        # Same action as scripts/launch-tradingview-debug.sh (quit-if-portless, relaunch,
        # wait), progress lines straight into the System log.
        launched = await launch_tradingview(emit=syslog.say)
        if not launched:
            syslog.say(
                "✕ TradingView Desktop is running but did not open its debug port within "
                f"{_TV_CDP_WAIT_S:.0f}s.\n\n"
                "Try once more, or from a Terminal:\n"
                "```\n./scripts/launch-tradingview-debug.sh\n```",
                "error",
            )
            return
        syslog.say("▶ Connecting tradingview-mcp sidecar…")
        async with _tv_bridge_lock:
            if _tv_bridge is not None:
                await _tv_bridge.stop()
                _tv_bridge = None
        bridge = await _get_tv_bridge()  # creates a fresh bridge under its own lock
        if _connectivity_checker is not None:
            _connectivity_checker.set_tv_bridge(bridge)
        tv_tools = bridge.get_tools()
        agent = _session.get("agent")
        if agent is not None:
            agent.set_tv_bridge(bridge, tv_tools)
        syslog.say(f"✅ TradingView connected ({len(tv_tools)} tools available).")
        # Re-poll LAST so the light follows without waiting for the timer — after the
        # agent is wired, so a checker hiccup can be reported without undoing the connect.
        if _connectivity_checker is not None:
            await _connectivity_checker._run_checks()

    async def _reconnect_drive() -> None:
        """Re-authenticate the Drive client, then re-poll the checker so the light follows."""
        if _gdrive_sync is None:
            syslog.say("Drive not configured — set GOOGLE_DRIVE_FOLDER_ID and restart.", "warning")
            return
        syslog.say("▶ Reconnecting Google Drive…")
        ok = await asyncio.to_thread(_gdrive_sync.reconnect)
        if ok:
            syslog.say("✅ Drive connected.")
        else:
            syslog.say(
                "✕ Drive reconnect failed — Drive is unreachable or not signed in. To sign in, "
                f"{sign_in_instruction()}; then click Drive.",
                "error",
            )
        if _connectivity_checker is not None:
            await _connectivity_checker._run_checks()

    def _status() -> dict[str, ServiceStatus]:
        """The checker's cached status, or nothing before the checker exists."""
        if _connectivity_checker is None:
            return {}
        return _connectivity_checker.get_status()

    def _report_error(line: str) -> None:
        """A reconnect that raised: one line for the user (System log + toast) AND the
        server log — the old handlers logged `log.error` too, and 2026-09-04 showed why:
        a launch that fails inside the browser tab leaves nothing to read on the server
        side otherwise."""
        log.error("Action bar: %s", line)
        syslog.say(line, "error")

    reconnect = {
        "ibkr": _reconnect_gateway,
        "tv": _reconnect_tradingview,
        "gdrive": _reconnect_drive,
    }
    if set(reconnect) != set(SERVICE_LABELS):
        raise RuntimeError(
            f"reconnect handlers {sorted(reconnect)} do not match SERVICE_LABELS {sorted(SERVICE_LABELS)}"
        )
    return ActionBar(
        reconnect=reconnect,
        end_session=_end_session,
        on_error=_report_error,
        status=_status,
    )


_ET = ZoneInfo("America/New_York")


def _now_utc() -> datetime:
    """Now, aware, UTC — a seam so tests can pose the clock without patching `datetime`."""
    return datetime.now(UTC)


async def _maybe_background_flex_sync(
    syslog: SystemLog,
    toolkit: ClaudeToolkit,
    ibkr_offline: bool,
    *,
    store: ConversationStore | None = None,
    session_id: str | None = None,
    decision: FlexPullDecision | None = None,
    on_done: Callable[[], Awaitable[None]] | None = None,
) -> bool:
    """Startup Flex sync: the decision (`_flex_pull_decision`) + the background sync.

    Returns whether a pull was spawned (gap #99, 2026-10-20): `False` means the store is as
    settled as this start can make it right now; `True` means it is once `on_done` runs.

    The decision (fast sqlite, threaded) is taken by `_flex_pull_decision` — passed in by a
    caller that already took it before sending the opening status (gap #77), or taken here
    — and only the actual work — Flex API call, conditional Drive backup, re-validation — is
    spawned as a background task. The rule (operator 2026-09-28: pull unless the store
    holds the statement for the weekday before today) is documented on `_flex_pull_decision`.

    Until 2026-09-25 the decision was the core's `get_trade_date_coverage()["stale"]`, which
    accepts a store two trading days old (core register F19) and so pulled nothing all day
    on 2026-09-24. `get_trade_date_coverage` is no longer read here at all.

    `on_done()` is awaited once the pull is over — landed or failed — so the caller can
    rewrite the opening line and re-stamp the model's context (gap #77). Until 2026-09-28 a
    failed pull skipped it and left "pull running" on screen for the whole session.

    **Where validation happens, and why not here.** Every session start validates the
    dataset through `opening_status.build_trade_lines`, which runs whether or not a sync
    was due — this function returns early when Flex is unconfigured or IBKR is offline,
    so hanging validation off it would skip exactly the sessions where a stale or damaged
    store matters most. It re-validates after a *successful* sync because a pull is the
    one thing in a session that can change the answer.
    """
    cfg = toolkit.config
    if decision is None:
        decision = await _flex_pull_decision(toolkit, ibkr_offline)
    if not decision.due:
        return False

    async def _background_flex_sync() -> None:
        """Run the Flex trade sync off the critical path, then back up store.db to Drive.

        Fire-and-forget: **never raises**. A sync failure falls back to reporting
        `check_flex_coverage` so the user learns what data is actually present rather than
        just that something broke.

        The backup is **conditional on the data having moved** (2026-08-05). Flex is T+1,
        so one pull per session is the entire refresh budget and an unchanged 53 MB file
        costs 21 measured seconds to re-send for nothing. `dataset_fingerprint` decides;
        an unreadable fingerprint uploads, because unknown is not "unchanged".
        """
        try:
            before = await asyncio.to_thread(dataset_fingerprint, cfg.sqlite_path)
            result, _ = await record_and_execute(
                toolkit,
                "sync_flex_trades",
                {},
                store=store,
                session_id=session_id,
                origin=STARTUP_ORIGIN,
            )
            # ✅ only when the store now holds the newest statement that can exist — the rule
            # that decided to pull (`_flex_pull_decision`), asked again after the call — and
            # the tool's own text carries no ⚠ (core 2.2.0 reports its Drive backup, its
            # validation, its archive and a stale or empty dataset that way). The text can
            # lower the mark, never raise
            # it: a refusal (core 2.2.0's rate limit) or a handler's failure ("Could not resolve
            # account ID…", an error) comes back as ordinary text too (operator 2026-12-02:
            # "show ✅/⚠", then "agree" to the text lowering it). An unreadable store is not
            # current: ⚠.
            held = await asyncio.to_thread(statement_through, cfg.sqlite_path)
            sound = not pull_due(_now_utc(), held) and "⚠" not in result
            syslog.say(
                f"{'✅' if sound else '⚠'} Startup Flex sync — {result}",
                "info" if sound else "warning",
            )
            after = await asyncio.to_thread(dataset_fingerprint, cfg.sqlite_path)
            # Back up the updated store.db to Drive account_data/.
            # upload_account_sqlite, not upload_account_file: store.db runs in WAL mode, so
            # a raw byte read would miss commits still sitting in store.db-wal and could tear
            # mid-checkpoint. Same consistent-snapshot guarantee GDriveSync.upload_db gives
            # claudia.db.
            changed = not (before is not None and after is not None and before == after)
            if not changed:
                log.info("store.db unchanged by this pull — Drive backup left as is")
            else:
                try:
                    await asyncio.to_thread(
                        toolkit._cache.upload_account_sqlite, cfg.sqlite_path, "store.db"
                    )
                    log.info("store.db backed up to Drive account_data/")
                except Exception as backup_exc:
                    log.warning("store.db Drive backup failed: %s", backup_exc)
            # A backup is only worth having if what it holds is sound, and the dashboard's
            # realised windows are computed from exactly these rows — so re-check after a
            # pull, and say so on screen rather than only in a log nobody is reading.
            validity = await asyncio.to_thread(validate_dataset, cfg.sqlite_path)
            if not validity.ok:
                log.error("Flex dataset validation FAILED after sync — %s", validity.summary)
                syslog.say(
                    f"⚠ Trade dataset failed validation after the sync — {validity.summary}. "
                    f"The realised P&L figures on the dashboard are computed from these rows; "
                    f"treat them as unverified until this is resolved.",
                    "warning",
                )
        except Exception as exc:
            log.warning("Background Flex sync failed: %s", exc)
            # Sync failed — still run integrity check so data status is known
            try:
                cov_result, _ = await record_and_execute(
                    toolkit,
                    "check_flex_coverage",
                    {},
                    store=store,
                    session_id=session_id,
                    origin=STARTUP_ORIGIN,
                )
                syslog.say(
                    f"⚠ Sync failed: {exc}. Run `sync_flex_trades` manually.\n\n{cov_result}",
                    "warning",
                )
            except Exception:
                syslog.say(
                    f"⚠ Trade data sync failed: {exc}. Run `sync_flex_trades` manually.",
                    "warning",
                )
        finally:
            # Landed or failed, the pull is over: the "pull running" line must not outlive it.
            if on_done is not None:
                await on_done()

    task = asyncio.get_running_loop().create_task(_background_flex_sync())
    _background_tasks.add(task)

    def _log_flex_done(t: asyncio.Task[None]) -> None:
        """Drop the strong task reference (RUF006) and log a task that died."""
        _background_tasks.discard(t)
        if not t.cancelled() and t.exception() is not None:
            log.error("Background Flex sync task died", exc_info=t.exception())

    task.add_done_callback(_log_flex_done)
    return True


# ── Session-end cleanup ───────────────────────────────────────────────────────


def _finalize_session(session_id: str, store: ConversationStore, *, ended_by: str) -> None:
    """Stamp the session row and write its Markdown report — the synchronous core shared by
    the End Session button, the destroy hook and the server shutdown.

    `ended_by` goes into the row's metadata: "user" (button), "disconnect" (destroy hook)
    or "shutdown" (server stopped with the session open). Until 2026-09-10 only the first
    two paths existed, so a SIGTERM left every open row without `ended_at` or a report.
    """
    store.close_session(session_id, metadata={"model": _MODEL, "ended_by": ended_by})
    connectivity = (
        {k: v.value for k, v in _connectivity_checker.get_status().items()}
        if _connectivity_checker
        else {}
    )
    session_meta = store.get_session(session_id) or {}
    generate_session_report(session_id, store, connectivity, session_meta.get("doc_version"))
    _open_sessions.pop(session_id, None)


def _finalize_open_sessions_at_shutdown() -> None:
    """Close every session row still open when the server stops (gap #41).

    Runs after `pn.serve` returns — the loop is stopped, so synchronous calls are fine.
    Each session gets its own try/except: one report failure must not stop the next
    session, nor the final Drive upload that follows.
    """
    for session_id, store in list(_open_sessions.items()):
        try:
            _finalize_session(session_id, store, ended_by="shutdown")
            log.info("Session %s closed at shutdown", session_id)
        except Exception as exc:
            log.warning("Could not finalise session %s at shutdown: %s", session_id, exc)
            _open_sessions.pop(session_id, None)


async def _run_session_cleanup(
    session_id: str | None,
    store: ConversationStore | None,
    loader: ContextLoader | None,
    *,
    ended_by: str = "user",
) -> str:
    """Close session, generate report, upload DB (parity with the removed app.py).
    Returns a one-line status string. The slow calls (report generation, Drive
    upload) are offloaded via asyncio.to_thread; stop_watching and the message count
    are ms-scale and run inline (app.py parity) — the destroy-hook path runs this on
    the shared loop, where blocking would freeze every live session (V4 probe).
    NO UI calls: on the destroy path the chat's Document is already gutted.
    `ended_by` is recorded in the row (gap #41)."""
    if loader:
        loader.stop_watching()

    if store and session_id:
        await asyncio.to_thread(_finalize_session, session_id, store, ended_by=ended_by)
        msg_count = store.count_messages(session_id)
    else:
        msg_count = 0

    drive_note = ""
    if _gdrive_sync is not None:
        # gap #5: read the RESULT, do not infer success from "did not raise". `upload_db`
        # handles its own failures and returns False, so the except below can only fire on
        # something it did not anticipate — it stays so cleanup cannot die on a surprise,
        # but it is no longer what reports an ordinary Drive outage.
        try:
            uploaded = await asyncio.to_thread(_gdrive_sync.upload_db, _DB_PATH)
        except Exception as exc:
            log.warning("End-session Drive upload raised: %s", exc)
            uploaded = False
        drive_note = " · claudia.db → Drive ✅" if uploaded else " · Drive upload failed ⚠️"

    return f"{msg_count} messages saved{drive_note}"


# ── Per-session factory ───────────────────────────────────────────────────────


def _build_chat_app(session_id: str | None = None) -> pn.chat.ChatInterface:
    """Per-session factory: called fresh for each new browser session by Bokeh's
    _eval_panel (confirmed live against Panel 1.9.3 — see Phase 2 header note).

    Phase 5 design (see 'Phase 5 design decisions' in the migration plan): only the
    chat surface is built synchronously — everything else (GDrive download, store,
    loader, agent) runs in a background _init_session task on the session's own event
    loop, with user input gated on an asyncio.Event so an early message waits for
    init instead of racing it or erroring.

    `session_id` is minted by `_build_session_root`, which hands the same id to the chart
    pane (gap #21); called alone — every earlier caller and test — this factory mints one.
    """
    session_id = session_id or str(uuid.uuid4())
    # renderers= routes every string sent through this feed via safe_markdown, closing the
    # raw-HTML/run_scripts execution path (security-audit-2026-07-25.md, H-1). Panel objects
    # (ChatStep, Column, image panes) bypass renderers and are unaffected. Note this must be
    # the top-level `renderers` param — passing it inside message_params raises TypeError,
    # since ChatFeed._build_message already forwards self.renderers explicitly.
    #
    # Phase-1 surface (2026-09-02, docs/panel/ui-customisation-reference.md §1): Rerun/Undo/
    # Clear are hidden — they replay or erase messages on a surface that can stage live
    # orders; Send stays (Enter sends too), Stop keeps its default. Reaction icons are off for
    # every message the feed builds, and so is the avatar's grey disc (AVATAR_STYLESHEET,
    # 2026-10-20). The box is the default ChatAreaInput, three rows, growing
    # to ten. The human's author label comes from CLAUDIA_USER_NAME.
    chat = pn.chat.ChatInterface(
        renderers=[safe_markdown],
        user=user_display_name(),
        widgets=pn.chat.ChatAreaInput(placeholder="Ask ClaudIA…", rows=3, max_rows=10),
        show_rerun=False,
        show_undo=False,
        show_clear=False,
        message_params={"show_reaction_icons": False, "stylesheets": [AVATAR_STYLESHEET]},
        # Viewport-bound, not page-growing (user request 2026-09-02): with a height of its
        # own, ChatInterface scrolls its feed internally and keeps the input row at the
        # bottom; the column holding it stretches too (_build_session_root), so the page
        # never scrolls and the KPI strip stays at the top for free.
        sizing_mode="stretch_both",
    )

    # store/loader are read by the session-end cleanup consumers (End Session
    # button + destroy hook); init_task keeps a strong reference to the
    # background task; closed guards against double cleanup (End Session then
    # tab close — app.py's session_closed parity).
    _session: dict[str, Any] = {
        "agent": None,
        "error": None,
        "store": None,
        "loader": None,
        "init_task": None,
        "closed": False,
        "unsubscribe": None,
        "unsubscribe_fills": None,
        "intro_task": None,
    }
    _init_done = asyncio.Event()
    # Session-level events go to the System log, not the chat; the action bar's reconnect
    # handlers read `_session` at click time (2026-09-03). Both are composed into the left
    # column by _build_session_root and handed off like the file input below.
    syslog = SystemLog()
    bar = _build_action_bar(syslog, _session, session_id)

    def _on_session_destroyed(session_context: Any) -> None:
        """V4 contract: sync, fires 15-32s after disconnect on the shared loop
        with pn.state.curdoc None — no UI calls; schedule async cleanup and
        return immediately (blocking here freezes every live session)."""
        if _session["closed"]:
            return
        _detach_subscriptions(_session)
        _session["closed"] = True
        task = asyncio.get_running_loop().create_task(
            _run_session_cleanup(
                session_id, _session["store"], _session["loader"], ended_by="disconnect"
            )
        )
        _cleanup_tasks.add(task)

        def _log_cleanup_done(t: asyncio.Task[str]) -> None:
            """Drop the strong task reference (RUF006) and log the cleanup outcome."""
            _cleanup_tasks.discard(t)
            try:
                log.info("Destroy-path cleanup (session %s): %s", session_id, t.result())
            except Exception:
                log.exception("Destroy-path cleanup failed (session %s)", session_id)

        task.add_done_callback(_log_cleanup_done)

    # Registered BEFORE the input callback wiring / init task, while curdoc is
    # set (i.e. on the session Document) — so even a session whose init later
    # fails still gets its cleanup on destroy.
    pn.state.on_session_destroyed(_on_session_destroyed)

    async def _on_user_input(contents: str, user: str, instance: pn.chat.ChatInterface) -> None:
        """ChatInterface callback — the primary chat entry point.

        Blocks on `_init_done` first, so a message typed during startup is answered once
        the agent exists rather than dropped. If init failed there is no agent, and the
        stored error is reported instead of the message being silently swallowed.
        """
        await _init_done.wait()
        agent = _session["agent"]
        if agent is None:
            error = _session["error"]
            # "Setup required" errors already carry their own label — re-prefixing
            # "Session init failed:" would double-label the same problem.
            label = "" if str(error).startswith("Setup required") else "**Session init failed:** "
            chat.send(
                f"{label}{error} — check the server logs and reload the page.",
                user="System",
                respond=False,
            )
            return
        try:
            await agent.handle_message(contents)
        except Exception:
            log.exception("Error handling message (session %s)", session_id)
            raise  # Panel's callback_exception="summary" still renders the friendly message

    chat.callback = _on_user_input
    # The opening bubble is the intro card: the standing portrait over the loading line
    # (user request 2026-09-02, once per session — never on reconnects). _init_session
    # settles the SAME message in place to the measured IBKR state, so the portrait is
    # the loading splash and the bubble ends as the ready line.
    #
    # Was "gathering your account status…", which stopped being true on 2026-08-05: the
    # dashboard gathers it, continuously, and this message no longer waits on any account
    # call. What still follows via _send_opening_status is the local dataset line,
    # TradingView, and a caveat if either half of IBKR is down.
    intro = chat.send(
        intro_card("**ClaudIA is ready** — loading your trade history…"),
        user="ClaudIA",
        respond=False,
    )
    intro_sent_at = time.monotonic()

    def _settle_intro(text: str) -> None:
        """Replace the intro card with its settled text (same message, updated in place),
        no earlier than _INTRO_MIN_SECONDS after it was sent. Called from the init task;
        the deferred path is a task on the same loop (context copied, so the session
        Document stays current) whose reference is kept in _session (RUF006)."""
        if intro is None:
            return
        # A later settle supersedes an earlier pending one (init can fail AFTER the
        # success settle was scheduled); cancelling keeps the two from racing.
        pending = _session.get("intro_task")
        if pending is not None:
            pending.cancel()
            _session["intro_task"] = None
        remaining = _INTRO_MIN_SECONDS - (time.monotonic() - intro_sent_at)
        if remaining <= 0:
            intro.object = text
            return

        async def _later() -> None:
            """Settle the card once the minimum display time has elapsed — unless the
            session was torn down meanwhile (a tab closed within the first seconds)."""
            await asyncio.sleep(remaining)
            if not _session["closed"]:
                intro.object = text

        task = asyncio.create_task(_later())
        task.add_done_callback(_log_settle_outcome)
        _session["intro_task"] = task

    def _log_settle_outcome(task: asyncio.Task[None]) -> None:
        """Surface a failed deferred settle in the log instead of as an unretrieved-exception
        warning at garbage collection; a cancelled one (superseded) is expected and silent."""
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.warning("Intro card settle failed (session %s): %r", session_id, exc)

    # Task 8.1: standalone screenshot upload. ChatInterface's native file tab
    # unpacks its upload wrapper before the callback sees it (mime/filename
    # lost, bare BytesIO delivered — see the ⚠ CORRECTION 2026-07-24 block in
    # the migration plan's Task 8.1 section), so screenshots arrive via this
    # widget instead: FileInput's own public value/mime_type/filename params
    # carry full metadata. accept= is a client-side hint only — the watcher
    # re-checks the mime type server-side.
    file_input = pn.widgets.FileInput(accept="image/*")

    async def _on_file_upload(event: Any) -> None:
        """Send an uploaded screenshot to the agent's vision path.

        All three widget params (`value`, `mime_type`, `filename`) are snapshotted at
        watcher entry, **before** the init await. `FileInput` is a single shared widget, so
        a second upload arriving during the init window would overwrite them mid-flight and
        cross-wire one image with another's metadata.
        """
        if not event.new:
            return  # our own post-processing reset re-fires the watcher with None
        # Snapshot all three params at watcher entry, BEFORE the init await.
        # event.new already snapshots `value`; mime_type/filename must be
        # captured now too, because a second upload arriving during the init
        # window would overwrite them on this shared widget — cross-wiring this
        # upload's bytes with the next one's metadata, i.e. a mislabeled
        # media_type to the vision API. Reading them post-await is the only
        # window (init typically completes in seconds), but a mislabeled
        # screenshot is a data-integrity defect, so close it unconditionally.
        data = event.new
        mime = file_input.mime_type or ""
        filename = file_input.filename
        await _init_done.wait()
        try:
            agent = _session["agent"]
            if agent is None:
                # Mirrors _on_user_input's init-failure branch.
                error = _session["error"]
                label = (
                    "" if str(error).startswith("Setup required") else "**Session init failed:** "
                )
                chat.send(
                    f"{label}{error} — check the server logs and reload the page.",
                    user="System",
                    respond=False,
                )
                return
            if not (isinstance(mime, str) and mime.startswith("image/")):
                chat.send(
                    "Only image attachments are supported (TradingView screenshots).",
                    user="System",
                    respond=False,
                )
                return
            # Echo the screenshot into the feed (the standalone widget renders
            # no message of its own), then hand the agent the Anthropic vision
            # block — parity with the removed app.py.
            # Signed with the same label as typed messages (CLAUDIA_USER_NAME), not a
            # hard-coded "User" — one human, one author label.
            chat.send(pn.pane.Image(io.BytesIO(data), width=400), user=chat.user, respond=False)
            block = {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": mime,
                    "data": base64.b64encode(data).decode(),
                },
            }
            await agent.handle_message(f"(screenshot attached: {filename})", images=[block])
        except Exception as exc:
            # Unlike the chat callback, no Panel exception renderer sits above a
            # param watcher — raising would vanish into the async executor, so
            # log AND tell the user honestly.
            log.exception("Screenshot upload failed (session %s)", session_id)
            chat.send(f"**Screenshot upload failed:** {exc}", user="System", respond=False)
        finally:
            # Reset both sides so re-uploading the same file re-fires the
            # watcher (param drops equal-value events): clear() only clears the
            # CLIENT widget (sends ClearInput; no server param change —
            # source-verified, panel/widgets/input.py FileInput.clear), and
            # value/mime_type never sync server→client, so the param update is
            # the server-side reset (its value=None re-fire is caught by the
            # falsy guard above).
            file_input.clear()
            file_input.param.update(value=None, mime_type=None, filename=None)

    file_input.param.watch(_on_file_upload, "value")
    # Handoff for _build_session_root's composition: a plain Python attribute
    # on our own object (not a Panel private). Read back via
    # _screenshot_file_input — the typed accessor keeps mypy's attr checking
    # everywhere else.
    chat._claudia_file_input = file_input  # type: ignore[attr-defined]
    chat._claudia_log = syslog  # type: ignore[attr-defined]
    chat._claudia_bar = bar  # type: ignore[attr-defined]

    async def _init_session() -> None:
        """Bring one session fully online, in order, as a background task.

        Drive DB download → store open → doc load + versioning → agent construction →
        connectivity checker → execution listener built and subscribed → opening status →
        TradingView connect → background Flex sync → once it has settled, the new-fills
        catch-up and only then the listener's start (gap #99). Sets `_init_done` when
        finished; `_on_user_input` waits on it.

        The Drive download runs under the process-wide `_init_lock`. `asyncio.to_thread`
        opens a yield window the old synchronous path did not have, so without the lock a
        second session could open the DB file while the first is replacing it — leaving the
        first holding an unlinked inode and silently writing to a file nobody will read.

        Never raises: any failure is captured into `_session["error"]` and surfaced on the
        next user message, so a broken startup degrades to an explained UI rather than a
        dead one.
        """
        global _gdrive_sync, _connectivity_checker, _execution_listener, _dashboard_poller
        try:
            # GDrive DB download — MUST complete before ConversationStore first opens
            # the DB file (design D1). Unlike app.py, whose download is synchronous and
            # therefore accidentally atomic (no await, no interleaving possible), the
            # asyncio.to_thread below opens a yield window: without the lock, session A
            # could set _gdrive_sync and await the download while session B's init sees
            # _gdrive_sync already set, skips the branch WITHOUT waiting, and opens
            # ConversationStore on the old DB file the download thread is about to
            # atomically replace — B's sqlite connection would hold the unlinked inode
            # and its writes would be silently lost. The lock serializes
            # check + download + first-store-open, so B blocks until A's download
            # finishes and then opens the fresh file.
            async with _init_lock:
                if _gdrive_sync is None and os.environ.get("GOOGLE_DRIVE_FOLDER_ID"):
                    # Deliberately OUTSIDE the Drive try below: a Config failure is
                    # env-wide (toolkit construction needs the same Config later), so
                    # swallowing it as "continuing without Drive sync" would mislead —
                    # and init would then fail identically on the toolkit anyway.
                    drive_cfg = env_file.core_config()
                    try:
                        _gdrive_sync = GDriveSync(drive_cfg)
                        if _conv_store is None:
                            await asyncio.to_thread(_gdrive_sync.download_db, _DB_PATH)
                    except Exception as exc:
                        log.warning(
                            "GDriveSync setup failed: %s — continuing without Drive sync", exc
                        )

                toolkit = _get_toolkit()
                store = _get_store()

                drive_context, drive_principles = await _read_context_docs()

            loader = ContextLoader(
                _DOCS_PATH, context_text=drive_context, principles_text=drive_principles
            )
            try:
                loader.load_system_prompt()  # validate docs exist before proceeding
            except FileNotFoundError as exc:
                _session["error"] = f"Setup required: {exc}"
                syslog.say(
                    f"**Setup required:** {exc}\n\nCreate the missing file and reload.",
                    "error",
                )
                return

            # Hot-reload alert (parity with the removed app.py). The watchdog fires in a
            # plain OS thread; the D4-verified loop bridge serializes the entire
            # chat.send onto this session's event loop (see the D4 RESOLVED note
            # in the migration plan — probe + official Panel docs in agreement).
            loop = asyncio.get_running_loop()

            def _on_doc_change(filename: str, new_prompt: str) -> None:
                """Announce a hot-reloaded document — called from the watchdog thread.

                Hops back to the session's event loop via `call_soon_threadsafe`, since
                Panel widgets must not be touched off-loop. A `RuntimeError` means the loop
                already closed (tab gone); that is expected and ignored.
                """
                try:
                    loop.call_soon_threadsafe(
                        partial(
                            syslog.say,
                            f"**Document updated:** `{filename}` reloaded. "
                            "Principles apply from your next message.",
                        )
                    )
                except RuntimeError:  # loop closed — session gone, alert moot
                    log.debug("Dropped doc-change alert for closed session %s", session_id)

            loader.start_watching(_on_doc_change)

            # Must run BEFORE this session's create_session below (see the
            # ordering invariant in _register_doc_version's docstring).
            current_hash, version_label, warning = _register_doc_version(store, loader)
            if warning is not None:
                syslog.say(warning, "warning")

            store.create_session(session_id, context_hash=current_hash, doc_version=version_label)
            _open_sessions[session_id] = store

            # Backend singletons (design D6, parity with the removed app.py). The
            # checker's 60s /tickle poll is the IBKR session KEEPALIVE — live-
            # session protection, not cosmetics. Constructed once per process,
            # started unconditionally each session (start() is idempotent and
            # restarts a cancelled task). Each session then subscribes its own
            # alert closure (Phase 6) — unsubscribed on End Session AND on the
            # destroy hook. Construction is synchronous
            # (no await between the None-check and assignment on this single-
            # threaded loop), so no lock is needed — same reasoning as
            # Parity with the removed app.py. tv_bridge stays None until Phase 9 (D5).
            cfg = toolkit.config
            # The session owner starts FIRST and is the only thing that reads IBKR
            # connectivity. Everything downstream — the status dot, the dashboard poller,
            # the execution listener — asks it rather than probing independently, which is
            # what makes them incapable of disagreeing about whether IBKR is up.
            _gateway_session = get_session()
            _gateway_session.start(url=env_file.gateway_url())
            if _connectivity_checker is None:
                _connectivity_checker = ConnectivityChecker(
                    gateway_url=cfg.gateway_url,
                    gdrive_token_file=cfg.gdrive_token_file,
                    tv_bridge=None,
                    gdrive_sync=_gdrive_sync,
                    session=_gateway_session,
                )
            _connectivity_checker.start()
            _session["unsubscribe"] = _connectivity_checker.subscribe(
                _make_alert_subscriber(syslog)
            )
            is_news = news_rule(cfg.sqlite_path, _get_store())
            if _execution_listener is None:
                _execution_listener = ExecutionListener(
                    cfg.gateway_url, toolkit.store, is_news=is_news
                )
            # Not started here: it starts once this start's catch-up has run (gap #99,
            # `_after_flex_settled` below), so fills found at start are one message and
            # IBKR's replay on the subscription has nothing left to report.
            listener = _execution_listener
            _session["unsubscribe_fills"] = _execution_listener.subscribe(
                _make_fill_subscriber(chat, syslog, _session, session_id, store),
                _make_fill_blocked_subscriber(syslog),
            )
            if _session["closed"]:
                # Session was destroyed while init was still running — undo the
                # subscriptions we just made into a dead session.
                _detach_subscriptions(_session)
            # Same construct-once/start-each-session shape as the checker above; start() is
            # idempotent and restarts a cancelled task. The poller reads `toolkit.client`
            # directly rather than going through ClaudeToolkit.execute(), which returns
            # rendered markdown rather than data — see claudia/dashboard_data.py.
            if _dashboard_poller is None:
                _dashboard_poller = DashboardPoller(toolkit.client, cfg.sqlite_path)
            _dashboard_poller.start()

            # tv_bridge_getter reads panel_app's live _tv_bridge module global at click
            # time, so a ```pine Inject button reflects a TradingView launched later.
            sink = PanelMessageSink(
                chat=chat,
                session_id=session_id,
                store=store,
                tv_bridge_getter=lambda: _tv_bridge,
                # A same-turn retry leaves its only visible trace here (System log, not
                # the chat — routing rule §2.6), at warning level.
                system_log=lambda text: syslog.say(text, "warning"),
            )
            _session["store"] = store
            _session["loader"] = loader
            agent = ClaudIAAgent(
                toolkit=toolkit,
                store=store,
                context_loader=loader,
                session_id=session_id,
                sink=sink,
                model=_MODEL,
                doc_version=version_label,
            )
            # TradingView connect + tool merge (parity with the removed app.py, deferred by
            # D5 into Phase 9). Runs before the opening status so the TV status line
            # reflects the real connection state, and before the buttons so tv_offline
            # decides whether to offer "Launch TradingView". Wrapped internally so a
            # TV failure NEVER blocks init — TV is optional.
            tv_offline = await _connect_tradingview(agent)
            # Stamp trade context BEFORE publishing the agent: an agent visible
            # to the input gate without _trade_context would silently answer
            # without trade-history grounding.
            agent._trade_context, ibkr_offline, opening = await _send_opening_status(
                chat, toolkit, tv_offline
            )
            # The positions part waits for the book's first read, never the session (2026-11-08).
            expiries_task = asyncio.create_task(
                _add_expiries_when_read(opening, _dashboard_poller, get_session())
            )
            _background_tasks.add(expiries_task)
            expiries_task.add_done_callback(_background_tasks.discard)
            _session["agent"] = agent
            _settle_intro(
                "**ClaudIA is ready** — IBKR not connected."
                if ibkr_offline
                else "**ClaudIA is ready** — connected to IBKR."
            )

            async def _after_flex_settled() -> None:
                """The store is as settled as this start can make it: report the fills
                nobody was told of, then listen (gap #99). The listener starts whatever
                the catch-up did — it never raises, and this is the one guard if it does."""
                try:
                    await _report_new_fills(
                        chat,
                        syslog,
                        agent,
                        session_id,
                        store,
                        toolkit,
                        ibkr_offline,
                        is_news=is_news,
                    )
                except Exception:
                    log.exception("New fills at start failed (session %s)", session_id)
                finally:
                    listener.start()

            async def _after_pull() -> None:
                """Rewrite the dataset line and re-stamp the model's context (gap #77), then
                the catch-up and the listener (gap #99) — the pull is over, landed or failed."""
                if opening is not None:
                    await _refresh_opening_after_pull(opening, agent, toolkit, ibkr_offline)
                await _after_flex_settled()

            spawned = await _maybe_background_flex_sync(
                syslog,
                toolkit,
                ibkr_offline,
                store=store,
                session_id=session_id,
                # The decision was taken before the opening line was sent; a stub in the
                # tests hands back no message, and then the sync decides for itself.
                decision=opening.pull if opening is not None else None,
                on_done=_after_pull,
            )
            if not spawned:
                await _after_flex_settled()
        except Exception as exc:
            log.exception("Session init failed (session %s)", session_id)
            _session["error"] = str(exc)
            _settle_intro("**ClaudIA** — session init failed, see the System log.")
            syslog.say(
                f"**Session init failed:** {exc} — check the server logs and reload the page.",
                "error",
            )
        finally:
            _init_done.set()

    # Safe here: _build_chat_app runs synchronously ON the session's live event loop
    # (verified empirically — see the Phase 5 'Resolved' note), so create_task schedules
    # onto the correct loop with no thread-crossing bridge. The task reference is kept
    # in _session (alive as long as chat holds the callback closure) — the loop itself
    # only weak-refs tasks, so a bare create_task could be GC'd mid-init (ruff RUF006).
    _session["init_task"] = asyncio.create_task(_init_session())
    return chat


def _screenshot_file_input(chat: pn.chat.ChatInterface) -> pn.widgets.FileInput:
    """Typed accessor for the plain-attribute handoff from _build_chat_app.
    mypy can't see ad-hoc attributes on ChatInterface (panel ships py.typed)
    and ruff B009 bans the literal-getattr spelling, so the single ignore
    lives here instead of at every read site."""
    return chat._claudia_file_input  # type: ignore[attr-defined, no-any-return]


def _system_log(chat: pn.chat.ChatInterface) -> SystemLog:
    """Typed accessor for the SystemLog handed off by _build_chat_app (see
    _screenshot_file_input for why the attribute handoff carries one ignore here)."""
    return chat._claudia_log  # type: ignore[attr-defined, no-any-return]


def _action_bar(chat: pn.chat.ChatInterface) -> ActionBar:
    """Typed accessor for the ActionBar handed off by _build_chat_app."""
    return chat._claudia_bar  # type: ignore[attr-defined, no-any-return]


def _build_session_root() -> pn.Column:
    """pn.serve target: the KPI strip across the top, chat left, dashboard tabs right.

    Layout (the plan's chosen shape, taken over three columns, floating FloatPanels and a
    second pn.serve route — all three costed and still available):

        Column( KPI strip
                Row( Column( chat, System log card, screenshot upload, action bar ),
                     Tabs( Chart · Positions · Orders · Fills · P&L ) ) )

    The KPI strip is a Column, not a Row, at the top level so account state is glanceable
    from any tab without switching. The candlestick pane moved from a bare right-hand
    column into the Chart tab; it is still driven by its own Load button and still
    decoupled from the conversation.

    **The root type changed from pn.Row to pn.Column here.** Composition tests that index
    into the root by position were updated with it — a new pane at the top necessarily
    shifts every positional index below it.

    Periodic refresh is session-scoped with automatic cleanup
    (pn.state.add_periodic_callback registers against this session's Document —
    source-verified, see the Phase 6 design note in the migration plan). Both the action
    bar's lights and the dashboard ride the same 5-second callback: one timer, two
    synchronous cache reads, no I/O on the session's event loop.
    """
    # Anywhere in the factory works — the session Document is current throughout and
    # Panel reads the theme at render time; what matters is that it is set HERE, per
    # session, which is what lets `?theme=` override CLAUDIA_THEME (panel_theme.py).
    apply_session_theme()
    # One session, one id, minted here and handed to both surfaces explicitly (gap #21):
    # the chart pane's Load click records a tool row under this session. The alternative —
    # the pane looking up its session from the callback's document at click time — works
    # and is magic; a parameter is duller and cannot depend on which callback fired.
    session_id = str(uuid.uuid4())
    chat = _build_chat_app(session_id=session_id)
    bar = _action_bar(chat)
    dashboard = build_dashboard(chart_pane=build_chart_pane(session_id=session_id))

    def _refresh() -> None:
        """Repaint the action bar's lights and the dashboard from their cached snapshots.

        Both reads are synchronous and I/O-free by construction — the checker and the
        poller each maintain their own background task. `DashboardView.refresh` swallows
        its own exceptions (a repaint that raises inside a periodic callback would take
        the timer down and freeze the lights too), so this function cannot break the
        lights by failing on the dashboard.
        """
        if _connectivity_checker is not None:
            bar.repaint(_connectivity_checker.get_status())
        if _dashboard_poller is not None:
            dashboard.refresh(_dashboard_poller.snapshot())

    # start=False + onload: starting at build time registers the callback
    # doc-side before the ServerSession exists, and the held SessionCallbackAdded
    # event is then replayed at unhold on top of the session-init sweep — a
    # double delivery that raises a per-session bokeh ValueError ("A callback of
    # the same type has already been added with this ID"); deferring the start
    # to onload (post-session) delivers it exactly once. The cb still registers
    # in pn.state._periodic[curdoc], so session auto-cleanup is preserved.
    cb = pn.state.add_periodic_callback(_refresh, period=5000, start=False)
    pn.state.onload(cb.start)
    return pn.Column(
        dashboard.kpi_strip,
        pn.Row(
            pn.Column(
                chat,
                # Everything below the chat is fixed-height — the collapsed System log
                # card, the screenshot picker, the action bar — and stretch_both here and
                # on the chat is what bounds the feed to the viewport, so it scrolls
                # inside and the input stays put (08d5654, 2026-09-03).
                _system_log(chat).card,
                _screenshot_file_input(chat),
                bar.row,
                sizing_mode="stretch_both",
            ),
            dashboard.tabs,
            sizing_mode="stretch_both",
        ),
        sizing_mode="stretch_both",
    )


# ── Entry point ───────────────────────────────────────────────────────────────


def _configure_logging() -> None:
    """Install a root log handler so `log.info` is actually emitted.

    Nothing else in the process does this. `pn.serve` does not configure logging —
    only bokeh's `bokeh serve` / `panel serve` CLI calls `bokeh.util.logconfig.basicConfig`,
    and ClaudIA serves natively (Panel-native serving rule, 2026-07-24). With no root
    handler, Python falls back to `logging.lastResort`, which emits WARNING and above
    only, so every `log.info` in this package was silently discarded — including
    `_log_thinking_usage`'s thinking-token line and `_log_cache_usage`'s prompt-cache
    numbers, i.e. exactly the telemetry those functions exist to produce.

    Third-party loggers stay at WARNING. That keeps httpx/anthropic per-request lines
    out of the log, which also means no request URL or header can carry a credential
    into it (Hard Rule 2 — never log ANTHROPIC_API_KEY).

    Called only from main(); importing this module configures nothing, so tests and
    embedders keep control of their own logging.
    """
    level = os.environ.get("CLAUDIA_LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )
    for noisy in (
        "httpx",
        "httpcore",
        "anthropic",
        "urllib3",
        "googleapiclient",
        "google_auth_httplib2",
        "bokeh",
        "tornado",
        "markdown_it",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def _port_is_free(port: int, address: str = "127.0.0.1") -> bool:
    """Whether `port` can be bound on `address` right now.

    Checked against the same loopback address `pn.serve` binds — a port free on one
    interface and taken on another is a real state, and testing the wrong one would give
    a confident wrong answer.

    Inherently racy: something could take the port between this call and `pn.serve`. That
    is acceptable because the failure it prevents is the *common* one (a second ClaudIA
    started by hand), and losing the race merely restores today's behaviour — an
    EADDRINUSE traceback — rather than introducing a new failure.
    """
    import socket

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            sock.bind((address, port))
        except OSError:
            return False
    return True


def main() -> None:
    """Serve ClaudIA on Panel's native Tornado server (design principle 2026-07-24:
    Panel-native serving, no workarounds — pn.serve(callable) invokes
    _build_session_root once per browser session while module singletons stay
    process-wide; verified by the pnserve probe, see the migration plan's
    re-verification note).

    Blocks until SIGINT (Ctrl-C): Panel installs its own SIGINT handler that stops
    the IO loop and returns from pn.serve. SIGTERM is translated to SIGINT so
    launchd/scripts reach the same clean-stop path; the final claudia.db upload
    runs after pn.serve returns — V5 contract.
    """
    _configure_logging()
    # Before the "server is up" line, so a stale install is the FIRST thing in the log
    # rather than something scrolled past. Every scraper import in claude_tools.py is
    # lazy, so a drifted editable install lets ClaudIA start perfectly and fail only when
    # a web tool is called — see claudia/install_check.py for the three times that cost
    # real debugging. Warns, never refuses: it breaks the web tools, not the trading ones.
    warn_if_stale()
    # Same shape and the same reason: a misconfiguration that lets ClaudIA start cleanly
    # and fail much later, where nobody would connect the symptom to the setting.
    warn_if_model_lacks_operator_channel(_MODEL)
    # Third of the same family: provable-only, and it names the app holding the
    # session so the fix is one action rather than a retry loop on the 2FA code.
    warn_if_session_borrowed()
    # Fourth (gap #93): a login IBKR refused leaves the gateway reading FREE, so ClaudIA
    # would start cleanly with every IBKR call failing for a reason nothing names.
    warn_if_login_refused()
    # Fifth (gap #103): the model key is read from `.env` only. A missing key or a file
    # readable by others would otherwise surface as the SDK's error at the first session,
    # naming an environment variable ClaudIA deliberately does not read.
    env_file.warn_if_model_unreachable()
    # The port has to be checked BEFORE the banner. `pn.serve` blocks until shutdown, so
    # there is no "after" in which to announce success — and until 2026-08-05 the banner
    # was simply logged first, which meant a start that then died on EADDRINUSE printed
    # "ClaudIA serving on …" and a stack trace. That is the precise inverse of the
    # guarantee the line exists for: it made a *failed* start look like a good one.
    if not _port_is_free(_PANEL_PORT):
        log.error(
            "PORT %d IS ALREADY IN USE — ClaudIA is very likely already running, and this "
            "process would have died with EADDRINUSE. Find the owner with: "
            "lsof -nP -iTCP:%d -sTCP:LISTEN   then stop it by PID (pkill -f "
            "'claudia.panel_app' does NOT match — the binary is named Python).",
            _PANEL_PORT,
            _PANEL_PORT,
        )
        return
    # The Gate 2 dialogs carry ClaudIA's mark instead of the core's own glyph (gap #67).
    set_dialog_icon(CLAUDIA_LOGO_PATH)
    # The only "server is up" signal. pn.serve(show=False) opens no browser, and
    # _configure_logging pins bokeh to WARNING, which suppresses its own
    # "Bokeh app running at" banner — so without this line a correctly-started
    # ClaudIA looks identical to one that failed to start. Logged by us rather than
    # left to bokeh so it cannot be silenced by a third-party logger setting.
    log.info("ClaudIA serving on http://localhost:%d (Ctrl-C to stop)", _PANEL_PORT)
    # The origin allowlist is declared here and nowhere else. Assigning the bokeh setting
    # makes it a *user-set* value, which `PrioritizedSetting` ranks above the environment
    # variable and above both config files — so `BOKEH_ALLOW_WS_ORIGIN`, a config override,
    # or a future settings file cannot substitute its own set for `websocket_origin` below.
    # See `_WEBSOCKET_ORIGINS` for the bokeh source line that makes this necessary.
    bokeh_settings.allowed_ws_origin = _WEBSOCKET_ORIGINS
    # Panel installs its SIGINT handler inside pn.serve; translating SIGTERM to
    # SIGINT routes both through the same io_loop.stop() → serve-returns path.
    # Empirically verified in this task's smoke step (V5 proved only SIGINT).
    signal.signal(signal.SIGTERM, lambda *_: signal.raise_signal(signal.SIGINT))
    try:
        pn.serve(
            _build_session_root,
            port=_PANEL_PORT,
            show=False,
            title="ClaudIA",
            # Loopback ONLY. Without address=, Panel passes address=None to bokeh, which
            # calls tornado bind_sockets(port, None) — "None to listen on all available
            # interfaces" — so the server binds *:8001 on both IPv4 and IPv6 and is
            # reachable from the LAN. Confirmed live 2026-07-25 via lsof before the fix
            # (security-audit-2026-07-25.md, H-3).
            #
            # websocket_origin below is NOT a substitute and must never be treated as one:
            #   1. It gates the websocket upgrade only — GET / (bokeh DocHandler) is not
            #      origin-checked at all, and serving it creates a full ClaudIA session
            #      (Drive download, IBKR calls, DB row, possible Flex sync).
            #   2. Tornado skips check_origin entirely when the request carries no Origin
            #      header ("we assume it did not come from a browser" — tornado/websocket.py),
            #      so any non-browser client just omits it.
            # There is no auth layer, so the bind address is the actual boundary.
            # Source: https://www.tornadoweb.org/en/stable/netutil.html#tornado.netutil.bind_sockets
            address="127.0.0.1",
            # Default allowlist is localhost:<port> only; 127.0.0.1 access would get a
            # 403 websocket refusal without this (probe-verified). Defence-in-depth against
            # cross-origin browser attacks (incl. DNS rebinding), layered on the bind above.
            websocket_origin=_WEBSOCKET_ORIGINS,
        )
    finally:
        # Loop is stopped here — synchronous blocking calls are fine (V5).
        _finalize_open_sessions_at_shutdown()
        if _gdrive_sync is not None:
            # Same defect as the end-session path (gap #5), second site: this logged
            # "upload complete" whenever upload_db did not raise, which it never does.
            try:
                uploaded = _gdrive_sync.upload_db(_DB_PATH)
            except Exception as exc:
                log.warning("Final Drive upload raised: %s — local DB preserved", exc)
                uploaded = False
            if uploaded:
                log.info("Final claudia.db upload complete")
            else:
                log.warning("Final claudia.db upload did NOT complete — local DB preserved")


if __name__ == "__main__":
    # `python -m claudia.panel_app` (the launcher's line, and the documented way to run
    # ClaudIA alone) executes THIS file as `__main__`. Python's import reference: even when
    # `__main__` corresponds with an importable module, "they're still considered distinct
    # modules". So any later `from claudia.panel_app import …` — the chart pane defers one
    # at click time to break an import cycle — bound a SECOND module object with its own
    # globals: `_open_sessions` empty and `_toolkit` None, so the pane built a toolkit of
    # its own and `session_store` answered None (found live 2026-09-25, gap #21; the test is
    # `test_running_the_module_as_main_serves_the_canonical_module_not_a_second_copy`).
    # Delegating to the canonical module keeps one set of singletons however the app is
    # launched. The module-level side effects (pn.extension, the avatar, dotenv) run once
    # more on that import; they already did whenever the pane's deferred import fired.
    from claudia.panel_app import main as _canonical_main

    _canonical_main()
