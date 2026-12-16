# Changelog

All notable changes to `claudia_ui` are documented here.

Format based on [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

This file starts at the PyPI switch below; earlier history is in the git log and in the dated
documents under `docs/`.

---

## [Unreleased]

### Security

- **Panel 1.9.6 or a later fixed release is required** (`panel>=1.9.6,!=1.10.0,!=1.10.1,!=1.11.0,!=1.11.1`).
  It brings the nine fixes of Panel's 2026-12-01 security release and the two of 1.9.5. Two of
  them closed something in ClaudIA: a web request could make the server import an installed
  module, and the error text of a tool step that raises would have been rendered as markup.
  `safe_text` no longer escapes on top of Panel: on a fixed Panel that showed `S&amp;P 500` in
  the System log. Upgrade an existing environment with `pip install -e ".[dev]"`; Python 3.11
  gets 1.9.6, 3.12 and later get 1.11.2.

### Changed

- **The yearly P&L chart draws one point and one bar per week**, every week of the year so far. A
  week without trading stands at zero, and the current week is drawn at full width with what is
  not yet on a statement inside it. Weekly and Monthly keep one bar per trading day. On every view
  a bar stands in the middle of its day or week.
- **The `store.db` Drive backup and the dataset check after a pull are the core's (core
  2.2.0).** ClaudIA backed `store.db` up to Drive `account_data/` after its own startup pull
  only, so a pull the model started mid-session left Drive's copy a version behind. Core
  2.2.0's `sync_flex_trades` makes the backup after any pull that changed the dataset, whoever
  started it, and validates the dataset after the pull. Its text, which is the startup line,
  says what became of the backup when a Drive folder is configured, and says so when the
  dataset fails validation. ClaudIA's startup sync no longer does either itself. Run over core
  2.2.0, each happened twice, once in the core and once in ClaudIA's own copy. Measured on
  2026-12-02 against the real core, with a recording stand-in for Drive:
  - a pull that changed the dataset uploaded `store.db` twice;
  - a dataset that failed validation showed the warning twice in the System log.

  The control, a pull that changed nothing, uploaded nothing.

  ClaudIA's fingerprint comparison, its upload and its post-pull validation are removed from
  `panel_app`. It no longer reaches into the core's private `_cache` for the upload; the chart
  pane's reads of it are unchanged. A failed validation still reaches the opening line, the
  model's context and the log, through the opening line's rewrite after the pull. Test,
  watched failing first: the startup sync makes no call on the core's Drive cache and writes
  one System log line, the tool's. Four tests of the removed code are retired. Each has a twin
  in the core's suite:
  - in `ibkr_core_mcp/tests/test_flex_query.py`: a pull that brings nothing new leaves the
    backup alone; a statement that lands on a live placeholder is a change; an unknown
    fingerprint backs up;
  - in `ibkr_core_mcp/tests/claude_tools/test_flex.py`: the sync reports a dataset that fails
    validation.

  `docs/startup-flow.md`, `docs/trading-data-reference.md`, `docs/connectivity.md`'s Drive
  table, the routing table in `docs/panel/ui-customisation-reference.md`, `CLAUDE.md` and the
  docstrings follow.
- **`ibkr_core_mcp` is installed from PyPI, not from a sibling checkout.** It is now a declared
  dependency — `ibkr-core-mcp>=2.0.1,<3` in `pyproject.toml` — resolved from
  [pypi.org/project/ibkr-core-mcp](https://pypi.org/project/ibkr-core-mcp/) (first release 2.0.1,
  2026-09-19, published via Trusted Publishing). Until now nothing in this repository's metadata
  declared the one library the whole application is built on: `pip install claudia_ui` produced a
  tree that could not import it, and the version range that works was written only in prose.
  The core's own guidance for consumers asks for exactly this specifier
  (`ibkr_core_mcp/docs/consumers.md` § "2.0.1 — the package is on PyPI").
