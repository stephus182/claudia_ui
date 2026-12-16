# ClaudIA UI — Developer Guide

ClaudIA is a Panel-based trading assistant chatbot that connects to Interactive Brokers via `ibkr_core_mcp`. It provides conversational access to IBKR data, backtesting, technical analysis, TradingView integration, an external candlestick chart pane, a live account dashboard (KPI strip · positions · working orders · realised P&L), and human-confirmed order staging. (It was migrated from Chainlit to Panel — see `docs/plans/2026-07-22-panel-migration.md`.)

---

## Architecture

```
Panel UI (localhost:8001 — native pn.serve Tornado, no FastAPI/uvicorn)
    ↓
claudia/panel_app.py        — pn.serve entry: session lifecycle, the reconnect coroutines, layout root
claudia/panel_system_log.py — System log: collapsed card + read-only feed for session-level events (not the chat)
claudia/panel_action_bar.py — action bar: IBKR/TradingView/Drive reconnect buttons lit by ConnectivityChecker
claudia/panel_sink.py       — PanelMessageSink: agent output → pn.chat.ChatInterface (MessageSink protocol)
claudia/panel_order_flow.py — order/cancel/modify proposal buttons → order_flow.py cores
claudia/panel_pinescript.py — Pine-fence copy (real clipboard) / inject buttons
                              (matches pine | pinescript | pine-script, any case)
claudia/panel_chart.py      — external HoloViews candlestick chart pane (STK, cache-backed)
claudia/panel_theme.py      — session theme (CLAUDIA_THEME + ?theme=), user label, ClaudIA's avatar
claudia/env_file.py         — the one reader of `.env` (gap #103): settings into the environment, secrets
                              held as SecretStr and never exported, an inherited secret removed at startup
claudia/dashboard_data.py   — live dashboard: pure data (ledger, positions, realised windows), no panel import
claudia/dashboard_poller.py — live dashboard: process-wide 15s poller caching one DashboardSnapshot
claudia/panel_dashboard.py  — live dashboard: KPI strip + Tabs(Chart/Positions/Orders/Fills/P&L), no IBKR and no SQL
claudia/agent.py            — Anthropic SDK streaming loop, tool routing, prompt caching (UI-agnostic via MessageSink)
claudia/proposal_tools.py   — the five propose_* declarations (no execution): order/cancel/modify strict;
                              bracket/attach non-strict by the API's union budget, validated in-process
                              against the same declared schema (2026-10-18, gap #36)
claudia/message_sink.py     — MessageSink / ToolStepHandle protocols (the UI-decoupling seam)
claudia/order_flow.py       — framework-agnostic order-execution cores → ibkr_core_mcp biometric gates
claudia/opening_status.py   — UI-free opening-status builders (session state + trade line; no account
                              figures); the trade line carries the startup pull's state and is rewritten
                              in place by panel_app once the pull lands (gap #77, 2026-09-26)
claudia/briefing.py         — startup briefing: today's exchange closures, sent with the opening
                              message, and every position with an expiry, added in place once the
                              dashboard's first read after the session is validated lands (none: no
                              line; not connected: "connect to IBKR, then restart ClaudIA"; a failed
                              read: ⚠ — operator 2026-11-08, gap #113: "It should read the book"); pure
                              builders, no network (section state is Ready/Weekend/Unavailable
                              so a failed read can never render as "nothing today"; who holds a
                              session is the core's `sessions_today`, one verdict per exchange from
                              its own calendar — operator rule 2026-09-26, gap #78: the regular
                              week first, holidays only subtract; a Saturday or Sunday stays a
                              weekend when no calendar can be read)
claudia/flex_sync.py        — session-start dataset validation (the day's verdict, kept while the
                              dataset's fingerprint holds) and the startup pull rule: pull unless
                              the store holds the statement for the weekday before today (ET), read
                              from IBKR's own `toDate` — no clock, no staleness definition (operator
                              2026-09-28, gap #79). The store.db Drive backup after a pull is the
                              core's own since 2.2.0
claudia/context_loader.py   — docs/context.md + docs/principles.md → system prompt
claudia/conversation_store.py — SQLite: sessions, messages, decisions, doc_versions
claudia/sqlite_read_only.py  — the one read-only SQLite opener: path escaped into the URI,
                              mode=ro, a NUL refused (gaps #83, #89); nothing else opens by URI
claudia/execution_listener.py — WebSocket execution/P&L capture, live-ledger fallback; since
                              2026-09-04 also the fill subscription: every execution reaches each
                              session as an IBKR-authored chat message + log toast + operator note
                              — once: only if it is neither on a statement nor already reported
                              (`news_rule`, gap #68, 2026-10-02); if that cannot be checked,
                              nothing is reported or recorded and the System log says so.
                              Since 2026-10-20 (gap #99) a start also reads IBKR's trades window
                              once the Flex pull has settled — the Fills tab's read through the
                              same rule — and the fills nobody was told of are ONE IBKR-authored
                              line pointing at the Fills tab; the listener starts after that, so
                              IBKR's arbitrary replay on the subscription has nothing left to say
claudia/gdrive_sync.py      — GDriveSync: download claudia.db at start / upload at stop
claudia/session_reporter.py — auto-generated Markdown session report (tool calls, decisions)
claudia/status.py           — ConnectivityChecker: IBKR/GDrive/TV polling, TCP health
claudia/tradingview.py      — tradingview-mcp sidecar + CDP health + TradingViewBridge
                              (execute() post-processes every result before the model sees it)
    ↓                               ↓
ibkr_core_mcp               tradingview-mcp (Node.js, stdio)
(local editable install)            ↓
    ↓                       TradingView Desktop (CDP, localhost:9222)
IBKR Client Portal Gateway
(Docker, localhost:5055)
```

`ibkr_core_mcp` is a direct Python import, not an MCP server — `ClaudeToolkit` tools drop
straight into the Anthropic SDK `tools=` parameter. TradingView tools come from a Node.js
sidecar. Full tool catalog: `ibkr_core_mcp/docs/tools-reference.md` (44 tools).

---

## Dev Setup

