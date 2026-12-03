# Trading Data & Connectivity Reference

## Trade Data Architecture

Two complementary sources — each covers what the other cannot:

| Source | Tool | Coverage | Latency |
|---|---|---|---|
| IBKR Flex Web Service | `sync_flex_trades` / `get_trades source='store'` | Full history (years), settled trades | T+1 — yesterday at best |
| IBKR Client Portal REST API | `get_trades source='live'` | Last 6 days, today's intraday | Real-time |

Flex never has today's trades. The live API fills that gap.

**Startup sync decision** (in `panel_app.py → _flex_pull_decision`; operator rule
2026-09-28, gap #79): **pull unless the store already holds the statement for the weekday
before today (ET)** — `flex_sync.statement_through` (IBKR's own `toDate`, `MAX(stmt_to_date)`
in `flex_change_in_nav`) against `flex_sync.pull_due`. IBKR offline or Flex unconfigured →
skip, logged. A pull that changed the dataset backs `store.db` up to Drive `account_data/`
itself (core 2.2.0's `fetch_trades`, for every caller). Until 2.2.0, ClaudIA made that backup,
after its startup pull only.
The same rule feeds the model's trade context (`opening_status._pull_verdict_sentence`), so
the prompt and the pull cannot disagree.

Until 2026-09-25 the decision was the core's `get_trade_date_coverage()["stale"]`, which
accepts a store two trading days old (core register F19; it skipped every pull on
2026-09-24); from 2026-09-25 to 09-28 it was "a pull that changed the store since midnight
ET", replayed from the `session_log`. Neither is read any more. Evidence (29 statements,
their `toDate` and `whenGenerated`): `docs/flex-query-setup.md` § When a day's statement
becomes available.

**Data stores:**
- `~/.ibkr_core/store.db` — SQLite. Legacy `trades` table **plus** the complete Flex archive
  in 14 generated `flex_*` tables (one per XML element type, one column per attribute);
  includes `flex_import_log` manifest
- `data/claudia.db` — SQLite, conversation history, sessions, decisions
- Drive `market_data/` — Parquet OHLCV cache
- Drive `account_data/` — auto-synced `flex_U*.xml` + `store.db` backup
- Drive `account_data/Flex_Archive/` — the 7 manual `ClaudIA_Full_Activity_*.xml` website
  pulls. **Anything enumerating account files must recurse** (`GDriveCache.account_folder_ids`);
  a single-level listing silently returns only the automated syncs.

### The two execution-id namespaces (fixed 2026-08-04)

The same fill has **two different IBKR identifiers**, and storing both in one primary-key
column is what produced 75 duplicate rows:

| Source | Identifier | Shape |
|---|---|---|
| Flex statement | `tradeID` | `9969169283` (10-digit) |
| Client Portal API | `execId` | `00010279.6a6b54b6.01.01` (dotted) |

The dotted value is Flex's `ibExecID` — present on the same `<Trade>` element all along.
Both paths now derive one **`execution_key`**:

```
execution_key = ibExecID            when non-empty
              = "flex:" + tradeID   otherwise   (exactly one 2021 trade)
```

so a live fill and its T+1 Flex statement land on the same row. The merge is one-way by
construction: a Flex row overwrites a live placeholder, a live row can never clobber Flex
data. Verified live in both arrival orders, 2026-08-04.

**Live rows carry no `trade_date`, deliberately.** The Client Portal timestamp is UTC, and a
trading day is not derivable from a UTC instant — a 20:56 ET fill on Monday reads as Tuesday
in UTC (observed: `2026-08-04T00:56:35` was a Monday-session CL trade). IBKR states the
authoritative `tradeDate` in the T+1 statement, which lands on the same row. All day / week /
month aggregation buckets on `trade_date`, never on a parsed timestamp.

**The dashboard follows the same rule for fills it reads live (gap #69, 2026-09-24).** An
execution from `/iserver/account/trades` is **pending** if and only if its `execution_id` is
not yet a `source='flex'` `execution_key` (`dashboard_data.settled_execution_ids`). The two
ids are the same dotted string (measured 2026-09-24: 4 of 4 live ids found as Flex keys; no
Flex row has an empty key). Pending realised P&L is its own window, "Not yet on a statement",
and is never placed in a dated window, because placing it would need a trade date only the
statement states. The rule it replaced compared the fill's UTC date with Flex's newest
`tradeDate`: a futures fill between 18:00 ET (the next CME trade date) and UTC midnight
dropped out for a day, and a winter after-hours stock fill (19:00-20:00 EST) could be counted
twice. No calendar library is used to derive a trade date either: `exchange_calendars` and
`pandas_market_calendars` both dated the tested holiday Globex sessions (Labor Day, the
Sunday before Memorial Day, Juneteenth 2026) on the holiday, where CME assigns them to the
next trade date (tested against CME's own holiday notices, 2026-09-24).

**`store.db` is uploaded via `upload_account_sqlite`, not `upload_account_file`** — it runs in
WAL mode, so a raw byte read can omit commits still sitting in `store.db-wal` and can tear
mid-checkpoint. The consistent-snapshot path is verified by downloading the Drive copy back
and re-running the full audit gate on it.

**Flex import integrity** — `verify_flex_import` cross-checks every tradeID in the Drive XML
archives against `store.db`. The `flex_import_log` manifest tracks SHA-256, trade count, and
`verified_at` per file. Manual archives are pre-validated and never re-verified; auto-synced
files are verified by hash on re-check (full tradeID scan only if hash changed).
`check_flex_coverage` is an activity distribution report only — gaps reflect genuine inactivity
(30-day min hold periods produce 50–68 day gaps), not missing imports.

**Two writers, two timestamp formats — and the report used to see only one (fixed 2026-08-05).**
`trades` is written by `flex_query` in ISO (`2026-08-04T14:21:42`) and by the live CP API and
streaming paths in IBKR's compact `20260804-14:21:42`. `upsert_trades`' `ON CONFLICT` does not
update `time` — the first observation of a fill is authoritative — so a live-captured row kept
the compact form permanently. The coverage query matched the ISO shape only and therefore could
not see them: **38 of 1,206 rows (3%) on the live store**, and the newest date it could report
was 2026-08-04 while the table already held 2026-08-05.

The missing day was not the sharp part. A window containing *only* live-captured trades would
have appeared as a 45+ day hole — and ClaudIA is told that date gaps are verified inactivity, so
a gap fabricated by a timestamp format would have been reported to the user as fact.

Two questions, deliberately split rather than fixed together:

| | reads | why |
|---|---|---|
| **Activity report** (oldest / newest / gaps / total) | **every** row, both formats | a live-only window must not read as "no trading" |
| **Staleness flag** | `flex_trade` rows with `source='flex'` only | it decides whether to pull a statement; Flex is T+1, so today's live fill is exactly the trade whose settled record has *not* arrived. Counting it would suppress the pull that brings the settled figures |

`time` is now normalised to ISO on write, and the 38 existing rows were migrated (row count
unchanged, the five audited gaps unchanged — see `project-flex-gap-audit`).

See `docs/flex-query-setup.md` for full setup and troubleshooting.

## Live Orders Two-Call Pattern

`get_live_orders` (and `diagnose_orders`) use a documented IBKR two-call pattern. Per IBKR
Campus documentation, `/iserver/account/orders` behaves like `/iserver/marketdata/snapshot`:
the first call instantiates the subscription and returns empty/snapshot data; the second call
returns the actual live order list.

**Implementation in `client.py`:**
```python
self._get("/iserver/account/orders?force=true")  # instantiate subscription
time.sleep(1)
data = self._get("/iserver/account/orders")       # retrieve actual data
```

Symptoms and diagnosis:
- `orders: [], snapshot: true` on only one call → missing second call, not a data issue
- Still empty after two calls → possible IBKR session not fully initialized; check `ping()` first
- Mobile-placed orders: **visible** — measured 2026-11-12, two orders placed on IBKR Mobile were
  in the list, and the API then modified and cancelled both (core register F47; the core's
  `docs/audits/live-test-log.md`, run 2026-11-12). TWS-placed orders: not measured.
- GTC orders from previous days: **in the list** — measured 2026-11-12, a GTC order ClaudIA staged
  on 2026-07-23 (its `CLAUDIA-` reference is a millisecond timestamp) was there. IBKR's page
  says the list "contains all orders placed on the account for the day"; a working GTC order from
  an earlier day is in it all the same.
- Cancelled orders: **still in the raw list the same day** — measured 2026-11-12, the two orders
  cancelled at 10:20–10:22 EST read `Cancelled` there at 11:59 EST. The core's
  `IBKRClient.get_live_orders`, which the `get_live_orders` tool reads, drops them: it keeps a row
  only if its status is present and not `Filled`, `Cancelled`, `ApiCancelled` or `Expired`
  (`_TERMINAL_STATUSES`).
- An order ClaudIA staged, then modified **on IBKR Mobile**: **still in the list with its
  `CLAUDIA-` reference and its id** — measured 2026-11-12 (the GTC order above, its limit moved on
  the phone), so its Origin stays ClaudIA.

Source: https://www.interactivebrokers.com/campus/trading-lessons/request-modify-orders/

## Execution-Triggered P&L Checks

`claudia/execution_listener.py`'s `ExecutionListener` runs one persistent WebSocket
connection subscribed only to IBKR's `str` (trade executions) topic — capturing fills
from any origin (mobile, TWS, web, API), not just trades ClaudIA itself places. On each
execution, it transiently subscribes to `spl` (P&L), waits (bounded by a 10s timeout)
for exactly one `PnLUpdate`, records it via `SQLiteStore.record_pnl_snapshot()`, and
unsubscribes — returning to its executions-only steady state.

**The subscription is sent the instant `connect()` returns, which is right from core 2.2.0 on:**
`connect()` returns only after `sts authenticated: true`. IBKR drops a topic sent before its `sts`
frame (measured 2026-09-24: 0 `str` frames before it, 37 after, gap #68) and says nothing, so on
`ibkr_core_mcp` 2.1.0 this listener never received an execution in production. Finding, sources
and the ClaudIA half that follows the pin:
`docs/order-api-reference.md` § Automatic execution reports.

This replaced an earlier design (`PnLStreamer`, see git history and
`docs/plans/archive/pnl-dashboard/2026-07-06-live-pnl-streaming-design.md`) that stayed
continuously subscribed to `spl` and wrote every tick — judged overkill for a chat
assistant where "live" never needed sub-second freshness, and it grew `pnl_snapshots`
unboundedly for data nobody read between trades.

Reconciliation: account P&L is cumulative (not per-trade), so one snapshot after the
*last* known execution is sufficient — but no execution is silently dropped as a
trigger. If more executions arrive while a capture round is already waiting for its
`PnLUpdate`, `ExecutionListener` runs one more round after the current one settles,
repeating until a round completes with zero additional executions observed during it.
Internally, a background "pump" task drains the WebSocket into an `asyncio.Queue` that
both the outer execution loop and the P&L capture read from — this avoids a subtle bug
where cancelling a shared async generator's `__anext__()` (e.g. on a capture timeout)
permanently exhausts it; cancelling a `queue.get()` waiter has no such effect.

ClaudIA does **not** run `ibkr_core_mcp.mcp_server` — `ExecutionListener` is a
self-contained subscriber, consistent with ClaudIA's direct-import architecture. Retry/backoff
on disconnect mirrors `ibkr_core_mcp.mcp_server._stream_loop_with_retry`'s shape (delays: 5s,
10s, 30s, 60s).

**Fill reports (2026-09-04).** Before the P&L capture, the listener delivers each execution to
its subscribers (`ExecutionListener.subscribe`, one callback per browser session) as an
`ExecutionReport` built only from IBKR's event fields; the session shows it as an IBKR-authored
chat message, a System-log toast, an operator note and an `execution_reported` decision row.
The user never has to ask "did it fill?". Surfaces and rules:
`docs/order-api-reference.md` § Automatic execution reports.

Both surfaces render via the same `format_pnl_snapshot()` helper
(`claudia/execution_listener.py`) so they can't drift out of sync — any individually
`None` numeric field renders as "n/a" rather than discarding the whole snapshot.

Surfaced two ways:
- **`get_live_pnl` tool** (`claudia/agent.py`, local tool) — on-demand, reads
  `SQLiteStore.get_latest_pnl()` directly.
- **Opening status block** (`claudia/panel_app.py::_send_opening_status`, via `opening_status.py`) — an "Account P&L" section
  in the session-start welcome message, reflecting P&L as of the last recorded
  execution (not literally "live" — refreshed only when a trade happens).

Design spec: `docs/plans/archive/pnl-dashboard/2026-07-07-execution-triggered-pnl-design.md`

## Market Data Fetch Behavior

`fetch_market_data` uses `get_market_history_paginated()` in `ibkr_core_mcp/client.py`, which
calls `GET /iserver/marketdata/history` with automatic pagination for requests exceeding the
**1000 data point limit** (verified from official docs). Pagination uses the `startTime`
parameter to walk backwards in 1000-calendar-day chunks.

**`_fetch_market_data` in `claude_tools.py` retries up to 3 times (2s delay) on
`IBKRAPIError` or empty response** — handles first-call warmup where IBKR returns 404/500
while initializing the subscription for a new symbol. The `with_retry` wrapper in
`rate_limiter.py` covers 429/503; warmup errors (404/500) are handled separately at the tool
level.

Symptoms and diagnosis:
- First call for a new symbol fails → warmup, auto-retried, transparent
- All retries fail → check account/positions endpoints; if those work, may be a subscription or period/bar validity issue
- Period too long → paginator splits into chunks automatically; if one chunk fails, the merged result will be incomplete

## Connectivity Status

`claudia/status.py` — `ConnectivityChecker` polls three services every 60s:

| Service | Check method | Transitions |
|---|---|---|
| IBKR | `GET /tickle` → parse `iserver.authStatus.authenticated && connected` | Sends "reconnected" / "disconnected" chat alert |
| GDrive | `GDriveSync.ping()` — live `files().list` round-trip | Sends alert on state change |
| TradingView | TCP connect to port 9222 | Sends alert on state change |

**IBKR:** `/tickle` returns HTTP 200 even when the session is not authenticated (e.g. before
login or after timeout). The check parses `iserver.authStatus` from the JSON body and
requires both `authenticated: true` and `connected: true`. Side effect: the `/tickle` call
also resets the IBKR session keepalive timer, so polling every 60s prevents auto-logout.

**GDrive:** `GDriveSync.ping()` is called every poll cycle when Drive sync is enabled. Falls
back to token-file existence check if `GDriveSync` was not wired (e.g.
`GOOGLE_DRIVE_FOLDER_ID` not set). The green light reflects real API reachability, not
just credential presence.

The cached status is served by `GET /api/status` (used by the UI connectivity lights).
TradingView status is `UNKNOWN` (gray) when no bridge is configured, `ERROR` (red) when
the bridge exists but CDP port 9222 is unreachable.

## IBKR Gateway Startup

`start-claudia.sh` is the recommended launcher for a fresh session — it calls
`GatewayManager.startup()` then starts the Panel UI.

If you launch `python -m claudia.panel_app` directly and the gateway is offline,
the **IBKR** button in the action bar under the chat is red. Clicking it (after a
read-only pre-flight that leaves a working session alone):

1. Ensures Docker Desktop is running (launches it on macOS if needed)
2. Starts the gateway container
3. Waits up to 120s for the Java process to be reachable
4. Opens `https://localhost:5055` in your browser
5. You complete the IBKR login + 2FA; `ConnectivityChecker` sends the "reconnected" alert

This uses `ibkr_core_mcp.gateway.GatewayManager` — no changes to ibkr_core_mcp needed.

## Price Alerts

Alerts are managed exclusively through IBKR's native server-side alert system — they fire
even when ClaudIA is not running, and appear on the IBKR mobile app.

**Creating or modifying an alert has never succeeded through this setup, and the cause is
not established.** What has been measured, and nothing more:

- **2026-07-17 (this project):** `create_price_alert` returned HTTP 403 on every attempt. The
  tool then offered only the operators `>=` and `<=`, so every attempt carried one of them.
- **2026-09-16 (ibkr_core_mcp, live gateway, published build of 2023-04-24):** a create body
  containing `>=`, `<=` or `!=`, in `operator` or in `alertName`, returned HTTP 403 with the text
  "Error 403 - Access Denied". A body with `>`, `<`, `=` or `==` returned HTTP 500 with an IBKR
  JSON validation error; for `>` it read `Condition #1:can't recognize fix [>]`. A modify body
  against a real alert, whose operator is `<=`, returned 403. A delete of a non-existent alert
  id returned IBKR's JSON error that the alert does not exist. The raw responses, headers
  included, were not kept.
- **Not established:** which component sends the 403, and why. The core's documentation and
  its tool descriptions attribute it to the Client Portal Gateway; that attribution has not
  been demonstrated. The gateway build IBKR publishes is still the 2023-04-24 one (download
  `Last-Modified`, read 2026-10-08).

Since core 2.0.0 both tool descriptions say "CURRENTLY BLOCKED UPSTREAM" and tell the model not
to retry, and a 403 returns an explanation instead of an alert. Measurements:
`ibkr_core_mcp/docs/ibkr-api-behaviors-reference.md` § Price alerts. IBKR Mobile can create an
alert: the real alert the 2026-09-16 modify measurement used was created there.

ClaudIA has five alert tools (via `ibkr_core_mcp.ClaudeToolkit`):

| Tool | What it does | Measured |
|---|---|---|
| `create_price_alert` | Posts a new alert | Never succeeded: 403 or 500 (above) |
| `get_alerts` | Lists all configured alerts with status | Works live (core live-test log) |
| `modify_price_alert` | Replaces an existing alert's fields | Never succeeded: 403 (above) |
| `delete_alert` | Removes an alert by ID | Reaches IBKR (non-existent id); never run on a real alert |
| `activate_alert` | Toggles an alert on or off | Never run on a real alert |

There is no background polling loop in claudia_ui — IBKR delivers the notification directly
to the mobile app and desktop.