- **`core-ref.txt` names a released version (`2.0.1`) instead of a commit SHA.** The file's job
  is unchanged — one source of truth for the release this repository is *supported* against —
  but what CI installs is now a version, so a SHA there would have been a second definition that
  nothing resolves. The immutability argument survives: PyPI refuses a second upload of an
  existing filename, where a git tag can be moved. The commit stays in the file as provenance
  (v2.0.1 = `4a70f8b`), verified by unpacking the published wheel and comparing it with the tag
  tree — 34/34 payload files byte-identical, none missing. The supported library code is
  unchanged by the bump: `git diff d88169c 4a70f8b -- ibkr_core_mcp/` is empty.
- **CI: the blocking lanes install the pinned release; only `forward-compat` still checks the
  core out.** `test` and `dependency-audit` no longer clone `stephus182/ibkr_core_mcp`; each
  reads the version out of `core-ref.txt` and installs it from PyPI, `dependency-audit` with the
  `[scraper]` extra as before. `forward-compat` keeps its checkout of core `main` and its
  editable install deliberately — early warning on *unreleased* changes cannot come from PyPI —
  and sets `CLAUDIA_CORE_UNPINNED=1`.
- Developer docs (`CLAUDE.md`, `README.md`, `SECURITY.md`, `docs/security-architecture.md`)
  describe the PyPI pin plus forward-compat design. The editable install remains documented as
  the *override* for working on both repositories at once.

### Removed

- **The chart's `30m` bar.** It was never a size IBKR offers: IBKR's table, and the core's,
  spells 30-minute bars `30min`, and `m` is a month. Under core 2.1.0 the request went out and
  IBKR chose what came back (measured 2026-08-03: 30-minute bars at `1m`, coarser at `3m` and
  `6m`, daily at `1y` and `2y`); core 2.2.0 refuses it before the request, so the item could
  only show that refusal. The Bar menu offers `1d` and `1h`, and a new test asks the core's own
  check (`client._bar_problem`) about every size it offers. `_infer_bar_label`'s docstring and
  `docs/panel/panel-reference.md` now say what that measurement shows, and that it does not
  show how IBKR read `30m`. 30-minute charts (`30min`, paged in 7-day chunks) exist on the core;
  offering them waits for a measured paged load.

### Fixed

- **The Weekly P&L chart no longer runs past today.** Its bars were as wide as the gap between two
  trading days, not as wide as a day.