```bash
# 1. Clone and enter the project
cd /Users/steph/Claude_Projects/claudia_ui

# 2. Create venv
python3.11 -m venv .venv && source .venv/bin/activate

# 3. Install claudia_ui (ibkr_core_mcp comes with it, from PyPI)
pip install -e ".[dev]"
git config core.hooksPath .githooks   # the four CI gates as a pre-push hook (see Testing)
#
# ibkr_core_mcp is a DECLARED DEPENDENCY since 2026-09-19 — `ibkr-core-mcp>=2.0.1,<3` in
# pyproject.toml, resolved from https://pypi.org/project/ibkr-core-mcp/ (first release
# 2.0.1, 2026-09-19, Trusted Publishing). It is no longer a sibling checkout you install by
# hand, and CI no longer checks it out. The one release this repository is *supported*
# against is `core-ref.txt`; the floor above is a compatibility range, a different claim,
# and `tests/security/test_cross_repo_contract.py` holds the two together.
#
# THE DEVELOPER OVERRIDE — working on both repositories at once. Add, after the line above:
#
#   pip install -e "../ibkr_core_mcp[scraper]" --config-settings editable_mode=strict
#
# It is the same distribution name, so pip uninstalls the PyPI wheel and installs the
# editable tree in its place; `python -c "import ibkr_core_mcp, pathlib;
# print(pathlib.Path(ibkr_core_mcp.__file__))"` then prints a path under
# ../ibkr_core_mcp/build/__editable__…/ instead of one under .venv/lib/…/site-packages/
# (both measured 2026-09-19). Re-running `pip install -e ".[dev]"` afterwards does NOT undo
# it: the editable version satisfies the floor, and pip does not upgrade a satisfied
# requirement. To go back, `pip install --force-reinstall "ibkr-core-mcp==$(grep -v '^#'
# core-ref.txt | grep -v '^$' | head -1)"`.
#
# While the override is in place, one assertion — "the installed core is the supported
# release" — compares the CHECKOUT's declared version with the pin. It passes while the two
# agree (both 2.0.1 on 2026-09-19) and fails the moment the core bumps its version, which is
# the signal working as intended rather than a problem to work around. Set
# `CLAUDIA_CORE_UNPINNED=1` to skip that one assertion — the whole rest of the contract still
# runs — exactly as the forward-compat CI lane does, unconditionally, so that lane cannot go
# red on the day the core bumps.
#
# Everything below applies to the OVERRIDE ONLY. A plain PyPI install is a wheel: it cannot
# go stale, needs no strict mode, and `stale_modules()` returns [] for it by construction.
#
# [scraper] is NOT optional in practice — it is what installs crawl4ai, and without it all
# four web tools (fetch_page, crawl_site, search_site, firecrawl_search) are dark. Every
# scraper import is lazy, so ClaudIA starts perfectly and each tool fails only when the
# model calls it. This exact omission already shipped once: it was found in the environment
# on 2026-07-28, fixed there, and left in these instructions, so every clean setup since
# would have reintroduced it. Corrected 2026-07-30. Fixing the environment is not fixing
# the bug — the instructions are what the next install actually runs.
#
# strict mode required for mypy — the default "lazy" editable install registers a
# meta-path finder mypy's static import resolution can't see. Re-confirmed 2026-07-30
# against mypy 2.3.0: a non-strict install produces 14 "Cannot find implementation or
# library stub for module named ibkr_core_mcp" errors, despite the package shipping
# py.typed and importing fine at runtime. So strict is not optional.
#
# THE COST, and it has bitten three times: strict mode snapshots a symlink farm under
# build/__editable__…/ of the modules that existed AT INSTALL TIME. Add, rename or
# delete a module in ibkr_core_mcp and this project keeps resolving the old set.
# Because every scraper import is lazy, ClaudIA starts perfectly and fails only when
# the affected tool is called. RE-RUN THIS COMMAND after any module is added, renamed
# or removed — not just after a new tool is added.
#
# Guarded since 2026-07-30: claudia/install_check.py compares the snapshot against the
# real source tree. panel_app logs a loud ERROR naming the modules and this command at
# startup, and tests/test_install_check.py fails in the ordinary pytest run. You should
# never have to diagnose this from a bare ModuleNotFoundError again.
#
# WHICH install is in this venv? `python -m claudia.install_check` says so — `editable`
# (the override), `index` (the PyPI release), `directory` (a frozen copy) or `unknown`.
# Read from PEP 610 metadata, not from the version, because the checkout and the release
# can declare the SAME version (both 2.0.1 on 2026-09-19, nine commits apart). Add
# `--require-editable` to make it exit non-zero on anything but the override; that is what
# CI's forward-compat lane runs, so a silently failed override cannot leave it testing the
# released core while reporting forward compatibility.
#
# ANOTHER CHECKOUT — a worktree, a scratch clone — needs its OWN venv. This venv's editable
# install of claudia_ui (step 3's default mode) is an import finder mapped to THIS checkout,
# consulted after sys.path. Put another checkout first on PYTHONPATH and every module it has
# comes from it, but a `claudia.*` module it LACKS — one its change deleted — is imported
# from this checkout instead of failing (setuptools 83.0.0, measured 2026-09-30: with
# `claudia/briefing.py` deleted in a clone, `import claudia.briefing` still succeeded, from
# here). A run meant to show the module gone shows the old one working. Run another
# checkout's code with its own venv (`pip install -e ".[dev]"` inside it), never this one.

# 4. Copy and fill in env vars
cp .env.example .env
# Edit .env — minimum required: ANTHROPIC_API_KEY. Full var reference: @docs/env-vars-reference.md

# 5. Personal documents (git-ignored; define ClaudIA's persona + trading rules)
# If GOOGLE_DRIVE_FOLDER_ID is set, both download from Drive automatically at session
# start — nothing to create. Otherwise create them by hand:
touch docs/context.md docs/principles.md   # then write persona / trading rules
chmod 600 docs/context.md docs/principles.md
# Loading/versioning mechanics: docs/context-loading-reference.md

# 6. TradingView sidecar (optional — one-time install)
git clone https://github.com/tradesdontlie/tradingview-mcp ~/.tradingview-mcp
cd ~/.tradingview-mcp && npm install && cd -   # pure JS — no build step
./scripts/archive-tv-mcp.sh   # snapshot the working version to vendor/
# Full sidecar details, curated tool list, recovery: @docs/tradingview-reference.md

# 7. Run ClaudIA
./start-claudia.sh            # recommended: IBKR gateway + ClaudIA
# or:
python -m claudia.panel_app   # ClaudIA only (the IBKR button under the chat starts the gateway)
# → Open http://localhost:8001
```

## Testing

```bash
source .venv/bin/activate   # every command below needs it — a bare `pytest` resolves to
                            # system Python and dies on `ModuleNotFoundError: panel`
pytest        # full suite — all unit, no IBKR gateway needed (2,536 collected 2026-09-30
              # in the main checkout; `pytest --collect-only -q | tail -1` reports it)
pytest tests/security   # the structural invariants alone, ~3s (also part of the full run)
ruff check . && ruff format --check . && mypy   # lint, format, type gates — all must be clean
# The ruff rule set (`[tool.ruff.lint]` in pyproject.toml) is identical to ibkr_core_mcp's,
# aligned 2026-09-08 — change it in both repos or in neither.
#
# No unit test opens a socket, resolves a name, or sees a real secret: pytest-socket is armed
# in pytest_configure and the loader is pointed at a stand-in `.env` of the suite's own there too
# (python-dotenv's default search cut; the real file refused by the audit hook), because importing
# panel_app reads `.env` at module scope and a fixture would be far too late. Two exemption lists in
# tests/conftest.py, each with its reason, each held against collection by a staleness test.
# No unit test writes into the operator's data either (gap #81, 2026-09-29): both DB path
# variables point at probe files that must never exist, the session reporter is redirected and
# leftover sessions cleared for every test, and the run FAILS at session end if a probe or a new
# file in the real data/test-sessions/ appears — for 19 days every run had left one there.
# Nor can test code reach anything under ~/.ibkr_core — the trade store, the Drive token and
# credentials — from collection to the end of the run (gaps #85, #89, 2026-09-30): an audit
# hook refuses every SQLite open there and every file opened, created, changed or removed
# there, before it happens, however the path is spelled, and the run fails if a refusal was
# swallowed. It catches accidents, not intent, and sees only what Python audits: SQL-level
# ATTACH and dir_fd-relative calls are out of its sight (docs/security-architecture.md § 9).
# Nor does a test read the OS keychain or add to the audit record, both the core's since 2.2.0:
# keyring's null backend for the run, the record under each test's tmp_path (2026-11-24).

