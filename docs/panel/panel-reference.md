# Panel implementation reference

**How ClaudIA uses Panel today.** Living document — updated in place as the code changes.
Every claim below names the function in this repo it describes, or the installed package version;
nothing is stated from memory (CLAUDE.md "API Docs First").

Companion docs in this folder:
- `ui-design-reference.md` — the styling/design surface and the official-source link index.
- The two dated `2026-07-24-*.md` files — point-in-time *research* from the migration
  (chart pane, PineScript/actionable buttons). Not updated in place.

Versions this document describes: **panel 1.9.6**, **bokeh 3.9.2**, Python 3.11.

---

## 1. Serving model

ClaudIA is served by Panel's own first-class Tornado server. There is **no FastAPI, no
uvicorn, and no ASGI wrapper** — the standing "Panel-native, no workarounds" rule
(2026-07-24) means any Panel workaround triggers a stop-and-reflect rather than a patch.

```python
pn.serve(
    _build_session_root,
    port=_PANEL_PORT,
    show=False,
    title="ClaudIA",
    address="127.0.0.1",
    websocket_origin=_WEBSOCKET_ORIGINS,
)
```
— [`main`](../../claudia/panel_app.py)

| Detail | Value | Why it matters |
|---|---|---|
| Port | `CLAUDIA_PANEL_PORT`, default `8001` (`_PANEL_PORT`) | |
| `address` | `127.0.0.1`, loopback only | **The boundary.** Without it Panel binds every interface and ClaudIA, which has no login, is reachable from the local network (found live 2026-07-25, finding H-3). `websocket_origin` does not replace it: it checks only the WebSocket upgrade, not the page request |
| `pn.serve` target | a **callable**, not an object — invoked once per browser session | Module-level singletons stay process-wide; per-session state is built inside the factory |
| `websocket_origin` | **both** `localhost:<port>` and `127.0.0.1:<port>` | Panel's default allowlist is `localhost:<port>` only; reaching the app via `127.0.0.1` without this returns a **403 websocket refusal** (probe-verified) |
| SIGTERM | translated to SIGINT in `main` | Panel installs its own SIGINT handler *inside* `pn.serve`; translating routes launchd/scripts through the same `io_loop.stop()` → serve-returns path |
| Shutdown | final `upload_db` in `main`'s `finally` | The loop is stopped by then, so a synchronous blocking upload is safe ("V5 contract") |

Run with `python -m claudia.panel_app` (or `./start-claudia.sh`, which also starts the IBKR
gateway). Serving behavior was verified by `docs/probes/pnserve_probe.py`.