- **The Drive sign-in is described as core 2.2.0 makes it: a command, never by itself.** With
  no usable token, `GDriveSync`'s error said "Authenticate via GDriveCache (ibkr_core_mcp)
  first", a flow 2.2.0 removed, and the Drive button's failure line ("token invalid or API
  unreachable") named no way out. Both now give the core's command with ClaudIA's own `.env` —
  "in a terminal with ClaudIA's .venv active, run python -m ibkr_core_mcp.gdrive_auth
  --env-file <ClaudIA's .env>" — from one function, `gdrive_sync.sign_in_instruction()`, and
  the button's line ends "then click Drive". The command is the core's `SIGN_IN_COMMAND`, not a
  copy of its text, and the path is quoted for the shell (operator, 2026-12-02: "use the core
  def and keep it consistent"). A test checks the instruction against ClaudIA's own reading
  ("need to make a test to remove any ambiguity"). It splits the instruction as a shell does
  and runs the core's own `main` on it, then builds `GDriveSync` as `panel_app` does, with
  only the token load replaced on each side. Both must ask for the same token file under the
  same scope. It failed first on a folder name with a space, and on three mutants: no
  `--env-file`; a command that differs from the core's (`ibkr_core_mcp.gdrive`); another
  scope. It compares text, so a correct copy of the core's command would pass it. It covers
  settings held in ClaudIA's `.env` as absolute paths and absent from the environment. A value
  set in the environment wins over the file, for the command as for ClaudIA, and a relative
  path is read from each process's own folder: `docs/connectivity.md` now says both.
  `SIGN_IN_COMMAND` joins the cross-repo contract's import list. The module's docstrings,
  `docs/connectivity.md` (with a row for a token file the core raises on, which signing in
  alone does not cure) and `docs/gdrive-sync-reference.md` follow. Seen live on 2026-12-02, in
  part: run as printed with ClaudIA's daily `.env`, the command named the token file that
  `.env` names and reported it usable. The shell was not checked for a `GDRIVE_*` value, which
  would win over the file. A token was already there, so nothing was signed in, and ClaudIA
  did not run: its own Drive code on this branch is seen live at the pin.
- **The startup Flex sync's check mark is earned, not a mark beside whatever the tool said.**
  `execute` returns text only, so a refusal (core 2.2.0's rate limit) or a
  handler's failure ("Could not resolve account ID…", an error) comes back as an ordinary
  result, and the line read `✅ <that text>`. The line is now `✅ Startup Flex sync — <the
  tool's own text>` when two things hold. The store holds, after the call, the newest statement
  that can exist (the rule that decided to pull, asked again). And the tool's text carries no ⚠
  of its own: core 2.2.0 reports its Drive backup, its validation, its archive and a stale or
  empty dataset that way.
  Otherwise the line is `⚠ …` at warning level, an unreadable store included. The text can
  lower the mark, never raise it (operator, 2026-12-02: "show ✅/⚠", then "agree" to the text
  lowering it). Tests: the happy path, a refusal that leaves the store behind, a ⚠ in the
  tool's text over a current store, and a stub store that holds nothing.
  `docs/startup-flow.md` and the routing table in `docs/panel/ui-customisation-reference.md`
  follow.
- **ClaudIA's own tool calls are recorded as the host's, not the model's** (core 2.2.0).
  `record_and_execute` — the seam behind the startup Flex sync, the coverage check and the
  chart's Load button — passes `actor="host"` to `ClaudeToolkit.execute`, whose audit record
  names the caller it is told of and says `model` when told nothing. The model's tool loop and
  `get_ledger` (reached by the model's `get_live_pnl`) keep the default. The eight assertions
  that checked the call without the keyword (`tests/test_tool_record.py`,
  `tests/test_panel_app.py`) expect it now. `docs/security-architecture.md` § 9 said the
  chart's Load was recorded as the model's; it now names the three calls as the host's.
- **The forward-compatibility CI lane now proves its editable override took, instead of
  printing a path.** That lane installs `ibkr_core_mcp` from a checkout of `main` over the
  PyPI copy; if the install silently failed, every seam assertion in it ran against the
  *pinned release* and passed for the wrong reason — and because the job carries
  `continue-on-error`, nothing turned red. The step ran `print(ibkr_core_mcp.__file__)` and
  exited 0 regardless. It now runs `python -m claudia.install_check --require-editable`,
  which fails the step. A version comparison could not have closed this: core `main` and the
  published release both declared `2.0.1` on 2026-09-19, nine commits apart, so the question
  has to be about provenance (PEP 610 `direct_url.json`), not version.

### Added

- **Tests: the core's tools reach the API non-strict** (core 2.2.0; tests only — nothing
  installed changes). `test_the_core_tools_are_sent_non_strict` builds the list ClaudIA sends
  from the real toolkit, with no network, and asserts that every core tool is in it, that none
  carries `strict`, and that at least one carries what strict mode refuses (a `maxLength` or a
  lookahead); it was watched failing on a mutant that set `strict` on one core tool.
  `test_live_api_accepts_the_core_tools_non_strict` (opt-in, `live_api`, two billed requests)
  sends that list, then as its control the same list with `get_order_status` strict, which must
  be refused with a 400 naming `maxLength` or the pattern; it prints the request's
  `input_tokens`. Not run yet: the operator runs it where ClaudIA's own store holds the key.
- `claudia.install_check.core_install_origin()` — `editable` / `directory` / `index` /
  `unknown` for the installed core, read from PEP 610 metadata, with `python -m
  claudia.install_check [--require-editable]` as its entry point. The module had no entry
  point before, so that command exited 0 in silence, which read exactly like a clean report.
- `tests/security/test_cross_repo_contract.py` asserts that the **installed** distribution
  version equals the pin, that the pin satisfies the declared dependency range, that each
  blocking CI lane resolves the core from `core-ref.txt` rather than from the floor, and that
  only `forward-compat` sets `CLAUDIA_CORE_UNPINNED`. The skip that variable triggers is scoped
  to the single installed-version assertion; every other contract check still runs under it.
- `packaging` as a declared dev dependency — the contract test needs real PEP 440 specifier
  semantics, and it resolved until now only because `pytest` happens to require it.