# Opt-in only — bills real Anthropic API calls, skipped by default (7 tests):
CLAUDIA_LIVE_SCHEMA_CHECK=1 pytest -m live_api
```

CI runs those four and **two more** since 2026-09-14: `pip-audit` over the resolved tree
(with `ibkr-core-mcp[scraper]` at the pinned release, because that is what a real install
carries, and because 19
packages here — the whole Panel/Bokeh/Tornado stack — are audited by no other repository) and
`gitleaks` over the pushed range. Both block. A no-fix dependency finding goes in
`security/pip-audit-ignores.txt` with a reason and a re-check date; a finding with a fix bumps
the floor instead. **If the secret scan is red, read the log before assuming a leak** — a
failure to run the scanner looks identical to a finding, and that is exactly what happened on
its first run.

**`ibkr_core_mcp` is resolved from `core-ref.txt`, and CI has two lanes** (2026-09-14;
PyPI since 2026-09-19). That file holds one exact released version — the release this
repository is *supported* against — and it is the only file here allowed to name one
(enforced by `tests/security/test_cross_repo_contract.py`, which also asserts that the
**installed** distribution version equals it). The blocking `test` and `dependency-audit`
jobs install exactly that release from PyPI, so a green commit is reproducible and a core
release published between two pushes here cannot silently become the tested core. A separate
`forward-compat` job still **checks out** the core from GitHub: its release branch while a
window is open (`release/2.2.0` since 2026-09-28), `main` between windows. That is the one
lane a checkout is right for, since its whole subject is unreleased changes. It installs the
checkout editable over the PyPI copy and runs the seam tests only (`tests/security/`,
`tests/test_order_flow.py`, `tests/test_install_check.py`) with `CLAUDIA_CORE_UNPINNED=1`,
which switches off the
supported-release assertion and nothing else. It is **informational** (`continue-on-error`)
on purpose — a push in the other repository must not be able to make this one un-mergeable,
and the value is seeing the drift days before an upgrade. To move the supported release:
change the version, check the published artifact against its git tag (core-ref.txt records
how), run the whole gate line locally against it, and say in the commit message what changed
and why the bump is safe. **The file held a commit SHA until 2026-09-19**; the reasoning for
the change, and why a PyPI version is at least as immutable as a SHA, is in its own comment
block.

The original four gates are also `.github/workflows/ci.yml`, step for step the same file as
ibkr_core_mcp's (aligned 2026-09-08): every push and PR to `main` runs them on Ubuntu for
Python 3.11 and 3.12, with ibkr_core_mcp installed from PyPI at the release in
`core-ref.txt`. `mypy` runs in **strict mode** over `tests/` as well as `claudia/`
(both since 2026-09-08, the same configuration as ibkr_core_mcp; the fetchers in
`dashboard_data` take read-only Protocols, so a test double type-checks without casts).

**Run the whole line locally before pushing, in CI's order.** CI stops at its first failing
step, so a red `ruff format --check` hides whatever mypy or pytest would have said — that is
how ibkr_core_mcp run 34082479743 masked two real mypy errors on 2026-09-07. `ruff format` is
a gate since that date; the whole repo was reformatted in one dedicated commit first. The
same four commands are `.githooks/pre-push`, which refuses a push that would go red — enable
it once per clone with `git config core.hooksPath .githooks` (Dev Setup step 3); `git push
--no-verify` bypasses it on purpose. Branch protection cannot do this job for a direct-push
workflow: a required status check rejects every push whose commit has not already passed CI,
which a direct push never has. CI skips
more tests than a local run does (29 against 4 on 2026-09-08): the extra skips are the suites
keyed on git-ignored account fixtures and the local conversation corpus, absent from a fresh
clone by design — not a regression. Three git-ignored personal documents are absent there
too, which is why the docs gate treats a git-ignored pointer as a local one.
**A `git worktree` has the same gap, for the same reason** — `git worktree add` does not copy
git-ignored files, so a suite run inside one silently skips those suites. Measured 2026-09-15
on the startup-briefing branch: **32 skips in the worktree against 7 in the main checkout**,
from an identical 2,027 collected. Those 25 tests only ran, and passed, after the merge.
**Verify a merge from the main checkout, never from the worktree the work was built in.**

**A bare `pytest` collects `tests/` and nothing else** (`testpaths` in `pyproject.toml`, gap #116,
2026-11-24). pytest does not read `.gitignore`: in the main checkout it also loaded what the probe
folders under `docs/plans/` held, which stopped the pre-push hook's collection with 24 errors.
Every test runs as before, measured test by test, and `tests/test_collection_scope.py` fails on a
test module put anywhere else, because nothing would run it and nothing would say so. A path on
the command line is still collected wherever it is.

**The `live_api` marker exists because local validation cannot prove API acceptance.** During
the 2026-07-27 guardrail work, three separate defects passed a docs read *and* a green suite
and would each have returned a 400 on every request: `exclusiveMinimum` and
`additionalProperties: true` in the tool schemas, and a `role: "system"` message placed after
an assistant turn. `jsonschema` validates that our schema is valid JSON Schema; it says
nothing about what the endpoint accepts. **Probe the live API before adding any JSON Schema
keyword or changing a message-role placement** — the published support list has been wrong in
both directions (`minLength` is accepted despite being documented as unsupported). Evidence
table: `claudia/proposal_tools.py` module docstring.

No test carries the `integration` marker (registered in `pyproject.toml`, meaning "live IBKR
gateway") — live IBKR verification is done manually and recorded in
`docs/project-status.md` § Live Test Log. ibkr_core_mcp's own integration suite lives in
that repo.

---

## Conventions

- **API Docs First**: never assume endpoint behavior, error codes, or field names from
  memory. Always `WebFetch` the official doc before writing any error message, fix, or
  diagnosis. Cite the source URL in the error string and commit message. This rule exists
  because two production bugs went undetected for months and were caught instantly once
  docs were checked. Full source table: `docs/api-reference.md`
- **All plans live in `docs/plans/`, and the directory is git-ignored** (dated
  `YYYY-MM-DD-<topic>.md` filenames — designs, implementation plans, and workflow-executed
  plans alike). Plans are personal working documents: kept local + Google Drive, never
  committed (user rule 2026-07-24). Never create a `docs/superpowers/` directory — this
  overrides any skill's default plan location. (The 2026-07-14 docs reorg dissolved
  `docs/superpowers/` into `docs/plans/`; a skill default recreated it on 2026-07-22 and it
  was re-dissolved on 2026-07-24, same day the directory went git-ignored.) `docs/plans/...`
  paths in tracked docs are pointers into the local archive, not repo files.
- `context.md` / `principles.md` define ClaudIA's persona and trading rules. Hot-reloaded
  mid-session, never commit either file. Loading/versioning mechanics: `docs/context-loading-reference.md`
- Prompt caching uses 3 breakpoints (tools → system → messages). Mechanics and live-verified
  numbers: `docs/context-loading-reference.md`. Design rationale and the three-round
  consistency review: `docs/plans/2026-07-03-prompt-caching-upgrade.md`

---

## Hard Rules for Developers

These rules must never be violated when extending ClaudIA:

1. **Never add a tool that calls `place_order`, `modify_order`, `cancel_order`, or
   `reply_order`.** *Proposing* is a tool call (`propose_order` / `propose_cancel` /
   `propose_modify` / `propose_bracket` / `propose_attach` — schema-validated, local
   handlers, no IBKR reachability). *Staging* is
   a UI-layer action triggered by a physical button click. The rule forbids the second as an
   LLM capability, not the first.
2. **Never log or expose `ANTHROPIC_API_KEY`** in UI output, logs, or error messages.
3. **Never modify the hardcoded safety block** in `claudia/agent.py` to weaken constraints.
4. **Never inject conversation history directly into the system prompt.** History must be
   added as `role: user/assistant` message objects to prevent prompt injection.
5. **ibkr_core_mcp is read-only from claudia_ui's perspective.** Never bypass `ClaudeToolkit`
   to call `IBKRClient` directly from within an LLM tool handler.

---

## Order Staging (safety-critical — summary only, full spec: `docs/order-api-reference.md`)

ClaudIA **cannot** place, modify, or cancel orders autonomously:
1. ClaudIA calls `propose_order` (or `propose_cancel` / `propose_modify`, or since
   2026-10-18 `propose_bracket` / `propose_attach`, gap #36) — declared in
   `claudia/proposal_tools.py`, `strict: true` for the first three. It reaches nothing: the
   handler records the proposal and returns a `tool_result`. There is no text format for a
   proposal.
2. `agent.py` hands the recorded `tool_use.input` to the `MessageSink`
   (`send_order_proposal`); `PanelMessageSink` routes it to
   `panel_order_flow.render_order_proposal()` → a Panel message with a blue
   **`STAGE ORDER`** button beside a red **`DISCARD`**. Every order-card label and colour is
   defined once (labels in `order_flow`, colours in `panel_order_flow._ORDER_BUTTON_COLORS`),
   agreed with the operator 2026-09-24 (gap #67): blue validates, red throws away or removes,
   neutral leaves in place, "CANCEL" only on the button that cancels a live order. Tests find
   each button **by its label** and click it, because the real risk is a label on the wrong
   handler.
3. Click → `panel_order_flow`'s handler → `order_flow._execute_staged_order_core()` →
   **Gate 1** (Touch ID — **once per order write**, as IBKR Mobile and TWS ask once per
   placement, modification or cancellation; IBKR's precaution replies validate through their
   own dialogs on the write's `OrderWriteAuthorization`, 2026-09-11) → **Gate 2** (AppKit
   dialog, values in bold, green/red banner by side,
   **SEND TO IBKR** button, a 60 s timeout that leaves the order as it was, Return key disabled). The pre-gate chat message names the Gate 2 button of its own path (`SEND TO IBKR` / `MODIFY ORDER` / `VALIDATE` on a cancel, copies held to the installed core by a contract test; the bracket and attach cards end at the core's bracket dialog, `SEND TO IBKR`) and says what a timeout leaves in place, never "auto-cancels" (gap #67, 2026-09-25). What the dialog answered is read off the core's exception type, never off its words: a network timeout on the write is not the dialog's (2026-11-24).
4. `IBKRClient.place_order()` fires only after both gates pass.

- **Order parameters are immutable**: ClaudIA must use the user's exact values (symbol,
  action, quantity, price, order type, TIF). No rounding or "helpful" adjustment. A risky
  parameter gets a text warning, never a silent change — changing a parameter requires
  explicit user approval in a follow-up message. Enforced in `claudia/agent.py` system
  prompt and in memory (`feedback-order-parameter-immutability.md`).
- **`outside_rth`** (2026-09-04): IBKR simulates stops on US futures and triggers them only in
  regular trading hours unless the `outsideRTH` attribute is set. The proposal carries it as a
  nullable boolean — `null` sends nothing, the user's `true`/`false` goes verbatim — on
  `propose_modify` too, and it is shown in the approval text, the Gate 2 dialog and the Orders
  tab (`—` there = not reported by IBKR, never "No"). Sources: `docs/order-api-reference.md`
  § Stop orders on US futures.
- **Display-only keys** (2026-09-10): `_`-prefixed keys on an order body (`_companyName`,
  `_multiplier`, `_multiplier_unknown`, `_currency`, `_changes`, `_current_description`) exist
  for Gate 2 only and are stripped by `client.py` before the POST on place **and** modify. The
  three dialogs draw from one typed row builder (`order_confirm._order_rows`); the reply chain
  IBKR sends before accepting a write is persisted as `ibkr_replies` on the decision row — the
  store no longer keeps only the terminal response. Since 2026-09-11 a **stock** proposal
  carries `_companyName` and `_currency` too (gap #49: a share price is money, so it shows its
  ISO code; a future's price is index points and shows none), and **every outcome after the
  button leaves a decision row** — `trade_refused` / `modify_refused` / `cancel_refused` with
  the stage, the reason and the reply log as far as it got, `*_rejected` with IBKR's payload,
  `*_dispatched_unverified` when the write landed and the reporting failed, or when its
  connection was lost before IBKR answered — never "nothing was sent" (gap #50: a DO NOT SEND
  used to leave only `trade_proposed`, and a declined precaution lost its record). A refusal before Gate 1 — no conid, no order id, no tradeable future — is stage `before_gates`
  (`RefusedBeforeGatesError`, gap #80, 2026-09-28: six such exits reported and returned,
  so they wrote nothing).
- **Attached profit taker / bracket orders (gap #36): BUILT 2026-10-18 on branch
  `bracket-orders`, waiting for the core 2.2.0 pin.** Two tools, one child shape:
  `propose_bracket` (a new order plus a profit taker and/or a stop loss) and `propose_attach`
  (ONE child on an order already working; a profit taker AND a stop loss are two calls). A
  child is the parent's size, the opposite side and the same contract — derived on the order
  path (`order_flow._child_ticket`) or by the core from IBKR's record of the parent, never
  typed; its TIF is the parent's unless it states an equal or shorter one, never longer
  (IBKR overrides a longer child TIF with the parent's — refused at the proposal and by the
  core, and both TIFs are explicit and bold on the card and the dialog, operator rule
  2026-10-18). IBKR takes a bracket as one request — an `orders` array where the parent carries
  `cOID` and each child `parentId` equal to it — and holds the child until the parent fills;
  the response order is not the submission order, so the legs are paired by identifier
  (`pair_bracket_response`, `attached_entry`), and a pairing problem is said and recorded,
  never reported as success. The parent gets IBKR's **All or None** where IBKR's product
  list allows it (stocks, options, bonds — never futures: refused on CME, NYMEX and COMEX),
  and a multi-lot parent without it gets the red partial-fill line on the card and on Gate 2:
  warned, never refused. IBKR's own whatif of the array runs before any gate, and a refusal it
  answers in a 2xx body (`error`, measured 2026-10-19: a margin shortfall) refuses there too, so
  no Touch ID is spent on an order IBKR has already refused. Both cards end
  at the core's bracket dialog (`SEND TO IBKR`); the cores are `_execute_staged_bracket_core`
  and `_execute_attach_core`, one `trade_staged` row per leg naming its parent and siblings; a
  held child is said to be held, never "working". On the Orders tab each bracket is one band,
  folded by its arrow and open by default (gap #105, operator 2026-11-06): the parent's row in
  bold, a `Role` column (Parent / Child / Single order), BUY green and SELL red on every order.
  A child reads `held (parent N)` while its parent is in the book; once the parent has left it,
  IBKR's own status word for the child with `· parent N executed` or `· parent N cancelled`
  when IBKR's status read of that parent says so (`ParentStatusCache`, one read per absent
  parent), and `· parent N not in the book` when it gave no final word — a parent leaves the
  book when it fills and when it is cancelled alike, so a fill is never inferred from an
  absence (`Submitted` there is a released child working, seen live 2026-10-19). A child
  inherits its parent's origin. The table is redrawn only when the book changed, because
  reassigning its frame re-opens every folded band; a header sort re-orders rows and bands, so
  the parent is told by its bold row and its Role, never by its place. A cancel
  or modify of a bracket leg says what IBKR does to the other legs before Touch ID, and the cancel
  details carry the two OCA keys the core's dialog draws its ⚠ rows from (2026-10-19). **Never
  approximate it with two independent proposals** (user rule 2026-09-07, a non-overridable
  section of the safety block since 2026-10-18): a standalone opposite-side limit is live
  immediately and can open the wrong position. Finding and sources:
  `docs/order-api-reference.md` § Attached profit taker.
- Modify requests require the **full original order**, not a diff (IBKR API requirement).
  `propose_modify` carries the replacement order in its top-level fields plus a `changes`
  array of `{field, previous_value}` objects, used only to render the before/after diff.
- **Placement resolves no symbols. Every sec_type except FUT requires a `conid` already in
  the proposal** (`order_flow._needs_conid_text`, 2026-08-05). The order path used to fall
  back to `search_contract` → `contracts[0]`, which is `/iserver/secdef/search`: no `isUS`,
  no currency, and an undocumented result order, so `contracts[0]` for IGV is the *Mexican*
  listing — the defect ibkr_core_mcp had already removed from every read path. FUT is the
  one exception, resolved by front month via `get_futures` — the earliest contract **still
  tradeable**, decided by the **earlier of `ltd` and `expirationDate`** (gap #58, 2026-09-20;
  corrected by gap #71, 2026-09-24). "Lowest `expirationDate`" was the rule until #58 and was
  not safe: IBKR keeps returning a contract after its last trade date, so a bare root resolved to
  an expired one for days after each roll. #58's `ltd` was generalised from ES, where it is the
  earlier date; **for NYMEX energy (CL, NG) IBKR's `ltd` is the first day of the contract month,
  after trading has stopped** (CLV6: `expirationDate` 20260922, `ltd` 20261001), so after each
  monthly roll a bare `CL` resolved to the expired contract for as long as IBKR still listed it —
  CLV6 was listed two days after it expired and gone by day seven (2026-09-24, 09-29); `ltd` alone
  would have allowed nine. The core has the same rule since 2.2.0 (register
  F16), under private names, so ClaudIA's copy stays until it has a public one. **HARD RULE (gap #71, operator 2026-09-24): an expired future is
  never staged** — the model usually supplies the conid from that core resolver, so the order
  path refuses any FUT whose `/iserver/contract/{conid}/info` `maturity_date` is today or
  earlier, or unreadable (fail-closed), **before Gate 1**, from the contract read it already
  makes (`ContractNotTradeableError`, stage `contract_not_tradeable`). FOP is not covered.
  This costs nothing: the model gets its conid from `get_market_snapshot` or `preview_order`,
  which route through the authoritative resolver and name the contract with its conid (the
  preview since core 2.2.0; until then it printed only the symbol, and on 2026-10-08 a futures
  proposal carried none — gap #96). **Every real placement proposal from 2026-07-10 to
  2026-08-05 carried one** (measured over the full order history that day). Do not
  "restore" symbol resolution here — re-implementing it would put a second, drifting
  definition next to the authoritative one.
- `strict: true` enforces types, `enum`s, required keys and closed objects at the API
  boundary — for the three original tools. **`propose_bracket` and `propose_attach` are
  non-strict** (2026-10-18): the API caps union-typed parameters at 16 across all strict
  schemas in one request, the three originals carry 10, and its internal grammar limit
  refused every four- or five-strict-tool layout even at 14 (the probe record in
  `claudia/proposal_tools.py`). For those two, `agent._schema_defect()` enforces the same
  declared schema in-process before any field is read, keyed on the declaration's own
  `strict` flag; what is lost is constrained decoding, and an invalid call is refused with a
  tool result like a defective one. **Seven** guarantees no schema can express are checked by `_proposal_defect()` in
  `claudia/agent.py`: positive quantity, non-blank `symbol`, non-blank `order_id`, no
  duplicate `changes` entries, `outside_rth` strictly boolean-or-null, every present price a
  finite non-zero number, and a priced `order_type` carrying the price it is priced by. A
  defective proposal is **rejected whole and never repaired**: the model gets an honest
  `tool_result` saying no button was created. The last two were added 2026-09-14 — a schema
  can say "number or null" but not "null only when the type is MKT", and `number` admits NaN
  and zero, which are not prices. Negatives stay legal: crude has printed below zero.
- **Narrated actions (2026-09-11):** a turn that ran no tool and still claims a tool result
  or an order action is withdrawn before display and retried once (`_RETRIES_PER_TURN`,
  `tool_choice: any` on the first request where the model is probed for it); a contradicted
  turn is never replayed as the model's words again (`message_withdrawals`); `propose_modify`
  is refused unless `get_order_status` ran in the same turn; refused / rejected / unverified
  clicks replay on the operator channel. Mechanism and measurements:
  `docs/agent-behavior-reference.md` §4d.

---

## ibkr_core_mcp Dependency

A PyPI dependency (`ibkr-core-mcp>=2.0.1,<3`), pinned for CI to the release in
`core-ref.txt`; `pip install -e ".[dev]"` brings it in. Dev Setup step 3 above documents the
editable override for working on both repositories at once, and the re-install that override
needs after ibkr_core_mcp adds, renames or removes a module — a PyPI wheel never needs it. No
Panel restart needed for tool definition changes; restart required for Python module
changes. Full tool catalog (40 core + 4 optional web-scraper = 44 total, verified against
`TOOL_DEFINITIONS` 2026-07-30): `ibkr_core_mcp/docs/tools-reference.md` — check there
before adding/debugging a tool. Recent additions log: `ibkr_core_mcp/CHANGELOG.md`.

`self._all_tools` in `claudia/agent.py` is **not** just that catalog: it is the toolkit's 44,
plus the TradingView extras when the sidecar is up (17 curated), plus 5 local utility tools
(`_LOCAL_TOOLS`) and the 5 `PROPOSAL_TOOLS`, both declared in claudia_ui. The proposal tools
are appended last so the tools cache breakpoint on the final entry stays stable.

No extras (e.g. `[server]`) are needed for the install above; `[scraper]` is the one that
matters, and it is not pulled in by the dependency — see Dev Setup step 3. `websockets` — the sole
runtime dependency of `IBKRWebSocket`, which `claudia/execution_listener.py` uses
unconditionally for live P&L/execution tracking — is a base dependency of ibkr_core_mcp, not
gated behind an extra. (It briefly wasn't: a bare install used to leave `websockets` missing
and `ExecutionListener` would silently retry-loop forever on `ModuleNotFoundError`. Fixed
ibkr_core_mcp-side by moving `websockets` out of `[server]` into base `dependencies`, since
`IBKRWebSocket`/`AlertManager` are core public API, not server-only.)

### Release batching — core changes accumulate into ONE release

**A window is OPEN since 2026-09-28** — branch `release/2.2.0` in the worktree
`../ibkr_core_mcp-2.2.0`, cut from `v2.1.0` (`41487a1`) and pushed; the forward-compat lane
checks it out; core `main` stays at the tag. The previous window (2026-09-21 → 09-22) shipped
as `2.1.0` and `core-ref.txt` moved to it the same day. What follows is the practice, and it
describes today.

**The practice (operator decision 2026-09-25, reaffirmed 2026-09-26).** Core changes driven
from this repository are accumulated **on a release branch in a separate `git worktree`** —
never on core `main`, which stays byte-identical to its release tag (`v2.1.0` = `41487a1`)
until the batch is finished, validated and reviewed — and released together, because releasing
each one would cost a version number for a one-line fix. **No intermediary commit reaches core
`main`**: the branch carries the work record, `main` receives one merge, then the tag and the
release. Meanwhile this repository keeps running and importing the *released* core (the
developer override points at the `main` checkout, which is that release), and nothing on
claudia_ui `main` references the branch. This is Keep a Changelog's `[Unreleased]` section used
for exactly what it is for — "Keep an `Unreleased` section at the top to track upcoming changes
… At release time, you can move the `Unreleased` section changes into a new release version
section" (https://keepachangelog.com/en/1.1.0/) — and the core's CHANGELOG already declares
that format. Until 2026-09-25 the batch lived on core `main` itself (the 2.1.0 window); the
worktree is the change.

**Which core you are actually running** — ask, never assume. `pip show ibkr-core-mcp` reports
the *checkout's declared version* when the developer override (Dev Setup step 3) is in place,
which is not the same claim as which code is imported: the checkout and the release can
declare the same version. `python -m claudia.install_check` reads PEP 610 provenance and
prints `editable` / `index` / `directory` / `unknown`. **Run it from this repository's root**
— from another repository's root it can resolve different metadata and answer `index` for an
editable install (measured 2026-09-22, from `../ibkr_core_mcp`). Measured 2026-09-22 after the
bump: `editable`, metadata `2.1.0`, and `tests/security/test_cross_repo_contract.py` green
with **`CLAUDIA_CORE_UNPINNED` unset** — the override satisfies the supported-release
assertion for as long as the checkout's declared version equals the pin, so do not set it.

**While a window is open, the blocking `test` lane installs the pinned release from PyPI, and
the developer override points at the `main` checkout — the same release — so a public name that
exists only on the release branch fails locally AND in that lane, and both are working
correctly; from here it is visible only through the forward-compat lane, which checks out the
branch, or a local, uncommitted override pointed at the worktree.** Keep such work on a branch, do not
merge it, and report it as blocked on the next core release. Measure the gap rather than
trusting a list: walk every top-level function, class and public method under `ibkr_core_mcp/`
at both refs (the command is in
`docs/plans/2026-09-07-attached-profit-taker-bracket-plan.md` § Phase 1) and
count `TOOL_DEFINITIONS` with AST at each ref — it is a list literal, and a count edited by
hand is how that claim drifted twice. The 2026-09-21 measurement is now history: the six
bracket-seam names it warned about are all in 2.1.0, so calling them no longer fails any lane.
**The bracket build itself is still deferred** (Known Gaps #36) — the seam being importable is
not the same as this repository expressing a bracket, and it still has zero call sites here.

**While a window is open, do not:** commit to core `main` (the batch lives on its worktree
branch); change `core-ref.txt`; tag, release, or bump the version of `../ibkr_core_mcp`; loosen
the `ibkr-core-mcp` range, add `--pre`, or repoint the dependency at a git ref; point the
developer override at the worktree except for a local, uncommitted integration check that is
pointed back before anything is committed; add `continue-on-error` to the `test` job, set
`CLAUDIA_CORE_UNPINNED=1`, or skip `tests/security/test_cross_repo_contract.py`; merge to
`main` with CI red.

Nothing here can publish by accident. `publish.yml` triggers only on `release: [published]`
and `workflow_dispatch` (TestPyPI only), and the `pypi` environment requires the owner's
manual approval (`required reviewer = the owner; deployment tag rule v*`). A push, a merge,
even a pushed tag, publishes nothing.

**When ClaudIA needs a core change:** make it on the release branch in its worktree — agreed
2026-09-26 for the next window: branch `release/2.2.0` (the core's own `release/2.0.1`
precedent), worktree `../ibkr_core_mcp-2.2.0` (a sibling, named after the branch), cut from
the tag so the base is provably the release: `git -C ../ibkr_core_mcp worktree add
../ibkr_core_mcp-2.2.0 -b release/2.2.0 v2.1.0` — done 2026-09-28. **ClaudIA pivots to the next core only when
it is released** (operator 2026-09-26): `core-ref.txt` moves to the published version, never to
the branch; the one exception is testing and validating the pre-release — a local, uncommitted
override pointed at the worktree, pointed back before any commit, and the informational
`forward-compat` lane, whose checkout ref is set to the branch when the window opens and back
to `main` in the same commit that moves the pin. Add an entry under `## [Unreleased]` in the core's CHANGELOG
— that entry *is* the next release note, written while you still remember why; run the core's
four gates **in that worktree, bare, unpiped, as four separate commands** (`ruff check .`,
`ruff format --check .`, `mypy`, `pytest -m "not integration"`) and its integration suite
against the live gateway where the change touches IBKR; commit and push **the branch**. Never
`main`, never a tag. The ClaudIA-side half of a change that needs a name only the branch has
goes on a claudia_ui branch and is merged only after `core-ref.txt` moves to the release that
carries it. If a module was added, renamed or removed, re-run the strict editable install from
Dev Setup step 3 once the pin moves, or this project keeps resolving the old set.