**`-m` runs the file as `__main__`, a distinct module object from `claudia.panel_app`** (Python's import reference: "they're still considered distinct modules"), so the `if __name__ == "__main__"` guard delegates to the canonical module's `main` rather than calling its own copy. Until 2026-09-25 it did not, and every deferred `from claudia.panel_app import …` — the chart pane's click-time import — bound a second copy with its own empty session map and a `_toolkit` of None, so the pane fetched through a toolkit of its own and could record nothing (gap #21; the test runs the module under the name `__main__` and asserts the canonical `main` is called).

---

## 2. Module map

| Module | Responsibility |
|---|---|
| [`claudia/panel_app.py`](../../claudia/panel_app.py) | `pn.serve` entry, session lifecycle, the reconnect coroutines behind the action bar, screenshot upload, layout root |
| [`claudia/panel_system_log.py`](../../claudia/panel_system_log.py) | System log: collapsed `pn.Card` + read-only `ChatFeed`; `say(text, level)` (2026-09-03) |
| [`claudia/panel_action_bar.py`](../../claudia/panel_action_bar.py) | Action bar: IBKR / TradingView / Drive reconnect buttons lit by `ConnectivityChecker`, + End Session (2026-09-03) |
| [`claudia/panel_sink.py`](../../claudia/panel_sink.py) | `PanelMessageSink` — agent output → `ChatInterface` |
| [`claudia/panel_order_flow.py`](../../claudia/panel_order_flow.py) | Order/cancel/modify proposals → buttons → `order_flow.py` cores |
| [`claudia/panel_chart.py`](../../claudia/panel_chart.py) | External HoloViews candlestick pane |
| [`claudia/panel_pinescript.py`](../../claudia/panel_pinescript.py) | ` ```pine ` copy/inject buttons |
| [`claudia/panel_dashboard.py`](../../claudia/panel_dashboard.py) | Live dashboard: KPI strip and the tabs Chart · Positions · Orders · Fills · P&L; renders a `DashboardSnapshot`, no IBKR and no SQL |
| [`claudia/panel_markdown.py`](../../claudia/panel_markdown.py) | The one place markup panes are built: `safe_markdown`, `safe_text`, `safe_toast`, `escape_markup` |
| [`claudia/panel_theme.py`](../../claudia/panel_theme.py) | Session theme, user label, ClaudIA's avatar |
| [`claudia/message_sink.py`](../../claudia/message_sink.py) | The UI-decoupling protocol — **zero Panel imports** |

`claudia/agent.py` imports **no Panel symbol at all**; see §5. Nor do `dashboard_data.py` and
`dashboard_poller.py`, which the dashboard reads.

---

## 3. Session lifecycle

Three layers, each with a contract that was verified rather than assumed.

### 3.1 Per-session factory

`pn.serve` calls [`_build_session_root()`](../../claudia/panel_app.py) once per browser
session, which calls [`_build_chat_app()`](../../claudia/panel_app.py). Only the chat
surface is built synchronously — everything heavy (GDrive download, `ConversationStore`,
`ContextLoader`, the agent) runs in a background `_init_session()` task.

### 3.2 Input gating

`_init_done = asyncio.Event()`, in [`_build_chat_app`](../../claudia/panel_app.py). The chat callback
`_on_user_input` does `await _init_done.wait()` first, so a message typed during startup **waits for
init instead of racing it or erroring**. The event is set in `_init_session`'s `finally`.

### 3.3 Session destroy — the "V4 contract"

`pn.state.on_session_destroyed(_on_session_destroyed)` is registered in
[`_build_chat_app`](../../claudia/panel_app.py), deliberately **before** the callback wiring and the
init task, so even a session whose init later fails still gets cleaned up.

The hook must respect all four verified
properties:

1. **Sync only** — Panel does not await it.
2. Fires **15–32 s after disconnect**, not immediately.
3. Runs **on the shared event loop** — blocking here freezes *every* live session. It
   schedules `_run_session_cleanup` as a task and returns immediately.
4. **`pn.state.curdoc` is `None`** — so **no UI calls** from this path.

Verified by `docs/probes/probe_d7_server_fixed.py`.

### 3.4 Task reference-keeping

`_cleanup_tasks` / `_background_tasks` ([`panel_app.py`](../../claudia/panel_app.py))
and `_session["init_task"]` hold strong references, because the event loop only weak-refs
tasks (ruff RUF006). Dropping the reference can garbage-collect a live cleanup mid-flight.

### 3.5 `_init_lock` — a data-integrity lock, not a performance one

The GDrive DB download **must** complete before `ConversationStore` first opens the DB file.
`asyncio.to_thread` opens a yield window that the old synchronous Chainlit path did not have:
without the lock, session B could see `_gdrive_sync` already set, skip the wait, and open
sqlite on the file the download thread is about to atomically replace — B would hold the
**unlinked inode and silently lose its writes**. The lock serializes
check + download + first-store-open. Full rationale in
[`_init_session`](../../claudia/panel_app.py) and at `_init_lock`.

### 3.6 Cleanup

[`_run_session_cleanup`](../../claudia/panel_app.py) stops the doc watcher, closes the
session in the store, generates the session report and uploads `claudia.db` — the last two via
`asyncio.to_thread` — and returns a one-line status string. **No UI calls** (it serves the
destroy path as well as the End Session button).

### 3.7 Process-wide services are started by the first session — a known limit (gap #106, parked)

The gateway session, the connectivity checker, the execution listener and the dashboard poller
are one per process, constructed and started inside whichever session initialises first
(`_init_session`). Each runs as an `asyncio` task, and a task copies the context it is created
in — so it carries **that session's document as Panel's current one** (`pn.state.curdoc`, a
context variable) for its whole life. Measured 2026-11-06, live and on a two-tab scratch app:

- **When that first session is destroyed, a delivery that builds a Panel object fails.**
  `chat.send` enters Panel's `hold()`, which schedules on `state.curdoc`; on a destroyed
  document Bokeh raises `'DocumentCallbackManager' object has no attribute '_change_callbacks'`.
  Two real fills went unannounced that way: the listener logs a raising subscriber and carries
  on, so nothing reached the chat, the System log or the store.
- **How a first session comes to die early.** At 16 starts in the store's history two sessions
  began within seconds of each other and the first ended 19–31 s later with no message — §3.3's
  destroy delay for an abandoned page. On 2026-11-06 ClaudIA had been restarted 30 s after a
  stop with its page left open (the page retries its connection for about a minute,
  `pn.config.reconnect`), and a fresh load followed two seconds later. That fits the
  timestamps; the two-session sequence was not reproduced on the scratch app.
- **What cures it, measured with the task left as it is:** the session's subscriber states its
  own document first — `pn.state.curdoc = doc`, Panel's documented setter — and both the chat
  message and the toast arrive. Bokeh's `doc.add_next_tick_callback` does **not** cure it (the
  callback inherits the same context), and a task created with an empty context delivers chat
  messages but loses toasts (`pn.state.notifications` is `None` with no current document). A
  bare `bokeh.document.Document` does not reproduce the failure: a test needs a served document.
- **Not built — parked by the operator (2026-11-06).** Since fills were first recorded
  (2026-10-02) those two were the only executions made while ClaudIA was open, and an
  unannounced fill is still on the Fills and Positions tabs. **The running rule instead: close
  ClaudIA's page before restarting it, and open one fresh tab after.**

Panel's own guidance on work that outlives a session is "Schedule Global Tasks": such tasks are
a different thing from per-session callbacks and "must not be declared in the application code
itself" (https://panel.holoviz.org/how_to/callbacks/schedule.html, scraped 2026-11-06).
Evidence: `docs/plans/probes/2026-11-06-fill-delivery-session-context/` (local-only).

---

## 4. Layout tree

The complete UI structure, verbatim from
[`_build_session_root`](../../claudia/panel_app.py):

```
pn.Column(                                   sizing_mode="stretch_both"
├── dashboard.kpi_strip                      ← KPI tiles + staleness line (2026-08-04)
└── pn.Row(                                  sizing_mode="stretch_both"
    ├── pn.Column(                           sizing_mode="stretch_both"
    │   ├── pn.chat.ChatInterface            ← the conversation (stretch_both: feed scrolls inside)
    │   ├── SystemLog.card                   ← pn.Card, collapsed: session-level events (2026-09-03)
    │   ├── FileInput                        ← screenshot upload
    │   └── ActionBar.row                    ← [IBKR] [TradingView] [Drive] [End Session]
    └── dashboard.tabs                       ← Tabs( Chart · Positions · Orders · Fills · P&L )
)
```

*(The tree above was a bare `pn.Row(Column(dots-row, chat), chart)` from 2026-07-24 until the
dashboard of 2026-08-04 and the 2026-09-03 restructure; the two dated notes are what changed.)*

**There is no template, no sidebar, no header, and no modal.** Split ratio and
side-by-side-vs-tabs are explicitly deferred restyle decisions. See `ui-design-reference.md`.

---

## 5. The MessageSink seam

The safety-critical agent loop — streaming, tool routing, the hardcoded safety block, the
`propose_*` tool handlers — knows nothing about Panel.

[`claudia/message_sink.py`](../../claudia/message_sink.py) is a pure `typing.Protocol` module
with **zero Panel imports**, defining `ToolStepHandle` (mutable `input`/`output` +
`__aenter__`/`__aexit__`) and `MessageSink` (nine methods, measured 2026-12-15 with
`grep -cE '^    (async )?def ' claudia/message_sink.py` minus `ToolStepHandle`'s:
`send_message`, `tool_step`, `send_incomplete_response_warning`, `send_system_note`,
`send_order_proposal`, `send_cancel_proposal`, `send_modify_proposal`,
`send_bracket_proposal`, `send_attach_proposal`).

`send_incomplete_response_warning` replaced `send_max_tokens_warning` on 2026-09-14: it
carries the text rather than implying it, because it now covers every `stop_reason` that
ends a turn early, not just the output cap (gap #16).

`claudia/agent.py` imports it **only under `TYPE_CHECKING`**, takes it as a
constructor parameter, and touches it at ten call sites (`grep -c 'self\._sink\.' claudia/agent.py`, measured
2026-12-15). Swapping UI frameworks means writing one new sink.

[`PanelMessageSink`](../../claudia/panel_sink.py) **duck-types** the protocol (no explicit
inheritance). Notable behavior:

- `send_message` sends as `user="ClaudIA"`, then auto-detects ` ```pine ` blocks and renders
  Copy/Inject buttons. Detection lives in
  the **sink** path specifically so `agent.py` stays untouched.
- `tool_step` constructs a real `pn.chat.ChatStep` — Panel's equivalent of Chainlit's
  `cl.Step` — and sends it as a chat message.
- [`_PanelToolStepHandle`](../../claudia/panel_sink.py) translates protocol
  attribute-sets into `ChatStep.stream()` calls. Consecutive string `.stream()` calls
  concatenate with no separator, so it supplies its own `"\n\n"`.
- It **deliberately leaves `failed_title` unset** — setting it suppresses the error text
  `ChatStep` adds on its own, because `__exit__` adds it only when `failed_title` is `None`.
  Leaving it unset yields a correct auto-title *and* the real error text. **Since Panel 1.9.6
  that text is a plain-text `Alert` pane of its own**; before, it was streamed unescaped into
  the last Markdown pane, so markup in an exception ran in the browser (measured 2026-12-15).
  Held by `test_a_failing_tool_steps_exception_is_not_markup`.
- The five proposal methods use **deferred imports** of `claudia.panel_order_flow` to avoid a
  `panel_app ↔ panel_sink` import cycle.

Wiring: `panel_app.py` constructs the sink with `tv_bridge_getter=lambda: _tv_bridge`, which
reads the live module global **at click time**, so a TradingView instance launched *after* a
` ```pine ` message rendered is still picked up ([`PanelMessageSink.__init__`](../../claudia/panel_sink.py)).

---

## 6. Widget idioms & gotchas

Read this section before touching any Panel code here. Each item cost real debugging time.

### `label=` / `color=`, never `name=` / `button_type=`
`Widget.name` raises `PendingDeprecationWarning` on Panel 1.9.6 (probe-verified), which would
break the test suite's 1-warning gate. `label=` is the supported replacement. Applies to
`Button`, `BooleanStatus` (retired 2026-09-03), `TextInput`, `Select`.

Three details from the 1.9.0 release notes + a 2026-07-31 probe of the installed package:
`label`, `color` and `variant` are the **canonical** parameters and `name`, `button_type`,
`button_style` the aliases (not the other way round); the warning names its removal
target — *"deprecated and will be removed in version 2.0"*; and it fires **only for
constructor keywords**. `pn.widgets.Button(name="x")` warns, `btn.name = "x"` after
construction is silent, so the warning gate cannot catch the assignment form.
In use: [`panel_action_bar.py`](../../claudia/panel_action_bar.py), [`build_chart_pane`](../../claudia/panel_chart.py)

### Disable-first async click handlers
Every button disables **before** the `await`, not in a `finally`. Re-enabling differs by risk:

| Module | Re-enables on failure? | Why |
|---|---|---|
| `panel_order_flow.py` | **No** | Safety-critical — one live order. [`render_order_proposal`](../../claudia/panel_order_flow.py) |
| `panel_pinescript.py` | **Yes** | Inject is idempotent (it just sets editor source); the commonest failure is "TV not launched yet", recoverable on the same button. [`_render_pine_block`](../../claudia/panel_pinescript.py) |

### Periodic callbacks: `start=False` + `onload`
```python
cb = pn.state.add_periodic_callback(_refresh, period=5000, start=False)
pn.state.onload(cb.start)
```
Starting at build time registers the callback doc-side before the `ServerSession` exists; the
held `SessionCallbackAdded` event is then replayed at unhold on top of the session-init sweep
— a double delivery raising a per-session bokeh `ValueError: A callback of the same type has
already been added with this ID`. Deferring the start to `onload` delivers it exactly once and
still registers in `pn.state._periodic[curdoc]`, preserving session auto-cleanup.
[`_build_session_root`](../../claudia/panel_app.py)

### Thread → session delivery
The watchdog doc-change alert fires in a plain OS thread. The verified bridge is
`loop.call_soon_threadsafe(partial(syslog.say, ...))`, guarded by `except RuntimeError` for a
closed loop. [`_on_doc_change`](../../claudia/panel_app.py); probe
`docs/probes/d4_probe.py`. A process-wide *task* is a different case from this OS thread: it
inherits the document of the session that created it (§3.7).

### File upload: standalone `FileInput`, not `ChatInterface(widgets=[...])`
`ChatInterface`'s native file tab **unpacks its upload wrapper before the callback sees it** —
mime type and filename are lost and a bare `BytesIO` is delivered. Screenshots therefore use a
standalone `pn.widgets.FileInput(accept="image/*")` plus a `param.watch` watcher, whose public
`value`/`mime_type`/`filename` params carry full metadata. `accept=` is a client-side hint
only; the watcher re-checks the mime type server-side. Metadata is snapshotted at watcher entry
*before* the init await, so a second upload can't cross-wire its mime type onto the first one's
bytes. Resetting needs **both** `file_input.clear()` (client) and
`param.update(value=None, mime_type=None, filename=None)` (server).
[`_on_file_upload`](../../claudia/panel_app.py)

The widget is handed to the layout root via a plain attribute `chat._claudia_file_input`, read
back through the typed accessor [`_screenshot_file_input`](../../claudia/panel_app.py) so
the single `type: ignore` lives in one place.

### `js_on_click` args are injection-safe
```python
copy_btn.js_on_click(args={"code": code}, code="navigator.clipboard.writeText(code)")
```
Bokeh serializes `code` into a JS variable of the same name — it is **not** concatenated into
the JS string, so arbitrary PineScript source cannot break out.
[`_render_pine_block`](../../claudia/panel_pinescript.py)

This is also the only real client-side clipboard write in the app, and the concrete
Panel-over-Chainlit win from the migration.

### Blocking work always via `asyncio.to_thread`
Drive calls, IBKR calls, sqlite-heavy work. The destroy-hook rationale generalizes: blocking
the shared loop freezes every live session.

---

## 7. Status lights (the action bar's buttons — dots until 2026-09-03)

`panel_action_bar.ActionBar` builds one `pn.widgets.Button` per service, keyed exactly like
`ConnectivityChecker.get_status()` (`SERVICE_LABELS`; the two key sets are pinned against each
other in `tests/test_panel_action_bar.py`). `ActionBar.repaint` maps:

| `ServiceStatus` | `color` | Appearance | Click |
|---|---|---|---|
| `OK` | `"success"` | green | reconnect anyway — for IBKR the pre-flight answers "already authenticated" and nothing opens |
| `ERROR` | `"danger"` | red | reconnect |
| `UNKNOWN` | `"default"` | white with a border — not configured / not checked yet, **not** an error | IBKR and TradingView: reconnect; Drive: **disabled**, tooltip says to set `GOOGLE_DRIVE_FOLDER_ID` |

`UNKNOWN` for Drive is published by the checker only when nothing is configured
(`ConnectivityChecker.gdrive_configured`, 2026-09-04 — before that Drive was never
`UNKNOWN` after the first poll). After End Session `repaint` is a no-op (`_ended`).

End Session is `"default"` too. Not `"light"`: Bokeh's `.bk-btn-light` rule ends in
`border-color: transparent` (bokeh.js, verified 2026-09-04), so on the white page a `light`
button is indistinguishable from loose text — the user's first remark on the live bar.

The reconnect coroutines are injected from `panel_app._build_action_bar`; the bar itself imports
neither IBKR nor `panel_app`. Disable-first + `loading` while a reconnect runs, always
re-enabled in `finally`, and `repaint` leaves a busy button alone.

**Two different intervals — do not conflate them:**

- The **UI** re-reads the checker's cached status every **5 s**
  (`add_periodic_callback(..., period=5000)`, [`_build_session_root`](../../claudia/panel_app.py)).
- The **checker** polls the actual services every **60 s**
  (`POLL_INTERVAL = 60`, [`status.py`](../../claudia/status.py)) — that interval is set
  by IBKR's `/tickle` keepalive requirement, not by the UI.

Alerts are separate from the lights: `ConnectivityChecker` pushes pre-formatted text to an
async subscriber (`_make_alert_subscriber`) that writes the **System log** as a `warning`
(entry + toast) — since 2026-09-03 no longer the chat. A direct feed send is safe because the
checker's poll task runs on the same process-wide loop as the session.

---

## 8. Action buttons → the action bar (2026-09-03)

Until 2026-09-03 the buttons were sent as one `pn.Row` inside a "System" chat message
(`_send_action_buttons`), and "Start IBKR Gateway" / "Launch TradingView" existed only when the
service was offline at init. Now `ActionBar.row` sits at the bottom of the chat column, the
three service buttons **always** exist, and state lives in their colour (§7). End Session is
the fourth button (`default` since 2026-09-04, §7), unchanged in behaviour. The per-service reconnect logic is
unchanged too — the handlers moved verbatim into `panel_app._build_action_bar` with their
progress lines redirected from `chat.send` to `SystemLog.say`.

The System log itself (`panel_system_log.SystemLog`) is a collapsed `pn.Card` under the input
holding a read-only `pn.chat.ChatFeed` (`height=240`, so it scrolls inside the card and the
pinned layout holds). The routing rule for what goes there and what stays in the chat:
`ui-customisation-reference.md` §2.6.

Original table, for the record:

| Button | Shown when | `color` |
|---|---|---|
| End Session | always | `light` (borderless — replaced by `default` on 2026-09-04) |
| Start IBKR Gateway | IBKR offline | `primary` |
| Launch TradingView | TradingView offline | `warning` |

All three streamed progress messages, drove blocking work through `asyncio.to_thread`, and
force-refreshed the connectivity checker afterwards — all still true of the action bar's
reconnects, whose progress now goes to the System log. The TradingView reconnect rebuilds the
bridge under `_tv_bridge_lock` and re-wires the checker and the agent's tool merge, and since
2026-09-04 quits a portless TradingView and relaunches it with the port first.

---

## 9. Chart pane

Self-contained and **decoupled from the conversation** — driven by its own Load button.
**Two presentation gaps are open and researched, not built** (gaps #76 continuous candles,
#75 the volume row — colour by candle, same axis, human numbers, taller): the mechanisms the
libraries guarantee, quoted and executed, are in
[`2026-09-25-chart-axis-ticks-volume-research.md`](2026-09-25-chart-axis-ticks-volume-research.md).

- **HoloViews/hvplot, not hand-built Bokeh glyphs** (superseded 2026-08-03 — see
  `data-surfaces-reference.md` D1). `build_chart_object`
  ([`panel_chart.py`](../../claudia/panel_chart.py)) makes two separate
  hvplot calls on a **plotting frame** whose x is the bar sequence (gap #76, 2026-09-25:
  `_plot_frame` numbers the bars 0…n−1 and carries the date as text; `_date_ticks` labels
  the first bar of each month, or of each day for intraday bars, with that bar's own date,
  at most eight, thinned never interpolated) — `frame.hvplot.ohlc(x="bar", xticks=…,
  hover_cols=["date"], …)` for the price row (wick `Segments` + body `Rectangles`; the
  20-period SMA `Curve` once overlaid on it was removed 2026-09-23) and
  `hv.Bars(frame, kdims=["bar"], vdims=["volume", "colour", "date"]).opts(color="colour",
  yformatter=NumeralTickFormatter("0.0a"), …)` for the volume row below (gap #75: each bar
  wears its own candle's colour from one rule computed in `_plot_frame` — hvplot's
  `open > close` → negative — and the axis reads `1.2m` / `450.0k` on three ticks), on the
  **same** `bar` key so both rows share one numeric `Range1d` — combined into one `holoviews.Layout`
  via `(price + volume).cols(1)` and rendered by `pn.pane.HoloViews` (not `pn.pane.Bokeh`).
  Weekends, holidays and overnights are therefore nothing on the axis, not empty stretches.
  The hover's date is read from the wick renderer the tool is bound to (the body Quad's
  source holds geometry only — measured 2026-09-25). Research behind the shape:
  [`2026-09-25-chart-axis-ticks-volume-research.md`](2026-09-25-chart-axis-ticks-volume-research.md).
- **Candle/bar width is derived by hvplot itself**, not computed by this module: both
  `.ohlc()` and `.bar()` scale their default width by `np.min(np.diff(x))` — the data's own
  **minimum** bar spacing — which on the bar-sequence axis is a constant one bar, so every
  body is `bar_width=0.7` of a bar at every bar size (until gap #76 this was 0.7 × the
  minimum clock gap, so 1h/30m candles were narrower than daily ones). Either way they
  cannot smear the way the old hand-built `p.vbar` recipe did before the fix in commit
  `a51b454` (some docs cited that fix as `794d7c0`; that hash is not a commit in this
  repository). `bar_width=0.7` (`_BODY_WIDTH_FRACTION`) is passed to both rows since gap #75
  (2026-09-25), so a volume bar is exactly as wide as the body above it.
- **Colors**: `UP_COLOR` / `DOWN_COLOR`, imported from
  [`claudia/palette.py`](../../claudia/palette.py) since 2026-09-23 (they were
  `_UP_COLOR` / `_DOWN_COLOR`, declared in this module, until then). They are passed to
  `.ohlc()` as `pos_color`/`neg_color` and only reach the candle **bodies** (`Rectangles`) —
  the wicks (`Segments`) render at hvplot's own default black regardless (verified
  2026-08-03 by inspecting the rendered glyphs' style). There is no wick-color constant in
  this module; the old `_WICK_COLOR = "#666"` was deleted along with the hand-built recipe,
  not renamed.
  ⚠ **The sentence that used to end this bullet — "these two are still the only hardcoded
  hex colors anywhere in `claudia/` (grepped 2026-08-03)" — was false when written**:
  `panel_dashboard.py` declared its own copies of both, plus `#8a8a8a`. That is precisely
  what let a green candle and a green number agree only by coincidence. Re-grepped
  2026-09-23 and now true by construction: every hex lives in `palette.py`, and
  `tests/test_palette.py` walks the package and fails if one is declared anywhere else.
- ⚠ **`.ohlc()` binds the OHLC columns by POSITION, not by name.** `converter.py` does
  `o, h, l, c = [col for col in data.columns if col != x][:4]` when `y is None`. Measured
  2026-08-03: move `volume` ahead of `open` in the frame and it silently charts
  **volume-vs-low with every candle red**, raising nothing. `build_chart_object` therefore
  passes `y=["open", "high", "low", "close"]` explicitly, and a test
  (`test_build_chart_object_is_column_order_independent`) pins it. **Do not delete that
  argument as redundant**: the hvPlot reference's `y` parameter line reads as a name-based
  guarantee (*"Field names of the OHLC fields. Default is `["open","high","low","close"]`"*),
  and only its surrounding prose states the positional rule — the isolated line is what a
  reader checks.
- **What the bars are** (gap #65, 2026-11-24): the title and the status line carry exchange and
  currency, the bar, the period, the hours and the listing's name, from the manifest row the cache
  recorded with the bars (`toolkit._cache.entry`); what the row does not say reads `not recorded`
  or `unknown`, never blank. The name is last because Bokeh cuts a title at the figure's edge
  without a sign. The pane is regular hours, said on every cache call and on the fetch,
  because the hours are part of the core's cache key since 2.2.0.
- **Data**: cache-first via `toolkit._cache.check/load` (parquet, `DatetimeIndex`, lowercase
  columns), fetching from IBKR on a miss — through `tool_record.record_and_execute`, never
  `toolkit.execute` directly (gap #21, 2026-09-25): the Load click leaves a `tool` row stamped
  `ui_button` under the session before the cache is read back, the pane having received its
  `session_id` from `_build_session_root` and resolving the store at click time via
  `panel_app.session_store`; `tests/security/test_out_of_loop_tool_calls.py` forbids the direct
  call package-wide. The tool returns `tuple[str, None]` — a text result and a legacy
  always-`None` slot — **not** bars, hence the direct cache read.
  That text is load-bearing on the failure path (below), so do not discard it.
- **Failure messaging** (rebuilt 2026-08-03 after the live run, `ba6c83e`): a failed load
  quotes the fetch's own words — `✕ Could not load ZZQQXX — fetch reported: Could not resolve
  conid for ZZQQXX (as STK). Is IBKR connected? Still showing AAPL 1d (6m).` Two deliberate
  choices there. It **attributes** rather than asserts a root cause, so the pathological
  "fetch reported success yet the load still failed" case stays visible. And it **names the
  chart still on screen**, because a failed load deliberately leaves the previous chart up —
  losing a chart to a typo is worse — which otherwise leaves the title and the symbol box
  disagreeing with nothing to reconcile them.
- **A 1-row frame is refused, not drawn.** hvplot sizes candles from `np.min(np.diff(x))`;
  one row makes `np.diff` empty and numpy raises. `build_chart_object` converts that into
  `ValueError("Cannot chart a single bar - need at least 2 bars.")` so the status line shows
  something actionable instead of numpy internals. 0 rows and 2 rows are both fine.
- **Refresh** by reassigning `chart.object`; the Load button sets `loading = True` first and
  always clears it in `finally`.
- **STK only.**

### Why min-spacing beats median — a live production case, not a theoretical one

The deleted `_body_width_ms` used **median** spacing; hvplot uses **min**. Review treated the
difference as a corner case. The 2026-08-03 live run found it occurring for real **[P]**.

IBKR answers a bar size it does not know with one of its own. Asking for `6m` at `30m` — not a
size IBKR offers, see the note under the matrix — returned 267 bars whose gaps were nothing
like 30 minutes — measured histogram: 150min ×102, 1290min ×80, 90min ×21, 240min ×21. So
`min = 90min` while `median = 240min`:

```
deleted _body_width_ms:  0.7 × median(240min)  = 168min body
actual minimum gap between bars                =  90min
                                    168 > 90  →  overlapping candles
```

The old helper would have smeared a chart the pane could load then, and every `1h` chart in the
matrix below makes the same case today. hvplot's min-based width gives
a 0.700 ratio with no overlap at every timeframe tested (1d, 6m/30m, 1m/30m). Two corollaries
worth keeping: **min is strictly safer than median** here, because `min ≤ every gap` makes
overlap arithmetically unreachable; and the risk it *does* carry is the opposite one — a
single anomalously *small* gap shrinks every body (a duplicate timestamp gives width 0).
`ibkr_core_mcp` sorts and de-duplicates its bars, so that is guarded upstream rather than here.

### The full matrix — measured, and it changes two conclusions

All fifteen `period × bar` combinations the UI offered then, swept against a live gateway
2026-08-03 **[P]**:

| period | bar | bars | min gap | median gap | median rule |
|---|---|---|---|---|---|
| 1m | 1d | 20 | 1440m | 1440m | ok |
| 1m | 1h | 147 | 30m | 60m | **would smear** |
| 1m | 30m | 273 | 30m | 30m | ok |
| 3m | 1h | 427 | 30m | 60m | **would smear** |
| 3m | 30m | 244 | 30m | 120m | **would smear (2.80×)** |
| 6m | 1h | 861 | 30m | 60m | **would smear** |
| 6m | 30m | 267 | 90m | 240m | **would smear (1.87×)** |
| 1y | 1h | 1408 | 30m | 60m | **would smear** |
| 2y | 1h | 3000 | 30m | 60m | **would smear** |
| 1y/2y | 30m | 250 / 499 | 1440m | 1440m | ok — *because it is daily data* |

**1. The median rule fails on 7 of 15, not on one edge case.** Every `1h` request smears
(5/5) — a "1h" series has a 30-minute *minimum* gap from the half-hour bar at the RTH open,
so `0.7 × median(60m) = 42m` overflows a 30m slot by 1.40×. `3m/30m` is the worst at 2.80×.
hvplot's min-based width measured **exactly 0.7000 on all fifteen**, zero overlaps, no spread.

**2. `1y/30m` and `2y/30m` do not return 30-minute bars — they return daily ones.** Verified
byte-identical index and close values to the same period at `1d`, on AAPL and TSLA. Neither
IBKR nor `ibkr_core_mcp` discloses it: the fetch summary reads *"Fetched TSLA **30M** (1y)
from IBKR: 250 bars"*. Until 2026-08-03 the chart repeated the claim in its title.

**Read again 2026-12-02:** `30m` is not a size IBKR offers — its table spells 30-minute bars
`30min`, and `m` is a month (`1m`). The `30m` rows above are what IBKR chose to return for it:
30-minute bars at `1m`, coarser at `3m` and `6m`, daily at `1y` and `2y`. They do not show how
IBKR read `30m`. Core 2.2.0 refuses `30m` before any request (`client._bar_problem`), and the
menu offers `1d` and `1h` only, held by
`test_every_bar_the_menu_offers_is_a_size_the_core_accepts`. A paged load at `30min` has not
been measured.

`_infer_bar_label` ([`panel_chart.py`](../../claudia/panel_chart.py)) now derives the bar size
from the frame's own **median** spacing and the pane titles what the data actually is — here as
on 2026-08-03, when the menu still offered `30m`:

```
AAPL 1d (1y) — requested 30m
Loaded 250 bars for AAPL. ⚠ IBKR returned 1d bars, not the 30m requested.
```

Median and not min here for the same reason the *width* wants min and not median: an hourly
series' 30-minute opening gap would make a min-based rule call all five `1h` combinations
"30m" and fire a false alarm on correct data. Non-standard spacings report as `~2h` so they
cannot be mistaken for a selectable bar.

See `ui-design-reference.md` §7 for why the color choice matters.

---

## 10. Testing Panel without a browser

**None of these starts a server or a browser.** The table below is a map of file to what it
covers — which is durable — and it deliberately carries **no test counts**, which are not.

To count, run the command; never trust a number written here:

```bash
for f in tests/test_panel*.py tests/test_palette.py; do
  echo "$f $(pytest "$f" --collect-only -q | tail -1)"
done
```

Measured that way on 2026-09-23: **418 across these ten files.** ⚠ The sentence this
replaced read *"123 tests across five files"* while the table under it listed **seven**
files summing to **139** — it contradicted itself on the day it was written (2026-08-03),
it omitted `test_panel_dashboard.py` entirely (today the largest of them at 170), and by
2026-09-23 every individual figure had rotted too. It even carried its own disclaimer,
*"re-count rather than trust this table"*, which is an admission that the numbers were
not worth their place. A count written into prose is a fact with an expiry date and no
way to notice it has passed; the command has neither problem. This is Known Gaps #43.

| File | Covers |
|---|---|
| `tests/test_panel_app.py` | Factory/callback wiring, Drive-DB-before-store ordering, init failure paths, doc versioning, opening status, watchdog alert delivery, singleton lifecycle, cleanup + destroy hook, the reconnect coroutines, Flex sync, System-log routing (incl. the source-scan guard), left-column composition, screenshot upload |
| `tests/test_panel_dashboard.py` | The largest of these, in three groups. **Safety regression guards:** every `Tabulator` stays `disabled=True` with no click/edit handler bound, asserted over all of them rather than over a fixed one (Hard Rule 1). **Honesty guards:** stale data reads as stale, the ledger figure and the Flex-derived windows stay labelled apart, a window's realised total and its round-trip counts come from the same window, every money figure carries an ISO code and never a bare `$`. **Rendering:** KPI tiles, the five tabs, the realised chart's bars (colour, width, place, one per week on the YTD view), the reconciliation line |
| `tests/test_panel_system_log.py` | Card state and count, toast levels, colour mapping (2026-09-03 module, headless) |
| `tests/test_panel_action_bar.py` | Button colour mapping, disable-first, error re-enable, busy-guard on repaint (2026-09-03 module, headless) |
| `tests/test_panel_pinescript.py` | Block-extraction edge cases, per-block closure correctness, `js_on_click` args, inject success/failure classification |
| `tests/test_panel_chart.py` | Pane composition, `_on_load` cache/fetch/error/spinner paths and failure messaging, `build_chart_object` HoloViews assembly (wicks/bodies/volume, no indicator overlay, width scaling, column-order independence, 1-row refusal) |
| `tests/test_panel_theme.py` | Phase 1 of the UI customisation track: session theme resolution (`CLAUDIA_THEME` plus the `?theme=` per-tab override), the user display name, ClaudIA's avatar |
| `tests/test_panel_sink.py` | Message routing, pine detection, `ChatStep` streaming + failure, proposal delegation |
| `tests/test_panel_order_flow.py` | Each proposal type, with every button **found by its label and clicked**: the agreed labels and colours; each click reaches exactly its own IBKR write or none (a dismissal does not even build a client); dismiss-then-confirm dispatches nothing; the naming/colour rules checked as a class, derived from what each click does; the card text names the button that exists. Mutation-checked 2026-09-24: swapped handlers, a retired label, a changed colour and a skipped one-shot each turn it red |
| `tests/test_palette.py` | The shared market palette, and the structural rule that keeps it single-source: walks every module under `claudia/` and fails if a palette hex is declared outside `palette.py` |

**The idiom that makes this possible** —
[`tests/conftest.py`](../../tests/conftest.py):

- `_find_buttons(chat)` walks chat messages for `pn.widgets.Button` objects.
- `_get_click_callback(button)` reads `button.param.watchers["clicks"]["value"]` and filters on
  `onlychanged is False`. Verified against panel 1.9.3 and again on 1.9.6: `Button.on_click(cb)` is
  implemented as `self.param.watch(cb, 'clicks', onlychanged=False)` and **there is no
  `_on_click` attribute**. Panel's internal sync watchers are always `onlychanged=True`, so
  that flag reliably isolates the production callback. Calling `.fn` and awaiting it exercises
  exactly what a real click would.

Three autouse fixtures in `test_panel_app.py` prevent tests from building a real
`ConnectivityChecker`/`ExecutionListener` or hitting Flex/TradingView, with
`@pytest.mark.real_flex_sync` / `real_tv_connect` escape hatches registered in
`pyproject.toml`.

### Asserting on a HoloViews chart

The chart moved from `pn.pane.Bokeh` to `pn.pane.HoloViews` on 2026-08-03, and that
**improved** the assertion surface rather than complicating it. `pane.object` is now the
declarative `holoviews.Layout`, so tests read the data being drawn instead of poking glyph
renderers:

```python
[type(e).__name__ for e in pane.object]        # ['Overlay', 'Bars']
_price(obj).Rectangles.I.data                  # candle count, lbound/ubound per body
sorted(type(e).__name__ for e in _price(obj))  # ['Rectangles', 'Segments'] — no overlay
hv.Store.lookup_options("bokeh", rects, "style").kwargs["color"].apply(rects)
                                               # per-row ['#26a69a', …, '#ef5350']
```

Seven traps this file hit, all worth knowing before writing such a test **[P]**:

- ⚠ **`hasattr` cannot distinguish an `Overlay` from a `Layout`.** HoloViews' dynamic
  attribute access answers `hasattr(overlay, "Overlay")` with **`True`** and returns an
  *empty* `:Overlay`, so a `hasattr`-based helper silently resolves to an element with no
  data. Dispatch on `isinstance(obj, hv.Layout)`. The symptom is `AssertionError` /
  `KeyError: 'ubound'` / `KeyError: 'color'`, never something that names the real cause.
- ⚠ **Bokeh's `Model.select()` returns a generator**, annotated `Iterable[Model]` — `len()`
  on it raises `TypeError: object of type 'generator' has no len()`. Wrap in `list(...)`.

- ⚠ **`hv.Area` SUBCLASSES `hv.Curve`**, so `isinstance(element, hv.Curve)` selects the
  filled **area** first when an overlay holds both (measured 2026-09-23 — it cost a green
  test that was reading the wrong element). Use `type(element) is hv.Curve` when an overlay
  contains an `Area * Curve`, which the realised-P&L chart does.
- ⚠ **hvPlot RE-SORTS your rows: `sort_date=True` is the default.** `.line()` / `.area()`
  sort by the datetime x, and where two rows share an x — which every stepped series has,
  because the duplicate pair *is* the vertical segment — the tie order between them is
  arbitrary. Reordering them turns a vertical into a **diagonal**. Measured 2026-09-23 on a
  23-row frame: row 10 came back as `1,929` where `0` was passed. **It only bites at
  length**: three short probes of the same shape all round-tripped unchanged, so a small
  repro will tell you the bug does not exist. Pass `sort_date=False` whenever row order
  carries meaning, and assert the element's own `dframe()` against the frame you handed it
  — the element is where the damage is visible, before any rendering.
- ⚠ **An `HLine`'s `Span` is in `figure.renderers`, not `figure.center`** (Bokeh 3.9.2,
  measured 2026-09-23). A helper that looks only in `center` reports "no zero line" on a
  chart that has one. `figure.select({"type": Span})` searches the whole model and survives
  Bokeh filing it somewhere else again.
- ⚠ **`from bokeh.models import Span` fails mypy** — *"Module 'bokeh.models' has no
  attribute 'Span'; maybe 'HSpan' or 'VSpan'?"* — while working fine at runtime, because
  the re-export is untyped. The class really lives at
  `bokeh.models.annotations.geometry.Span`; import it from `bokeh.models.annotations`.
  Do **not** switch to `HSpan` to satisfy the checker: `HLine` renders a `Span`, so a
  selector looking for `HSpan` finds nothing.
- ⚠ **Step interpolation expands the data source, so it changes what a tooltip says.**
  A three-point series renders as five points, the first of each pair holding the value the
  day *opened* with — so a hover at that point reports the figure from *before* that day
  traded. `panel_dashboard`'s cumulative row therefore carries no tooltip at all; its bars, one
  per day or per week on the YTD view, carry it instead.

### Stepped lines: what the libraries actually support

Scraped 2026-09-23, because the realised-P&L curve had been drawing a **slope** across
non-trading days — implying money moved on days no statement covers.

| Claim | Source |
|---|---|
| `Curve` takes an `interpolation` plot option — *"whether to linearly interpolate the curve values or to draw discrete steps"* — one of `linear`, `steps-mid`, `steps-pre`, `steps-post` | https://holoviews.org/reference/elements/bokeh/Curve.html (HoloViews 1.23.2) |
| hvPlot exposes the same as `.step(x, y, where=...)`, `where` one of `mid` / `pre` / `post`, **default `mid`** | https://hvplot.holoviz.org/reference/pandas/step.html (hvPlot 0.12.2) |

What the docs do **not** say, measured here the same day unless dated:

- **The two are equivalent at the glyph.** `df.hvplot.step(where="post")` and
  `df.hvplot.line(...).opts(interpolation="steps-post")` both render `[1000, 3000, 0]` as
  `[1000, 1000, 3000, 3000, 0]`. Pick either; they are the same picture.
- **A stepped `Area` must not carry NaN.** An `Area` renders as a Bokeh `Patch` — *one
  closed polygon*. A NaN in a `Line` breaks it cleanly, which is what lets a split series
  stop at a crossing; a NaN in a `Patch` does not open a gap, it **tears the polygon**, and
  the torn edges draw as stray diagonals. Clip the values instead (`0 .. max(y, 0)`), which
  covers the same region and needs no gap.
- **`Area` accepts neither.** `area.opts(interpolation=...)` raises
  `ValueError: Unexpected option 'interpolation' for Area type across all extensions`.
  A linear fill beneath a stepped line cuts across every corner, so an `Area * Curve`
  overlay must be built from **one pre-stepped frame** rather than by setting an option on
  the line. `panel_dashboard._step_frame` is that expansion: x repeated and shifted forward,
  y repeated and shifted back, which is `steps-post` by construction.
- **`Bars` on a date axis take their width from the closest pair, for every bar.** HoloViews
  multiplies `bar_width` by the smallest spacing (`BarPlot.get_data`, HoloViews 1.23.1), so one
  pair two days apart makes a year of weekly bars two days wide, and two bars on the same date
  make every bar 0 wide: no error, an empty row (both measured 2026-12-16, gap #130).
  `build_realised_chart` divides `bar_width` by that spacing, draws one bar per date, and stands
  each bar in the middle of its day or week: on the opening midnight, the left edge cut the first
  bar in half.

Candle-geometry assertions need `pytest.approx`: at daily spacing the measured body is
`16:47:59.999998`, one microsecond under an exact `Timedelta(hours=24) * 0.7`, because
`hv.Dataset` exposes the index as `datetime64[us]` and the sampling arithmetic truncates
twice.

### Verifying a *served* app — beyond `get_root()`

`pn.pane.HoloViews(obj).get_root()` succeeding in a bare process proves an import side
effect, **not** that a served app renders — inside a Panel server, JS loading is governed by
`pn.extension()`, a different mechanism. Two checks that look decisive and are not, both
tried on 2026-08-03:

- Grepping the saved HTML for `"HoloViews"` / `"hv.plotting"` returns **0** for a page that
  renders perfectly — those are Python namespace strings that never appear in serialized
  Bokeh JSON.
- `GET`ting the served URL and looking for `docs_json` also fails: a Panel server returns a
  small HTML shell and delivers the document over **WebSocket**.

What does work — pull the live session and inspect the real document:

```python
from bokeh.client import pull_session
srv = pn.serve({"/c": app}, port=5601, show=False, threaded=True)
doc = pull_session(url="http://localhost:5601/c").document
Counter(type(m).__name__ for m in doc.roots[0].references())
# figure: 2, GlyphRenderer: 4, ColumnDataSource: 4, GridPlot: 1  → heights [120, 300]
```

Or, from a driven browser, query `window.Bokeh.documents` directly — which is how the
zoom-sync claim was settled (same `x_range` object; mutating one figure's range moved both).
That is stronger than a screenshot, because it reads the state rather than its rendering.

Full suite: `pytest` (**780 passed, 3 skipped** — re-run 2026-08-03). Gates:
`ruff check claudia/ tests/ && mypy claudia/`, both clean on the same run.

---

## 11. Versions & dependencies

| Package | Declared | Installed |
|---|---|---|
| `panel` | `>=1.9.6,!=1.10.0,!=1.10.1,!=1.11.0,!=1.11.1` — a security floor, its reason in [`pyproject.toml`](../../pyproject.toml) | **1.9.6** |
| `bokeh` | `>=3.8` — lower bound only | **3.9.2** |
| `pandas` | `>=2.2` — lower bound only | **3.0.5** |
| `panel-material-ui` | not declared | 0.14.1 (transitive via panel; **imported nowhere**) |

**Resolved 2026-07-24 (was a known gap):** [`panel_chart.py`](../../claudia/panel_chart.py)
imports `bokeh` directly, but `bokeh` used to appear nowhere in `pyproject.toml` — it
resolved only because panel depends on it, so a panel release dropping or renaming that dependency
would have broken the chart pane at import time. It is now a declared direct dependency, with no
upper bound, leaving panel as the single place that caps the version.

mypy note: panel and bokeh both ship `py.typed`, so `ignore_missing_imports` is **not** needed
for them — `pandas` does not, and is one of the three modules in the override list
([`pyproject.toml`](../../pyproject.toml), `[[tool.mypy.overrides]]`).

**Import cost, measured 2026-08-03:** `import hvplot.pandas`
([`panel_chart.py`](../../claudia/panel_chart.py)) is the dominant cost of importing
`claudia.panel_chart` at all, paid once at `panel_app` import (`panel_app.py` imports
`build_chart_pane` at module top — that module's own docstring). Measured via
`python -X importtime -c "import claudia.panel_chart"`, six fresh-process runs (one ~1.3s
outlier excluded as system jitter): `hvplot.pandas`'s own cumulative import time ranged
**~536–584ms**, against a `claudia.panel_chart` total of **~692–753ms** — roughly 75–80% of
the total. Reported as a range because it did not settle on a single figure across runs, not
because it is imprecise.

### Upstream release checkpoint — 2026-12-15

Sources, scraped with Firecrawl: the release pages <https://github.com/holoviz/panel/releases/tag/v1.9.6>
and <https://panel.holoviz.org/about/releases.html> (1.9.4 to 1.11.2), and the advisory
<https://github.com/holoviz/panel/security/advisories/GHSA-fwj9-wv8q-h7x9>. Every "measured"
below was run on 1.9.3, 1.9.6 and 1.11.2 side by side.

**1.9.6 is the last line for Python 3.11.** Panel calls it "a security release for Python 3.10
and 3.11" and advises moving to 1.11.2 where possible; 1.10.0 dropped Python 3.10 and 3.11.

| Finding | What it means here |
|---|---|
| **A request can no longer make the server import a module** (1.9.5, GHSA-wfhv-r23p-8x9w: any client could, "and shut it down with a single request") | **It reached ClaudIA.** Served with `pn.serve` on 1.9.3, a throwaway page imported a module of our choosing on a plain GET; on 1.9.6 it does not |
| **`Str` escapes its own text** (GHSA-fwj9-wv8q-h7x9; affected: below 1.9.6, 1.10.0–1.10.1, 1.11.0–1.11.1) | `safe_text` no longer escapes as well: both together showed `S&amp;P 500`. The version rule in `pyproject.toml` excludes exactly the affected ranges, because on an affected Panel a bare `Str` runs markup |
| **A `ChatStep` exception gets its own plain-text `Alert` pane** | Closes a hole our helpers could not reach (§5). No tool path raises into it today: the toolkit, the TradingView bridge and the local handlers all return their errors as text |
| **An explicit `sizing_mode` now wins over a child's smaller one, and Panel warns when a child's overrides it** (1.9.4, #8687) | Nothing moved: ClaudIA's whole page, 67 components, has the same sizes on the three versions, and no warning is raised |
| **`?theme=` with bytes that are not UTF-8 no longer raises** in Panel's own getter | `panel_theme.resolve_theme` already replaced them; no change |
| **The loading spinner is redrawn** (1.9.4, #8686) | Cosmetic: the chart's Load button and the action bar |
| **Events held before the page connects are sent once it has**, not dropped (1.9.4, #8698) | The `start=False` + `onload` pattern (§6) still runs. A served page doing what a ClaudIA session does — a repeating callback, a message from a thread, a click, a toast, a streamed reply, both addresses, the session-end callback — behaved the same on the three versions. The double registration that pattern avoids did not appear in so small a page on any of them, so that claim is not re-checked: keep the pattern |
| `Tabulator.movable_columns` (1.9.4, #8685) | New and off by default; not used |
| The rest of the nine: the Jupyter preview, two OAuth fixes, the guest cookie, `FileSelector`, `location.sync`, `/rest/session_info`, and the error page of a function-served app | ClaudIA uses none of these features. The error page is what a failing session factory would show; Panel now escapes it |

57 checks of the measured claims in the five references gave the same results on 1.9.6 as on
1.9.3, apart from the rows above; the line numbers into Panel's source that moved are corrected
in place. Every other claim keeps its 1.9.3 measurement.

**Seen live on 1.9.6, 2026-12-16**, by the operator, every surface in the light theme: good. The
dark theme works with defects, to be reviewed (`ui-customisation-reference.md` §1.1). A reply that
fails, which Panel now draws in its own red box, was not seen.

**For the move off Python 3.11** (CI's 3.12 lane already runs 1.11.2, and the suite passes on
it): 1.11.0 drops pandas from Panel's own requirements, and `pyproject.toml` already declares it
here; `Tabulator` ignores a `width` set by a pandas Styler; a browser change reaches Python after
20 ms, not 50. Nobody has looked at ClaudIA's interface on 1.10 or 1.11 yet.

### Upstream release checkpoint — 2026-07-31

Source: <https://panel.holoviz.org/about/releases.html> — fetched whole (101 version sections,
1.9.3 down to 0.1.3). **Depth is not uniform, deliberately:** 1.9.0–1.9.3 read line by line,
1.8.0–1.8.10 scanned for deprecations, compatibility notes and anything naming a component this
app uses; the pre-1.8 sections were not reviewed (they describe versions this project has never
run). Every finding below is cross-checked against the installed dist metadata, a probe of the
installed package, or PyPI — never against the notes alone.

**No upgrade was pending on that date.** 1.9.3 was the newest Panel release on both the releases page and
PyPI (uploaded 2026-06-01), and the venv was on it. Everything below came out of that read.

| Finding | Where it landed |
|---|---|
| **Release notes run ahead of packaging metadata — twice.** 1.9.0 says "Dropped support for Bokeh 3.7", yet 1.9.3's metadata still declares `bokeh<3.10,>=3.7.0`. 1.8.4 announced that from 1.9.0 "pandas will no longer be installed by default", yet 1.9.3 still declares `pandas>=1.2`. Copying panel's metadata floor — which is what the 2026-07-24 note did — inherits a floor panel itself no longer supports | `bokeh>=3.7` → **`>=3.8`** ([`pyproject.toml`](../../pyproject.toml)) |
| **`pandas` was an undeclared direct import** — same class as the bokeh gap closed 2026-07-24. [`panel_chart.py`](../../claudia/panel_chart.py) imports it, nothing in `pyproject.toml` did; it resolved only via panel (announced for removal) and ibkr_core_mcp (installed separately, not a declared dependency here) | added **`pandas>=2.2`** ([`pyproject.toml`](../../pyproject.toml)) |
| **The `name`/`button_type`/`button_style` deprecations have a removal target: Panel 2.0.** The warning text is explicit ("deprecated and will be removed in version 2.0"). All three fire `PendingDeprecationWarning` **only when passed as constructor keywords** — attribute assignment after construction is silent, so the suite's warning gate cannot catch a late `w.name = …` | §6, `label=`/`color=` item |
| **`color`/`variant` are the canonical parameters, `button_type`/`button_style` the aliases** — the 2026-07-24 research doc had the direction reversed | corrected in place, [`2026-07-24-pinescript-and-actionable-buttons-research.md`](2026-07-24-pinescript-and-actionable-buttons-research.md) §B1 |
| **1.9.0 switched Panel's HTML sanitization from `bleach` to `nh3` (#8503).** Checked against our own XSS control: [`panel_markdown.py`](../../claudia/panel_markdown.py) does not use Panel's sanitizer at all — it closes the vector with markdown-it's `html: False` plus `html.escape`. The engine swap does not touch it | no change needed |
| **`panel-material-ui>=0.10.0` is now a hard runtime dependency of panel** (not an extra), and 1.9.0's reference gallery was rewritten to use it. It is still imported nowhere here | noted in the version table above; relevant to `ui-design-reference.md` |

Also read and deliberately **not** acted on: wildcard routes for `pn.serve` (1.9.0 — our single
`_build_session_root` needs no dynamic routing), `PANEL_CDN_ROOT` / `pn.config.cdn_root`
(1.8.10), `ChatFeed.feed_type` (1.9.0), and the Tabulator/Plotly/Vega fix streams (no Tabulator,
Plotly or Vega in this app yet — see `data-surfaces-reference.md`).

#### Dependency sweep, same day

`pip list --outdated` over the venv, with each candidate's changelog read before it moved.
**Applied** (patch releases, gates re-run green afterwards — 765 passed, 3 skipped): `bokeh`
3.9.1 → **3.9.2**, `anthropic` 0.120.0 → **0.120.2**, `panel-material-ui` 0.14.0 → **0.14.1**,
`ruff` 0.16.0 → **0.16.1**. **Held back, each for a stated reason:**

| Held | Why |
|---|---|
| `mcp` 1.28.1 (2.0.0 available) | The `<2` pin is deliberate — 2.0.0 removed the `Server` decorators `ibkr_core_mcp/mcp_server.py` uses. Newly relevant: `anthropic` 0.120.2 added "support mcp sdk v2 alongside v1", so the Anthropic SDK is no longer part of what blocks that port |
| `websockets` 16.1.1 (17.0.1 available) | Major. 17.0 deprecates the legacy asyncio implementation, requires Python ≥3.11 and makes several args keyword-only. `ibkr_core_mcp/streaming.py` already uses the modern API (`websockets.connect(…, additional_headers=…)`, positional `send`), so it **reads** as compatible — but it is the live P&L/execution path and only a live gateway session can prove it. Not a claudia_ui dependency; it belongs to ibkr_core_mcp |
| `snowballstemmer` 2.2.0 (3.1.1 available) | **Must not move** — Crawl4AI pins `~=2.2`. Upgrading breaks the web-scraper tools |
| `playwright`, `openai`, `huggingface_hub`, `trimesh`, `filelock`, `tqdm`, `pydantic_core`, `cryptography`, `uvicorn` | Incidental transitives of the crawl4ai / google-auth / mcp stacks. Nothing here imports them directly; they move when their parent asks |

Tools checked the same day: `ibkr_core_mcp` clean and in sync with its origin (editable 1.2.2,
44 tools); the **TradingView sidecar was 60 commits behind with 4 npm vulnerabilities — since
upgraded** to `55534aa`, 0 vulnerabilities, 84 tools, all 16 curated names intact. That upgrade
silently broke the CDP-port override (the sidecar renamed the env var) and the fix is in
[`tradingview.py`](../../claudia/tradingview.py); full record in
[`docs/tradingview-reference.md`](../tradingview-reference.md) § Upgrading the sidecar.

---

## 12. See also

- `ui-design-reference.md` — styling surface, shadow-DOM constraint, official-source index
- [`docs/connectivity.md`](../connectivity.md) — what the status lights (the action bar's buttons) are reporting
- [`docs/startup-flow.md`](../startup-flow.md) — startup phase by phase
- [`docs/order-api-reference.md`](../order-api-reference.md) — the full order-staging spec
  behind `panel_order_flow.py`
- [`docs/probes/`](../probes/README.md) — the runnable scripts behind the serving, thread-bridge
  and destroy-hook findings
- `docs/plans/2026-07-22-panel-migration.md` — the full migration record (local-only,
  git-ignored)
