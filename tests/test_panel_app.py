"""Tests for claudia/panel_app.py's per-session app factory.

Phase 5 (Task 5.1): _build_chat_app is now split — only the chat surface, callback
wiring, and welcome message are synchronous; everything else (GDrive DB download,
store, loader, agent construction) runs in a background _init_session task gated by
an asyncio.Event. Every test therefore needs a running event loop (asyncio.create_task
inside the factory), and awaiting the chat callback is the natural synchronization
point: it awaits init internally, so no sleeps or timing assertions. Every callback
await is wrapped in asyncio.wait_for so a future regression in the init gate (e.g.
_init_done.set() falling out of the finally) fails cleanly instead of hanging the
suite. Every test also awaits the callback BEFORE leaving its patch context — an init
task left merely scheduled would run after the patches are removed and construct real
singletons (empirically probed during review: one await asyncio.sleep(0) after the
with-block was enough to build a real toolkit/store).

Task 5.2: _init_session now reads context.md/principles.md from Drive (when
_gdrive_sync is set), registers the document version, writes a snapshot, warns on
hash change, and stamps the session row + agent with hash/version. Tests whose init
reaches that code use _make_mock_store/_configure_loader for the required returns and
patch claudia.panel_app._write_version_snapshot so no real files land under
docs/versions/.

Task 5.3: _init_session now sends the opening status message (account status +
trade/calendar context) via _send_opening_status before publishing the agent. The
nine tests whose init completes patch it with an AsyncMock: without the patch they
would still pass via the offline-degrade path, but only through incidental
MagicMock behavior — patching keeps them focused and deterministic. The two
failure-path tests don't patch it (their init never reaches the status code);
test_opening_status.py covers the builders themselves.

Task 5.5: the autouse backend_singletons fixture guarantees no test in this module
ever constructs or starts a real ConnectivityChecker/ExecutionListener, with the
module globals reset to None (not restored — a restore would re-install a
previously leaked object) on teardown.

Unless a test targets the GDrive branch, GOOGLE_DRIVE_FOLDER_ID is blanked via
patch.dict so that branch of _init_session is skipped — unit tests must never touch
the real Drive (the developer .env sets that var, and panel_app's `env_file.load()` would
otherwise activate the branch).
"""

import asyncio
import logging
import os
import signal
import threading
import time
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import ANY, AsyncMock, MagicMock, Mock, patch

import panel as pn
import pytest
from ibkr_core_mcp.gateway import SessionPhase, SessionState

from claudia.panel_app import (
    _DOCS_PATH,
    _action_bar,
    _build_chat_app,
    _connect_tradingview,
    _screenshot_file_input,
)
from tests.conftest import _find_buttons, _get_click_callback

_NO_GDRIVE = {"GOOGLE_DRIVE_FOLDER_ID": ""}
_CALLBACK_TIMEOUT = 5


def _message_texts(chat) -> list[str]:
    """Every plain-string message sent into a chat feed, in order."""
    return [(m.object if hasattr(m, "object") else str(m)) for m in chat.objects]


def _log_texts(chat) -> list[str]:
    """Every message in the System log attached to a built chat, in order (2026-09-03)."""
    from claudia.panel_app import _system_log

    return list(_system_log(chat).entries)


def _bar_button(chat, key: str):
    """One service button (`ibkr`/`tv`/`gdrive`) of the action bar attached to a built chat."""
    from claudia.panel_app import _action_bar

    return _action_bar(chat).buttons[key]


def _iter_tree(node):
    """Depth-first walk over a Panel layout tree (yields the node then descendants).
    Task 10.1 nested the chat one Column deeper inside the session-root Row, so the
    composition tests find the chat by type across the whole tree rather than by a
    fixed root.objects index."""
    yield node
    for child in getattr(node, "objects", []):
        yield from _iter_tree(child)


def _find_chat(root) -> pn.chat.ChatInterface:
    """Locate the ChatInterface inside a built session root."""
    return next(n for n in _iter_tree(root) if isinstance(n, pn.chat.ChatInterface))


def _make_mock_store() -> MagicMock:
    """ConversationStore mock with the versioning defaults every happy-path init
    consumes (Task 5.2): no prior session hash (first run — no WARNING expected)
    and a fixed registered version label."""
    store = MagicMock()
    store.list_doc_versions.return_value = []
    store.get_doc_version.return_value = None
    store.get_last_context_hash.return_value = None
    store.register_doc_version_if_new.return_value = "v7"
    return store


def _configure_loader(mock_loader_cls: MagicMock) -> None:
    """Give a patched ContextLoader class the happy-path returns _init_session
    consumes: a REAL 2-tuple from get_effective_texts (the code unpacks it) and a
    stable hash."""
    loader = mock_loader_cls.return_value
    loader.load_system_prompt.return_value = "# Role\nStub."
    loader.reload_count = 0
    loader.get_effective_texts.return_value = ("ctx text", "pri text")
    loader.compute_hash.return_value = "hash123"


@pytest.fixture(autouse=True)
def backend_singletons():
    """No test in this module may construct or start a real ConnectivityChecker/
    ExecutionListener/DashboardPoller (module docstring discipline — they are
    network-facing and their .start() binds an asyncio task to whatever loop is
    running). Globals are reset to None on BOTH sides — deliberately NOT restored —
    because a monkeypatch-style restore would re-install any previously leaked object.

    DashboardPoller joined the list on 2026-08-04. It is not patched by default, only
    reset: several tests exercise the real construction path, and a real poller that is
    never started performs no I/O at all. The reset is what matters — a poller leaked
    from an earlier test would make the next test's construction assertion pass or fail
    depending on execution order.

    The briefing's positions task (`_add_expiries_when_read`, 2026-11-08) is stood in for too:
    it waits on that real poller's first poll, which runs against a mock client and lands at
    an arbitrary moment — racing every exact-text assertion on the opening message. Its own
    tests drive the real function, handed out here as `add_expiries_when_read`."""
    import claudia.panel_app as pa

    real_add_expiries_when_read = pa._add_expiries_when_read
    pa._connectivity_checker = None
    pa._execution_listener = None
    pa._dashboard_poller = None
    with (
        patch("claudia.panel_app.ConnectivityChecker") as checker_cls,
        patch("claudia.panel_app.ExecutionListener") as listener_cls,
        patch("claudia.panel_app._add_expiries_when_read", new=AsyncMock()) as expiries_task,
    ):
        yield SimpleNamespace(
            checker_cls=checker_cls,
            listener_cls=listener_cls,
            expiries_task=expiries_task,
            add_expiries_when_read=real_add_expiries_when_read,
        )
    pa._connectivity_checker = None
    pa._execution_listener = None
    pa._dashboard_poller = None


@pytest.fixture(autouse=True)
def flex_sync(request):
    """Autouse seam for the Flex-sync decision call in _init_session. Tests
    marked @pytest.mark.real_flex_sync get the REAL function (the decision/sync
    unit tests); everything else gets an AsyncMock so init-driving tests stay
    isolated."""
    if request.node.get_closest_marker("real_flex_sync"):
        yield None
        return
    with patch(
        "claudia.panel_app._maybe_background_flex_sync", new_callable=AsyncMock
    ) as mock_seam:
        mock_seam.return_value = False  # "no pull spawned": the store is settled at once
        yield mock_seam


@pytest.fixture(autouse=True)
def new_fills(request):
    """Autouse seam for the start's catch-up (gap #99) in _init_session: an AsyncMock, so an
    init-driving test makes no trades read. Tests marked @pytest.mark.real_new_fills get
    the REAL function (the catch-up's own tests)."""
    if request.node.get_closest_marker("real_new_fills"):
        yield None
        return
    with patch("claudia.panel_app._report_new_fills", new_callable=AsyncMock) as seam:
        yield seam


@pytest.fixture(autouse=True)
def tv_connect(request):
    """Autouse seam for the TradingView connect call in _init_session (Phase 9).
    Tests marked @pytest.mark.real_tv_connect exercise the real
    _connect_tradingview (patching _get_tv_bridge/check_cdp_running themselves);
    everything else gets an AsyncMock returning tv_offline=False so init-driving
    tests stay isolated and NO real tradingview-mcp sidecar subprocess is ever
    spawned. Mirrors the flex_sync seam."""
    if request.node.get_closest_marker("real_tv_connect"):
        yield None
        return
    with patch(
        "claudia.panel_app._connect_tradingview", new=AsyncMock(return_value=False)
    ) as mock_seam:
        yield mock_seam


@pytest.mark.asyncio
async def test_build_chat_app_returns_a_chat_interface_with_callback_wired():
    """The per-session factory returns a chat interface with its input callback attached."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        # Drain the init task while the patches are still active (see module docstring).
        await asyncio.wait_for(chat.callback("x", "User", chat), timeout=_CALLBACK_TIMEOUT)

    assert chat.callback is not None


@pytest.mark.asyncio
async def test_build_chat_app_callback_waits_for_init_then_dispatches_to_agent():
    """The gating contract: a message sent immediately after render must wait for
    the background _init_session task to finish, then reach the real agent —
    never race it and never error out because the agent doesn't exist yet."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(
            chat.callback("hello world", "User", chat), timeout=_CALLBACK_TIMEOUT
        )

    mock_agent_cls.return_value.handle_message.assert_called_once_with("hello world")