**Closing the window is the operator's step, in this order:** core `[Unreleased]` →
`## [X.Y.Z] — <date>`, `pyproject.toml` version, four gates, tag, GitHub Release, approve the
`pypi` environment, verify the install in a fresh venv, then move `core-ref.txt` here with a
commit message saying what changed in the core and why the bump is safe. **Moving the pin is
not only editing that file**: verify the published artifact against its tag (core-ref.txt
records the method and the 2.1.0 result), re-run the strict editable install so the override's
metadata declares the new version — otherwise the supported-release assertion fails against
stale metadata — and re-read every tracked sentence that described the old release's
behaviour. The 2.1.0 bump found one in `order_flow`, asserting that the pinned release
returned an array where it now returns a dict.


## Pointers

Plain file references below, not `@import`s — read on demand via normal file tools, not
loaded into every session's context automatically. Compliant with the official Claude Code
memory docs (verified 2026-07-10, https://code.claude.com/docs/en/memory): a bare `@path` is
a real import ("expanded and loaded into context at launch"); backtick-wrapping keeps it a
literal path instead. See `docs/plans/2026-07-10-claude-md-delink-imports.md` for
the fix that established this (75,480 → 2,910 tokens/session).

- **Security architecture** (the living design — read before changing anything a safety
  property rests on): `docs/security-architecture.md`. Principals and what each is *not*
  trusted for, the trust-boundary map, the **fourteen invariants** with the test that fails when
  each stops being true and an honest BUILT/PARTIAL/OPEN status per row, a dated decision log,
  and the known limits stated plainly rather than implied. The control inventory and
  vulnerability reporting are `SECURITY.md`; point-in-time evidence is `docs/audits/`.
  **Facts the core owns are pointed at, never restated here** — a copied gate policy was wrong
  for three days after ibkr_core_mcp changed, and the 2026-09-13 audit found six such stale
  claims. The change recipes in § 10 are the short version of what a new tool, a new UI
  surface, a new button or a new core import each have to do.
  **One item there is a running-the-app rule, not a coding one** (§ 9, 2026-09-14): web
  research and live account data are kept in **separate ClaudIA sessions** — each browser tab
  on `localhost:8001` is an independent session — because a hostile page can steer the model
  into fetching a URL that carries account figures in its query string, and every public host
  is allowed by design. Nothing enforces the separation; § 9 records the three ways it leaks
  anyway (a fill reaches *every* open session) and the two gates that were designed and
  deliberately not built.
- Connectivity (IBKR/GDrive/TV status lights, check logic, reconnection flows): `docs/connectivity.md`.
  Since 2026-09-03 the lights are the colours of the action bar's buttons under the chat, and a
  click **reconnects** (IBKR through the session owner's read-only pre-flight, never a forced
  re-login); session-level events go to the collapsed **System log** card, not the chat —
  routing rule and button table in `docs/panel/ui-customisation-reference.md` §2.6.
  **Before opening the IBKR login page — from a script, a button, or by hand — run
  `python -m claudia.gateway_preflight`** (read-only: two GETs, never a write — and after a
  `[FREE]` reading one read of the gateway's own log, the only place a login IBKR *refused*
  shows: `[REFUSED]`, gap #93, 2026-10-12). Only one
  brokerage session exists per username across Client Portal, TWS and IBKR Mobile, so a
  needless re-login is what escalates into the IB Key challenge/response, and some login
  failures *cannot* be fixed by retrying. The case that cost days on 2026-08-05: the gateway
  held an SSO session issued to **IBKR Mobile**, so it could not authenticate as itself —
  visible only in `/sso/validate`'s `CLIENT_APP`, while `/tickle` showed `userId` populated,
  `ssoExpires` renewing and `competing` *false*. `POST /logout` could not clear it (three
  ticklers renewed it every 60s); `docker restart` could. Recovery: `./scripts/gateway-reset.sh`,
  which refuses to run against a healthy session, a refused login or one IBKR is still
  answering (a restart did not clear a refusal on 2026-10-08 — refused again under two minutes after one — and would cut off a login being validated). A
  refusal was cleared on 2026-10-08 by one login on IBKR's website, then one gateway login. Full diagnosis
  and verdict table: `docs/ibkr-gateway.md` § A borrowed session / § Refused after "Client
  login succeeds" / § Runbook
- Panel implementation (serving model, session lifecycle, MessageSink seam, widget gotchas,
  headless button testing): `docs/panel/panel-reference.md`
- **UI customisation** (what is set and how to change it — theme default + per-tab URL
  override, ClaudIA's avatar, user label, Send-only footer, no reaction icons; the costed menu
  of next easy changes; phase-2 candidates): `docs/panel/ui-customisation-reference.md`.
  The theme is set **per session**, never on `pn.extension()` — a global theme silences the
  `?theme=` override (Panel reads the global slot first). Panel's only built-in theme switch
  (Fast template) is a page reload, i.e. a new ClaudIA session — do not add it as a "toggle".
- Panel UI design & styling (no-styling baseline, shadow-DOM constraint, scraped styling
  surface, proposed restyle direction): `docs/panel/ui-design-reference.md`
- Panel component model (object taxonomy, the real class hierarchy, the Param foundation,
  the four interactivity APIs and how they rank, and the four routes to building a component
  of our own): `docs/panel/component-model-reference.md`
- Panel data surfaces — Tabulator/Number/ECharts, the `pn.extension()` gate, side windows,
  stream/patch + connectivity, the editing / buttons / selection toolkit for a write surface
  (§2.2.1, scraped and probed 2026-10-08), and 40 measured gotchas (16 onwards found live against the
  account): `docs/panel/data-surfaces-reference.md`
- **Live dashboard** (KPI strip · Positions · P&L, shipped 2026-08-04): the three modules in
  the diagram above. Read `claudia/dashboard_data.py`'s module docstring first — it carries the
  realised-P&L rule, the T+1 gap, and the source table for every figure. Two invariants that
  must not be relaxed: a failed poll republishes the previous `as_of` (so staleness stays
  visible instead of being masked by a fresh timestamp), and **every** `Tabulator` —
  positions, the working-order book and the fills list — is `disabled=True` with **no**
  click/edit handler bound (Hard Rule 1, asserted over every `Tabulator` the tabs contain in
  tests, not over a fixed one). The order
  book is where that matters most: it is the one surface where a click could plausibly be
  wired to "cancel this", and cancelling stays behind `propose_cancel` and both gates.
  `DashboardSnapshot.orders` is `tuple | None` because `()` ("nothing resting") and a
  failed lookup are opposite claims — never render an empty book for an unknown one.
  **Fills tab (gap #68, 2026-09-25, between Orders and P&L):** the executions not yet on a
  statement — membership by execution id against Flex, the Daily tab's rule, no trade date
  derived — one row per IBKR execution with the execution ID verbatim, so the chat's fill
  message and IBKR's own record can be checked against it at a glance. **Name and Currency
  are IBKR's contract info by conid** (operator, same day: "the correct source"), never the
  trades row's own strings — the row carries no currency and its name sits beside its own
  ticker, so a by-conid read is a second check that "F is Ford, in USD"; a dash until read.
  BUY is green and SELL red (the palette's up/down pair) through the same pandas Styler the
  Positions table uses. It reads the same
  fetch as the Avg entry column and the Daily tab (`PendingWindow.fills`); the poller now
  refetches `/iserver/account/trades` when a position's **quantity** moves as well as when
  the realised figure does, because an opening fill moves no realised figure (until then an
  opening fill reached neither surface until something later closed). `pending is None`
  renders "unavailable", never an empty list.
  **Flex is the only source of a trade date (gap #69, operator 2026-09-24).** A live fill
  carries a UTC time and no trade date, so it is **pending** if and only if its
  `execution_id` is not yet a Flex `execution_key`, and pending realised P&L is its own
  "Not yet on a statement" window (the P&L pane's **Daily** tab; its heading says "Not yet
  on a statement · Flex statement through <date>" — the statement's own `toDate`, the one
  date every "through" on the dashboard and the opening line print, never the newest trade
  date (operator 2026-10-20) — which can include an earlier day while a statement is late),
  never placed in a dated window. **Every dated window — week, month, YTD — and
  the week tile are to date: settled plus the pending part, both named on the tab** (operator
  rule 2026-09-29, gap #82: "flex realised + realised new", "one rule is the only way"; a
  flat week had read as down by the whole pending amount, and Monthly read +4,037.77 with
  +3,307.92 realised). The curve is Flex's settled days plus one last point at the window's
  end for the part not yet on a statement (placed at today, because a pending fill has no trade
  date), and since 2026-10-20 it starts at zero on the window's first day (`from_zero`: a
  to-date window stands at nothing before its first trade, so one trading day is a curve; the
  daily bars take no anchor). **The YTD chart is one point and one bar per week, every week of
  the year so far** (operator 2026-12-16, gap #130, `weekly_series`): Monday-to-Sunday weeks, a
  week without trading at 0, the current week at full width with the pending part inside it, so
  a week is final once its last statement is in. Weekly and Monthly stay one bar per trading
  day. On every view a bar stands in the middle of its day or week, under its own step, and is
  as wide as that day or week, never as the spacing.
  The Daily line's book is every Flex execution of a contract plus the fills not on a
  statement yet (`flex_fills` + `build_book`), so a contract is never declined by a
  fill-window edge — the seven-day window alone had declined CL when its first fill closed a
  lot opened before it, hiding +1,775.84 (2026-09-29, reconciled to the ledger to the cent).
  Never bucket a live fill by its UTC date, its ET date, or a calendar library: each
  disagrees with IBKR's trade date (evening futures, CME holiday sessions).
  **The two realised figures on that screen are different quantities — never add them or
  "fix" one to match the other.** Ledger `realizedpnl` is today only; the week/month/YTD
  windows are Flex, which is T+1 and never includes today. They also use different day
  boundaries: Flex on IBKR's session date, the ledger on IBKR's **accounting** roll —
  measured 2026-08-05 as late-ET-evening **at an hour that varies**, and **not midnight**
  in ET or UTC, so late in the evening the "Realised today" tile can already be on
  tomorrow. (It was documented as a calendar day until that measurement.) Midnight ET,
  midnight UTC and a fixed clock hour were each killed by a reading, the last by a
  37-read watch that ended exactly on the surviving bracket's bound with the field
  unmoved. **Do not put a specific time in user-facing text** — a claim the user can
  check against the clock is worse than a vague one if it is wrong. Those two differences
  are why they disagree on screen. Futures realised there is **entry → exit at the traded prices, not
  settlement-relative** — a lot opened at 80.84 and closed the next trade date across a
  75.77 settlement still reports against 80.84.
  They are additionally defined on different cost bases — ledger on IBKR's real-time
  `avgCost`, Flex on the statement basis — but **that divergence was measured on 2026-08-05
  and did not appear**: the CRM close read −2,810.47 on both, to the cent, and the earlier
  ≈−252.60 counter-figure was a projection, not a measurement. Do not restate it. Evidence
  at `dashboard_data.REALISED_LEDGER_WINDOW` and `RealisedWindow`.
  The positions table leads with **"Avg entry"** — the average price of
  the open lots, FIFO over the account's own fills (`dashboard_data.economic_entries`) —
  and shows IBKR's basis beside it: a basis is a fiscal figure, and a trader sizing an exit
  needs the level actually traded at. The reconstruction publishes a number **only when it
  independently reproduces IBKR's own position quantity**, and a blank cell means it declined.
  That check was called the whole safety argument until **2026-08-10 disproved it**: CL closed
  both open lots and reopened two more inside one session, so a book that stopped at the last
  statement reproduced IBKR's `2` exactly and certified 77.185 for lots bought at 82.05 — and
  the pane turned the gap into a **+9,734.72 USD** claim that the unrealised P&L was "basis
  rather than market". Same quantity, different lots; no quantity comparison can see it. The
  input is what closes it: the book is every Flex execution plus the
  `/iserver/account/trades` executions Flex does not have yet (by execution id, gap #69),
  keyed on **conid** (never symbol), and **fills that
  could not be read (`None`, as against `()`) blank the column rather than certify the stored
  history**
- **Futures contract identity (2026-09-10, gap #37):** a bare root (`ES`) keeps meaning the
  front month, as IB does, and the resolved contract is named in IB's own strings on every
  surface: `get_market_snapshot` FUT results carry `_contract` (`local_symbol ESU6`, `month
  SEP26`, `expires`, `name`), `get_futures` is sorted by expiry with `front_month: true`, the
  approval text carries a `Contract: ESU6 · SEP26 · expires 2026-09-18` line, and on the
  Positions and Orders tabs `Symbol` shows the local symbol once contract info is read while
  `Name` carries IB's long name with the month (`E-mini S&P 500 · Sep18'26`). One definition:
  `claudia/contract_identity.py` (cached per conid, never a guess). `ESU6` is an output only —
  IB's search rejects it as an input (measured 2026-09-10).
- Panel folder hub (both references + dated research + smoke screenshots): `docs/panel/README.md`
- Startup flow, phase by phase (diagnose startup failures): `docs/startup-flow.md`
- Trade data sync (Flex vs live API, integrity checks): `docs/flex-query-setup.md` and
  `docs/trading-data-reference.md`. **Realised P&L = `SUM(flex_trade.fifo_pnl_realized)` over
  ALL trades — no open/close filter** (settled 2026-08-04 against IBKR's own annual statements,
  6/6 years exact). `flex_lot` is pre-wash-sale detail and must not be summed instead;
  `Trade == Lot + WashSale`. Both traps were live in this repo and are gated now.
- Market calendar (20 exchanges, futures schedules): `docs/market-calendar-reference.md`
- GDrive sync (folder layout, error handling): `docs/gdrive-sync-reference.md`
- TradingView integration (sidecar, curated tools, recovery): `docs/tradingview-reference.md` and
  `docs/tradingview-mcp-recovery.md`. **Since 2026-08-11 `execute()` post-processes every sidecar
  result**, so a payload in `claudia.db` need not match what the sidecar emitted: epoch fields gain
  a `<key>_utc` ISO sibling, a tool reporting success over its own empty result gains a
  `claudia_warning`, and oversized Pine `text` blobs become `<omitted: N chars>`. The seam is inert
  otherwise — 12 of 16 real payloads pass through byte-identical — and it fails open on anything it
  cannot parse. **Do not set `ensure_ascii=False` there**: it turns a JS-escaped lone surrogate into
  a string that cannot be UTF-8 encoded and crashes the `conversation_store` insert (tried and
  reverted 2026-08-11). Full table and rationale: `docs/tradingview-reference.md` § Result
  post-processing
- Web scraping — the 4 tools ClaudIA can call (`fetch_page`, `crawl_site`, `search_site`,
  `firecrawl_search`), paywalled-site logins, and what a blocked page looks like:
  `ibkr_core_mcp/docs/web-scraper-reference.md`. Two things that bite from ClaudIA's side:
  the tools need the `[scraper]` extra (`pip install "ibkr_core_mcp[scraper]"`) and fail only
  at call time without it, and **a fetch of a domain with a saved login profile opens a real
  browser window** — required, not a bug (§6 has the evidence).
- Environment variables (full reference): `docs/env-vars-reference.md`
- Conversation memory schema: `docs/conversation-memory-reference.md`
- API source-of-truth URLs (IBKR, Anthropic, Drive, Panel, libraries): `docs/api-reference.md`
- Known gaps, live test log, project status: `docs/project-status.md`
- Full documentation catalog (every doc in `docs/`, categorized): `docs/README.md`