@pytest.mark.asyncio
async def test_build_chat_app_constructs_sink_with_the_real_store():
    """Code-quality review of Task 3.3 flagged this as untested: PanelMessageSink now
    needs store= wired through so staged/cancelled/modified orders actually get logged
    to ConversationStore.decisions — forgetting it silently defaults to None (no error,
    no test failure), the same class of silent audit-trail gap this project treats as
    non-negotiable elsewhere."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.agent.AsyncAnthropic"),
        patch("claudia.panel_app.PanelMessageSink") as mock_sink_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        chat = _build_chat_app()
        # Sink construction happens in the background init task — awaiting the
        # callback is the synchronization point that guarantees init has finished.
        await asyncio.wait_for(chat.callback("ping", "User", chat), timeout=_CALLBACK_TIMEOUT)

    mock_sink_cls.assert_called_once()
    assert mock_sink_cls.call_args.kwargs["store"] is mock_store


@pytest.mark.asyncio
async def test_build_chat_app_wires_tv_bridge_getter_reading_live_module_global(monkeypatch):
    """Task 9.2: the sink's tv_bridge_getter must read panel_app's live _tv_bridge
    module global at click time — so a ```pine Inject button reflects a TradingView
    launched AFTER the message rendered, not a snapshot captured at init."""
    import claudia.panel_app as panel_app

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.agent.AsyncAnthropic"),
        patch("claudia.panel_app.PanelMessageSink") as mock_sink_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("ping", "User", chat), timeout=_CALLBACK_TIMEOUT)

    getter = mock_sink_cls.call_args.kwargs["tv_bridge_getter"]
    assert callable(getter)
    # Reads the live global: mutate _tv_bridge after init, the getter reflects it.
    sentinel = object()
    monkeypatch.setattr(panel_app, "_tv_bridge", sentinel)
    assert getter() is sentinel


@pytest.mark.asyncio
async def test_init_downloads_drive_db_before_first_store_open(monkeypatch):
    """Design D1 ordering: the GDrive DB download must COMPLETE before
    ConversationStore first opens the DB file — otherwise the store's sqlite
    connection would hold the old inode the download atomically replaces and its
    writes would be silently lost."""
    # Reset the module singletons this test exercises (order-independence;
    # monkeypatch restores the originals afterwards).
    monkeypatch.setattr("claudia.panel_app._gdrive_sync", None)
    monkeypatch.setattr("claudia.panel_app._conv_store", None)

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    # Shared manager records cross-mock call order.
    manager = Mock()
    mock_sync_cls = MagicMock()
    manager.attach_mock(mock_sync_cls.return_value.download_db, "download_db")
    mock_get_store = MagicMock(return_value=mock_store)
    manager.attach_mock(mock_get_store, "get_store")

    with (
        patch.dict(os.environ, {"GOOGLE_DRIVE_FOLDER_ID": "test-folder-id"}),
        patch("claudia.env_file.core_config"),
        patch("claudia.panel_app.GDriveSync", mock_sync_cls),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", mock_get_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    call_names = [name for name, _args, _kwargs in manager.mock_calls]
    assert "download_db" in call_names
    assert "get_store" in call_names
    assert call_names.index("download_db") < call_names.index("get_store")
    mock_agent_cls.return_value.handle_message.assert_called_once_with("hello")


@pytest.mark.asyncio
async def test_init_continues_without_drive_when_gdrive_sync_fails(monkeypatch):
    """Drive failure is non-fatal: a GDriveSync that blows up at construction must be
    logged and skipped — init still completes and the agent is usable."""
    monkeypatch.setattr("claudia.panel_app._gdrive_sync", None)
    monkeypatch.setattr("claudia.panel_app._conv_store", None)

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, {"GOOGLE_DRIVE_FOLDER_ID": "test-folder-id"}),
        patch("claudia.env_file.core_config"),
        patch("claudia.panel_app.GDriveSync", side_effect=RuntimeError("drive down")),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    mock_agent_cls.return_value.handle_message.assert_called_once_with("hello")
    assert not any("Session init failed" in t for t in _message_texts(chat))


@pytest.mark.asyncio
async def test_init_failure_missing_docs_sends_setup_required_and_callback_answers_honestly():
    """Missing context.md/principles.md must surface as a visible 'Setup required'
    message, and a subsequent user message must get an honest 'Setup required' reply —
    not a re-prefixed 'Session init failed' double label, and never reach an agent
    that was never built."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
    ):
        mock_loader_cls.return_value.load_system_prompt.side_effect = FileNotFoundError(
            "docs/context.md not found"
        )
        mock_loader_cls.return_value.reload_count = 0
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    # The init-time 'Setup required' is a session event → System log; the callback's honest
    # reply answers the user's own message → stays in the chat (2026-09-03 routing rule).
    assert any("Setup required" in t for t in _log_texts(chat))
    assert any("Setup required" in t for t in _message_texts(chat))
    # Neither side may re-prefix 'Session init failed:' (double label).
    assert not any("Session init failed" in t for t in _message_texts(chat) + _log_texts(chat))
    mock_agent_cls.return_value.handle_message.assert_not_called()


@pytest.mark.asyncio
async def test_init_unexpected_failure_reports_error_not_crash():
    """Any unexpected init failure (here: toolkit construction blowing up) must be
    reported in-chat, never crash the session or leave the input gate deadlocked."""
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", side_effect=RuntimeError("boom")),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
    ):
        mock_loader_cls.return_value.load_system_prompt.return_value = "# Role\nStub."
        mock_loader_cls.return_value.reload_count = 0
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    texts = _message_texts(chat)
    assert any("Session init failed" in t for t in texts)
    mock_agent_cls.return_value.handle_message.assert_not_called()


@pytest.mark.asyncio
async def test_init_registers_doc_version_and_creates_session_with_metadata():
    """Parity with app.py:302-322 (design D3): every session registers the document
    version (idempotent), writes the human-readable snapshot, and stamps both the
    session row and the agent with the current hash + version label."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot") as mock_snapshot,
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    mock_store.register_doc_version_if_new.assert_called_once_with(
        "hash123", "ctx text", "pri text"
    )
    mock_snapshot.assert_called_once_with("v7", "ctx text", "pri text")
    create_kwargs = mock_store.create_session.call_args.kwargs
    assert create_kwargs["context_hash"] == "hash123"
    assert create_kwargs["doc_version"] == "v7"
    assert mock_agent_cls.call_args.kwargs["doc_version"] == "v7"


@pytest.mark.asyncio
async def test_init_hash_change_sends_warning():
    """When the current doc hash differs from the last session's, init must send the
    security WARNING naming both the previous and current version labels
    (app.py:309-320 parity)."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    mock_store.get_last_context_hash.return_value = "oldhash"
    mock_store.get_version_label.return_value = "v6"

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    texts = _log_texts(chat)  # a session event → System log (2026-09-03)
    assert any("WARNING" in t and "v6" in t and "v7" in t for t in texts)
    # Ordering invariant (same technique as the D1 download-before-store test):
    # get_last_context_hash must run BEFORE this session's create_session — the
    # query reads the newest session row, so inserting ours first would make it
    # see its own hash and the warning would never fire again.
    call_names = [name for name, _args, _kwargs in mock_store.mock_calls]
    assert call_names.index("get_last_context_hash") < call_names.index("create_session")


@pytest.mark.asyncio
async def test_init_no_warning_when_hash_unchanged_or_first_run():
    """First run (no prior session row) must NOT produce the hash-change WARNING —
    get_last_context_hash returning None means there is nothing to compare against."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()  # get_last_context_hash already returns None

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    assert not any("WARNING" in t for t in _message_texts(chat))


@pytest.mark.asyncio
async def test_init_reads_context_docs_from_drive_when_sync_available(monkeypatch):
    """User-confirmed requirement: context.md/principles.md live in Google Drive —
    EVERY session must read them via GDriveSync.read_text (which itself falls back
    to the local file when Drive is unreachable or the file is absent), not from
    local disk alone (app.py:256-265 parity)."""
    mock_sync = MagicMock()

    def _drive_read_text(filename, local_path=None):
        """Return posed Drive content for the requested document."""
        return "drive ctx" if filename == "context.md" else "drive pri"

    mock_sync.read_text.side_effect = _drive_read_text
    # With _gdrive_sync already set, the download branch is skipped entirely (its
    # condition checks `_gdrive_sync is None`) — no GOOGLE_DRIVE_FOLDER_ID needed;
    # the _NO_GDRIVE env guard stays anyway for isolation. monkeypatch restores the
    # module global afterwards (same hygiene as the Task 5.1 GDrive tests).
    monkeypatch.setattr("claudia.panel_app._gdrive_sync", mock_sync)

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    assert mock_loader_cls.call_args.kwargs["context_text"] == "drive ctx"
    assert mock_loader_cls.call_args.kwargs["principles_text"] == "drive pri"
    # Local-fallback wiring: read_text must receive the local path so its internal
    # freshness guard / fallback can compare against (and fall back to) the file.
    mock_sync.read_text.assert_any_call("context.md", local_path=_DOCS_PATH / "context.md")
    mock_sync.read_text.assert_any_call("principles.md", local_path=_DOCS_PATH / "principles.md")


@pytest.mark.asyncio
async def test_init_sends_opening_status_and_stamps_trade_context():
    """Task 5.3: after the agent is built, init must send the status message
    (trade status line, plus an IBKR caveat when there is one) and stamp
    agent._trade_context BEFORE the input gate opens (app.py:399-514 parity) — an agent
    published without its trade context would silently answer without trade-history
    grounding."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app.gather_session_state",
            new=AsyncMock(return_value=("", False)),
        ),
        patch(
            "claudia.panel_app.build_trade_lines",
            return_value=("trade status line", "TRADE CTX"),
        ) as mock_build,
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    texts = _message_texts(chat)
    status = [t for t in texts if "trade status line" in t]
    assert len(status) == 1
    # An empty caveat must be DROPPED, not joined — a healthy start opened with a blank
    # line and a separator where the account blocks used to be, which reads as a message
    # that failed to load rather than one with nothing to report.
    assert status[0].startswith("_trade status line_")
    assert mock_agent_cls.return_value._trade_context == "TRADE CTX"
    mock_build.assert_called_once_with(mock_toolkit, False, pull_note=ANY)
    mock_agent_cls.return_value.handle_message.assert_called_once_with("hello")


@pytest.mark.asyncio
async def test_init_offline_flag_flows_from_gather_to_trade_lines():
    """Pins the ibkr_offline plumbing: gather_session_state's offline result must
    flow into build_trade_lines as its second argument — a hardcoded False or an
    argument swap must fail this test. Also the only state that still renders IBKR text
    at startup, so it pins that the caveat is not dropped along with the figures."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app.gather_session_state",
            new=AsyncMock(return_value=("OFFLINE BLOCK", True)),
        ),
        patch(
            "claudia.panel_app.build_trade_lines",
            return_value=("trade status line", "TRADE CTX"),
        ) as mock_build,
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    mock_build.assert_called_once_with(mock_toolkit, True, pull_note=ANY)
    assert any("OFFLINE BLOCK" in t for t in _message_texts(chat))


@pytest.mark.asyncio
async def test_init_starts_doc_watcher_with_alert_callback():
    """Task 5.4: init must register a hot-reload callback on the loader
    (app.py:275-294 parity)."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    loader = mock_loader_cls.return_value
    loader.start_watching.assert_called_once()
    assert callable(loader.start_watching.call_args.args[0])


@pytest.mark.asyncio
async def test_doc_change_callback_delivers_alert_from_a_plain_thread():
    """The D4-verified loop bridge: the watchdog callback fires in a plain OS
    thread with no asyncio/Bokeh context; the alert must still land in the System log
    via loop.call_soon_threadsafe. The test invokes the REAL registered callback
    from a real thread — if the bridge is replaced with a naive chat.send-only
    callback this still passes (direct sends work too, per the D4 probe), but if
    the callback raises on a foreign thread or the partial wiring breaks, the
    alert never renders and this fails."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

        on_reload = mock_loader_cls.return_value.start_watching.call_args.args[0]
        t = threading.Thread(target=on_reload, args=("context.md", "new prompt text"))
        t.start()
        t.join(timeout=5)
        assert not t.is_alive()
        # call_soon_threadsafe scheduled the send onto THIS loop — yield to run it.
        await asyncio.sleep(0.05)

    texts = _log_texts(chat)
    assert any("Document updated" in t_ and "context.md" in t_ for t_ in texts)


@pytest.mark.asyncio
async def test_init_starts_connectivity_and_execution_singletons(monkeypatch, backend_singletons):
    """Task 5.5 (design D6): first session constructs + starts both process
    singletons. The checker's 60s /tickle poll is the IBKR session KEEPALIVE —
    a live-session-protection requirement, not cosmetics (app.py:348-377
    parity). Since Task 6.2 each session also subscribes its alert closure."""
    sentinel = MagicMock()
    monkeypatch.setattr("claudia.panel_app._gdrive_sync", sentinel)

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    checker_kwargs = backend_singletons.checker_cls.call_args.kwargs
    assert checker_kwargs["gateway_url"] is mock_toolkit.config.gateway_url
    assert checker_kwargs["gdrive_token_file"] is mock_toolkit.config.gdrive_token_file
    assert checker_kwargs["tv_bridge"] is None
    assert checker_kwargs["gdrive_sync"] is sentinel
    backend_singletons.checker_cls.return_value.start.assert_called_once()
    # Task 6.2 flipped this from assert_not_called(): the Phase 5 placeholder
    # pinned the ABSENCE of per-session subscription; Phase 6 delivers it.
    backend_singletons.checker_cls.return_value.subscribe.assert_called_once()
    backend_singletons.listener_cls.assert_called_once_with(
        mock_toolkit.config.gateway_url, mock_toolkit.store, is_news=ANY
    )
    backend_singletons.listener_cls.return_value.start.assert_called_once()


@pytest.mark.asyncio
async def test_second_session_reuses_singletons_but_restarts_them(backend_singletons):
    """app.py:360-361 parity: construction happens once, but .start() is called
    unconditionally every session (idempotent — restarts a cancelled task)."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat1 = _build_chat_app()
        await asyncio.wait_for(chat1.callback("a", "User", chat1), timeout=_CALLBACK_TIMEOUT)
        chat2 = _build_chat_app()
        await asyncio.wait_for(chat2.callback("b", "User", chat2), timeout=_CALLBACK_TIMEOUT)

    backend_singletons.checker_cls.assert_called_once()
    backend_singletons.listener_cls.assert_called_once()
    assert backend_singletons.checker_cls.return_value.start.call_count == 2
    assert backend_singletons.listener_cls.return_value.start.call_count == 2


@pytest.mark.asyncio
async def test_singletons_not_started_when_docs_missing(backend_singletons):
    """Setup-required parity with app.py control flow: the missing-docs guard
    returns before app.py's singleton block runs — Panel matches (keepalive only
    for sessions that got past doc validation)."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
    ):
        mock_loader_cls.return_value.load_system_prompt.side_effect = FileNotFoundError(
            "docs/context.md not found"
        )
        mock_loader_cls.return_value.reload_count = 0
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    backend_singletons.checker_cls.assert_not_called()
    backend_singletons.listener_cls.assert_not_called()


@pytest.mark.asyncio
async def test_run_session_cleanup_closes_reports_uploads(monkeypatch):
    """app.py:670-700 parity: stop watching, close session with model metadata,
    generate report (threaded), count messages, upload DB to Drive."""
    from claudia.panel_app import _run_session_cleanup

    mock_sync = MagicMock()
    monkeypatch.setattr("claudia.panel_app._gdrive_sync", mock_sync)
    monkeypatch.setattr("claudia.panel_app._connectivity_checker", None)
    store = MagicMock()
    store.get_session.return_value = {"doc_version": "v7"}
    store.count_messages.return_value = 42
    loader = MagicMock()

    with patch("claudia.panel_app.generate_session_report") as mock_report:
        status = await _run_session_cleanup("sid-1", store, loader)

    loader.stop_watching.assert_called_once()
    store.close_session.assert_called_once_with(
        "sid-1", metadata={"model": ANY, "ended_by": "user"}
    )
    mock_report.assert_called_once_with("sid-1", store, {}, "v7")
    mock_sync.upload_db.assert_called_once()
    assert status == "42 messages saved · claudia.db → Drive ✅"


@pytest.mark.asyncio
async def test_run_session_cleanup_reports_a_refused_upload(monkeypatch):
    """gap #5: the real failure mode is `upload_db` RETURNING False, not raising.

    `upload_db` catches everything internally, so the `except` beside it can never fire on
    a genuine Drive failure — which is how a session could print "claudia.db → Drive ✅"
    while nothing had been uploaded. The sibling test below drives the raise path, which
    the real function does not take; this one drives the path it does.
    """
    from claudia.panel_app import _run_session_cleanup

    mock_sync = MagicMock()
    mock_sync.upload_db.return_value = False
    monkeypatch.setattr("claudia.panel_app._gdrive_sync", mock_sync)
    monkeypatch.setattr("claudia.panel_app._connectivity_checker", None)
    store = MagicMock()
    store.get_session.return_value = {}
    store.count_messages.return_value = 5
    with patch("claudia.panel_app.generate_session_report"):
        status = await _run_session_cleanup("sid-1", store, MagicMock())

    assert "✅" not in status, f"a refused upload must not render as success: {status!r}"
    assert "Drive upload failed ⚠️" in status


@pytest.mark.asyncio
async def test_run_session_cleanup_drive_failure_is_nonfatal(monkeypatch):
    """A Drive upload failure at session end is reported in the status line, not raised."""
    from claudia.panel_app import _run_session_cleanup

    mock_sync = MagicMock()
    mock_sync.upload_db.side_effect = RuntimeError("drive down")
    monkeypatch.setattr("claudia.panel_app._gdrive_sync", mock_sync)
    monkeypatch.setattr("claudia.panel_app._connectivity_checker", None)
    store = MagicMock()
    store.get_session.return_value = {}
    store.count_messages.return_value = 5
    with patch("claudia.panel_app.generate_session_report"):
        status = await _run_session_cleanup("sid-1", store, MagicMock())
    assert "Drive upload failed ⚠️" in status


@pytest.mark.asyncio
async def test_session_destroy_hook_registered_and_runs_cleanup_once():
    """V4 contract: a sync per-session destroy hook is registered at build time;
    invoking it schedules cleanup exactly once (the closed flag suppresses the
    second invocation — End Session button parity, app.py session_closed)."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "on_session_destroyed") as mock_register,
        patch(
            "claudia.panel_app._run_session_cleanup", new=AsyncMock(return_value="ok")
        ) as mock_cleanup,
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

        mock_register.assert_called_once()
        hook = mock_register.call_args.args[0]
        hook(MagicMock())  # first destroy → schedules cleanup
        hook(MagicMock())  # second → suppressed by closed flag
        await asyncio.sleep(0.05)  # let the created task run

    # ANY = the session's uuid; store/loader pin the holder wiring (the hook
    # must pass THIS session's store and loader, not fresh or global objects).
    from claudia.panel_app import _open_sessions

    # The build registered this session's store for the shutdown path (gap #41); cleanup was
    # mocked, so the entry is still there.
    assert mock_store in _open_sessions.values()
    _open_sessions.clear()
    mock_cleanup.assert_awaited_once_with(
        ANY, mock_store, mock_loader_cls.return_value, ended_by="disconnect"
    )


@pytest.mark.asyncio
async def test_end_session_button_always_present_and_runs_cleanup():
    """End Session sits in the action bar of every session and runs cleanup when clicked;
    the outcome is a System log entry, not a chat message (2026-09-03)."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch(
            "claudia.panel_app._run_session_cleanup", new=AsyncMock(return_value="7 messages saved")
        ) as mock_cleanup,
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

        assert not _find_buttons(chat)  # no button message in the chat feed any more
        # Simulate a real click via the Phase 3 idiom (test_panel_order_flow.py).
        await _get_click_callback(_action_bar(chat).end_button)(None)
    mock_cleanup.assert_awaited_once_with(
        ANY, mock_store, mock_loader_cls.return_value, ended_by="user"
    )
    assert any("Session ended." in t and "7 messages saved" in t for t in _log_texts(chat))
    assert not any("Session ended." in t for t in _message_texts(chat))


@pytest.mark.asyncio
async def test_ibkr_button_is_always_in_the_bar_whatever_the_ibkr_state():
    """Since 2026-09-03 the IBKR button always exists; its colour, not its presence, says
    whether IBKR is up. Nothing is offered through a chat message any more."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status", new=AsyncMock(return_value=(None, True, None))
        ),  # offline
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    assert _bar_button(chat, "ibkr").label == "IBKR"
    assert not _find_buttons(chat)


@pytest.mark.asyncio
async def test_destroy_hook_cleanup_failure_is_logged_not_raised(caplog):
    """5.6b quality review (I2): the destroy-path task's outcome must be
    consumed by the done callback — a failing cleanup logs 'Destroy-path
    cleanup failed' (log.exception) instead of dying as an unretrieved task
    exception on the shared loop."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "on_session_destroyed") as mock_register,
        patch(
            "claudia.panel_app._run_session_cleanup",
            new=AsyncMock(side_effect=RuntimeError("cleanup blew up")),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

        hook = mock_register.call_args.args[0]
        hook(MagicMock())
        await asyncio.sleep(0.05)  # let the task fail and the done callback run

    assert "Destroy-path cleanup failed" in caplog.text


@pytest.mark.asyncio
async def test_start_gateway_click_success_path_streams_and_refreshes_status(monkeypatch):
    """Clicking the button delegates to the session owner and renders a LIVE result.

    The button is presentation only since 2026-08-06: the sequencing, the pre-flight and
    the login wait all live in the session owner, the core's since core F45, and their
    ordering is pinned in its `test_gateway_session.py`, where the call sequence is
    observable.

    `get_session` is patched rather than `GatewayManager`, and that boundary is not
    cosmetic. A MagicMock manager reports a truthy `is_running()` and `wait_for_gateway()`,
    so the real `establish()` proceeds to a live `read_state` and then sits in its
    300-second login wait — measured 2026-08-06, it hung the whole suite. A double that is
    easier to satisfy than the real thing keeps a broken path green; here it made a
    working path hang.
    """
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    session = MagicMock()
    session.establish.return_value = SessionState(
        phase=SessionPhase.LIVE, as_of=datetime.now(UTC), detail="account(s) <redacted>"
    )

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status", new=AsyncMock(return_value=(None, True, None))
        ),  # offline → button present
        patch("claudia.panel_app.GatewayManager"),
        patch("claudia.panel_app.get_session", return_value=session),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

        checker = MagicMock()
        checker._run_checks = AsyncMock()
        checker.get_status.return_value = {}
        monkeypatch.setattr("claudia.panel_app._connectivity_checker", checker)

        gw_btn = _bar_button(chat, "ibkr")
        await _get_click_callback(gw_btn)(None)

    session.establish.assert_called_once()
    checker._run_checks.assert_awaited_once()
    # Re-enabled after the reconnect: the light says what happened, not the button state.
    assert gw_btn.disabled is False
    texts = _log_texts(chat)
    assert any("Session is live" in t for t in texts)


@pytest.mark.asyncio
async def test_start_gateway_click_timeout_reports_and_skips_login_page():
    """A gateway that never answers is reported, and no success message is rendered."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    session = MagicMock()
    session.establish.return_value = SessionState(
        phase=SessionPhase.DOWN,
        as_of=datetime.now(UTC),
        detail="The gateway did not answer within 120s.",
    )

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status", new=AsyncMock(return_value=(None, True, None))
        ),  # offline → button present
        patch("claudia.panel_app.GatewayManager"),
        patch("claudia.panel_app.get_session", return_value=session),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

        await _get_click_callback(_bar_button(chat, "ibkr"))(None)

    texts = _log_texts(chat)
    assert any("Gateway is not answering" in t for t in texts)
    assert not any("Session is live" in t for t in texts)


def test_main_serves_with_locked_kwargs_and_uploads_on_exit(monkeypatch):
    """5.6b-pre review deferral (M2) + V5 shutdown contract: pn.serve kwargs are
    behavior-bearing (websocket_origin: 403 without 127.0.0.1 — probe-verified),
    and the final Drive upload must run in the finally even if serve raises.
    Task 6.2 quality review (I1): the serve TARGET is behavior-bearing too —
    reverting main() to serve _build_chat_app would silently drop the status
    indicators while every other test stays green."""
    from claudia.panel_app import _build_session_root, main

    mock_sync = MagicMock()
    monkeypatch.setattr("claudia.panel_app._gdrive_sync", mock_sync)
    with (
        patch("claudia.panel_app.pn.serve", side_effect=KeyboardInterrupt) as mock_serve,
        # `warn_if_session_borrowed` is a real GET /tickle against the gateway — the
        # IBKR session keepalive — and `read_state` swallows the failure, so an
        # unpatched call left the suite touching a live session while staying green
        # (audit 2026-09-13, finding A-5).
        patch("claudia.panel_app.warn_if_session_borrowed"),
        patch("claudia.panel_app.warn_if_login_refused"),
        patch("claudia.panel_app.signal.signal") as mock_signal,
        # main() now refuses to serve on a taken port; without this the suite would
        # depend on whether 8001 happens to be free on the machine running it.
        patch("claudia.panel_app._port_is_free", return_value=True),
        pytest.raises(KeyboardInterrupt),
    ):
        main()
    assert mock_serve.call_args.args[0] is _build_session_root
    kwargs = mock_serve.call_args.kwargs
    assert kwargs["show"] is False
    assert any("127.0.0.1" in o for o in kwargs["websocket_origin"])
    assert any(o.startswith("localhost") for o in kwargs["websocket_origin"])
    mock_signal.assert_called_once_with(signal.SIGTERM, ANY)
    mock_sync.upload_db.assert_called_once()


# ── Task 5.7: background Flex sync decision + sync + store.db backup ──────────


async def _drain_flex_sync() -> None:
    """Wait for the spawned sync task to finish, done callback included.

    The `for _ in range(10): await asyncio.sleep(0)` idiom these tests used is not a
    drain — it yields to the loop ten times, which says nothing about an
    `asyncio.to_thread` round trip completing. It happened to be enough while the task
    made two thread hops; the 2026-08-05 backup/validation work took it to four, and the
    assertions started racing the task instead of testing it.
    """
    import claudia.panel_app as pa

    await asyncio.wait_for(asyncio.gather(*pa._background_tasks, return_exceptions=True), timeout=5)
    await asyncio.sleep(0)  # done callbacks are scheduled via call_soon


def _flex_toolkit(stale: bool) -> MagicMock:
    """A stub toolkit whose Flex coverage can be posed.

    `stale` is the core's flag; the startup decision does not read it (gap #72), and the
    tests below assert that. The store path cannot exist, so `statement_through` reads
    nothing unless a test poses it — and nothing held means a pull is due.
    """
    toolkit = MagicMock()
    toolkit.config.flex_token = "tok"
    toolkit.config.flex_query_id = "qid"
    toolkit.config.sqlite_path = "/nonexistent/claudia-tests/store.db"
    toolkit.store.get_trade_date_coverage.return_value = {
        "stale": stale,
        "newest": "2026-07-22",
        "last_trading_day": "2026-07-23",
    }
    toolkit.execute.return_value = ("synced 3 trades", None)
    return toolkit


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_flex_sync_skips_when_the_store_holds_the_previous_weekdays_statement(caplog):
    """Monday 10:44 ET with Friday's statement held: nothing newer can exist. No Flex call,
    and the log names the statement held."""
    from datetime import UTC, date, datetime

    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)  # the core's flag says stale; it is not consulted
    with (
        patch("claudia.panel_app._now_utc", return_value=datetime(2026, 9, 28, 14, 44, tzinfo=UTC)),
        patch("claudia.panel_app.statement_through", return_value=date(2026, 9, 25)),
        caplog.at_level(logging.INFO),
    ):
        spawned = await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=False)
        await _drain_flex_sync()
    toolkit.execute.assert_not_called()
    assert spawned is False  # the caller's cue that the store is settled now (gap #99)
    assert any(
        "Flex sync skipped" in r.message and "2026-09-25" in r.message for r in caplog.records
    )


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_flex_sync_runs_when_the_previous_weekdays_statement_is_missing(caplog):
    """Tuesday with only Friday's statement held: Monday's can exist, so pull — whatever the
    core's flag says, and however recently Flex was last asked."""
    from datetime import UTC, date, datetime

    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=False)  # the core's flag says current; not consulted
    with (
        patch("claudia.panel_app._now_utc", return_value=datetime(2026, 9, 29, 13, 0, tzinfo=UTC)),
        patch("claudia.panel_app.statement_through", return_value=date(2026, 9, 25)),
        caplog.at_level(logging.INFO),
    ):
        spawned = await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=False)
        await _drain_flex_sync()
    toolkit.execute.assert_any_call("sync_flex_trades", {}, actor="host")
    assert spawned is True  # the store settles when `on_done` runs, not before (gap #99)
    toolkit.store.get_trade_date_coverage.assert_not_called()
    assert any(
        "Flex sync due" in r.message and "2026-09-25" in r.message and "2026-09-28" in r.message
        for r in caplog.records
    )


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_flex_sync_offline_skip_is_logged(caplog):
    """Gap #72 defect (3): the offline skip used to be silent. The gate itself is needed —
    the sync resolves the account id through the gateway — so the fix is the log line."""
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    with caplog.at_level(logging.INFO):
        await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=True)
    toolkit.execute.assert_not_called()
    assert any("Flex sync skipped" in r.message and "offline" in r.message for r in caplog.records)


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_flex_sync_runs_and_backs_up_when_stale_and_never_attempted():
    """Stale and never attempted triggers a sync, then a Drive backup of the store."""
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    syslog = MagicMock()
    # Pinned rather than left to the real fingerprint of the fixture's store path:
    # that path not existing is what made this pass, which is a filesystem accident, not
    # the behaviour under test. A pull that lands new trades is.
    with patch(
        "claudia.panel_app.dataset_fingerprint",
        side_effect=[(1101, 1101, "2026-08-03"), (1110, 1110, "2026-08-04")],
    ):
        await _maybe_background_flex_sync(syslog, toolkit, ibkr_offline=False)
        await _drain_flex_sync()
    toolkit.execute.assert_called_once_with("sync_flex_trades", {}, actor="host")
    # upload_account_sqlite, not upload_account_file: store.db runs in WAL mode, so a raw
    # byte read would miss commits still in store.db-wal and could tear mid-checkpoint.
    toolkit._cache.upload_account_sqlite.assert_called_once_with(
        toolkit.config.sqlite_path, "store.db"
    )
    toolkit._cache.upload_account_file.assert_not_called()
    sent = [c.args[0] for c in syslog.say.call_args_list]
    # The stub's store path holds no statement, so the line is ⚠: the mark is the store's.
    assert "⚠ Startup Flex sync — synced 3 trades" in sent


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_the_startup_flex_sync_leaves_a_tool_row(monkeypatch):
    """gap #21: a real tool ran, so the store must be able to show that it ran.

    Nothing about the Flex decision, wording, gating or API usage changes — the row is
    purely additive. It is stamped `startup` so an audit can tell a background task apart
    from the model's own call and from a user's click.
    """
    from claudia.panel_app import _maybe_background_flex_sync
    from claudia.tool_record import STARTUP_ORIGIN

    toolkit = _flex_toolkit(stale=True)
    store = MagicMock()
    with patch(
        "claudia.panel_app.dataset_fingerprint",
        side_effect=[(1101, 1101, "2026-08-03"), (1110, 1110, "2026-08-04")],
    ):
        await _maybe_background_flex_sync(
            MagicMock(), toolkit, ibkr_offline=False, store=store, session_id="s1"
        )
        await _drain_flex_sync()

    # the tool itself still ran exactly as before
    toolkit.execute.assert_called_once_with("sync_flex_trades", {}, actor="host")
    rows = [c for c in store.add_message.call_args_list if c.args[1:2] == ("tool",)]
    assert rows, "the startup sync left no record that it ran"
    kwargs = rows[0].kwargs
    assert kwargs["content"] == STARTUP_ORIGIN
    assert kwargs["tool_name"] == "sync_flex_trades"


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_a_failing_startup_sync_still_records_both_calls(monkeypatch):
    """The fallback coverage read is a real tool call too, and the failure is the record."""
    from claudia.panel_app import _maybe_background_flex_sync
    from claudia.tool_record import STARTUP_ORIGIN

    toolkit = _flex_toolkit(stale=True)
    toolkit.execute.side_effect = [RuntimeError("Flex 1025"), ("coverage report", None)]
    store = MagicMock()
    await _maybe_background_flex_sync(
        MagicMock(), toolkit, ibkr_offline=False, store=store, session_id="s1"
    )
    await _drain_flex_sync()

    named = [
        c.kwargs["tool_name"]
        for c in store.add_message.call_args_list
        if c.args[1:2] == ("tool",) and c.kwargs.get("content") == STARTUP_ORIGIN
    ]
    assert named == ["sync_flex_trades", "check_flex_coverage"], named


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_flex_sync_failure_sends_coverage_fallback():
    """A failed sync still reports what data is present, rather than only that something broke."""
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    toolkit.execute.side_effect = [
        RuntimeError("flex api down"),
        ("coverage: 1129 trades", None),
    ]
    syslog = MagicMock()
    await _maybe_background_flex_sync(syslog, toolkit, ibkr_offline=False)
    await _drain_flex_sync()
    assert toolkit.execute.call_args_list[1].args[0] == "check_flex_coverage"
    sent = [str(c.args[0]) for c in syslog.say.call_args_list]
    assert any(s.startswith("⚠ Sync failed") and "coverage: 1129 trades" in s for s in sent)


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_a_failed_pull_still_rewrites_the_running_line():
    """Found in review 2026-09-28: `on_done` ran only after a pull that landed, so a failed
    pull left "startup Flex pull running — this line updates when it lands" on screen for the
    whole session. The rebuilt line is true after a failure too: it names the statement held
    and the last pull that succeeded."""
    from claudia.panel_app import _maybe_background_flex_sync

    calls: list[None] = []

    async def on_done() -> None:
        """Record the call."""
        calls.append(None)

    toolkit = _flex_toolkit(stale=True)
    toolkit.execute.side_effect = [RuntimeError("flex api down"), ("coverage", None)]
    await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=False, on_done=on_done)
    await _drain_flex_sync()
    assert calls == [None]


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_flex_sync_task_death_is_logged_by_done_callback(caplog):
    """I1 (Task 5.7 quality review): if the background sync coroutine itself
    dies — sync fails AND the fallback System-log line raises too — the done callback
    must retrieve and log the exception ('Background Flex sync task died',
    exc_info attached) instead of leaving an unretrieved task exception on the
    shared loop."""
    import claudia.panel_app as pa
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    toolkit.execute.side_effect = RuntimeError("flex api down")  # both execute calls fail
    syslog = MagicMock()
    syslog.say.side_effect = RuntimeError("session gone")
    with caplog.at_level(logging.WARNING):
        await _maybe_background_flex_sync(syslog, toolkit, ibkr_offline=False)
        # Sturdier drain than the sleep(0) loop: this assertion needs the task
        # fully completed AND its done callback run before we inspect caplog.
        await asyncio.wait_for(
            asyncio.gather(*pa._background_tasks, return_exceptions=True), timeout=2
        )
        await asyncio.sleep(0)  # done callback is scheduled via call_soon — run it
    died = [r for r in caplog.records if "Background Flex sync task died" in r.message]
    assert len(died) == 1
    # exc_info present == the exception WAS retrieved (no unraisable/never-retrieved).
    assert died[0].exc_info is not None
    assert pa._background_tasks == set()  # discard still ran


# ── 2026-08-05: the backup follows the data, and the data is checked ──────────
#
# Found in the live session: the 08-05 statement imported locally at 12:18Z while the
# Drive copy still read 2026-08-04T17:47Z. The backup was correct code in the wrong
# place. The rule the user set alongside the fix — Flex is T+1, one pull per session is
# the whole budget — is why the upload is conditional rather than unconditional: 53 MB
# takes 21s measured, and re-sending an unchanged file buys nothing.


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_no_upload_when_the_pull_changed_nothing():
    """A pull that returns the same dataset must not spend 21s re-sending 53 MB."""
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    syslog = MagicMock()
    with patch("claudia.panel_app.dataset_fingerprint", return_value=(1110, 1110, "2026-08-04")):
        await _maybe_background_flex_sync(syslog, toolkit, ibkr_offline=False)
        await _drain_flex_sync()

    toolkit.execute.assert_called_once_with("sync_flex_trades", {}, actor="host")
    toolkit._cache.upload_account_sqlite.assert_not_called()


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_upload_when_the_merge_moves_the_source_mix_without_moving_the_count():
    """The 2026-08-05 shape: 1,110 rows before and after, because the statement merged
    onto nine live-captured rows via execution_key. Row count alone would have called
    that 'unchanged' and skipped the backup — losing the settled statement figures."""
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    with patch(
        "claudia.panel_app.dataset_fingerprint",
        side_effect=[(1110, 1101, "2026-08-03"), (1110, 1110, "2026-08-04")],
    ):
        await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=False)
        await _drain_flex_sync()

    toolkit._cache.upload_account_sqlite.assert_called_once_with(
        toolkit.config.sqlite_path, "store.db"
    )


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_an_unreadable_fingerprint_uploads_rather_than_skips():
    """Unknown is not 'unchanged'. If the fingerprint cannot be taken, the safe move is
    to refresh the backup — a redundant upload costs seconds, a skipped one costs the
    restore point."""
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    with patch("claudia.panel_app.dataset_fingerprint", return_value=None):
        await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=False)
        await _drain_flex_sync()

    toolkit._cache.upload_account_sqlite.assert_called_once()


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_a_pull_that_breaks_the_dataset_is_reported_not_swallowed(caplog):
    """The backup is only worth having if what it backs up is sound. A pull that leaves
    the dataset failing validation has to say so — in the log AND on screen, because the
    realised-P&L windows on the dashboard are computed from exactly these rows."""
    from claudia.flex_sync import DatasetCheck, DatasetValidity
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    syslog = MagicMock()
    broken = DatasetValidity(
        (DatasetCheck("execution_key is unique", False, "75 duplicated key(s)"),)
    )
    with (
        patch("claudia.panel_app.dataset_fingerprint", return_value=None),
        patch("claudia.panel_app.validate_dataset", return_value=broken),
        caplog.at_level(logging.ERROR),
    ):
        await _maybe_background_flex_sync(syslog, toolkit, ibkr_offline=False)
        await _drain_flex_sync()

    sent = [str(c.args[0]) for c in syslog.say.call_args_list]
    assert any("75 duplicated key(s)" in s for s in sent)
    assert any("execution_key" in r.message for r in caplog.records)


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_a_sound_pull_stays_quiet():
    """No second message on the happy path — the sync's own line is the whole report.

    The line is the tool's text under a label naming the call, marked ✅ because the store now
    holds the newest statement that can exist: the rule that decided to pull, asked again after
    the call (operator, 2026-12-02: "show ✅/⚠"). The mark is the store's answer; the text can
    only lower it, since a refusal or a handler's failure comes back as ordinary text too.
    """
    from datetime import date

    from claudia.flex_sync import DatasetValidity
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    syslog = MagicMock()
    with (
        # Monday 10:44 ET: the newest statement that can exist is Friday's.
        patch("claudia.panel_app._now_utc", return_value=datetime(2026, 9, 28, 14, 44, tzinfo=UTC)),
        # Thursday's before the pull (so it is due), Friday's after it.
        patch(
            "claudia.panel_app.statement_through",
            side_effect=[date(2026, 9, 24), date(2026, 9, 25)],
        ),
        patch("claudia.panel_app.dataset_fingerprint", return_value=None),
        patch("claudia.panel_app.validate_dataset", return_value=DatasetValidity((), empty=True)),
    ):
        await _maybe_background_flex_sync(syslog, toolkit, ibkr_offline=False)
        await _drain_flex_sync()

    said = [c.args for c in syslog.say.call_args_list]
    assert said == [("✅ Startup Flex sync — synced 3 trades", "info")]


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_a_pull_that_leaves_the_store_behind_is_a_warning():
    """✅ only when the store holds the newest statement after the call; anything short is ⚠.

    A refusal is the plain case: `execute` returns it as ordinary text, the store is as it was,
    and the line says so at warning level. The refusal carries no ⚠, so the mark here is the
    store's answer alone (operator, 2026-12-02: "show ✅/⚠").
    """
    from datetime import date

    from claudia.flex_sync import DatasetValidity
    from claudia.panel_app import _maybe_background_flex_sync

    refused = (
        "Refused: the limit is 60 tool calls in 60 seconds, and it is reached. "
        "Wait a little, then try again. Nothing ran."
    )
    toolkit = _flex_toolkit(stale=True)
    toolkit.execute.return_value = (refused, None)
    syslog = MagicMock()
    with (
        patch("claudia.panel_app._now_utc", return_value=datetime(2026, 9, 28, 14, 44, tzinfo=UTC)),
        # Thursday's statement before the call and after it: still short of Friday's.
        patch("claudia.panel_app.statement_through", return_value=date(2026, 9, 24)),
        patch("claudia.panel_app.dataset_fingerprint", return_value=None),
        patch("claudia.panel_app.validate_dataset", return_value=DatasetValidity((), empty=True)),
    ):
        await _maybe_background_flex_sync(syslog, toolkit, ibkr_offline=False)
        await _drain_flex_sync()

    said = [c.args for c in syslog.say.call_args_list]
    assert said == [(f"⚠ Startup Flex sync — {refused}", "warning")]


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_a_warning_in_the_tools_own_text_lowers_the_mark():
    """A current store with a ⚠ in the tool's own text is ⚠, never ✅ beside that ⚠.

    Core 2.2.0's `sync_flex_trades` reports its own Drive backup, its re-validation, its archive
    and a stale or empty dataset with a "⚠". The store's answer says only whether the store is
    current, so the
    text can lower the mark, never raise it (operator, 2026-12-02: "1 agree", to "any ⚠ in the
    tool's text turns the mark into ⚠").
    """
    from datetime import date

    from claudia.flex_sync import DatasetValidity
    from claudia.panel_app import _maybe_background_flex_sync

    reported = (
        "Flex sync complete: 3 trades fetched for account U******.\n"
        "⚠ store.db Drive backup failed: the network was unreachable"
    )
    toolkit = _flex_toolkit(stale=True)
    toolkit.execute.return_value = (reported, None)
    syslog = MagicMock()
    with (
        patch("claudia.panel_app._now_utc", return_value=datetime(2026, 9, 28, 14, 44, tzinfo=UTC)),
        # Thursday's before the pull (so it is due), Friday's after it: the store is current.
        patch(
            "claudia.panel_app.statement_through",
            side_effect=[date(2026, 9, 24), date(2026, 9, 25)],
        ),
        patch("claudia.panel_app.dataset_fingerprint", return_value=None),
        patch("claudia.panel_app.validate_dataset", return_value=DatasetValidity((), empty=True)),
    ):
        await _maybe_background_flex_sync(syslog, toolkit, ibkr_offline=False)
        await _drain_flex_sync()

    said = [c.args for c in syslog.say.call_args_list]
    assert said == [(f"⚠ Startup Flex sync — {reported}", "warning")]


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_flex_sync_noop_when_offline_or_unconfigured():
    """Offline or unconfigured, the startup sync does nothing at all."""
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=True)
    toolkit.store.get_trade_date_coverage.assert_not_called()
    toolkit2 = _flex_toolkit(stale=True)
    toolkit2._config.flex_token = ""
    await _maybe_background_flex_sync(MagicMock(), toolkit2, ibkr_offline=False)
    toolkit2._store.get_trade_date_coverage.assert_not_called()


# ── Task 6.2: periodic refresh + alert delivery (Phase 6). The status dots this section
# once tested were replaced by the action bar on 2026-09-03 — see test_panel_action_bar.py
# and the "System log + action bar" section at the end of this file. ──────────────────


@pytest.mark.asyncio
async def test_build_session_root_registers_5s_periodic_refresh():
    """One 5-second periodic callback drives both the action bar's lights and the dashboard."""
    from claudia.panel_app import _build_session_root

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "add_periodic_callback") as mock_cb,
        patch.object(pn.state, "onload") as mock_onload,
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = _build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("x", "User", chat), timeout=_CALLBACK_TIMEOUT)
    assert mock_cb.call_args.kwargs["period"] == 5000
    # start=False + onload(cb.start) pin the held-event double-delivery fix:
    # starting at build time double-registers the callback on the ServerSession
    # (bokeh ValueError per session), while dropping the onload start would
    # freeze the dots gray forever (refresh never starts) with no test failing.
    assert mock_cb.call_args.kwargs.get("start") is False
    mock_onload.assert_called_once_with(mock_cb.return_value.start)


# ── Live dashboard wire-up (2026-08-04) ──────────────────────────────────────


def test_tabulator_extension_is_actually_loaded():
    """Assert on the loaded-extension list, NOT on the argument string.

    `pn.extension('typo')` does not raise — panel logs "extension not recognized and
    will be skipped" via param.warning and continues, so a misspelled name yields a
    silently non-functional table. Only `_loaded_extensions` proves it took effect.
    """
    import claudia.panel_app  # noqa: F401 - importing is what runs pn.extension

    assert "tabulator" in pn.extension._loaded_extensions


def test_notifications_and_reconnect_are_enabled():
    """`reconnect` cannot tell the user anything without `notifications`."""
    import claudia.panel_app  # noqa: F401

    assert pn.config.notifications is True
    assert pn.config.reconnect is True


def test_extension_call_does_not_pre_empt_the_restyle_track():
    """`design=` is still a deferred restyle decision; `theme=` must NEVER go here.

    A global theme silences the `?theme=` URL override (panel/config.py `_config.theme`
    reads the global slot before the session args), so the theme is set per session in
    `panel_theme.apply_session_theme` — see the test below and claudia/panel_theme.py."""
    import inspect

    import claudia.panel_app as app

    source = inspect.getsource(app)
    call = source[source.index("pn.extension(") :]
    call = call[: call.index(")") + 1]
    assert "design=" not in call and "theme=" not in call


# ── UI customisation phase 1 (2026-09-02) ────────────────────────────────────


def test_import_registers_claudia_avatar_after_the_extension_call():
    """The avatar hook runs at import, once, after pn.extension — and is effective only
    when the asset exists (the letter fallback is the documented alternative)."""
    import inspect

    import claudia.panel_app as app
    from claudia.panel_theme import CLAUDIA_AVATAR_PATH

    source = inspect.getsource(app)
    # Line-anchored: the comment above the call also says "pn.extension(".
    assert source.index('\npn.extension("') < source.index("\nregister_claudia_avatar()")
    registered = pn.chat.ChatMessage.default_avatars.get("ClaudIA")
    expected = CLAUDIA_AVATAR_PATH.read_bytes() if CLAUDIA_AVATAR_PATH.is_file() else None
    assert registered == expected


@pytest.mark.asyncio
async def test_chat_interface_phase1_surface(monkeypatch):
    """Send-only footer, no reaction icons, a multi-line box with ClaudIA's placeholder,
    and the human's configured display name."""
    monkeypatch.setenv("CLAUDIA_USER_NAME", "Steph")
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("x", "Steph", chat), timeout=_CALLBACK_TIMEOUT)

    # Rerun/Undo/Clear replay or erase messages on a surface that can stage live orders.
    assert (chat.show_rerun, chat.show_undo, chat.show_clear) == (False, False, False)
    assert chat.show_send is True
    assert chat.message_params["show_reaction_icons"] is False
    # Every message the feed builds inherits it — including the ones already sent — and so
    # does the avatar rule: no grey disc and no shadow behind any avatar, so the round
    # portrait's own ring is its only edge (operator 2026-10-20, V3b).
    messages = [m for m in chat.objects if isinstance(m, pn.chat.ChatMessage)]
    assert messages
    assert all(m.show_reaction_icons is False for m in messages)
    assert all(
        any(
            ".avatar" in s and "background-color: transparent" in s and "box-shadow: none" in s
            for s in m.stylesheets
        )
        for m in messages
    )
    assert chat.user == "Steph"
    widget = chat.active_widget
    assert isinstance(widget, pn.chat.ChatAreaInput)
    assert widget.placeholder == "Ask ClaudIA…"
    assert widget.rows == 3
    assert widget.enter_sends is True


@pytest.mark.asyncio
async def test_session_root_applies_the_session_theme():
    """The theme is resolved inside the per-session factory, where Panel scopes it to the
    session Document — the only place `?theme=` can override `CLAUDIA_THEME`."""
    from claudia.panel_app import _build_session_root

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch("claudia.panel_app.apply_session_theme", return_value="dark") as apply_theme,
        patch.object(pn.state, "add_periodic_callback"),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = _build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    apply_theme.assert_called_once_with()


async def _build_chat_with_ibkr(
    ibkr_offline: bool,
    *,
    toolkit_raises: Exception | None = None,
    min_seconds: float = 0.0,
    settle_wait: float = 0.0,
):
    """Build the chat under the standard patches, return (chat, first_message_before_init,
    the same message after init + `settle_wait`). `toolkit_raises` forces the init-failure
    path; `min_seconds` is the intro card's minimum display time."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    toolkit_patch = (
        patch("claudia.panel_app._get_toolkit", side_effect=toolkit_raises)
        if toolkit_raises is not None
        else patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit)
    )
    with (
        patch.dict(os.environ, _NO_GDRIVE),
        toolkit_patch,
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, ibkr_offline, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        with patch("claudia.panel_app._INTRO_MIN_SECONDS", min_seconds):
            chat = _build_chat_app()
            first = chat.objects[0]
            before = first.object
            await asyncio.wait_for(chat.callback("x", "User", chat), timeout=_CALLBACK_TIMEOUT)
            await asyncio.sleep(settle_wait)
    return chat, before, first.object


@pytest.mark.asyncio
async def test_opening_bubble_starts_as_the_portrait_card():
    """While the session loads, the first ClaudIA bubble is the standing portrait over the
    ready text — the intro the user asked for, once per session."""
    from claudia.panel_theme import CLAUDIA_INTRO_PATH

    assert CLAUDIA_INTRO_PATH.is_file(), "the intro asset is part of the repo"
    chat, before, _after = await _build_chat_with_ibkr(ibkr_offline=False)
    assert chat.objects[0].user == "ClaudIA"
    assert isinstance(before, pn.Column)
    assert isinstance(before.objects[0], pn.pane.Image)
    assert "ClaudIA is ready" in before.objects[1].object


@pytest.mark.asyncio
async def test_opening_bubble_settles_to_connected_when_ibkr_answers():
    """Same message, updated in place: the portrait goes, the measured IBKR state stays."""
    _chat, _before, after = await _build_chat_with_ibkr(ibkr_offline=False)
    assert after == "**ClaudIA is ready** — connected to IBKR."


@pytest.mark.asyncio
async def test_opening_bubble_settles_to_not_connected_when_ibkr_is_offline():
    """Offline is stated, not implied by a missing 'connected'."""
    _chat, _before, after = await _build_chat_with_ibkr(ibkr_offline=True)
    assert after == "**ClaudIA is ready** — IBKR not connected."


@pytest.mark.asyncio
async def test_opening_bubble_does_not_claim_ready_when_init_fails():
    """A failed init must not leave 'ClaudIA is ready' under her portrait."""
    _chat, _before, after = await _build_chat_with_ibkr(
        ibkr_offline=False, toolkit_raises=RuntimeError("boom")
    )
    assert after == "**ClaudIA** — session init failed, see the System log."


def _parent_of(root, node):
    """The layout that directly holds `node`."""
    return next(n for n in _iter_tree(root) if node in getattr(n, "objects", []))


@pytest.mark.asyncio
async def test_chat_pane_is_viewport_bound_so_the_input_stays_at_the_bottom():
    """User request 2026-09-02: the chat box pinned to the bottom of the chat pane and the
    KPI strip pinned at the top. Both follow from one thing — the chat must be bounded by
    the viewport instead of growing the page: ChatInterface scrolls its own feed
    (`.chat-feed-log { max-height: calc(100% - 75px) }`) only when it has a height, so it
    and the column that holds it must both stretch to the Row's height."""
    from claudia.panel_app import _build_session_root

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "add_periodic_callback"),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = _build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    assert chat.sizing_mode == "stretch_both"
    chat_column = _parent_of(root, chat)
    assert isinstance(chat_column, pn.Column)
    assert chat_column.sizing_mode == "stretch_both"
    # Nothing below the chat may stretch in height, or it would take half the column
    # (the System log card, the file picker and the action bar, since 2026-09-03).
    assert chat_column.objects[0] is chat
    for below in chat_column.objects[1:]:
        assert below.sizing_mode in (None, "stretch_width", "fixed"), below


@pytest.mark.asyncio
async def test_opening_bubble_keeps_the_portrait_for_the_minimum_display_time():
    """A fast init (IBKR offline answers in ~1s) must not reduce the intro to a flicker:
    the card stays for at least the minimum, then settles — without delaying init itself."""
    chat, _before, right_after_init = await _build_chat_with_ibkr(
        ibkr_offline=True, min_seconds=1.0, settle_wait=0.0
    )
    assert isinstance(right_after_init, pn.Column)  # init done, portrait still up
    await asyncio.sleep(1.2)
    assert chat.objects[0].object == "**ClaudIA is ready** — IBKR not connected."


@pytest.mark.asyncio
async def test_opening_bubble_failure_after_success_settle_wins():
    """Init can fail AFTER the success settle was scheduled (a later step raises). The
    failure text must be what stays — the earlier deferred settle is cancelled, not raced."""
    with patch("claudia.panel_app._maybe_background_flex_sync", side_effect=RuntimeError("late")):
        chat, _before, right_after_init = await _build_chat_with_ibkr(
            ibkr_offline=False, min_seconds=1.0, settle_wait=0.0
        )
        assert isinstance(right_after_init, pn.Column)
        await asyncio.sleep(1.2)
    assert chat.objects[0].object == "**ClaudIA** — session init failed, see the System log."


@pytest.mark.asyncio
async def test_session_root_composes_the_dashboard_tabs_and_table():
    """One Tabs with the five named tabs, Fills before P&L, and no editable Tabulator."""
    from claudia.panel_app import _build_session_root

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "add_periodic_callback"),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = _build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    tabs = [n for n in _iter_tree(root) if isinstance(n, pn.Tabs)]
    assert len(tabs) == 1
    assert list(tabs[0]._names) == ["Chart", "Positions", "Orders", "Fills", "P&L"]

    tables = [n for n in _iter_tree(root) if isinstance(n, pn.widgets.Tabulator)]
    assert len(tables) == 3  # positions, the orders book (2026-08-05), fills (2026-09-25)
    # Hard Rule 1 regression guard, asserted at the composed-root level: a display
    # surface must never become an order path, and Tabulator cells are editable by
    # default. The absence of handlers is checked, not just the flag.
    #
    # Asserted over EVERY table rather than a fixed one. When the orders tab was added
    # this test failed on the count alone, which would have been satisfied by bumping
    # the number — and a fourth table could then arrive editable with nothing objecting.
    # The order book is exactly where that matters: it is the one surface where a click
    # could plausibly be wired to "cancel this".
    for table in tables:
        assert table.disabled is True
        assert not table._on_click_callbacks
        assert not table._on_edit_callbacks

    # Two HoloViews panes now: the candlestick pane inside the Chart tab, and the
    # realised-P&L pane inside the P&L tab.
    assert len([n for n in _iter_tree(root) if isinstance(n, pn.pane.HoloViews)]) == 2

    # The KPI strip sits above the chat/tabs Row, so it is glanceable from any tab.
    assert isinstance(root, pn.Column)
    assert isinstance(root.objects[-1], pn.Row)
    tiles = [n for n in _iter_tree(root.objects[0]) if isinstance(n, pn.indicators.Number)]
    assert len(tiles) == 5
    # The win-rate grid was removed from the strip on 2026-08-07 as clutter; the daily
    # figures it carried are the P&L pane's Daily window now. Asserted at the composed-root
    # level so a
    # re-add has to be deliberate.
    assert not any("Win rate" in str(getattr(n, "object", "")) for n in _iter_tree(root.objects[0]))


@pytest.mark.asyncio
async def test_periodic_refresh_repaints_both_the_dots_and_the_dashboard():
    """One 5s timer drives both cache reads; neither performs I/O."""
    from datetime import UTC, datetime

    import claudia.panel_app as app
    from claudia.dashboard_data import DashboardSnapshot, LedgerSnapshot

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    snapshot = DashboardSnapshot(
        as_of=datetime.now(UTC),
        ledger=LedgerSnapshot(
            "USD", 100000.0, 25000.0, 24000.0, 60000.0, 0.0, -3638.52, 412.10, -3516.98
        ),
    )
    poller = MagicMock()
    poller.snapshot.return_value = snapshot

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "add_periodic_callback") as mock_cb,
        patch.object(app, "_dashboard_poller", poller),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = app._build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("x", "User", chat), timeout=_CALLBACK_TIMEOUT)
        refresh = mock_cb.call_args.args[0]
        refresh()

    poller.snapshot.assert_called()
    tiles = [n for n in _iter_tree(root.objects[0]) if isinstance(n, pn.indicators.Number)]
    by_label = {t.label: t for t in tiles}
    assert by_label["Net liquidation"].value == 100000.0
    assert by_label["Net liquidation"].format == "{value:,.2f} USD"


@pytest.mark.asyncio
async def test_periodic_refresh_survives_a_poller_that_is_not_up_yet():
    """The dots must still repaint when the dashboard poller has not been built."""
    import claudia.panel_app as app

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "add_periodic_callback") as mock_cb,
        patch.object(app, "_dashboard_poller", None),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = app._build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("x", "User", chat), timeout=_CALLBACK_TIMEOUT)
        mock_cb.call_args.args[0]()  # must not raise


@pytest.mark.asyncio
async def test_init_starts_the_dashboard_poller_on_the_toolkit_client(backend_singletons):
    """The poller is built once per process from toolkit.client, then started."""
    import claudia.panel_app as app

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "add_periodic_callback"),
        patch.object(app, "DashboardPoller") as poller_cls,
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = app._build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("x", "User", chat), timeout=_CALLBACK_TIMEOUT)

    poller_cls.assert_called_once_with(mock_toolkit.client, mock_toolkit.config.sqlite_path)
    poller_cls.return_value.start.assert_called()


@pytest.mark.asyncio
async def test_init_subscribes_alert_callback_and_it_writes_the_system_log(backend_singletons):
    """The singleton block must subscribe an async alert callback; invoking the
    captured callback writes the pre-formatted alert text into the System log
    (not the chat — 2026-09-03 routing rule)."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        unsub = MagicMock()
        backend_singletons.checker_cls.return_value.subscribe.return_value = unsub
        chat = _build_chat_app()  # subscription is in _init_session — plain factory is fine
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
        backend_singletons.checker_cls.return_value.subscribe.assert_called_once()
        alert_cb = backend_singletons.checker_cls.return_value.subscribe.call_args.args[0]
        await alert_cb("⚠️ GDrive disconnected.")
    assert any("GDrive disconnected" in t for t in _log_texts(chat))
    assert not any("GDrive disconnected" in t for t in _message_texts(chat))


@pytest.mark.asyncio
async def test_destroy_hook_unsubscribes_before_cleanup(backend_singletons):
    """The hook must unsubscribe BEFORE invoking cleanup (plan design point) —
    ordering pinned via the shared-parent-Mock technique the D1 download-order
    test established (6.2 quality review M4: the earlier body asserted only
    that unsubscribe happened, not the ordering the name claims)."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    unsub_mock = MagicMock()
    mock_cleanup = AsyncMock(return_value="ok")
    manager = Mock()
    manager.attach_mock(unsub_mock, "unsub")
    manager.attach_mock(mock_cleanup, "cleanup")

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "on_session_destroyed") as mock_register,
        patch("claudia.panel_app._run_session_cleanup", mock_cleanup),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        backend_singletons.checker_cls.return_value.subscribe.return_value = unsub_mock
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

        hook = mock_register.call_args.args[0]
        hook(MagicMock())
        await asyncio.sleep(0.05)
    unsub_mock.assert_called_once()
    call_names = [name for name, _args, _kwargs in manager.mock_calls]
    assert "unsub" in call_names
    assert "cleanup" in call_names
    assert call_names.index("unsub") < call_names.index("cleanup")


@pytest.mark.asyncio
async def test_destroy_during_init_undoes_fresh_subscription(backend_singletons):
    """Init-race hardening: the destroy hook can fire while _init_session is
    still running (init blocked 15-32s), i.e. BEFORE the subscription exists —
    the hook's own unsubscribe then sees None and does nothing. Init must
    therefore re-check the closed flag right after subscribing and undo its
    fresh subscription, or a process-lifetime subscriber closure over a dead
    chat leaks. Deterministic shape: _build_chat_app only schedules the init
    task (it cannot have run yet — no await between create_task and return),
    so invoking the destroy hook before the first callback await guarantees
    closed=True is seen by init's guard, not by the hook's unsub path."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    unsub_mock = MagicMock()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "on_session_destroyed") as mock_register,
        patch("claudia.panel_app._run_session_cleanup", new=AsyncMock(return_value="ok")),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        backend_singletons.checker_cls.return_value.subscribe.return_value = unsub_mock
        chat = _build_chat_app()

        # Destroy the session BEFORE init has run: unsubscribe is still None,
        # so the hook itself cannot be the caller of unsub_mock below.
        hook = mock_register.call_args.args[0]
        hook(MagicMock())
        unsub_mock.assert_not_called()

        # Drain init: it subscribes, sees closed=True, and must undo it.
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
    backend_singletons.checker_cls.return_value.subscribe.assert_called_once()
    unsub_mock.assert_called_once()


@pytest.mark.asyncio
async def test_end_session_button_unsubscribes_too(backend_singletons):
    """Ending a session drops its connectivity subscription, so a closed session gets no alerts."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    unsub_mock = MagicMock()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch(
            "claudia.panel_app._run_session_cleanup", new=AsyncMock(return_value="7 messages saved")
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        backend_singletons.checker_cls.return_value.subscribe.return_value = unsub_mock
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

        await _get_click_callback(_action_bar(chat).end_button)(None)
    unsub_mock.assert_called_once()


@pytest.mark.asyncio
async def test_init_awaits_flex_sync_seam_with_gather_offline_flag(flex_sync):
    """Wiring: _init_session must await the decision function with the
    gather-derived ibkr_offline (True here)."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status", new=AsyncMock(return_value=(None, True, None))
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hi", "User", chat), timeout=_CALLBACK_TIMEOUT)

    flex_sync.assert_awaited_once()
    a = flex_sync.await_args
    offline = a.args[2] if len(a.args) > 2 else a.kwargs.get("ibkr_offline")
    assert offline is True


# ── Task 8.1: screenshot upload via standalone FileInput watcher ──────────────
# (ChatInterface's native file tab unpacks its upload wrapper before the chat
# callback sees it — mime/filename lost, bare BytesIO delivered. See the
# "⚠ CORRECTION 2026-07-24" block in the migration plan's Task 8.1 section.)


async def _wait_until(predicate, timeout=_CALLBACK_TIMEOUT):
    """Drain the loop until an async-watcher-driven condition holds. param
    schedules async watchers as tasks rather than running them inline
    (probe-verified, param 2.4.1), so tests poll instead of awaiting a handle."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise TimeoutError("watcher condition not met within timeout")
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
async def test_image_upload_reaches_agent_as_vision_block(monkeypatch):
    """Driving the FileInput's public params (mime_type/filename first, value
    last — the watcher keys on value) must deliver the fixed caption plus an
    Anthropic base64 vision block whose data round-trips to the raw bytes, echo
    the image into the feed — signed with the configured display name, the same
    label as typed messages — and reset the widget for the next upload."""
    monkeypatch.setenv("CLAUDIA_USER_NAME", "Steph")
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        handle = mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
        fi = _screenshot_file_input(chat)
        fi.mime_type = "image/png"
        fi.filename = "shot.png"
        fi.value = b"\x89PNG fake"
        # call 1 = "hello"; call 2 = the upload; value None = post-upload reset ran.
        await _wait_until(lambda: handle.call_count >= 2 and fi.value is None)

    call = handle.call_args_list[-1]
    assert "shot.png" in call.args[0]
    img = call.kwargs["images"][0]
    assert img["type"] == "image"
    assert img["source"]["type"] == "base64"
    assert img["source"]["media_type"] == "image/png"
    import base64 as b64

    assert b64.b64decode(img["source"]["data"]) == b"\x89PNG fake"
    # The screenshot is echoed into the feed (the standalone widget renders no
    # message of its own), and the server-side reset also cleared the metadata
    # so re-uploading the same file re-fires the watcher.
    echoed = [m for m in chat.objects if isinstance(m.object, pn.pane.Image)]
    assert echoed and all(m.user == "Steph" for m in echoed)
    assert fi.mime_type is None and fi.filename is None


@pytest.mark.asyncio
async def test_non_image_upload_gets_honest_refusal_no_agent_call():
    """FileInput.accept is a client-side hint only — a non-image can still
    arrive. It must get an honest System refusal and never reach the agent —
    no silent drop, no pretend-processing."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
        fi = _screenshot_file_input(chat)
        fi.mime_type = "application/pdf"
        fi.filename = "doc.pdf"
        fi.value = b"%PDF"
        # _message_texts includes non-str objects (action-button Row, Image
        # panes) — the predicate filters to strings.
        await _wait_until(
            lambda: any(isinstance(t, str) and "image" in t.lower() for t in _message_texts(chat))
        )

    # handle_message called only for the earlier text message, not the PDF
    assert mock_agent_cls.return_value.handle_message.call_count == 1


@pytest.mark.asyncio
async def test_file_widget_configured_and_composed_in_session_root():
    """The upload widget must be an image/*-restricted FileInput, reachable via
    the chat handoff attribute AND actually composed into the session root's
    left column — a built-but-unplaced widget would pass the other two tests."""
    from claudia.panel_app import _build_session_root

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        # Same discipline as the Task 6.2 composition test: the timer is not
        # this test's subject.
        patch.object(pn.state, "add_periodic_callback"),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = _build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    from panel.widgets import FileInput

    fi = _screenshot_file_input(chat)
    assert isinstance(fi, FileInput)
    assert fi.accept == "image/*"
    # Located structurally, not by index: the 2026-08-04 dashboard added a KPI strip
    # above the whole layout and shifted every positional path beneath it.
    assert any(
        fi in getattr(n, "objects", []) for n in _iter_tree(root) if isinstance(n, pn.Column)
    )


@pytest.mark.asyncio
async def test_upload_metadata_snapshotted_before_init_gate():
    """Data-integrity guard: a second upload arriving during the init window
    must not cross-wire the first upload's bytes with the second's mime/filename
    (a mislabeled media_type to the vision API). The watcher snapshots all three
    params at entry, before awaiting _init_done — proven here by firing an upload
    while init is still blocked, overwriting the widget metadata, then releasing
    init and asserting the first upload kept ITS snapshot."""
    import base64 as b64

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    release_init = asyncio.Event()

    async def _blocked_status(chat, toolkit, tv_offline):
        """Record the status line and block, so ordering around the await can be asserted."""
        await release_init.wait()
        return (None, False, None)

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch("claudia.panel_app._send_opening_status", new=_blocked_status),
    ):
        _configure_loader(mock_loader_cls)
        handle = mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        fi = _screenshot_file_input(chat)
        # Upload #1 fires the watcher while init is still blocked → it suspends
        # at `await _init_done.wait()` after snapshotting its metadata.
        fi.mime_type = "image/png"
        fi.filename = "first.png"
        fi.value = b"FIRSTBYTES"
        await asyncio.sleep(0.05)  # let the watcher reach the init await
        # Upload #2's metadata lands on the shared widget mid-suspension.
        fi.mime_type = "image/jpeg"
        fi.filename = "second.jpg"
        # Release init; watcher #1 resumes and must use its own snapshot.
        release_init.set()
        await _wait_until(lambda: handle.call_count >= 1)

    call = handle.call_args_list[-1]
    assert "first.png" in call.args[0] and "second.jpg" not in call.args[0]
    img = call.kwargs["images"][0]
    assert img["source"]["media_type"] == "image/png"  # NOT the overwritten jpeg
    assert b64.b64decode(img["source"]["data"]) == b"FIRSTBYTES"


# ── Phase 9 (Task 9.1): TradingView launch button + sidecar tool merge ─────────


@pytest.mark.asyncio
async def test_connect_tradingview_success_wires_agent_and_checker(monkeypatch):
    """_connect_tradingview happy path: sidecar up AND CDP open → merge the TV
    tools into the agent, hand the bridge to the ConnectivityChecker, and report
    tv_offline=False (online)."""
    agent = MagicMock()
    bridge = MagicMock()
    tv_tools = [{"name": "tv_get_chart_snapshot"}]
    bridge.get_tools.return_value = tv_tools
    checker = MagicMock()
    monkeypatch.setattr("claudia.panel_app._connectivity_checker", checker)

    with (
        patch("claudia.panel_app._get_tv_bridge", new=AsyncMock(return_value=bridge)),
        patch("claudia.panel_app.check_cdp_running", return_value=True),
    ):
        tv_offline = await _connect_tradingview(agent)

    assert tv_offline is False
    agent.set_tv_bridge.assert_called_once_with(bridge, tv_tools)
    checker.set_tv_bridge.assert_called_once_with(bridge)


@pytest.mark.asyncio
async def test_connect_tradingview_offline_paths_return_true_without_wiring(monkeypatch):
    """Every non-online outcome returns tv_offline=True and NEVER merges tools:
    (a) sidecar up but CDP down; (b) _get_tv_bridge raises (sidecar unavailable)."""
    checker = MagicMock()
    monkeypatch.setattr("claudia.panel_app._connectivity_checker", checker)

    # (a) sidecar up, tools present, but Desktop/CDP down.
    agent_a = MagicMock()
    bridge = MagicMock()
    bridge.get_tools.return_value = [{"name": "tv_get_chart_snapshot"}]
    with (
        patch("claudia.panel_app._get_tv_bridge", new=AsyncMock(return_value=bridge)),
        patch("claudia.panel_app.check_cdp_running", return_value=False),
    ):
        assert await _connect_tradingview(agent_a) is True
    agent_a.set_tv_bridge.assert_not_called()
    checker.set_tv_bridge.assert_not_called()

    # (b) sidecar unavailable — _get_tv_bridge raises. Must be swallowed.
    agent_b = MagicMock()
    with (
        patch(
            "claudia.panel_app._get_tv_bridge",
            new=AsyncMock(side_effect=RuntimeError("sidecar down")),
        ),
        patch("claudia.panel_app.check_cdp_running", return_value=True),
    ):
        assert await _connect_tradingview(agent_b) is True
    agent_b.set_tv_bridge.assert_not_called()
    checker.set_tv_bridge.assert_not_called()

    # (c) sidecar up + CDP up but it exposes NO tools → still offline, no wiring.
    agent_c = MagicMock()
    bridge_c = MagicMock()
    bridge_c.get_tools.return_value = []
    with (
        patch("claudia.panel_app._get_tv_bridge", new=AsyncMock(return_value=bridge_c)),
        patch("claudia.panel_app.check_cdp_running", return_value=True),
    ):
        assert await _connect_tradingview(agent_c) is True
    agent_c.set_tv_bridge.assert_not_called()
    checker.set_tv_bridge.assert_not_called()


@pytest.mark.real_tv_connect
@pytest.mark.asyncio
async def test_tradingview_button_is_always_in_the_bar():
    """Since 2026-09-03 the TradingView button always exists in the action bar; here the
    init reports offline (sidecar up, CDP down) and the button is the way to reconnect."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    bridge = MagicMock()
    bridge.get_tools.return_value = [{"name": "tv_get_chart_snapshot"}]

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),  # IBKR online
        patch("claudia.panel_app._get_tv_bridge", new=AsyncMock(return_value=bridge)),
        patch("claudia.panel_app.check_cdp_running", return_value=False),  # → tv_offline
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    assert _bar_button(chat, "tv").label == "TradingView"
    assert not _find_buttons(chat)


@pytest.mark.real_tv_connect
@pytest.mark.asyncio
async def test_tv_failure_does_not_block_init_and_chat_still_works():
    """A TradingView failure at init is non-fatal: the agent is still built, the
    chat callback reaches it, and the TradingView button is there to reconnect."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch(
            "claudia.panel_app._get_tv_bridge",
            new=AsyncMock(side_effect=RuntimeError("sidecar down")),
        ),
    ):
        _configure_loader(mock_loader_cls)
        handle = mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        # Callback awaits init internally — if a TV failure blocked/aborted init,
        # this would time out or the agent would be absent.
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    handle.assert_awaited_once()  # agent built + reachable despite TV failure
    assert _bar_button(chat, "tv").label == "TradingView"


@pytest.mark.real_tv_connect
@pytest.mark.asyncio
async def test_launch_tv_button_click_success_wires_agent_in_order(monkeypatch):
    """Clicking Launch drives launch_tradingview → _get_tv_bridge → agent.set_tv_bridge
    in that order and renders the success message."""
    monkeypatch.setattr("claudia.panel_app._tv_bridge", None)
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    init_bridge = MagicMock()
    init_bridge.get_tools.return_value = [{"name": "tv_a"}]
    launched_bridge = MagicMock()
    launched_bridge.get_tools.return_value = [{"name": "tv_a"}, {"name": "tv_b"}]

    order = MagicMock()
    launch_mock = AsyncMock(return_value=True)
    get_bridge_mock = AsyncMock()
    order.attach_mock(launch_mock, "launch")
    order.attach_mock(get_bridge_mock, "get_bridge")

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch("claudia.panel_app._get_tv_bridge", new=get_bridge_mock),
        patch("claudia.panel_app.check_cdp_running", return_value=False),  # init → offline
        patch("claudia.panel_app.launch_tradingview", new=launch_mock),
    ):
        _configure_loader(mock_loader_cls)
        agent = mock_agent_cls.return_value
        agent.handle_message = AsyncMock()
        # Init calls _get_tv_bridge once (bridge with cdp down → button, no wiring).
        get_bridge_mock.return_value = init_bridge
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hi", "User", chat), timeout=_CALLBACK_TIMEOUT)

        tv_btn = _bar_button(chat, "tv")
        # After init: the click rebuilds a fresh bridge. Reset order tracking so the
        # asserted sequence is the click's, not init's.
        order.reset_mock()
        agent.set_tv_bridge.reset_mock()
        get_bridge_mock.return_value = launched_bridge
        await _get_click_callback(tv_btn)(None)

    launch_mock.assert_awaited_once()
    agent.set_tv_bridge.assert_called_once_with(
        launched_bridge, [{"name": "tv_a"}, {"name": "tv_b"}]
    )
    call_order = [name for name, _, _ in order.mock_calls if name in ("launch", "get_bridge")]
    assert call_order == ["launch", "get_bridge"]
    assert tv_btn.disabled is False  # re-enabled: the light carries the state
    texts = _log_texts(chat)
    assert any("✅ TradingView connected (2 tools available)." in t for t in texts)


@pytest.mark.real_tv_connect
@pytest.mark.asyncio
async def test_launch_tv_click_stops_stale_bridge_before_rebuild(monkeypatch):
    """The rebuild must tear down the stale (CDP-less) bridge FIRST: on a Launch
    click, a resident _tv_bridge.stop() is awaited BEFORE _get_tv_bridge rebuilds
    (removing the stop() line would leak the old sidecar connection)."""
    old_bridge = MagicMock()
    old_bridge.stop = AsyncMock()
    launched_bridge = MagicMock()
    launched_bridge.get_tools.return_value = [{"name": "tv_a"}]

    order = MagicMock()
    launch_mock = AsyncMock(return_value=True)
    get_bridge_mock = AsyncMock(return_value=launched_bridge)
    order.attach_mock(old_bridge.stop, "stop")
    order.attach_mock(get_bridge_mock, "get_bridge")

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch("claudia.panel_app._get_tv_bridge", new=get_bridge_mock),
        patch("claudia.panel_app.check_cdp_running", return_value=False),  # init → offline
        patch("claudia.panel_app.launch_tradingview", new=launch_mock),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hi", "User", chat), timeout=_CALLBACK_TIMEOUT)
        tv_btn = _bar_button(chat, "tv")
        # A stale bridge is resident in the module global (init's patched
        # _get_tv_bridge never set the real global); the click must stop it first.
        monkeypatch.setattr("claudia.panel_app._tv_bridge", old_bridge)
        order.reset_mock()
        await _get_click_callback(tv_btn)(None)

    old_bridge.stop.assert_awaited_once()
    call_order = [name for name, _, _ in order.mock_calls if name in ("stop", "get_bridge")]
    assert call_order == ["stop", "get_bridge"]


@pytest.mark.real_tv_connect
@pytest.mark.asyncio
async def test_launch_tv_button_click_failure_shows_manual_launch(monkeypatch):
    """launch_tradingview returning False renders the manual-launch instructions
    and NEVER rebuilds the bridge or re-wires the agent."""
    monkeypatch.setattr("claudia.panel_app._tv_bridge", None)
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    init_bridge = MagicMock()
    init_bridge.get_tools.return_value = [{"name": "tv_a"}]
    get_bridge_mock = AsyncMock(return_value=init_bridge)

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch("claudia.panel_app._get_tv_bridge", new=get_bridge_mock),
        patch("claudia.panel_app.check_cdp_running", return_value=False),  # init → offline
        patch("claudia.panel_app.launch_tradingview", new=AsyncMock(return_value=False)),
    ):
        _configure_loader(mock_loader_cls)
        agent = mock_agent_cls.return_value
        agent.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hi", "User", chat), timeout=_CALLBACK_TIMEOUT)

        tv_btn = _bar_button(chat, "tv")
        get_bridge_mock.reset_mock()  # ignore the init-time bridge fetch
        agent.set_tv_bridge.reset_mock()
        await _get_click_callback(tv_btn)(None)

    get_bridge_mock.assert_not_awaited()  # no rebuild on failed launch
    agent.set_tv_bridge.assert_not_called()
    texts = _log_texts(chat)
    # Points at the one-command quit+relaunch helper — the debug port can only be
    # set at launch, so an already-running TV must be relaunched, not patched.
    assert any("./scripts/launch-tradingview-debug.sh" in t for t in texts)


@pytest.mark.asyncio
async def test_chat_interface_installs_the_safe_markdown_renderer():
    """Security regression (2026-07-25 audit, H-1): the feed must escape untrusted HTML.

    Panel's Markdown pane defaults to markdown-it `html: True` plus bokeh
    `run_scripts=True`, so without this renderer any chat text — the LLM response, opening
    status, Flex results, the seven exception sends — could execute injected <script>.
    Lives here rather than in test_security_regressions.py because asserting it requires
    this module's _init_session scaffolding.
    """
    from claudia.panel_markdown import safe_markdown

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("x", "User", chat), timeout=_CALLBACK_TIMEOUT)

    assert safe_markdown in chat.renderers, (
        f"safe_markdown missing from ChatInterface.renderers: {chat.renderers!r}"
    )


# ── Logging configuration ─────────────────────────────────────────────────────


@pytest.fixture
def _restore_root_logging():
    """Save/restore root logger state — _configure_logging mutates global state."""
    root = logging.getLogger()
    saved = (root.level, list(root.handlers))
    saved_children = {
        name: logging.getLogger(name).level
        for name in ("httpx", "anthropic", "bokeh", "claudia.agent")
    }
    yield
    root.level, root.handlers[:] = saved[0], saved[1]
    for name, lvl in saved_children.items():
        logging.getLogger(name).setLevel(lvl)


def test_importing_panel_app_does_not_configure_logging():
    """Import must stay side-effect free: tests and embedders own their logging."""
    assert logging.getLogger().handlers == [] or not any(
        getattr(h, "_claudia_configured", False) for h in logging.getLogger().handlers
    )


def test_configure_logging_makes_info_actually_emitted(_restore_root_logging):
    """Without this, `log.info` is discarded and Task 1's whole measurement is invisible.

    pn.serve does not configure logging (only bokeh's `panel serve` CLI does), so with
    no root handler Python falls back to logging.lastResort, which emits WARNING+ only.
    _log_thinking_usage and _log_cache_usage both log at INFO.
    """
    from claudia.panel_app import _configure_logging

    logging.getLogger().handlers.clear()
    _configure_logging()

    assert logging.getLogger("claudia.agent").isEnabledFor(logging.INFO)
    assert logging.getLogger().handlers, "no root handler installed"


def test_configure_logging_keeps_third_party_quiet(_restore_root_logging):
    """httpx/anthropic per-request lines would log request URLs; keeping them at
    WARNING means no credential can reach the log via that route (Hard Rule 2)."""
    from claudia.panel_app import _configure_logging

    logging.getLogger().handlers.clear()
    _configure_logging()

    for noisy in ("httpx", "anthropic", "bokeh"):
        assert not logging.getLogger(noisy).isEnabledFor(logging.INFO), noisy


def test_configure_logging_honours_claudia_log_level(_restore_root_logging):
    """The log level is taken from the environment, defaulting sanely."""
    from claudia.panel_app import _configure_logging

    logging.getLogger().handlers.clear()
    with patch.dict(os.environ, {"CLAUDIA_LOG_LEVEL": "WARNING"}):
        _configure_logging()

    assert not logging.getLogger("claudia.agent").isEnabledFor(logging.INFO)
    assert logging.getLogger("claudia.agent").isEnabledFor(logging.WARNING)


def test_main_logs_a_startup_banner(_restore_root_logging, caplog):
    """The only 'server is up' signal: show=False opens no browser and bokeh is pinned
    to WARNING, so without this a healthy start looks identical to a failed one."""
    from claudia import panel_app

    with (
        patch("claudia.panel_app.pn.serve") as mock_serve,
        # main() now refuses to serve on a taken port; without this the suite would
        # depend on whether 8001 happens to be free on the machine running it.
        patch("claudia.panel_app._port_is_free", return_value=True),
        patch("claudia.panel_app.signal.signal"),
        patch("claudia.panel_app._gdrive_sync", None),
        caplog.at_level(logging.INFO, logger="claudia.panel_app"),
        # `warn_if_session_borrowed` is a real GET /tickle against the gateway — the
        # IBKR session keepalive — and `read_state` swallows the failure, so an
        # unpatched call left the suite touching a live session while staying green
        # (audit 2026-09-13, finding A-5).
        patch("claudia.panel_app.warn_if_session_borrowed"),
        patch("claudia.panel_app.warn_if_login_refused"),
    ):
        panel_app.main()

    assert mock_serve.called, "pn.serve was not reached"
    banner = [r.getMessage() for r in caplog.records if "ClaudIA serving on" in r.getMessage()]
    assert banner, f"no startup banner logged; got {[r.getMessage() for r in caplog.records]}"
    assert "http://localhost:" in banner[0]


def test_main_runs_both_startup_checks_before_serving(_restore_root_logging):
    """`main()` reaches both misconfiguration checks, and reaches them before serving.

    Both exist to catch a setting that lets ClaudIA start cleanly and fail much later —
    a stale editable install (web tools die at call time) and a model that cannot carry
    the operator channel (every turn 400s once a proposal has rendered). Neither warning
    is worth anything if the call is dropped, and dropping one would not fail any other
    test, so the wiring is pinned here rather than assumed.
    """
    from claudia import panel_app

    with (
        patch("claudia.panel_app.warn_if_stale") as mock_stale,
        # Unpatched, this reached the live gateway: `warn_if_session_borrowed` does a
        # real GET /tickle, which is the IBKR session keepalive, and `read_state`
        # swallows the failure so the test passed either way (audit 2026-09-13, A-5).
        patch("claudia.panel_app.warn_if_session_borrowed"),
        patch("claudia.panel_app.warn_if_login_refused"),
        patch("claudia.panel_app.warn_if_model_lacks_operator_channel") as mock_model,
        patch("claudia.panel_app.pn.serve") as mock_serve,
        # main() now refuses to serve on a taken port; without this the suite would
        # depend on whether 8001 happens to be free on the machine running it.
        patch("claudia.panel_app._port_is_free", return_value=True),
        patch("claudia.panel_app.signal.signal"),
        patch("claudia.panel_app._gdrive_sync", None),
    ):
        panel_app.main()

    mock_stale.assert_called_once_with()
    mock_model.assert_called_once_with(panel_app._MODEL)
    assert mock_serve.called


def test_main_gives_the_gate2_dialogs_claudias_mark_before_serving(_restore_root_logging):
    """`main()` hands the core ClaudIA's logo, once, before the first session can reach a
    dialog (gap #67). The file must be there: the core draws its own glyph, and says nothing,
    for one it cannot read."""
    from claudia import panel_app, panel_theme

    calls: list[str] = []
    with (
        patch(
            "claudia.panel_app.set_dialog_icon", side_effect=lambda _: calls.append("icon")
        ) as icon,
        patch("claudia.panel_app.warn_if_session_borrowed"),
        patch("claudia.panel_app.warn_if_login_refused"),
        patch("claudia.panel_app.warn_if_stale"),
        patch("claudia.panel_app.warn_if_model_lacks_operator_channel"),
        patch("claudia.panel_app.pn.serve", side_effect=lambda *a, **k: calls.append("serve")),
        patch("claudia.panel_app._port_is_free", return_value=True),
        patch("claudia.panel_app.signal.signal"),
        patch("claudia.panel_app._gdrive_sync", None),
    ):
        panel_app.main()

    icon.assert_called_once_with(panel_theme.CLAUDIA_LOGO_PATH)
    assert calls == ["icon", "serve"]
    assert panel_theme.CLAUDIA_LOGO_PATH.is_absolute()
    assert panel_theme.CLAUDIA_LOGO_PATH.read_bytes()[:8] == b"\x89PNG\r\n\x1a\n"


def test_main_warns_when_another_ibkr_app_holds_the_session(_restore_root_logging):
    """`main()` reaches the borrowed-session check before serving.

    Third of the same family as the stale-install and model checks. Without it, ClaudIA
    starts cleanly against a gateway holding the phone's SSO session and every IBKR call
    fails for a reason nothing on screen explains.
    """
    from claudia import panel_app

    with (
        patch("claudia.panel_app.warn_if_session_borrowed") as mock_borrowed,
        patch("claudia.panel_app.warn_if_login_refused"),
        patch("claudia.panel_app.warn_if_stale"),
        patch("claudia.panel_app.warn_if_model_lacks_operator_channel"),
        patch("claudia.panel_app.pn.serve"),
        # main() now refuses to serve on a taken port; without this the suite would
        # depend on whether 8001 happens to be free on the machine running it.
        patch("claudia.panel_app._port_is_free", return_value=True),
        patch("claudia.panel_app.signal.signal"),
        patch("claudia.panel_app._gdrive_sync", None),
    ):
        panel_app.main()

    mock_borrowed.assert_called_once_with()


def test_main_warns_when_the_last_login_was_refused(_restore_root_logging):
    """`main()` reaches the refused-login check before serving (gap #93), beside the
    borrowed-session check and for the same reason: ClaudIA starting cleanly against a gateway
    IBKR has refused, with nothing on screen saying why every IBKR call fails."""
    from claudia import panel_app

    with (
        patch("claudia.panel_app.warn_if_session_borrowed"),
        patch("claudia.panel_app.warn_if_login_refused") as mock_refused,
        patch("claudia.panel_app.warn_if_stale"),
        patch("claudia.panel_app.warn_if_model_lacks_operator_channel"),
        patch("claudia.panel_app.pn.serve"),
        patch("claudia.panel_app._port_is_free", return_value=True),
        patch("claudia.panel_app.signal.signal"),
        patch("claudia.panel_app._gdrive_sync", None),
    ):
        panel_app.main()

    mock_refused.assert_called_once_with()


@pytest.mark.asyncio
async def test_start_gateway_refuses_to_open_the_login_page_on_a_borrowed_session():
    """A borrowed session must be named, not retried.

    The decision belongs to the owner; what this pins is that the button surfaces it —
    including which app holds the session, the field that actually explains a stuck login.
    """
    from claudia import panel_app
    from claudia.panel_system_log import SystemLog

    syslog = SystemLog()
    session_state = {
        "closed": False,
        "unsubscribe": None,
        "store": None,
        "loader": None,
        "agent": None,
    }
    owner = MagicMock()
    owner.establish.return_value = SessionState(
        phase=SessionPhase.BORROWED,
        as_of=datetime.now(UTC),
        detail="The gateway holds a session issued to IBKRMOBILE_000.a-000.",
    )

    with (
        patch("claudia.panel_app.GatewayManager"),
        patch("claudia.panel_app.get_session", return_value=owner),
    ):
        bar = panel_app._build_action_bar(syslog, session_state, "s1")
        await _get_click_callback(bar.buttons["ibkr"])(None)

    texts = " ".join(syslog.entries)
    assert "IBKRMOBILE_000.a-000" in texts
    assert "BORROWED" in texts


@pytest.mark.asyncio
async def test_start_gateway_does_not_relogin_a_session_that_already_works():
    """An authenticated session is left alone — re-authenticating it is the harm."""
    from claudia import panel_app
    from claudia.panel_system_log import SystemLog

    syslog = SystemLog()
    session_state = {
        "closed": False,
        "unsubscribe": None,
        "store": None,
        "loader": None,
        "agent": None,
    }
    owner = MagicMock()
    owner.establish.return_value = SessionState(
        phase=SessionPhase.LIVE, as_of=datetime.now(UTC), detail="account(s) <redacted>"
    )

    with (
        patch("claudia.panel_app.GatewayManager"),
        patch("claudia.panel_app.get_session", return_value=owner),
    ):
        bar = panel_app._build_action_bar(syslog, session_state, "s1")
        await _get_click_callback(bar.buttons["ibkr"])(None)

    texts = " ".join(syslog.entries)
    assert "Session is live" in texts


def test_main_refuses_to_announce_a_server_it_cannot_start(_restore_root_logging, caplog):
    """A taken port must not print the 'serving on' banner and then die.

    `pn.serve` blocks until shutdown, so there is no moment after it in which to announce
    success — the banner therefore has to be guarded before it. Until 2026-08-05 it was
    logged unconditionally, so an EADDRINUSE start printed "ClaudIA serving on …"
    immediately followed by a stack trace: the exact inverse of what the line is for.
    """
    from claudia import panel_app

    with (
        patch("claudia.panel_app._port_is_free", return_value=False),
        patch("claudia.panel_app.pn.serve") as mock_serve,
        patch("claudia.panel_app.signal.signal"),
        patch("claudia.panel_app.warn_if_stale"),
        patch("claudia.panel_app.warn_if_model_lacks_operator_channel"),
        patch("claudia.panel_app.warn_if_session_borrowed"),
        patch("claudia.panel_app.warn_if_login_refused"),
        patch("claudia.panel_app._gdrive_sync", None),
        caplog.at_level(logging.INFO, logger="claudia.panel_app"),
    ):
        panel_app.main()

    assert not mock_serve.called, "must not attempt to serve on a taken port"
    assert "serving on" not in caplog.text, "announced a server it never started"
    assert "ALREADY IN USE" in caplog.text
    assert "lsof" in caplog.text, "the message must say how to find the owner"


def test_port_is_free_detects_a_bound_port():
    """Measured against a really-bound socket, not a mock of one."""
    import socket

    from claudia.panel_app import _port_is_free

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as held:
        held.bind(("127.0.0.1", 0))
        held.listen(1)
        taken = held.getsockname()[1]
        assert _port_is_free(taken) is False
    # released once the with-block closes it
    assert _port_is_free(taken) is True


# ── 2026-09-03: System log + action bar ─────────────────────────────────────


def test_no_session_level_system_send_reaches_the_chat_feed():
    """The System log is the ONLY route for session-level events. The per-turn exceptions
    (tool steps, truncated reply, upload feedback, Pine feedback) live in panel_sink.py,
    panel_pinescript.py and — in panel_app — the reply to a user action that arrives after a
    failed init, plus the two upload-feedback lines. Named here, not exempted by pattern:
    any other `user="System"` send in panel_app is a regression."""
    import re
    from pathlib import Path

    src = Path("claudia/panel_app.py").read_text()
    hits = [m.start() for m in re.finditer(r'user="System"', src)]
    allowed = (
        "Only image attachments are supported",
        "Screenshot upload failed",
        "check the server logs and reload the page",  # reply to a message/upload after init failed
    )
    for pos in hits:
        window = src[max(0, pos - 400) : pos]
        assert any(a in window for a in allowed), (
            f"session-level System send at offset {pos} must go through SystemLog.say"
        )
    assert len(hits) == 4, f"expected the four per-turn sends, found {len(hits)}"


@pytest.mark.asyncio
async def test_build_chat_app_attaches_a_log_and_a_bar():
    """The chat carries its SystemLog and ActionBar for _build_session_root to compose."""
    from claudia.panel_action_bar import ActionBar
    from claudia.panel_app import _action_bar, _system_log
    from claudia.panel_system_log import SystemLog

    chat, _, _ = await _build_chat_with_ibkr(ibkr_offline=True)
    assert isinstance(_system_log(chat), SystemLog)
    assert isinstance(_action_bar(chat), ActionBar)


@pytest.mark.asyncio
async def test_connectivity_alert_lands_in_the_log_not_the_chat():
    """The checker's alert subscriber writes to the System log as a warning."""
    from claudia.panel_app import _make_alert_subscriber
    from claudia.panel_system_log import SystemLog

    log = SystemLog()
    chat = pn.chat.ChatInterface()
    await _make_alert_subscriber(log)(
        "⚠️ **IBKR Gateway disconnected** — check the Client Portal and log in."
    )
    assert len(chat.objects) == 0
    assert any("IBKR Gateway disconnected" in t for t in log.entries)


@pytest.mark.asyncio
async def test_session_root_left_column_is_chat_log_picker_bar():
    """Left column order: chat (stretch_both), System log card, file picker, action bar —
    the three below the chat are fixed-height so the pinned layout of 08d5654 holds. No
    BooleanStatus dot anywhere in the tree any more."""
    from claudia.panel_app import _action_bar, _build_session_root, _system_log

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "add_periodic_callback"),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = _build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
    left = next(n for n in _iter_tree(root) if isinstance(n, pn.Column) and chat in n.objects)
    assert left.objects[0] is chat
    assert left.objects[1] is _system_log(chat).card
    assert isinstance(left.objects[2], pn.widgets.FileInput)
    assert left.objects[3] is _action_bar(chat).row
    assert chat.sizing_mode == "stretch_both"
    assert left.sizing_mode == "stretch_both"
    assert not any(isinstance(n, pn.indicators.BooleanStatus) for n in _iter_tree(root))


@pytest.mark.asyncio
async def test_refresh_repaints_the_bar_from_the_checker(monkeypatch):
    """The 5-second timer recolours the buttons from ConnectivityChecker.get_status()."""
    from claudia.panel_app import _action_bar, _build_session_root
    from claudia.status import ServiceStatus

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    checker = MagicMock()
    checker.get_status.return_value = {
        "ibkr": ServiceStatus.OK,
        "tv": ServiceStatus.ERROR,
        "gdrive": ServiceStatus.UNKNOWN,
    }
    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "add_periodic_callback") as periodic,
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        root = _build_session_root()
        chat = _find_chat(root)
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
        monkeypatch.setattr("claudia.panel_app._connectivity_checker", checker)
        refresh = periodic.call_args.args[0]
        refresh()
    bar = _action_bar(chat)
    assert bar.buttons["ibkr"].color == "success"
    assert bar.buttons["tv"].color == "danger"
    assert bar.buttons["gdrive"].color == "default"


@pytest.mark.asyncio
async def test_drive_button_reconnects_the_sync_client_and_repolls(monkeypatch):
    """Drive click: GDriveSync.reconnect on a thread, outcome in the log, checker re-run."""
    from claudia import panel_app

    chat, _, _ = await _build_chat_with_ibkr(ibkr_offline=True)
    sync = MagicMock()
    sync.reconnect.return_value = True
    checker = MagicMock()
    checker._run_checks = AsyncMock()
    checker.get_status.return_value = {}
    monkeypatch.setattr(panel_app, "_gdrive_sync", sync)
    monkeypatch.setattr(panel_app, "_connectivity_checker", checker)
    await _get_click_callback(_bar_button(chat, "gdrive"))(None)
    sync.reconnect.assert_called_once()
    checker._run_checks.assert_awaited_once()
    assert any("Drive connected" in t for t in _log_texts(chat))


@pytest.mark.asyncio
async def test_drive_button_reports_a_failed_reconnect_as_an_error(monkeypatch):
    """A False from reconnect() is a failure line in the log, not a green light.

    The line says how to sign in — the core's command with ClaudIA's `.env` (since core 2.2.0
    nothing signs in by itself) — and that a click on Drive connects after (operator,
    2026-12-02: "drive failure in system logs / connection by clicking the button"). The text
    is what is checked: the System log keeps it in `entries`, and the level only in the line it
    renders.
    """
    from claudia import panel_app
    from claudia.gdrive_sync import sign_in_instruction

    chat, _, _ = await _build_chat_with_ibkr(ibkr_offline=True)
    sync = MagicMock()
    sync.reconnect.return_value = False
    monkeypatch.setattr(panel_app, "_gdrive_sync", sync)
    monkeypatch.setattr(panel_app, "_connectivity_checker", None)
    await _get_click_callback(_bar_button(chat, "gdrive"))(None)
    failed = [t for t in _log_texts(chat) if "Drive reconnect failed" in t]
    assert len(failed) == 1
    assert f"{sign_in_instruction()}; then click Drive." in failed[0]


@pytest.mark.asyncio
async def test_a_raising_reconnect_reaches_the_server_log_and_the_system_log(monkeypatch, caplog):
    """2026-09-04: a launch that raises inside the browser tab must also be readable on the
    server side — the System log alone left nothing to diagnose from."""
    from claudia import panel_app

    chat, _, _ = await _build_chat_with_ibkr(ibkr_offline=True)
    monkeypatch.setattr(panel_app, "_connectivity_checker", None)
    with (
        patch(
            "claudia.panel_app.launch_tradingview",
            new=AsyncMock(side_effect=RuntimeError("TradingView Desktop never started")),
        ),
        caplog.at_level(logging.ERROR, logger="claudia.panel_app"),
    ):
        await _get_click_callback(_bar_button(chat, "tv"))(None)
    assert any("never started" in t for t in _log_texts(chat))
    assert any("never started" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_tradingview_click_streams_launch_progress_into_the_system_log(monkeypatch):
    """The launch's own progress lines (quitting, launching, waiting) go to the System log:
    launch_tradingview is handed the log's `say` as `emit` (2026-09-04)."""
    from claudia import panel_app
    from claudia.panel_app import _system_log

    chat, _, _ = await _build_chat_with_ibkr(ibkr_offline=True)
    monkeypatch.setattr(panel_app, "_connectivity_checker", None)
    launch = AsyncMock(return_value=False)
    with patch("claudia.panel_app.launch_tradingview", new=launch):
        await _get_click_callback(_bar_button(chat, "tv"))(None)
    assert launch.call_args.kwargs["emit"] == _system_log(chat).say


@pytest.mark.asyncio
async def test_gateway_progress_lines_emitted_from_the_worker_thread_reach_the_log():
    """`establish` calls `emit` on its worker thread; each line must land in the System log
    via the loop (review 2026-09-04: no Panel object is touched off-loop)."""
    import threading

    from claudia import panel_app
    from claudia.panel_system_log import SystemLog

    syslog = SystemLog()
    session_state = {
        "closed": False,
        "unsubscribe": None,
        "store": None,
        "loader": None,
        "agent": None,
    }
    owner = MagicMock()
    seen_thread: dict[str, str] = {}

    def establish(manager, emit, **_):
        """Emit one progress line from this (worker) thread, then report DOWN."""
        seen_thread["name"] = threading.current_thread().name
        emit("▶ progress from the worker")
        return SessionState(phase=SessionPhase.DOWN, as_of=datetime.now(UTC), detail="no answer")

    owner.establish.side_effect = establish
    with (
        patch("claudia.panel_app.GatewayManager"),
        patch("claudia.panel_app.get_session", return_value=owner),
    ):
        bar = panel_app._build_action_bar(syslog, session_state, "s1")
        await _get_click_callback(bar.buttons["ibkr"])(None)
        await asyncio.sleep(0)  # let the call_soon_threadsafe callback run
    assert seen_thread["name"] != threading.main_thread().name
    texts = list(syslog.entries)
    assert "▶ progress from the worker" in texts
    assert any("Gateway is not answering" in t for t in texts)


@pytest.mark.asyncio
async def test_the_ibkr_button_leaves_no_secret_in_the_environment(tmp_path, monkeypatch):
    """The core's REAL session owner, reached as the button reaches it, with a `.env` where the
    core's own search would find one: given no URL, or an empty one, it reads that file and
    exports the model key from it (run 2026-11-25). conftest turns the search off for every
    other test, so without the bait this one could not fail. Break: no `url=`, or
    `url=cfg.gateway_url`, on the call — red."""
    from ibkr_core_mcp import config as core_config
    from ibkr_core_mcp.gateway import GatewaySession

    from claudia import env_file, panel_app
    from claudia.panel_system_log import SystemLog

    bait = tmp_path / "bait.env"
    bait.write_text("ANTHROPIC_API_KEY=sk-ant-bait\n", encoding="utf-8")
    bait.chmod(0o600)
    monkeypatch.setattr(core_config, "find_dotenv", lambda *args, **kwargs: str(bait))
    monkeypatch.setenv("IBKR_GATEWAY_URL", "")
    for name in env_file.secret_names():
        monkeypatch.setenv(name, "so that the undo restores what was there")
        monkeypatch.delenv(name)
    session_state = {
        "closed": False,
        "unsubscribe": None,
        "store": None,
        "loader": None,
        "agent": None,
    }
    owner = GatewaySession()
    with (
        patch("claudia.panel_app.GatewayManager") as manager,
        patch("claudia.panel_app.get_session", return_value=owner),
    ):
        manager.return_value.wait_for_gateway.return_value = False
        bar = panel_app._build_action_bar(SystemLog(), session_state, "s1")
        await _get_click_callback(bar.buttons["ibkr"])(None)

    assert [name for name in env_file.secret_names() if name in os.environ] == []
    assert owner.phase.value == "down"


@pytest.mark.asyncio
async def test_end_session_reports_a_failed_cleanup_instead_of_vanishing():
    """A cleanup that raises leaves `closed` True (no double cleanup) and says so in the
    log as an error — the bar has no try of its own (review 2026-09-04)."""
    from claudia import panel_app
    from claudia.panel_system_log import SystemLog

    syslog = SystemLog()
    session_state = {
        "closed": False,
        "unsubscribe": None,
        "store": None,
        "loader": None,
        "agent": None,
    }
    with patch(
        "claudia.panel_app._run_session_cleanup",
        new=AsyncMock(side_effect=RuntimeError("drive upload exploded")),
    ):
        bar = panel_app._build_action_bar(syslog, session_state, "s1")
        await _get_click_callback(bar.end_button)(None)
    assert session_state["closed"] is True
    texts = list(syslog.entries)
    assert any("Session cleanup failed" in t and "drive upload exploded" in t for t in texts)
    assert not any("Session ended." in t for t in texts)


# ── Automatic execution report (2026-09-04) ───────────────────────────────────
#
# The ES stop filled at 12:47 and nothing on screen said so until the user asked. The
# listener now tells each session; this is the wiring. The chat message is authored IBKR —
# the broker's record, not the assistant's claim — and is the one documented exception to
# the "session events go to the System log" rule.


def _report():
    """Today's real fill as an ExecutionReport."""
    from ibkr_core_mcp.streaming import TradeExecution

    from claudia.execution_listener import ExecutionReport

    return ExecutionReport.from_event(
        TradeExecution(
            execution_id="00010181.6a9a4b19.01.01",
            symbol="ES",
            side="B",
            size=1.0,
            price=7732.0,
            trade_time="20260904-16:47:05",
            order_ref="CLAUDIA-1788538622110",
            exchange="CME",
            contract_description_1="Sep18 '26",
        )
    )


@pytest.mark.asyncio
async def test_fill_subscriber_posts_an_ibkr_authored_message_a_log_line_and_an_agent_note():
    """One fill → chat message by 'IBKR', a warning line in the System log (toast), and an
    operator note for the agent when one exists."""
    from claudia.panel_app import _make_fill_subscriber
    from claudia.panel_markdown import safe_markdown
    from claudia.panel_system_log import SystemLog

    chat = pn.chat.ChatInterface(renderers=[safe_markdown])
    syslog = SystemLog()
    agent = MagicMock()
    store = MagicMock()
    session_state = {"agent": agent, "closed": False}
    await _make_fill_subscriber(chat, syslog, session_state, "s1", store)(_report())

    assert len(chat.objects) == 1
    message = chat.objects[0]
    assert message.user == "IBKR"
    assert "FILLED: BOUGHT 1 ES Sep18 '26 @ 7,732.00" in message.object
    assert any("FILLED: BOUGHT 1 ES Sep18 '26 @ 7,732.00" in e for e in syslog.entries)
    agent.note_execution.assert_called_once()
    assert "7,732.00" in agent.note_execution.call_args.args[0]
    store.add_decision.assert_called_once()
    kwargs = store.add_decision.call_args.kwargs
    assert kwargs["decision_type"] == "execution_reported"
    assert kwargs["session_id"] == "s1" and kwargs["symbol"] == "ES"
    assert kwargs["metadata"]["execution"]["execution_id"] == "00010181.6a9a4b19.01.01"
    assert kwargs["metadata"]["source"] == "websocket"  # the row names its input (gap #99)


@pytest.mark.real_new_fills
@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["listener_blocked", "offline", "read_failed", "rule_raised"])
async def test_a_blocked_fill_report_is_an_error_in_the_system_log(case):
    """Fill reporting that could not run is an ERROR line, the level that raises the toast —
    a silent stop would look like "no fills". The listener's blocked path, and the three ways
    the start's catch-up cannot run (gap #99): IBKR offline, the read failing, the news rule
    unable to read a store — nothing reported and nothing recorded in each."""
    from claudia.live_realised import LiveFill
    from claudia.panel_app import _make_fill_blocked_subscriber, _report_new_fills
    from claudia.panel_markdown import safe_markdown
    from claudia.panel_system_log import SystemLog

    syslog = SystemLog()
    with patch.object(syslog, "say", wraps=syslog.say) as say:
        if case == "listener_blocked":
            await _make_fill_blocked_subscriber(syslog)("**Fill reporting stopped.** unreadable")
            say.assert_called_once_with("Fill reporting stopped. unreadable", "error")
            return

        def raising_rule(execution_id: str) -> bool:
            """The news rule when a store cannot be read: it raises, never guesses."""
            raise OSError("claudia.db unreadable")

        chat = pn.chat.ChatInterface(renderers=[safe_markdown])
        store, toolkit = MagicMock(), MagicMock()
        one = (LiveFill("E1", 1, "F", "STK", 1.0, 7.0, 1.0, 1.0, "20261020-14:00:00"),)
        read = MagicMock(
            side_effect=RuntimeError("no bridge") if case == "read_failed" else None,
            return_value=one,
        )
        with patch("claudia.panel_app.fetch_fills", read):
            await _report_new_fills(
                chat,
                syslog,
                MagicMock(),
                "s1",
                store,
                toolkit,
                case == "offline",
                is_news=raising_rule if case == "rule_raised" else lambda execution_id: True,
            )
    say.assert_called_once()
    text, level = say.call_args.args
    assert level == "error" and text.startswith("New fills")
    reason = {
        "offline": "IBKR not connected",
        "read_failed": "no bridge",
        "rule_raised": "claudia.db unreadable",
    }[case]
    assert reason in text and "Nothing reported" in text
    if case == "offline":
        read.assert_not_called()  # no read against a gateway that is not there
    assert chat.objects == []
    store.add_decision.assert_not_called()


@pytest.mark.asyncio
async def test_fill_subscriber_without_an_agent_still_reports_on_screen():
    """Before init finishes there is no agent yet — the screen must still get the fill."""
    from claudia.panel_app import _make_fill_subscriber
    from claudia.panel_markdown import safe_markdown
    from claudia.panel_system_log import SystemLog

    chat = pn.chat.ChatInterface(renderers=[safe_markdown])
    syslog = SystemLog()
    await _make_fill_subscriber(chat, syslog, {"agent": None, "closed": False}, "s1", None)(
        _report()
    )
    assert chat.objects[0].user == "IBKR"
    assert len(syslog.entries) == 1


@pytest.mark.real_new_fills
@pytest.mark.asyncio
@pytest.mark.parametrize("count", [3, 1, 0])
async def test_new_fills_at_start_are_one_message_a_log_line_a_note_and_a_row_per_fill(count):
    """Fills nobody was told of, found at start (gap #99, operator 2026-10-20): ONE chat
    message by 'IBKR' with the count and a pointer to the Fills tab, which holds the detail;
    one warning line (the toast); an operator note per fill saying it was read from IBKR's
    trades window, never "WebSocket"; an `execution_reported` row per fill, oldest first, so
    each is reported once across restarts. Silence, and no row, when there is nothing."""
    from claudia.agent import TRADES_WINDOW_SOURCE
    from claudia.live_realised import LiveFill
    from claudia.panel_app import _report_new_fills
    from claudia.panel_markdown import safe_markdown
    from claudia.panel_system_log import SystemLog

    fills = tuple(
        LiveFill(f"E{i}", 1, "F", "STK", 1.0, 7.0 + i, 1.0, 1.0, f"20261020-14:0{i}:00")
        for i in range(count)
    )
    chat = pn.chat.ChatInterface(renderers=[safe_markdown])
    syslog = SystemLog()
    agent, store, toolkit = MagicMock(), MagicMock(), MagicMock()
    with patch("claudia.panel_app.fetch_fills", return_value=fills) as read:
        await _report_new_fills(
            chat,
            syslog,
            agent,
            "s1",
            store,
            toolkit,
            False,
            is_news=lambda execution_id: True,
        )
    read.assert_called_once_with(toolkit.client)  # the Fills tab's read, warm-up included
    if count == 0:
        assert chat.objects == [] and syslog.entries == []
        agent.note_execution.assert_not_called()
        store.add_decision.assert_not_called()
        return
    noun = "fill" if count == 1 else "fills"
    line = f"**{count} new {noun}** — check the Fills tab for the details."
    assert len(chat.objects) == 1
    assert chat.objects[0].user == "IBKR" and chat.objects[0].object == line
    assert len(syslog.entries) == 1 and line.replace("**", "") in syslog.entries[0]
    notes = agent.note_execution.call_args_list
    assert len(notes) == count
    assert all(c.kwargs["source"] == TRADES_WINDOW_SOURCE for c in notes)
    assert "FILLED: BOUGHT 1 F @ 7.00" in notes[0].args[0]
    rows = store.add_decision.call_args_list
    assert [r.kwargs["metadata"]["execution"]["execution_id"] for r in rows] == [
        f"E{i}" for i in range(count)
    ]
    assert {r.kwargs["decision_type"] for r in rows} == {"execution_reported"}
    assert {r.kwargs["metadata"]["source"] for r in rows} == {"trades_window"}


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["skipped", "spawned", "raised"])
async def test_init_reports_new_fills_once_flex_has_settled_then_starts_the_listener(
    backend_singletons, flex_sync, new_fills, path
):
    """The catch-up (gap #99) runs when the store is as settled as this start can make it —
    at once when the pull is skipped, from `on_done` once a pull is over — and the listener
    starts after it in every path: a raising catch-up neither fails the session nor stops
    the listener."""
    order: list[str] = []
    flex_sync.return_value = path == "spawned"
    new_fills.side_effect = (
        RuntimeError("boom") if path == "raised" else (lambda *a, **k: order.append("report"))
    )
    backend_singletons.listener_cls.return_value.start.side_effect = lambda: order.append("start")
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
        if path == "spawned":
            assert order == []  # nothing until the pull is over
            await flex_sync.await_args.kwargs["on_done"]()

    assert order == (["start"] if path == "raised" else ["report", "start"])
    new_fills.assert_awaited_once()
    assert not any("init failed" in str(getattr(m, "object", "")) for m in chat.objects)


@pytest.mark.asyncio
async def test_init_subscribes_to_fills_and_end_session_unsubscribes(backend_singletons):
    """The session subscribes its fill callback next to its alert callback, and End Session
    detaches both — a closed session must get no fill reports."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    unsub_alerts = MagicMock()
    unsub_fills = MagicMock()
    backend_singletons.checker_cls.return_value.subscribe.return_value = unsub_alerts
    backend_singletons.listener_cls.return_value.subscribe.return_value = unsub_fills

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch(
            "claudia.panel_app._run_session_cleanup", new=AsyncMock(return_value="7 messages saved")
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
        backend_singletons.listener_cls.return_value.subscribe.assert_called_once()
        fill_cb = backend_singletons.listener_cls.return_value.subscribe.call_args.args[0]
        handled_before = mock_agent_cls.return_value.handle_message.await_count
        await fill_cb(_report())
        assert any(m.user == "IBKR" for m in chat.objects)
        # Review #2: respond=False is what keeps IBKR's text out of the user channel — a fill
        # must never be handled as a user turn (it would be persisted as one, the spoofable
        # channel the design forbids).
        assert mock_agent_cls.return_value.handle_message.await_count == handled_before
        # Review #6: the store exists at subscription time and the row is written with it.
        mock_store.add_decision.assert_any_call(
            session_id=ANY,
            decision_type="execution_reported",
            summary_text=ANY,
            symbol="ES",
            metadata=ANY,
        )
        await _get_click_callback(_action_bar(chat).end_button)(None)
    unsub_alerts.assert_called_once()
    unsub_fills.assert_called_once()


@pytest.mark.asyncio
async def test_destroy_hook_unsubscribes_fills_too(backend_singletons):
    """Closing the tab must detach the fill callback as well as the alert callback."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()
    unsub_fills = MagicMock()
    backend_singletons.listener_cls.return_value.subscribe.return_value = unsub_fills

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
        patch.object(pn.state, "on_session_destroyed") as mock_register,
        patch("claudia.panel_app._run_session_cleanup", new=AsyncMock(return_value="ok")),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
        hook = mock_register.call_args.args[0]
        hook(MagicMock())
        await asyncio.sleep(0.05)
    unsub_fills.assert_called_once()


def test_finalize_session_stamps_ended_by_and_writes_the_report(monkeypatch):
    """Gap #41 core: the row is closed with the reason and the report is generated; the
    session leaves the open-session registry."""
    from claudia.panel_app import _finalize_session, _open_sessions

    monkeypatch.setattr("claudia.panel_app._connectivity_checker", None)
    store = MagicMock()
    store.get_session.return_value = {"doc_version": "v7"}
    _open_sessions["sid-1"] = store
    with patch("claudia.panel_app.generate_session_report") as mock_report:
        _finalize_session("sid-1", store, ended_by="shutdown")
    store.close_session.assert_called_once_with(
        "sid-1", metadata={"model": ANY, "ended_by": "shutdown"}
    )
    mock_report.assert_called_once_with("sid-1", store, {}, "v7")
    assert "sid-1" not in _open_sessions


def test_shutdown_finalises_only_the_sessions_still_open(monkeypatch):
    """Measured 2026-09-10: SIGTERM left `sessions.ended_at` NULL and wrote no report. A
    session already closed by the button is not in the registry and must not be stamped
    twice; a failure on one session must not stop the next."""
    from claudia.panel_app import _finalize_open_sessions_at_shutdown, _open_sessions

    monkeypatch.setattr("claudia.panel_app._connectivity_checker", None)
    _open_sessions.clear()
    broken, healthy = MagicMock(), MagicMock()
    broken.close_session.side_effect = RuntimeError("disk full")
    healthy.get_session.return_value = {}
    _open_sessions["broken"] = broken
    _open_sessions["healthy"] = healthy
    with patch("claudia.panel_app.generate_session_report") as mock_report:
        _finalize_open_sessions_at_shutdown()
    healthy.close_session.assert_called_once_with(
        "healthy", metadata={"model": ANY, "ended_by": "shutdown"}
    )
    mock_report.assert_called_once_with("healthy", healthy, {}, None)
    assert _open_sessions == {}


@pytest.mark.asyncio
async def test_run_session_cleanup_passes_ended_by_through(monkeypatch):
    """The destroy hook's reason reaches the row: `ended_by` is not swallowed on the way."""
    from claudia.panel_app import _run_session_cleanup

    monkeypatch.setattr("claudia.panel_app._gdrive_sync", None)
    monkeypatch.setattr("claudia.panel_app._connectivity_checker", None)
    store = MagicMock()
    store.get_session.return_value = {}
    store.count_messages.return_value = 1
    with patch("claudia.panel_app.generate_session_report"):
        await _run_session_cleanup("sid-2", store, None, ended_by="disconnect")
    store.close_session.assert_called_once_with(
        "sid-2", metadata={"model": ANY, "ended_by": "disconnect"}
    )


def test_a_failing_store_degrades_the_closures_section_rather_than_the_whole_briefing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A calendar read that raises must NOT blank the briefing — it must say so.

    The store failure is caught by the INNER handler (`mkt = None`), so `build_closures`
    renders `Unavailable`. Returning "" here would drop the closures line and tell the
    operator nothing about why. Hard rule 2 in the wiring: a failed
    read is reported, not silently dropped.

    Pinned to a weekday: on a Saturday or Sunday the weekend verdict needs no calendar
    (gap #78), so the real date would decide the outcome. It passed on weekends only while
    the positions part — "not polled yet" — sat in the same text (until 2026-11-08).
    """
    from datetime import date as real_date

    import claudia.panel_app as pa

    class _Wednesday(real_date):
        """`date` whose today() is a weekday, so the holiday branch is the one exercised."""

        @classmethod
        def today(cls) -> "_Wednesday":
            """Wednesday 2026-11-04."""
            return cls(2026, 11, 4)

    monkeypatch.setattr(pa, "date", _Wednesday)

    class _Boom:
        """A toolkit whose store access raises — the calendar half fails, nothing else."""

        @property
        def _store(self):
            """Always raises, standing in for an unreadable market calendar."""
            raise RuntimeError("store exploded")

    text = pa._build_briefing_text(_Boom())  # type: ignore[arg-type]
    assert text != ""
    assert "⚠" in text
    assert "could not be read" in text


def test_build_expiries_text_never_names_a_contract_from_an_untrusted_snapshot() -> None:
    """A REAL `DashboardSnapshot` with `error` set (the IBKR half of the poll failed) next to
    a non-empty, real `identities` mapping — the shape `_publish_stale` produces when a poll
    fails after identities were resolved on an earlier good one. `positions_for_briefing`
    keys on `error` alone, so `build_expiries` returns `Unavailable` before it ever consults
    `identities`: the positions part warns, and the identity's strings never reach it."""
    import claudia.panel_app as pa
    from claudia.contract_identity import ContractIdentity
    from claudia.dashboard_data import DashboardSnapshot

    identity = ContractIdentity(
        conid=495512563,
        local_symbol="ESU6",
        month="SEP26",
        expires="2026-09-18",
        name="E-mini S&P 500",
        multiplier=50.0,
        currency=None,
    )
    snapshot = DashboardSnapshot(
        as_of=datetime(2026, 9, 15, 12, 0, tzinfo=UTC),
        positions=(),
        error="IBKR session not authenticated (401)",
        identities={495512563: identity},
    )
    text = pa._build_expiries_text(snapshot, connected=True)

    assert "⚠" in text
    assert "ESU6" not in text
    assert "E-mini S&P 500" not in text


def _future_position(expiry: str = "20991218"):
    """A real FUT `Position` with an expiry, for the positions part's tests."""
    from claudia.dashboard_data import Position

    return Position(
        conid=495512563,
        symbol="ESZ6",
        description="E-mini S&P 500",
        asset_class="FUT",
        quantity=2.0,
        average_cost=450000.0,
        market_price=4500.0,
        market_value=900000.0,
        unrealised_pnl=0.0,
        realised_pnl=0.0,
        currency="USD",
        expiry=expiry,
    )


def test_build_expiries_text_lists_a_future_from_a_healthy_read() -> None:
    """Operator 2026-11-08: "if there is a FUT position then check and message" — any held
    future, however far its expiry."""
    import claudia.panel_app as pa
    from claudia.dashboard_data import DashboardSnapshot

    snapshot = DashboardSnapshot(
        as_of=datetime(2026, 11, 8, 21, 0, tzinfo=UTC), positions=(_future_position(),)
    )
    text = pa._build_expiries_text(snapshot, connected=True)
    assert text.startswith("**Positions with an expiry:**")
    assert "ESZ6" in text and "expires 2099-12-18" in text


def test_build_expiries_text_says_nothing_when_no_position_has_an_expiry() -> None:
    """Operator 2026-11-08: "if no positions then no message" — a healthy read of a book
    with no position that expires adds nothing to the opening message."""
    import claudia.panel_app as pa
    from claudia.dashboard_data import DashboardSnapshot

    snapshot = DashboardSnapshot(as_of=datetime(2026, 11, 8, 21, 0, tzinfo=UTC), positions=())
    assert pa._build_expiries_text(snapshot, connected=True) == ""


def test_build_expiries_text_asks_to_connect_when_ibkr_is_not_connected() -> None:
    """Operator 2026-11-08: "Message should be pls connect to IB" — when the first validated
    read finds IBKR not connected, the part says so and what to do, and names no contract."""
    import claudia.panel_app as pa
    from claudia.dashboard_data import DashboardSnapshot

    snapshot = DashboardSnapshot(
        as_of=datetime(2026, 11, 8, 21, 0, tzinfo=UTC),
        positions=(_future_position(),),
        error="IBKR not usable: The gateway holds no session.",
    )
    text = pa._build_expiries_text(snapshot, connected=False)
    assert "⚠" in text
    assert "IBKR is not connected; connect to IBKR, then restart ClaudIA" in text
    assert "ESZ6" not in text


def test_build_expiries_text_does_not_blame_the_connection_for_a_failed_read() -> None:
    """Connected, but the positions read itself failed: "could not be read", not "connect"."""
    import claudia.panel_app as pa
    from claudia.dashboard_data import DashboardSnapshot

    snapshot = DashboardSnapshot(
        as_of=datetime(2026, 11, 8, 21, 0, tzinfo=UTC),
        positions=(),
        error="IBKR unavailable: HTTP 503",
    )
    text = pa._build_expiries_text(snapshot, connected=True)
    assert "could not be read" in text
    assert "connect to IBKR" not in text


def test_build_expiries_text_warns_rather_than_falls_silent_when_it_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silence means "no position with an expiry", so an unanticipated failure here must
    never return "" — hard rule 2: a failed read is never "nothing"."""
    import claudia.panel_app as pa
    from claudia.dashboard_data import DashboardSnapshot

    def _explode(*_args: object, **_kwargs: object) -> object:
        """Stand in for an unanticipated failure inside the builder."""
        raise RuntimeError("builder exploded")

    monkeypatch.setattr(pa, "build_expiries", _explode)
    snapshot = DashboardSnapshot(
        as_of=datetime(2026, 11, 8, 21, 0, tzinfo=UTC), positions=(_future_position(),)
    )
    text = pa._build_expiries_text(snapshot, connected=True)
    assert text and "⚠" in text
    assert "ESZ6" not in text


def test_build_briefing_text_returns_empty_string_when_rendering_itself_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Hard rule 1 (NEVER BREAK STARTUP) made structural.

    The OUTER handler is the last line of defence: if anything the inner handlers do not
    anticipate raises, the helper returns "" and the session still opens. Patching
    `render_closures` is how we reach that handler — the inner one already absorbs the
    store, which is why a store failure alone does NOT exercise this path.
    """
    import claudia.panel_app as pa

    def _explode(*_args: object, **_kwargs: object) -> str:
        """Stand in for an unanticipated failure inside rendering."""
        raise RuntimeError("render exploded")

    monkeypatch.setattr(pa, "_dashboard_poller", None)
    monkeypatch.setattr(pa, "render_closures", _explode)
    assert pa._build_briefing_text(object()) == ""  # type: ignore[arg-type]


@pytest.mark.asyncio
async def test_send_opening_status_appends_a_present_briefing_as_a_further_part():
    """Finding 4 (final-review cleanup, 2026-09-15): pins `_send_opening_status`'s
    `if briefing_text: parts.append(briefing_text)` guard on its POSITIVE path.

    Every existing briefing-adjacent test here (`test_a_failing_store_degrades...`,
    `test_build_briefing_text_returns_empty_string...`) calls `_build_briefing_text`
    directly and never reaches the wiring in `_send_opening_status` that appends its
    result to the sent message. Both tests that DO exercise `_send_opening_status` for
    real (`test_init_sends_opening_status_and_stamps_trade_context`,
    `test_init_offline_flag_flows_from_gather_to_trade_lines`) predate the briefing and
    never gave it a non-empty return, so the append was untested: removing the `if`
    entirely would add a stray blank `\n\n`-joined part and nothing here would notice.

    Same harness as `test_init_sends_opening_status_and_stamps_trade_context` — init is
    driven for real via `chat.callback`, `gather_session_state`/`build_trade_lines` are
    mocked for deterministic text, and TradingView is already forced offline=False by the
    autouse `tv_connect` fixture. The only addition is patching `_build_briefing_text`
    itself, which is the seam `_send_opening_status` calls through
    `asyncio.to_thread` — nothing here needs a real dashboard poller or market calendar.
    """
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app.gather_session_state",
            new=AsyncMock(return_value=("", False)),
        ),
        patch(
            "claudia.panel_app.build_trade_lines",
            return_value=("trade status line", "TRADE CTX"),
        ),
        patch(
            "claudia.panel_app._build_briefing_text",
            return_value="All tracked exchanges open today.",
        ),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    texts = _message_texts(chat)
    status = [t for t in texts if "trade status line" in t]
    assert len(status) == 1
    # A present briefing is a THIRD \n\n-joined part, after the trade line and the
    # TradingView line — not merged into either, and not dropped.
    assert status[0] == (
        "_trade status line_\n\n_TradingView: connected._\n\nAll tracked exchanges open today."
    )


@pytest.mark.asyncio
async def test_init_hands_the_opening_message_and_the_poller_to_the_positions_task(
    backend_singletons,
):
    """The wiring: after the opening message is sent, init starts the positions task with
    that message and the process-wide poller — and records where the closures line sits."""
    import claudia.panel_app as pa

    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch("claudia.panel_app.gather_session_state", new=AsyncMock(return_value=("", False))),
        patch(
            "claudia.panel_app.build_trade_lines", return_value=("trade status line", "TRADE CTX")
        ),
        patch(
            "claudia.panel_app._build_briefing_text",
            return_value="All tracked exchanges open today.",
        ),
        patch.object(pa, "DashboardPoller") as poller_cls,
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)
        await asyncio.sleep(0)

    backend_singletons.expiries_task.assert_awaited_once()
    opening, poller, session = backend_singletons.expiries_task.await_args.args
    assert poller is poller_cls.return_value
    from ibkr_core_mcp.gateway import get_session

    assert session is get_session()
    assert opening.parts[opening.briefing_index] == "All tracked exchanges open today."
    assert "trade status line" in opening.message.object


@pytest.mark.asyncio
async def test_send_opening_status_omits_an_empty_briefing_without_a_trailing_blank_part():
    """Finding 4's negative path: when `_build_briefing_text` returns "" (no expiries, no
    closures, or the whole builder degraded to its outer catch-all), the message must end
    cleanly after the TradingView line — no trailing `\n\n` and no empty part joined in.
    Same harness as the positive-path test above."""
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.panel_app.ClaudIAAgent") as mock_agent_cls,
        patch(
            "claudia.panel_app.gather_session_state",
            new=AsyncMock(return_value=("", False)),
        ),
        patch(
            "claudia.panel_app.build_trade_lines",
            return_value=("trade status line", "TRADE CTX"),
        ),
        patch("claudia.panel_app._build_briefing_text", return_value=""),
    ):
        _configure_loader(mock_loader_cls)
        mock_agent_cls.return_value.handle_message = AsyncMock()
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("hello", "User", chat), timeout=_CALLBACK_TIMEOUT)

    texts = _message_texts(chat)
    status = [t for t in texts if "trade status line" in t]
    assert len(status) == 1
    assert status[0] == "_trade status line_\n\n_TradingView: connected._"
    assert not status[0].endswith("\n\n")


# ── Gap #6: an absent staleness verdict is not a claim that data is current ───
#
# `get_trade_date_coverage` returns EARLY when the trades table holds no dated rows, and
# that short form omits `stale` altogether. Measured 2026-09-23 against a brand-new
# `SQLiteStore`, which is the literal dict below. `_flex_toolkit` above always sets a
# `stale` key, so the existing double could not produce this shape at all — the test
# fixture was weaker than the dependency, and the defect lived in the space between them.

_EMPTY_STORE_COVERAGE: dict[str, Any] = {
    "oldest": None,
    "newest": None,
    "total_trades": 0,
    "gaps": [],
}


def _flex_toolkit_empty_store() -> MagicMock:
    """A toolkit over a store whose trades table has never been written to."""
    toolkit = _flex_toolkit(stale=False)
    toolkit.store.get_trade_date_coverage.return_value = dict(_EMPTY_STORE_COVERAGE)
    return toolkit


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_an_empty_trades_table_triggers_the_first_ever_sync(caplog):
    """A store with no trades needs a sync more than any other, not less.

    The branch read `not cov.get("stale")`, so an ABSENT verdict was indistinguishable
    from `False`: the first-ever sync was skipped and the log announced
    "data current (newest: None)".
    """
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit_empty_store()
    # Pinned rather than left to the real fingerprint of the fixture's store path —
    # that path not existing would be a filesystem accident standing in for behaviour.
    with (
        caplog.at_level(logging.INFO),
        patch(
            "claudia.panel_app.dataset_fingerprint",
            side_effect=[(0, 0, None), (12, 12, "2026-09-22")],
        ),
    ):
        await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=False)
        await _drain_flex_sync()

    toolkit.execute.assert_called_once_with("sync_flex_trades", {}, actor="host")
    assert not any("data current" in r.message for r in caplog.records), (
        "an empty dataset was described as current"
    )


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_an_empty_store_pulls(caplog):
    """Gap #6's intent under the statement rule: an empty store holds no statement, which is
    the strongest reason to pull, and the log says nothing is held."""
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit_empty_store()
    with caplog.at_level(logging.INFO):
        await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=False)
        await _drain_flex_sync()

    toolkit.execute.assert_any_call("sync_flex_trades", {}, actor="host")
    assert not any("Flex sync skipped" in r.message for r in caplog.records)
    assert any("Flex sync due" in r.message and "nothing" in r.message for r in caplog.records)


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_the_core_staleness_flag_decides_nothing_any_more(caplog):
    """Inverse of the guard that stood here until 2026-09-25 ("an explicit `stale=False`
    keeps its existing behaviour"). That flag accepts a store two trading days old (core
    register F19) and skipped every pull on 2026-09-24; gap #72 replaced it with evidence
    from the store's own pull log, and the flag is not even read."""
    from claudia.panel_app import _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=False)
    with caplog.at_level(logging.INFO):
        await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=False)
        await _drain_flex_sync()
    toolkit.execute.assert_any_call("sync_flex_trades", {}, actor="host")
    toolkit.store.get_trade_date_coverage.assert_not_called()
    assert not any("data current" in r.message for r in caplog.records)


# ── gap #21 (2026-09-25): the session root owns the session id ───────────────────────────


def test_the_session_root_hands_one_session_id_to_the_chat_and_the_chart_pane():
    """The chat factory used to mint the session id privately, so the chart pane — built
    beside it from the same root — could not know which session a Load click belongs to.
    The root mints it now and passes it to both, explicitly: one owner, no lookup by
    callback context (that alternative works and is magic — the record would depend on
    which callback the click fired in)."""
    import uuid

    from claudia.panel_app import _build_session_root

    with (
        patch("claudia.panel_app.apply_session_theme"),
        patch("claudia.panel_app._build_chat_app") as chat_factory,
        patch("claudia.panel_app._action_bar"),
        patch("claudia.panel_app.build_chart_pane") as chart_factory,
        patch("claudia.panel_app.build_dashboard"),
        patch.object(pn.state, "add_periodic_callback"),
        patch.object(pn.state, "onload"),
        patch("claudia.panel_app.pn.Column"),
    ):
        _build_session_root()

    chat_id = chat_factory.call_args.kwargs["session_id"]
    chart_id = chart_factory.call_args.kwargs["session_id"]
    assert chat_id == chart_id
    uuid.UUID(chat_id)  # a real uuid4 string, not a placeholder


def test_session_store_answers_only_for_an_open_session():
    """The click-time accessor: the registered store for an open session, None otherwise."""
    import claudia.panel_app as pa

    store = _make_mock_store()
    with patch.dict(pa._open_sessions, {"open-1": store}, clear=True):
        assert pa.session_store("open-1") is store
        assert pa.session_store("never-opened") is None


def test_running_the_module_as_main_serves_the_canonical_module_not_a_second_copy():
    """`python -m claudia.panel_app` (the launcher's line) executes this file as `__main__`.
    Any later `from claudia.panel_app import …` — the chart pane defers one at click time
    to break an import cycle — then binds a SECOND module object with its own globals: an
    empty session map and a `_toolkit` of None. Found live 2026-09-25 (gap #21): a Load
    click fetched GLD through a toolkit of its own and `session_store` answered None, so no
    row was written. The guard must delegate to the canonical module's `main`, so one set
    of singletons exists whichever way the app is launched.

    Executed rather than read: the module is run under the name `__main__` with the
    canonical `main` replaced; the replacement must be what gets called.
    """
    import runpy

    with patch("claudia.panel_app.main") as canonical_main:
        namespace = runpy.run_module("claudia.panel_app", run_name="__main__", alter_sys=False)
    canonical_main.assert_called_once_with()
    # The copy that just ran defined its own `main`; it must not be the one the guard called.
    assert namespace["main"] is not canonical_main


# ── Gap #77: the opening line follows the startup pull ──────────────────────────────────


class _SentMessage:
    """What `ChatInterface.send` hands back: an object whose `.object` is the text."""

    def __init__(self, text: str) -> None:
        """Hold the text as sent."""
        self.object = text


class _FakeChat:
    """A chat whose `send` returns a message handle, like Panel's, and keeps the texts."""

    def __init__(self) -> None:
        """Start with nothing sent."""
        self.sent: list[_SentMessage] = []

    def send(self, text: str, user: str = "", respond: bool = True) -> _SentMessage:
        """Record the message and return its handle."""
        msg = _SentMessage(text)
        self.sent.append(msg)
        return msg


def _today_1442z() -> datetime:
    """2026-09-26 14:42Z — 10:42 ET, the Saturday start that found the defect."""
    from datetime import UTC, datetime

    return datetime(2026, 9, 26, 14, 42, tzinfo=UTC)


@pytest.mark.asyncio
async def test_the_opening_line_says_a_startup_pull_is_running_when_one_is_due():
    """The Saturday 10:42 start: the store held Thursday's statement, Friday's could exist,
    so a pull is due and starts seconds later. The line must say so instead of reading as
    the final word."""
    from datetime import date

    from claudia.opening_status import PULL_RUNNING_NOTE
    from claudia.panel_app import _send_opening_status

    now = _today_1442z()
    toolkit = _flex_toolkit(stale=False)
    chat = _FakeChat()
    with (
        patch("claudia.panel_app._now_utc", return_value=now),
        patch("claudia.panel_app.statement_through", return_value=date(2026, 9, 24)),
        patch("claudia.panel_app.gather_session_state", new=AsyncMock(return_value=("", False))),
        patch("claudia.panel_app._build_briefing_text", return_value=""),
        patch(
            "claudia.panel_app.build_trade_lines",
            side_effect=lambda t, o, pull_note="": (
                f"dataset line; {pull_note}" if pull_note else "dataset line",
                "CTX",
            ),
        ) as build,
    ):
        _ctx, offline, opening = await _send_opening_status(
            cast(Any, chat), toolkit, tv_offline=True
        )
    assert offline is False
    assert opening.pull is not None and opening.pull.due is True
    build.assert_called_once_with(toolkit, False, pull_note=PULL_RUNNING_NOTE)
    assert chat.sent[0].object.startswith(f"_dataset line; {PULL_RUNNING_NOTE}_")


@pytest.mark.asyncio
async def test_the_opening_line_makes_no_pull_claim_when_none_is_due():
    """Friday's statement already held on a Saturday: no pull runs, so the line says nothing
    about one."""
    from datetime import date

    from claudia.panel_app import _send_opening_status

    now = _today_1442z()
    toolkit = _flex_toolkit(stale=False)
    chat = _FakeChat()
    with (
        patch("claudia.panel_app._now_utc", return_value=now),
        patch("claudia.panel_app.statement_through", return_value=date(2026, 9, 25)),
        patch("claudia.panel_app.gather_session_state", new=AsyncMock(return_value=("", False))),
        patch("claudia.panel_app._build_briefing_text", return_value=""),
        patch("claudia.panel_app.build_trade_lines", return_value=("dataset line", "CTX")) as build,
    ):
        _ctx, _offline, opening = await _send_opening_status(
            cast(Any, chat), toolkit, tv_offline=True
        )
    assert opening.pull is not None and opening.pull.due is False
    build.assert_called_once_with(toolkit, False, pull_note="")
    assert chat.sent[0].object.startswith("_dataset line_")


def test_replace_dataset_line_rewrites_only_that_part_of_the_same_message():
    """The `_settle_intro` shape: the same chat message, its text replaced in place — no new
    chat line, so the routing rule (session events go to the System log) still holds."""
    from claudia.panel_app import OpeningMessage

    msg = _SentMessage("_old dataset line_\n\n_TradingView: connected._\n\nbriefing")
    opening = OpeningMessage(
        message=msg,
        parts=["_old dataset line_", "_TradingView: connected._", "briefing"],
        dataset_index=0,
        pull=None,
    )
    opening.replace_dataset_line("new dataset line")
    assert msg.object == "_new dataset line_\n\n_TradingView: connected._\n\nbriefing"


def _opening_with_a_briefing_line():
    """An opening message as `_send_opening_status` sends it: dataset, TradingView, closures."""
    from claudia.panel_app import OpeningMessage

    parts = ["_dataset_", "_TradingView: connected._", "All tracked exchanges open today."]
    msg = _SentMessage("\n\n".join(parts))
    return msg, OpeningMessage(
        message=msg, parts=parts, dataset_index=0, pull=None, briefing_index=2
    )


def test_add_expiries_inserts_the_positions_part_before_the_closures_line():
    """The positions part lands where the briefing always put it — before the closures line
    — in the same message, its text replaced in place (#77's mechanism, no new chat line)."""
    msg, opening = _opening_with_a_briefing_line()
    opening.add_expiries("**Positions with an expiry:**\n- ESZ6 …")
    assert msg.object == (
        "_dataset_\n\n_TradingView: connected._\n\n**Positions with an expiry:**\n- ESZ6 …"
        "\n\nAll tracked exchanges open today."
    )


def test_add_expiries_with_nothing_to_say_leaves_the_message_untouched():
    """No position with an expiry → no line, and no repaint."""
    msg, opening = _opening_with_a_briefing_line()
    before = msg.object
    opening.add_expiries("")
    assert msg.object == before
    assert len(opening.parts) == 3


def test_add_expiries_without_a_briefing_line_appends_it():
    """When the briefing's closures line was skipped (its builder's catch-all), the positions
    part still lands — at the end — rather than before the TradingView line."""
    from claudia.panel_app import OpeningMessage

    msg = _SentMessage("_dataset_\n\n_TradingView: connected._")
    opening = OpeningMessage(
        message=msg, parts=["_dataset_", "_TradingView: connected._"], dataset_index=0, pull=None
    )
    opening.add_expiries("**Positions with an expiry:**")
    assert msg.object == "_dataset_\n\n_TradingView: connected._\n\n**Positions with an expiry:**"


def test_the_dataset_line_is_still_found_after_the_positions_part_lands():
    """The Flex pull's rewrite (#77) can land after the positions part: it must still
    rewrite the dataset line, not the part that moved."""
    msg, opening = _opening_with_a_briefing_line()
    opening.add_expiries("POSITIONS")
    opening.replace_dataset_line("fresh dataset")
    assert msg.object.split("\n\n") == [
        "_fresh dataset_",
        "_TradingView: connected._",
        "POSITIONS",
        "All tracked exchanges open today.",
    ]


@pytest.mark.asyncio
async def test_the_positions_part_waits_for_the_first_read_of_the_book(backend_singletons):
    """The cause of the 2026-11-08 finding: the briefing read the poller's snapshot before its
    first poll had landed. Now nothing is said until the read completes, then the book read
    decides — and the opening message never waited for it (hard rule 1)."""
    from claudia.dashboard_data import DashboardSnapshot

    read = asyncio.Event()
    snapshot = DashboardSnapshot(
        as_of=datetime(2026, 11, 8, 21, 0, tzinfo=UTC), positions=(_future_position(),)
    )

    class _Poller:
        """`polled()` resolves only once the test says the first poll has landed."""

        async def polled(self):
            """Wait for the first completed poll, then hand back its snapshot."""
            await read.wait()
            return snapshot

    session = MagicMock()
    session.state.return_value.is_live = True
    msg, opening = _opening_with_a_briefing_line()
    before = msg.object
    task = asyncio.create_task(
        backend_singletons.add_expiries_when_read(opening, _Poller(), session)
    )
    await asyncio.sleep(0)
    assert msg.object == before, "something was said before the book was read"
    read.set()
    await asyncio.wait_for(task, timeout=1)
    assert "**Positions with an expiry:**" in msg.object
    assert msg.object.index("ESZ6") < msg.object.index("All tracked exchanges open today.")


@pytest.mark.asyncio
async def test_the_positions_part_asks_to_connect_when_the_session_is_not_live(backend_singletons):
    """The session owner — the one source the status dot and the dashboard ask — decides
    "not connected"; the part then asks to connect rather than reporting a failed read."""
    from claudia.dashboard_data import DashboardSnapshot

    snapshot = DashboardSnapshot(
        as_of=datetime(2026, 11, 8, 21, 0, tzinfo=UTC), positions=(), error="IBKR not usable: down"
    )

    class _Poller:
        """The first validated read has landed: IBKR is down."""

        async def polled(self):
            """Hand back the read at once."""
            return snapshot

    session = MagicMock()
    session.state.return_value.is_live = False
    msg, opening = _opening_with_a_briefing_line()
    await backend_singletons.add_expiries_when_read(opening, _Poller(), session)
    assert "connect to IBKR, then restart ClaudIA" in msg.object
    assert msg.object.index("connect to IBKR") < msg.object.index(
        "All tracked exchanges open today."
    )


def test_the_dataset_line_keeps_its_place_after_an_ibkr_caveat():
    """With an IBKR caveat first, the dataset line is the second part; the index says so."""
    from claudia.panel_app import OpeningMessage

    msg = _SentMessage("caveat\n\n_old_\n\n_TradingView: connected._")
    opening = OpeningMessage(
        message=msg,
        parts=["caveat", "_old_", "_TradingView: connected._"],
        dataset_index=1,
        pull=None,
    )
    opening.replace_dataset_line("new")
    assert msg.object == "caveat\n\n_new_\n\n_TradingView: connected._"


@pytest.mark.asyncio
async def test_after_the_pull_the_opening_line_and_the_model_context_are_refreshed():
    """The two things the 10:42 start left stale, made current from a fresh store read —
    whatever the pull brought: the rebuilt line names the statement held and the pull time,
    so a pull that brought nothing needs no note of its own (gap #79)."""
    from claudia.panel_app import OpeningMessage, _refresh_opening_after_pull

    msg = _SentMessage("_old_\n\n_TradingView: connected._")
    opening = OpeningMessage(
        message=msg, parts=["_old_", "_TradingView: connected._"], dataset_index=0, pull=None
    )
    agent = MagicMock()
    agent._trade_context = "OLD CTX"
    toolkit = MagicMock()
    with patch(
        "claudia.panel_app.build_trade_lines", return_value=("fresh line", "FRESH CTX")
    ) as build:
        await _refresh_opening_after_pull(opening, agent, toolkit, ibkr_offline=False)
    build.assert_called_once_with(toolkit, False)
    assert msg.object.startswith("_fresh line_")
    assert agent._trade_context == "FRESH CTX"


@pytest.mark.asyncio
async def test_a_failed_refresh_never_takes_down_the_session():
    """The refresh runs inside the background sync task: it logs and returns."""
    from claudia.panel_app import OpeningMessage, _refresh_opening_after_pull

    opening = OpeningMessage(
        message=_SentMessage("_old_"), parts=["_old_"], dataset_index=0, pull=None
    )
    with patch("claudia.panel_app.build_trade_lines", side_effect=RuntimeError("store locked")):
        await _refresh_opening_after_pull(opening, MagicMock(), MagicMock(), ibkr_offline=False)


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_the_sync_tells_its_caller_once_the_pull_has_landed():
    """`on_done()` is what lets the caller rewrite the opening line; it runs after every
    pull that landed, whatever it brought."""
    from claudia.panel_app import _maybe_background_flex_sync

    calls: list[None] = []

    async def on_done() -> None:
        """Record the call."""
        calls.append(None)

    toolkit = _flex_toolkit(stale=True)
    with patch(
        "claudia.panel_app.dataset_fingerprint",
        side_effect=[(1377, 1377, "2026-09-25"), (1377, 1377, "2026-09-25")],
    ):
        await _maybe_background_flex_sync(MagicMock(), toolkit, ibkr_offline=False, on_done=on_done)
        await _drain_flex_sync()
    assert calls == [None]


@pytest.mark.real_flex_sync
@pytest.mark.asyncio
async def test_a_decision_taken_before_the_opening_status_is_reused_by_the_sync():
    """The decision is taken once, before the line is sent, and handed to the sync — the
    sync must not read the store a second time and reach a different verdict."""
    from claudia.panel_app import FlexPullDecision, _maybe_background_flex_sync

    toolkit = _flex_toolkit(stale=True)
    with patch("claudia.panel_app.statement_through") as read:
        await _maybe_background_flex_sync(
            MagicMock(),
            toolkit,
            ibkr_offline=False,
            decision=FlexPullDecision(due=False),
        )
    toolkit.execute.assert_not_called()
    read.assert_not_called()


@pytest.mark.asyncio
async def test_the_sent_message_records_where_its_dataset_line_sits_after_a_caveat():
    """With an IBKR caveat leading the message, the dataset line is the second part, and
    the handle must say so — otherwise the refresh after the pull would overwrite the
    caveat and leave the stale dataset line in place (the surviving mutant of 2026-09-26)."""
    from claudia.panel_app import _send_opening_status

    toolkit = _flex_toolkit(stale=False)
    chat = _FakeChat()
    with (
        patch("claudia.panel_app._now_utc", return_value=_today_1442z()),
        patch(
            "claudia.panel_app.gather_session_state",
            new=AsyncMock(return_value=("OFFLINE BLOCK", True)),
        ),
        patch("claudia.panel_app._build_briefing_text", return_value=""),
        patch("claudia.panel_app.build_trade_lines", return_value=("dataset line", "CTX")),
    ):
        _ctx, _offline, opening = await _send_opening_status(
            cast(Any, chat), toolkit, tv_offline=True
        )
    assert opening.dataset_index == 1
    opening.replace_dataset_line("fresh")
    assert chat.sent[0].object.startswith("OFFLINE BLOCK\n\n_fresh_\n\n")


@pytest.mark.asyncio
async def test_a_refused_or_keyless_env_file_is_said_in_the_system_log(monkeypatch):
    """Gap #103: when the core refuses the secrets, or the file holds no key, building the
    agent raises `Setup required: …`, and the existing init-failure path puts that sentence —
    the file and the `chmod 600` fix — in the System log (and, through `_on_user_input`, in
    the chat). No new path: this proves the agent's refusal reaches the operator where
    session events go. Break: the agent building a client with `api_key=None` instead of
    raising — red (init succeeds, nothing is said)."""
    from pathlib import Path

    from ibkr_core_mcp.config import EnvFile

    from claudia import env_file
    from claudia.panel_app import _system_log

    monkeypatch.setattr(
        env_file,
        "_loaded",
        EnvFile(path=Path("/x/.env"), secrets={}, refused="/x/.env is open — chmod 600 /x/.env"),
    )
    mock_toolkit = MagicMock()
    mock_toolkit.tools = []
    mock_store = _make_mock_store()

    with (
        patch.dict(os.environ, _NO_GDRIVE),
        patch("claudia.panel_app._get_toolkit", return_value=mock_toolkit),
        patch("claudia.panel_app._get_store", return_value=mock_store),
        patch("claudia.panel_app.ContextLoader") as mock_loader_cls,
        patch("claudia.panel_app._write_version_snapshot"),
        patch("claudia.agent.AsyncAnthropic"),
        patch("claudia.panel_app.PanelMessageSink"),
        patch(
            "claudia.panel_app._send_opening_status",
            new=AsyncMock(return_value=(None, False, None)),
        ),
    ):
        _configure_loader(mock_loader_cls)
        chat = _build_chat_app()
        await asyncio.wait_for(chat.callback("ping", "User", chat), timeout=_CALLBACK_TIMEOUT)

    entries = _system_log(chat).entries
    assert any("chmod 600 /x/.env" in e for e in entries), entries
