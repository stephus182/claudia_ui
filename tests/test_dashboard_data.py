"""Tests for claudia/dashboard_data.py — the dashboard's pure data layer.

The realised-P&L fixture is the point of this module. It contains, deliberately:

  * a wash-sale-zeroed close (realises exactly 0.00),
  * an *opening* leg that realises (open_close_indicator='O' with a non-zero figure),
  * a live Client Portal row with no trade_date at all,
  * a non-USD trade,

because each of those is a way the plan's verified rule can be broken by a plausible
"improvement": adding an open/close filter, summing flex_lot instead, bucketing live
rows, or stamping USD on a mixed window. Every one of those mistakes was made for real
during the 2026-08-04 dataset rebuild.
"""

from __future__ import annotations

import sqlite3
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from claudia import dashboard_data as dd
from claudia.live_realised import LiveFill

# ── Fixture database ──────────────────────────────────────────────────────────

_TODAY = date(2026, 8, 6)  # a Thursday; its week starts Monday 2026-08-03

# (trade_date_iso, source, asset_category, currency, open_close, fifo_pnl_realized)
_TRADES = [
    # --- this week (Mon 2026-08-03 onwards) ---
    ("2026-08-03", "flex", "FUT", "USD", "C", -3516.98),
    ("2026-08-03", "flex", "FUT", "USD", "O", 0.0),
    # An OPENING leg that realises: a buy closing a short and opening a long. Filtering
    # on open_close_indicator would drop this and understate the week by 1071.75.
    ("2026-08-04", "flex", "STK", "USD", "O", 1071.75),
    # A wash-sale-zeroed close: a real closing trade whose entire loss is disallowed.
    ("2026-08-05", "flex", "STK", "USD", "C", 0.0),
    ("2026-08-06", "flex", "STK", "USD", "C", 250.25),
    # --- earlier this month, before this week ---
    ("2026-08-01", "flex", "FUT", "USD", "C", -100.00),
    # --- earlier this year, before this month ---
    ("2026-03-10", "flex", "OPT", "USD", "C", -1511.20),
    ("2026-02-02", "flex", "STK", "EUR", "C", -200.00),
    # --- last year: must never reach a YTD window ---
    ("2025-12-31", "flex", "FUT", "USD", "C", 9999.99),
    # --- a live row: no trade_date, no realised figure ---
    (None, "live", "FUT", "USD", None, None),
]

# (trade_date YYYYMMDD, fifo_pnl_realized)
# `asset_category` is on the REAL flex_lot — verified against the live store 2026-08-06
# (FUT 296, STK 405, OPT 4, FUND 2). A fixture without it is a double weaker than its
# dependency: it let `realised_by_type` and the breakdown windows pass here while failing
# against the real schema, which is exactly the class of gap this project has been bitten
# by before.
_LOTS = [
    ("20260803", "FUT", -3516.98),
    ("20260804", "FUT", 1071.75),
    ("20260805", "STK", -812.40),  # the pre-wash-sale detail behind the 0.00 trade above
    ("20260806", "FUT", 250.25),
    ("20260801", "STK", -100.00),
    ("20251231", "FUT", 9999.99),
]


@pytest.fixture
def store(tmp_path):
    """A miniature ibkr_core_mcp store carrying the traps described in the module docstring.

    Only the columns the dashboard queries are created — the real tables have ~90 each,
    and reproducing them would test the schema generator rather than these functions.
    Returns a read-only connection opened through the production `connect` helper, so
    the read-only-URI path is exercised by every test rather than being assumed.
    """
    path = tmp_path / "store.db"
    with sqlite3.connect(path) as w:
        # One row per statement, as the core's archive writes it; the newest `toDate` is a day
        # AFTER the newest trade (2026-08-06), so a reader of the trade date would differ.
        w.execute("CREATE TABLE flex_change_in_nav (stmt_to_date TEXT)")
        w.executemany("INSERT INTO flex_change_in_nav VALUES (?)", [("20260805",), ("20260807",)])
        w.execute(
            "CREATE TABLE flex_trade (trade_date_iso TEXT, trade_date TEXT, source TEXT,"
            " asset_category TEXT, currency TEXT, open_close_indicator TEXT,"
            " fifo_pnl_realized REAL)"
        )
        w.execute(
            "CREATE TABLE flex_lot (trade_date TEXT, asset_category TEXT, fifo_pnl_realized REAL)"
        )
        w.executemany(
            "INSERT INTO flex_trade VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (iso, iso.replace("-", "") if iso else None, src, cat, ccy, oc, pnl)
                for iso, src, cat, ccy, oc, pnl in _TRADES
            ],
        )
        w.executemany("INSERT INTO flex_lot VALUES (?, ?, ?)", _LOTS)
    conn = dd.connect(path)
    yield conn
    conn.close()


# ── Date windows ──────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("today", "expected"),
    [
        (date(2026, 8, 6), date(2026, 8, 3)),  # Thursday -> Monday
        (date(2026, 8, 3), date(2026, 8, 3)),  # Monday -> itself
        (date(2026, 8, 9), date(2026, 8, 3)),  # Sunday -> the Monday that started it
    ],
)
def test_week_start_is_monday(today, expected):
    """The trading week starts Monday, whichever day it is read on."""
    assert dd.week_start(today) == expected


def _breakdown(w, asset_type):
    """The per-type breakdown, asserted present so the test reads the figure, not `None`."""
    b = w.for_type(asset_type)
    assert b is not None, asset_type
    return b


def test_month_and_year_start():
    """Month and year windows start on the first calendar day."""
    assert dd.month_start(date(2026, 8, 6)) == date(2026, 8, 1)
    assert dd.year_start(date(2026, 8, 6)) == date(2026, 1, 1)


# ── Realised windows: the verified rule ───────────────────────────────────────


def test_week_total_matches_a_plain_unfiltered_sum(store):
    """The week total is the plain sum over flex rows — no open/close filter.

    -3516.98 + 0.00 + 1071.75 + 0.00 + 250.25. Pinned against a sum computed in SQL
    from the same table rather than against a hand-typed constant, so the assertion
    still means something if the fixture changes.
    """
    win = dd.realised_window(store, date(2026, 8, 3), _TODAY)
    expected = store.execute(
        "SELECT SUM(fifo_pnl_realized) FROM flex_trade WHERE source='flex'"
        " AND trade_date_iso BETWEEN '2026-08-03' AND '2026-08-06'"
    ).fetchone()[0]
    assert win.total == pytest.approx(expected)
    assert win.total == pytest.approx(-2194.98)


def test_opening_leg_that_realises_is_counted(store):
    """An open_close_indicator='O' row with a non-zero figure must be in the total.

    This is trap #1 from the rule: a buy that closes a short and opens a long is flagged
    'O' and still realises. Asserted by comparing against the same window computed with
    the wrong filter — the two must differ by exactly that row.
    """
    win = dd.realised_window(store, date(2026, 8, 3), _TODAY)
    with_filter = store.execute(
        "SELECT SUM(fifo_pnl_realized) FROM flex_trade WHERE source='flex'"
        " AND open_close_indicator LIKE '%C%'"
        " AND trade_date_iso BETWEEN '2026-08-03' AND '2026-08-06'"
    ).fetchone()[0]
    assert win.total - with_filter == pytest.approx(1071.75)


def test_wash_sale_zeroed_close_contributes_zero_not_the_lot_loss(store):
    """A 0.00 close stays 0.00 — flex_lot's -812.40 must not leak into the total.

    Trap #2: flex_lot is pre-wash-sale detail, Trade == Lot + WashSale. Summing lots
    for the same week gives a materially worse number, and the test states that gap
    explicitly so nobody "fixes" the window query by pointing it at flex_lot.
    """
    win = dd.realised_window(store, date(2026, 8, 3), _TODAY)
    lot_sum = store.execute(
        "SELECT SUM(fifo_pnl_realized) FROM flex_lot"
        " WHERE trade_date BETWEEN '20260803' AND '20260806'"
    ).fetchone()[0]
    assert lot_sum == pytest.approx(-3007.38)
    assert win.total != pytest.approx(lot_sum)


def test_live_rows_are_excluded_entirely(store):
    """The live row has no trade_date and must not be counted, in any window."""
    ytd = dd.realised_window(store, date(2026, 1, 1), _TODAY)
    flex_rows = store.execute(
        "SELECT COUNT(*) FROM flex_trade WHERE source='flex' AND trade_date_iso >= '2026-01-01'"
    ).fetchone()[0]
    assert ytd.trade_count == flex_rows
    assert ytd.trade_count == 8  # every 2026 flex row; the live row and 2025 excluded


def test_year_boundary_excludes_last_years_trade(store):
    """2025-12-31's +9999.99 must not reach a YTD window that starts 2026-01-01."""
    ytd = dd.realised_window(store, date(2026, 1, 1), _TODAY)
    assert ytd.total == pytest.approx(-2194.98 - 100.00 - 1511.20 - 200.00)


def test_window_splits_by_asset_class(store):
    """FUT vs STK vs OPT — the futures/equities split the requirements ask for."""
    ytd = dd.realised_window(store, date(2026, 1, 1), _TODAY)
    assert ytd.by_asset["FUT"] == pytest.approx(-3616.98)
    assert ytd.by_asset["STK"] == pytest.approx(1122.00)
    assert ytd.by_asset["OPT"] == pytest.approx(-1511.20)
    assert ytd.asset_total("STK", "OPT") == pytest.approx(-389.20)
    assert ytd.asset_total("NOPE") == 0.0


def test_currency_label_reports_mixed_rather_than_assuming_usd(store):
    """A window holding EUR and USD is labelled 'mixed', never stamped USD."""
    ytd = dd.realised_window(store, date(2026, 1, 1), _TODAY)
    assert set(ytd.currencies) == {"EUR", "USD"}
    assert ytd.currency_label == "mixed"

    week = dd.realised_window(store, date(2026, 8, 3), _TODAY)
    assert week.currency_label == "USD"


def test_an_empty_window_states_no_currency_rather_than_guessing_usd(store):
    """Nothing realised means no currency to state — and "USD" would be a guess.

    The same refusal `parse_ledger` makes. The view substitutes the account's own base
    currency when it has one; `fmt_signed` renders a bare number when it does not.
    """
    win = dd.realised_window(store, date(2026, 6, 1), date(2026, 6, 7))
    assert (win.total, win.trade_count, win.by_asset) == (0.0, 0, {})
    assert win.currency_label == ""


# ── Realised series ───────────────────────────────────────────────────────────


def test_series_is_daily_with_a_running_total(store):
    """One point per trading day, cumulative running forward, non-trading days absent."""
    pts = dd.realised_series(store, date(2026, 8, 3), _TODAY)
    assert [p.day for p in pts] == [
        date(2026, 8, 3),
        date(2026, 8, 4),
        date(2026, 8, 5),
        date(2026, 8, 6),
    ]
    assert pts[0].realised == pytest.approx(-3516.98)  # both 08-03 rows summed
    assert pts[-1].cumulative == pytest.approx(-2194.98)
    assert pts[-1].cumulative == pytest.approx(
        dd.realised_window(store, date(2026, 8, 3), _TODAY).total
    )


def test_series_excludes_live_rows_and_other_years(store):
    """The YTD curve starts in 2026 and never picks up the untimed live row."""
    pts = dd.realised_series(store, date(2026, 1, 1), _TODAY)
    assert all(p.day.year == 2026 for p in pts)
    # 7 distinct 2026 trading days (08-03's two rows collapse into one point).
    assert len(pts) == 7


# ── Round trips ───────────────────────────────────────────────────────────────


def test_round_trip_stats_counts_lots_not_executions(store):
    """Winners/losers come from flex_lot — the true round trips (D1)."""
    st = dd.round_trip_stats(store, date(2026, 8, 3), _TODAY)
    assert (st.closed_lots, st.winners, st.losers, st.scratches) == (4, 2, 2, 0)
    assert st.gross_win == pytest.approx(1322.00)
    assert st.gross_loss == pytest.approx(-4329.38)
    assert st.win_rate == pytest.approx(50.0)


def test_round_trip_stats_uses_compact_dates_for_flex_lot(store):
    """flex_lot has no trade_date_iso — the bounds must be YYYYMMDD or it matches nothing.

    A window written in ISO would return zero lots against real data while raising no
    error at all, so this pins the format rather than the count alone.
    """
    st = dd.round_trip_stats(store, date(2026, 1, 1), _TODAY)
    assert st.closed_lots == 5  # the 2025 lot is excluded
    assert dd.round_trip_stats(store, date(2025, 1, 1), date(2025, 12, 31)).closed_lots == 1


def test_win_rate_excludes_scratches_and_is_none_when_nothing_closed(store):
    """A 0.00 lot is neither a win nor a loss; an empty window has no rate at all."""
    empty = dd.round_trip_stats(store, date(2026, 6, 1), date(2026, 6, 7))
    assert (empty.closed_lots, empty.win_rate) == (0, None)

    scratch = dd.RoundTripStats(
        start=date(2026, 1, 1),
        end=date(2026, 1, 2),
        closed_lots=3,
        winners=1,
        losers=1,
        scratches=1,
        gross_win=10.0,
        gross_loss=-5.0,
    )
    assert scratch.win_rate == pytest.approx(50.0)


# ── Flex coverage / the T+1 gap ───────────────────────────────────────────────


def test_flex_coverage_reports_the_newest_statement_day(store):
    """`through` is the newest STATEMENT day the store holds — IBKR's own `toDate`, the same
    reading the opening line makes — never the newest trade date (2026-08-06 here): a weekday
    with no trades still has a statement, and every "through" on the dashboard must agree with
    the opening line (operator 2026-10-20). A stored live row does not move it."""
    cov = dd.flex_coverage(store)
    assert cov.through == date(2026, 8, 7)


def test_flex_coverage_on_an_empty_store(tmp_path):
    """No Flex rows at all: `through` is None rather than a crash or a fake date."""
    path = tmp_path / "empty.db"
    with sqlite3.connect(path) as w:
        w.execute(
            "CREATE TABLE flex_trade (trade_date_iso TEXT, source TEXT,"
            " asset_category TEXT, currency TEXT, fifo_pnl_realized REAL)"
        )
    conn = dd.connect(path)
    try:
        assert dd.flex_coverage(conn) == dd.FlexCoverage(through=None)
    finally:
        conn.close()


def test_connect_is_read_only(store):
    """The store handle cannot write. A display surface must not be able to corrupt it."""
    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        store.execute("INSERT INTO flex_trade (source) VALUES ('flex')")


def test_connect_reads_a_path_holding_uri_metacharacters_read_only(tmp_path):
    """`#`, `?` and `%HH` in the store's path (https://www.sqlite.org/uri.html § 3.1): the
    handle reads that store, cannot write, and nothing appears beside the directory. A
    hand-formatted `file:{path}?mode=ro` opened a new file there, read-write (gap #83)."""
    path = tmp_path / "odd dir #1 ?x %41" / "store.db"
    path.parent.mkdir()
    writer = sqlite3.connect(path)
    writer.execute("CREATE TABLE marker (v)")
    writer.execute("INSERT INTO marker VALUES ('the store')")
    writer.commit()
    writer.close()
    before = sorted(p.name for p in tmp_path.iterdir())

    conn = dd.connect(path)
    try:
        assert conn.execute("SELECT v FROM marker").fetchone()[0] == "the store"
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("CREATE TABLE written (x)")
    finally:
        conn.close()
    assert sorted(p.name for p in tmp_path.iterdir()) == before


def test_connect_reads_a_relative_path_against_the_working_directory(tmp_path, monkeypatch):
    """The escaped URI names what the hand-formatted one named for a relative path: the file
    under the working directory, as SQLite resolved it."""
    writer = sqlite3.connect(tmp_path / "store.db")
    writer.execute("CREATE TABLE marker (v)")
    writer.execute("INSERT INTO marker VALUES ('relative')")
    writer.commit()
    writer.close()
    monkeypatch.chdir(tmp_path)

    conn = dd.connect("store.db")
    try:
        assert conn.execute("SELECT v FROM marker").fetchone()[0] == "relative"
    finally:
        conn.close()


def test_connect_refuses_a_nul_even_when_its_prefix_is_a_database(tmp_path):
    """A NUL names no file. Carried into the URI as `%00` it would end the path, and the
    database at the prefix — a real one here — would open in its place (gap #89)."""
    writer = sqlite3.connect(tmp_path / "store")
    writer.execute("CREATE TABLE marker (v)")
    writer.commit()
    writer.close()

    with pytest.raises(ValueError, match="NUL"):
        dd.connect(tmp_path / "store\x00.db")


def test_build_flex_sections_wires_every_window(store):
    """One threaded hop produces every section, all consistent."""
    s = dd.build_flex_sections(store, _TODAY)
    assert set(s) == {
        "week",
        "month",
        "ytd",
        "stats",
        "breakdowns",
        "series",
        "coverage",
        "pending",
        "to_date",
    }
    assert s["week"].start == date(2026, 8, 3)
    assert s["month"].start == date(2026, 8, 1)
    assert s["ytd"].start == date(2026, 1, 1)
    assert s["month"].total == pytest.approx(s["week"].total - 100.00)
    assert s["series"][-1].cumulative == pytest.approx(s["ytd"].total)
    assert set(s["stats"]) == {"week", "month", "ytd"}
    assert s["stats"]["week"].start == date(2026, 8, 3)
    assert s["stats"]["ytd"].start == date(2026, 1, 1)


def test_breakdowns_are_the_dated_flex_windows_only(store):
    """Gap #69: no "day" window. Flex is the only source of a trade date, and a live fill
    carries none, so every dated window is Flex alone. Pending fills are `pending`."""
    s = dd.build_flex_sections(store, _TODAY)
    assert set(s["breakdowns"]) == {"week", "month", "ytd"}
    assert set(s["stats"]) == {"week", "month", "ytd"}


def test_pending_is_unknown_without_a_reconstruction(store):
    """No executions in hand is "we could not look", never "nothing pending"."""
    assert dd.build_flex_sections(store, _TODAY)["pending"] is None


def test_round_trip_stats_are_computed_per_window_not_reused(store):
    """Each window gets its OWN counts — reuse put week figures under a YTD heading.

    Caught in the Phase 3 smoke: a single `week_stats` field rendered "1 closed round
    trip" beneath a "YTD" title while the YTD total beside it covered 636 executions.
    A count cannot be sliced out of a wider window, so it must be queried per window.
    """
    s = dd.build_flex_sections(store, _TODAY)
    assert s["stats"]["week"].closed_lots == 4
    assert s["stats"]["ytd"].closed_lots == 5
    assert s["stats"]["week"].closed_lots != s["stats"]["ytd"].closed_lots


# ── Ledger parsing ────────────────────────────────────────────────────────────


def _ledger_row(**over):
    """A minimal ledger currency object with the fields the dashboard reads."""
    row = {
        "currency": "USD",
        "netliquidationvalue": 100000.0,
        "cashbalance": 25000.5,
        "settledcash": 24000.0,
        "stockmarketvalue": 60000.0,
        "futuremarketvalue": 0.0,
        "unrealizedpnl": -3638.52,
        "realizedpnl": 412.10,
        "futuresonlypnl": -3516.98,
    }
    row.update(over)
    return row


def test_the_real_ledger_shape_resolves_to_usd_not_base():
    """The exact payload the live account returns — the shape that broke this once.

    Measured 2026-08-04: `{'USD': {'currency': 'USD', ...}, 'BASE': {'currency':
    'BASE', ...}}`. The BASE row's `currency` field is the literal string "BASE", not
    the base currency's code, contrary to how IBKR's documentation reads. Trusting it
    put **"57,600.71 BASE"** on the KPI strip on the first real run — a currency label
    that is not a currency, on a money figure.
    """
    snap = dd.parse_ledger(
        {
            "USD": _ledger_row(currency="USD", netliquidationvalue=57600.71),
            "BASE": _ledger_row(currency="BASE", netliquidationvalue=57600.71),
        }
    )
    assert snap is not None
    assert snap.currency == "USD"
    assert snap.currency != "BASE"
    assert snap.net_liquidation == 57600.71
    assert "BASE" not in snap.other_currencies


def test_parse_ledger_prefers_the_account_base_currency_hint():
    """`/portfolio/accounts`'s `currency` is authoritative and beats every other rule."""
    snap = dd.parse_ledger(
        {
            "BASE": _ledger_row(currency="BASE", netliquidationvalue=999.0),
            "USD": _ledger_row(),
            "EUR": _ledger_row(currency="EUR", netliquidationvalue=10.0),
        },
        base_currency="usd",  # lower case: the hint is normalised, not trusted verbatim
    )
    assert snap is not None
    assert snap.currency == "USD"
    assert snap.net_liquidation == 100000.0  # the USD row, not BASE's 999.0
    assert snap.other_currencies == ("EUR",)


def test_a_base_hint_is_never_used_as_a_currency_label():
    """A caller passing "BASE" must not make "BASE" the label — it is not a currency."""
    snap = dd.parse_ledger(
        {"BASE": _ledger_row(currency="BASE"), "USD": _ledger_row()},
        base_currency="BASE",
    )
    assert snap is not None
    assert snap.currency == "USD"


def test_parse_ledger_falls_back_to_a_base_row_that_names_a_real_key():
    """A BASE row naming a currency that has its own row is still honoured (rule 3)."""
    snap = dd.parse_ledger(
        {
            "BASE": _ledger_row(currency="CHF"),
            "CHF": _ledger_row(currency="CHF", cashbalance=7.0),
            "EUR": _ledger_row(currency="EUR"),
        }
    )
    assert snap is not None
    assert (snap.currency, snap.cash) == ("CHF", 7.0)


def test_parse_ledger_will_not_label_a_lone_base_row():
    """A BASE row alone naming nothing resolvable is unlabelable — return None.

    Showing its numbers under "BASE" would put a non-currency on a money figure, and
    inventing USD would be a guess. The caller renders "ledger unavailable", which is
    the only true statement available.
    """
    assert dd.parse_ledger({"BASE": _ledger_row(currency="BASE")}) is None


def test_parse_ledger_accepts_a_single_currency_with_no_base_row():
    """A single-currency response resolves without a BASE row to disambiguate against."""
    snap = dd.parse_ledger({"USD": _ledger_row()})
    assert snap is not None
    assert snap.currency == "USD"
    assert snap.other_currencies == ()


def test_parse_ledger_refuses_to_guess_between_currencies():
    """Several currencies, no BASE row: there is no evidence which is the account's.

    Returning None makes the UI say "ledger unavailable", which is true. Picking the
    largest balance, or USD-if-present, would put a guess on a money figure.
    """
    assert dd.parse_ledger({"USD": _ledger_row(), "EUR": _ledger_row(currency="EUR")}) is None


@pytest.mark.parametrize("payload", [None, {}, {"USD": "not-a-dict"}, "nonsense"])
def test_parse_ledger_handles_junk(payload):
    """A malformed or empty payload resolves to None rather than a half-built snapshot."""
    assert dd.parse_ledger(payload) is None


def test_parse_ledger_coerces_string_and_missing_numbers():
    """IBKR ships numbers as float, int or numeric string; blanks must read as 0.0."""
    snap = dd.parse_ledger(
        {"USD": {"currency": "USD", "cashbalance": "1234.56", "netliquidationvalue": None}}
    )
    assert snap is not None
    assert snap.cash == pytest.approx(1234.56)
    assert snap.net_liquidation == 0.0
    assert snap.unrealised_pnl == 0.0


def test_fetch_ledger_passes_the_account_id_and_currency_hint_through():
    """The resolved account id reaches the client and the currency hint picks the right row."""

    class _Client:
        """Records the account id it was asked for."""

        def __init__(self):
            """Start with no recorded account id."""
            self.seen = None

        def get_account_ledger(self, account_id):
            """Return the live ledger shape and remember the account id."""
            self.seen = account_id
            return {
                "USD": _ledger_row(),
                "BASE": _ledger_row(currency="BASE"),
                "EUR": _ledger_row(currency="EUR"),
            }

    client = _Client()
    snap = dd.fetch_ledger(client, "U1234567", "USD")
    assert client.seen == "U1234567"
    assert snap is not None and snap.currency == "USD"


def test_realised_ledger_window_is_the_measured_calendar_day():
    """Settled 2026-08-04: ledger `realizedpnl` is today's realised P&L.

    The ledger endpoint documents no window, but `realizedpnl` was measured to be
    exactly the sum of the per-position `realizedPnl`, which IBKR does document as
    "the total profit made today through trades". Seven reads spanning both the 18:00 ET
    futures roll and the 20:00 ET stock roll never moved, ruling out the session
    reading; IGV — realised on 2026-07-30, never flat, reporting 0.00 — ruled out every
    cumulative reading. Full evidence at the constant.
    """
    assert dd.REALISED_LEDGER_WINDOW == "day"
    assert dd.realised_ledger_label() == "Realised today"


def test_realised_ledger_label_falls_back_rather_than_overclaiming():
    """An unknown window must render the label that claims least, not raise or guess."""
    assert dd.realised_ledger_label("unverified") == "Realised (ledger)"
    assert dd.realised_ledger_label("cumulative") == "Realised (cumulative)"
    assert dd.realised_ledger_label("something-else") == "Realised (ledger)"
    # "session" was the rival reading and is now disproven: it must not survive as a
    # key, or a future edit could quietly relabel the tile with a window we ruled out.
    assert "session" not in dd._REALISED_LEDGER_LABELS
    assert dd.realised_ledger_label("session") == "Realised (ledger)"


# ── Economic entry ────────────────────────────────────────────────────────────


@pytest.fixture
def fills(tmp_path):
    """The settled half of the book: Flex rows only, through 2026-08-07.

    Today's executions are never in here — they arrive as `live_fills`, which is the
    whole point of the boundary.

    GLD  — built over two days and partly sold today, so it reconstructs to 50 shares
           only when the live sale is supplied.
    IGV  — untouched today; reconstructs from Flex alone.
    OLD  — a position whose opening fills are not in the store at all, which is what a
           history that predates the Flex coverage looks like.
    DUPa/DUPb — two conids that have both traded under the ticker "DUP", the case that
           made symbol matching untenable.
    CL   — two open lots averaging 77.185 as of the last statement, every one of which
           was closed and replaced on 2026-08-10.
    """
    path = tmp_path / "store.db"
    with sqlite3.connect(path) as w:
        w.execute(
            "CREATE TABLE flex_trade (conid TEXT, symbol TEXT, underlying_symbol TEXT,"
            " source TEXT, trade_date TEXT, trade_date_iso TEXT, date_time TEXT,"
            " quantity REAL, trade_price REAL, execution_key TEXT)"
        )
        w.executemany(
            "INSERT INTO flex_trade (conid, symbol, underlying_symbol, source, trade_date,"
            " trade_date_iso, date_time, quantity, trade_price) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                # GLD: +60 @ 100, +40 @ 110. Today's -50 arrives as a live fill, not a row.
                (
                    "1",
                    "GLD",
                    None,
                    "flex",
                    "20260601",
                    "2026-06-01",
                    "20260601;100000",
                    60.0,
                    100.0,
                ),
                (
                    "1",
                    "GLD",
                    None,
                    "flex",
                    "20260602",
                    "2026-06-02",
                    "20260602;100000",
                    40.0,
                    110.0,
                ),
                # IGV: +100 @ 90, nothing today
                (
                    "2",
                    "IGV",
                    None,
                    "flex",
                    "20260610",
                    "2026-06-10",
                    "20260610;100000",
                    100.0,
                    90.0,
                ),
                # OLD: only a partial sale is on record, never the opening buy
                ("3", "OLD", None, "flex", "20260701", "2026-07-01", "20260701;100000", -5.0, 50.0),
                # Two contracts that have both traded under the ticker "DUP"
                (
                    "4",
                    "DUPa",
                    "DUP",
                    "flex",
                    "20260601",
                    "2026-06-01",
                    "20260601;100000",
                    10.0,
                    10.0,
                ),
                (
                    "5",
                    "DUPb",
                    "DUP",
                    "flex",
                    "20260601",
                    "2026-06-01",
                    "20260601;110000",
                    10.0,
                    20.0,
                ),
                # CL: the 2026-08-10 case. Flex's last word is two open lots averaging
                # 77.185 — and every one of them was closed and replaced *today*.
                (
                    "6",
                    "CLU6",
                    "CL",
                    "flex",
                    "20260807",
                    "2026-08-07",
                    "20260807;150000",
                    1.0,
                    77.47,
                ),
                (
                    "6",
                    "CLU6",
                    "CL",
                    "flex",
                    "20260807",
                    "2026-08-07",
                    "20260807;150100",
                    1.0,
                    76.90,
                ),
            ],
        )
        # Every Flex row carries IBKR's execution id, as the real table does (no Flex row
        # in the live store has an empty key, measured 2026-09-24). The two CL lots get the
        # ids the "already covered" test hands back as live fills.
        w.execute("UPDATE flex_trade SET execution_key = 'flex.' || rowid")
        w.execute(
            "UPDATE flex_trade SET execution_key = '20260807.90'"
            " WHERE conid = '6' AND date_time = '20260807;150000'"
        )
        w.execute(
            "UPDATE flex_trade SET execution_key = '20260807.91'"
            " WHERE conid = '6' AND date_time = '20260807;150100'"
        )
    conn = dd.connect(path)
    yield conn
    conn.close()


def _entry_pos(conid, symbol, quantity, **over):
    """A `Position` carrying only the fields `economic_entries` and the deltas read."""
    fields = {
        "conid": conid,
        "symbol": symbol,
        "description": symbol,
        "asset_class": "STK",
        "quantity": quantity,
        "average_cost": 0.0,
        "market_price": 0.0,
        "market_value": 0.0,
        "unrealised_pnl": 0.0,
        "realised_pnl": 0.0,
        "currency": "USD",
        "average_price": 0.0,
        "multiplier": 1.0,
    }
    fields.update(over)
    return dd.Position(**fields)


def test_fifo_open_average_prices_the_lots_still_open():
    """A partial sale consumes the OLDEST lots, so the newest are what remains.

    +60 @ 100 then +40 @ 110, sell 50: FIFO eats 50 of the 100s, leaving 10 @ 100 and
    40 @ 110 -> (10*100 + 40*110) / 50 = 108.0. An average-cost method would answer
    104.0 here, which is why the two are not interchangeable.
    """
    average, held = dd._fifo_open_average([(60.0, 100.0), (40.0, 110.0), (-50.0, 120.0)])
    assert held == pytest.approx(50.0)
    assert average == pytest.approx(108.0)


def test_fifo_open_average_returns_none_when_flat():
    """A flat book has no entry price, and 0.0 would look like a tradeable level."""
    assert dd._fifo_open_average([(10.0, 5.0), (-10.0, 7.0)]) == (None, 0.0)


def test_fifo_open_average_resets_after_going_flat():
    """A closed position must not contaminate the next one — the six-year-history case."""
    average, held = dd._fifo_open_average([(10.0, 5.0), (-10.0, 7.0), (4.0, 200.0)])
    assert held == pytest.approx(4.0)
    assert average == pytest.approx(200.0)


def test_fifo_open_average_handles_a_reversal_through_zero():
    """Selling through flat opens a short at the reversing fill's price, not an average."""
    average, held = dd._fifo_open_average([(10.0, 5.0), (-15.0, 9.0)])
    assert held == pytest.approx(-5.0)
    assert average == pytest.approx(9.0)


def _live_fill(conid, symbol, signed_quantity, price, day="20260810", seq="01", hms="14:00:00"):
    """One execution as `/iserver/account/trades` reports it — conid and all."""
    return LiveFill(
        execution_id=f"{day}.{seq}",
        conid=conid,
        symbol=symbol,
        asset_class="FUT" if symbol == "CL" else "STK",
        signed_quantity=signed_quantity,
        price=price,
        commission=0.0,
        multiplier=1000.0 if symbol == "CL" else 1.0,
        trade_time=f"{day}-{hms}",
    )


# The seven CL executions of 2026-08-10, in order, as IBKR reported them. The position
# ends the day the same size it started it — 2 long — which is exactly why this is here.
_CL_2026_08_10 = [
    _live_fill(6, "CL", -2.0, 78.21, seq="01"),
    _live_fill(6, "CL", +1.0, 78.70, seq="02"),
    _live_fill(6, "CL", +1.0, 78.70, seq="03"),
    _live_fill(6, "CL", -1.0, 81.99, seq="04"),
    _live_fill(6, "CL", -1.0, 81.82, seq="05"),
    _live_fill(6, "CL", +1.0, 82.00, seq="06"),
    _live_fill(6, "CL", +1.0, 82.10, seq="07"),
]


def test_economic_entry_follows_a_live_fill(fills):
    """A fill newer than the statement dataset is part of the book, not an extra.

    Without today's sale the reconstruction would hold 100 shares against IBKR's 50 and
    be declined; with it, the FIFO average of the surviving lots is 108.0.
    """
    entries = dd.economic_entries(
        fills, [_entry_pos(1, "GLD", 50.0)], [_live_fill(1, "GLD", -50.0, 120.0)]
    )
    assert entries[1] == pytest.approx(108.0)


def test_economic_entry_is_todays_lots_when_a_position_was_replaced_intraday(fills):
    """The 2026-08-10 CL defect: same quantity, entirely different lots.

    CL closed its two 77.185-average lots and reopened two at 82.00 and 82.10 within one
    session, so the quantity check — the only safety check there is — passes against a
    book that is four dollars a barrel out of date. The published entry was 77.185 while
    IBKR's own basis said 82.0524, and the positions pane turned that gap into a
    +9,734.72 USD claim that the unrealised P&L was "basis rather than market". It was
    not: the fills and the basis agree to the commission.
    """
    entries = dd.economic_entries(fills, [_entry_pos(6, "CL", 2.0)], _CL_2026_08_10)
    assert entries[6] == pytest.approx(82.05)


def test_economic_entry_declines_when_the_live_fills_are_unknown(fills):
    """No fills in hand means no claim — stored history alone can be a day stale.

    `None` is "we could not read the executions", which is not the same claim as "there
    were none" (`()`), and the CL case is what the difference costs: the stored history
    reproduces IBKR's quantity all by itself and would certify the wrong lots.
    """
    assert dd.economic_entries(fills, [_entry_pos(6, "CL", 2.0)], None) == {}


def test_economic_entry_ignores_fills_the_statement_already_covers(fills):
    """A live fill whose execution id is already in Flex is the duplicate it is.

    The CL lots of 2026-08-07 are in the fixture as Flex rows, keyed `20260807.90` and
    `.91`. Handing them back as live fills must change nothing: counting both would double
    the position and decline it. Decided by the id (gap #69), never by the date.
    """
    settled = [
        _live_fill(6, "CL", 1.0, 77.47, day="20260807", seq="90"),
        _live_fill(6, "CL", 1.0, 76.90, day="20260807", seq="91"),
    ]
    entries = dd.economic_entries(fills, [_entry_pos(6, "CL", 2.0)], settled)
    assert entries[6] == pytest.approx(77.185)


def test_economic_entry_counts_an_evening_fill_flex_does_not_have(fills):
    """Gap #69: the fill the old UTC-date cutoff dropped for a day.

    Flex reaches 2026-08-07. A CL buy at 22:30 UTC on 08-07 (18:30 EDT, trade date 08-08)
    carries the UTC date 08-07, so "UTC date after Flex's newest day" called it settled
    although Flex does not have it. Its id is not a Flex key, so it is in the book: the
    position reconstructs to IBKR's 3 instead of being declined.
    """
    evening = [_live_fill(6, "CL", 1.0, 80.0, day="20260807", seq="99", hms="22:30:00")]
    entries = dd.economic_entries(fills, [_entry_pos(6, "CL", 3.0)], evening)
    assert entries[6] == pytest.approx((77.47 + 76.90 + 80.0) / 3)


def test_economic_entry_from_flex_alone(fills):
    """FIFO over Flex fills alone reconstructs the open-lot average."""
    entries = dd.economic_entries(fills, [_entry_pos(2, "IGV", 100.0)], [])
    assert entries[2] == pytest.approx(90.0)


def test_economic_entry_declines_when_the_quantity_does_not_reconstruct(fills):
    """The one safety check: if we cannot reproduce IBKR's own quantity, we say nothing.

    A position whose opening fills predate the stored history reconstructs to the wrong
    size, and a wrong size means a wrong average. Absence is the honest answer.
    """
    assert dd.economic_entries(fills, [_entry_pos(3, "OLD", 20.0)], []) == {}


def test_economic_entry_tells_two_contracts_sharing_a_ticker_apart(fills):
    """A ticker is not a unique key — so the fills are keyed on conid, which is one.

    Both conids have traded under "DUP". Executions carry the conid IBKR settled them
    against, so neither position has to be declined for the other's ambiguity, and no
    symbol is ever matched.
    """
    entries = dd.economic_entries(
        fills,
        [_entry_pos(4, "DUPa", 11.0), _entry_pos(5, "DUPb", 10.0)],
        [_live_fill(4, "DUP", 1.0, 30.0)],
    )
    assert entries[4] == pytest.approx((10 * 10.0 + 30.0) / 11)
    assert entries[5] == pytest.approx(20.0)


def test_economic_entry_ignores_positions_that_are_flat(fills):
    """A flat position has no entry price and is left out entirely."""
    assert dd.economic_entries(fills, [_entry_pos(1, "GLD", 0.0)], []) == {}


def test_with_economic_entries_leaves_unreconstructed_positions_at_none():
    """An unreconstructed position keeps `economic_entry` None — a blank cell, never a guess."""
    positions = (_entry_pos(1, "GLD", 50.0), _entry_pos(3, "OLD", 20.0))
    out = dd.with_economic_entries(positions, {1: 108.0})
    assert out[0].economic_entry == pytest.approx(108.0)
    assert out[1].economic_entry is None


def test_basis_delta_is_none_without_a_reconstructed_entry():
    """No entry means no comparison — not a delta of zero, which would read as agreement."""
    position = _entry_pos(1, "GLD", 50.0, average_price=110.0)
    assert position.basis_delta is None
    assert position.basis_delta_value is None


def test_multiplier_is_derived_when_ibkr_omits_it():
    """IBKR served a lean CL row with no `multiplier` and a full one minutes later.

    `avgCost / avgPrice` is the multiplier by definition, and both come from the same
    row, so deriving it keeps the three fields consistent. Defaulting to 1 instead put
    +0.00472 on screen where the answer was +4.72 (measured live 2026-08-04).
    """
    (position,) = dd.parse_positions(
        [
            {
                "conid": 9,
                "ticker": "CL",
                "assetClass": "FUT",
                "position": 2.0,
                "avgCost": 80932.36,
                "avgPrice": 80.93236,
                "currency": "USD",
            }
        ]
    )
    assert position.multiplier == pytest.approx(1000.0)
    assert position.average_price == pytest.approx(80.93236)


def test_multiplier_stays_unknown_when_it_cannot_be_established():
    """No multiplier and no way to derive one means no money figure — not a guess of 1."""
    (position,) = dd.parse_positions(
        [{"conid": 9, "ticker": "CL", "assetClass": "FUT", "position": 2.0, "currency": "USD"}]
    )
    assert position.multiplier is None
    assert replace(position, economic_entry=80.0).basis_delta_value is None


def test_stock_multiplier_derives_to_one():
    """`avgCost == avgPrice` for stock, so the ratio establishes 1 rather than assuming it."""
    (position,) = dd.parse_positions(
        [
            {
                "conid": 1,
                "ticker": "GLD",
                "assetClass": "STK",
                "position": 50.0,
                "avgCost": 383.270899,
                "avgPrice": 383.270899,
                "currency": "USD",
            }
        ]
    )
    assert position.multiplier == pytest.approx(1.0)


def test_basis_delta_is_none_without_a_basis():
    """A missing `average_price` is not a basis of zero — subtracting from it would turn
    an absent field into a confident, enormous number."""
    position = _entry_pos(1, "GLD", 50.0, average_price=0.0, economic_entry=380.0)
    assert position.basis_delta is None
    assert position.basis_delta_value is None


def test_basis_delta_value_applies_the_futures_multiplier():
    """Per-unit difference times size times multiplier — the money the column means.

    CL-shaped: 2 contracts, multiplier 1000, basis 80.93236 against an entry of 80.93
    is 4.72, which is what commission looks like on a clean futures position.
    """
    position = _entry_pos(
        9, "CL", 2.0, average_price=80.93236, economic_entry=80.93, multiplier=1000.0
    )
    assert position.basis_delta == pytest.approx(0.00236)
    assert position.basis_delta_value == pytest.approx(4.72)


def test_basis_delta_value_is_signed_by_direction_not_by_profit():
    """A short with a basis BELOW its entry yields a positive figure, and must.

    The delta answers "how much of Unrealised is basis", and for a short position a
    lower basis inflates the P&L the same way a higher one deflates a long's.
    """
    position = _entry_pos(9, "XYZ", -100.0, average_price=9.0, economic_entry=10.0)
    assert position.basis_delta_value == pytest.approx(100.0)


# ── Positions ─────────────────────────────────────────────────────────────────


def _position_row(**over):
    """A minimal IBKR position row with the fields the dashboard reads."""
    row = {
        "conid": 495512563,
        "ticker": "ESU6",
        "contractDesc": "ESU6",
        "assetClass": "FUT",
        "position": 1.0,
        "avgCost": 6500.0,
        "mktPrice": 6480.0,
        "mktValue": 324000.0,
        "unrealizedPnl": -1000.0,
        "realizedPnl": 0.0,
        "currency": "USD",
    }
    row.update(over)
    return row


def test_parse_positions_types_the_fields():
    """A raw position row is typed field by field."""
    (pos,) = dd.parse_positions([_position_row()])
    assert (pos.symbol, pos.asset_class, pos.quantity) == ("ESU6", "FUT", 1.0)
    assert pos.unrealised_pnl == -1000.0
    assert pos.currency == "USD"


def test_parse_positions_drops_closed_rows_but_keeps_unparseable_ones():
    """position: 0 is a closed trade IBKR keeps echoing; a missing field is not."""
    rows = dd.parse_positions(
        [
            _position_row(position=0.0),
            _position_row(ticker="AAPL"),
            {k: v for k, v in _position_row(ticker="MSFT").items() if k != "position"},
        ]
    )
    assert [p.symbol for p in rows] == ["AAPL", "MSFT"]
    assert rows[1].quantity == 0.0


def test_parse_positions_falls_back_to_contract_desc_for_the_symbol():
    """A lean row with no ticker falls back to `contractDesc` rather than showing blank."""
    (pos,) = dd.parse_positions([_position_row(ticker="", contractDesc="CLU6")])
    assert pos.symbol == "CLU6"


def test_parse_positions_skips_non_mapping_rows():
    """Junk entries inside the list are skipped without affecting the real rows."""
    assert dd.parse_positions(["junk", None, _position_row()]) == dd.parse_positions(
        [_position_row()]
    )


def test_position_carries_ibkr_expiry_for_futures() -> None:
    """The positions payload carries `expiry`; the typed row must not drop it.

    Measured 2026-09-15 on the live account: ES DEC2026 came back with
    `expiry: '20261218'`. Without this field the briefing would have to make a second
    call per conid for a fact already in hand.
    """
    (pos,) = dd.parse_positions([_position_row(expiry="20261218")])
    assert pos.expiry == "20261218"


def test_position_expiry_is_none_for_a_stock() -> None:
    """A stock row omits the `expiry` key entirely; the absent key must type to None."""
    (pos,) = dd.parse_positions([_position_row(assetClass="STK", ticker="IGV", contractDesc="IGV")])
    assert pos.expiry is None


@pytest.mark.parametrize("raw_expiry", ["", "  "])
def test_position_expiry_blank_string_is_none_not_empty_string(raw_expiry: str) -> None:
    """A *present* but blank `expiry` — empty or whitespace-only — must still type to None.

    IBKR's own field is not guaranteed absent on a stock row; `""` is at least as likely a
    real shape as a missing key. Both must land on None, never on `""`, so a caller can
    make one `is None` check rather than also handling a falsy-but-truthy-looking string.
    """
    (pos,) = dd.parse_positions(
        [_position_row(assetClass="STK", ticker="IGV", contractDesc="IGV", expiry=raw_expiry)]
    )
    assert pos.expiry is None


class _PagingClient:
    """A client that serves `pages` in order and records which pages were asked for."""

    def __init__(self, pages):
        """Serve the given pages in order and record which page numbers were asked for."""
        self.pages = pages
        self.asked = []

    def get_positions(self, account_id, page=0):
        """Return the page at `page`, or [] past the end."""
        self.asked.append(page)
        return self.pages[page] if page < len(self.pages) else []


def test_fetch_positions_pages_past_the_first_thirty():
    """Page 0 returns only 30 — reading it alone would silently show a partial book."""
    full = [_position_row(ticker=f"S{i}") for i in range(30)]
    client = _PagingClient([full, [_position_row(ticker="LAST")]])
    out = dd.fetch_positions(client, "U1")
    assert len(out) == 31
    assert out[-1].symbol == "LAST"
    assert client.asked == [0, 1]


def test_fetch_positions_stops_on_a_short_page():
    """A short page ends paging — IBKR reports no total, so that is the only signal."""
    client = _PagingClient([[_position_row()]])
    assert len(dd.fetch_positions(client, "U1")) == 1
    assert client.asked == [0]


def test_fetch_positions_stops_on_an_empty_first_page():
    """An empty first page ends paging immediately."""
    client = _PagingClient([[]])
    assert dd.fetch_positions(client, "U1") == ()
    assert client.asked == [0]


def test_fetch_positions_is_capped_against_a_never_shortening_response(caplog):
    """A response that always returns a full page must not spin forever."""

    class _Endless:
        """Always returns a full page, whatever the page number."""

        def get_positions(self, account_id, page=0):
            """Return a full page every time."""
            return [_position_row(ticker=f"P{page}") for _ in range(30)]

    with caplog.at_level("WARNING"):
        out = dd.fetch_positions(_Endless(), "U1")
    assert len(out) == 30 * dd._MAX_POSITION_PAGES
    assert "page cap" in caplog.text


# ── Snapshot ──────────────────────────────────────────────────────────────────


def test_snapshot_age_grows_and_never_goes_negative():
    """Age tracks elapsed time and clamps at zero for a clock that ran backwards."""
    now = datetime(2026, 8, 6, 12, 0, tzinfo=UTC)
    snap = dd.DashboardSnapshot(as_of=now)
    assert snap.age_seconds(now + timedelta(seconds=45)) == pytest.approx(45.0)
    assert snap.age_seconds(now - timedelta(seconds=10)) == 0.0


def test_empty_snapshot_carries_an_error_and_no_data():
    """The pre-first-poll snapshot carries its reason and no account figures."""
    snap = dd.empty_snapshot(error="IBKR gateway not reachable")
    assert snap.ledger is None
    assert snap.positions == ()
    assert snap.error == "IBKR gateway not reachable"


# ── Reconciliation ────────────────────────────────────────────────────────────


def _snapshot_for_reconcile(positions, unrealised, currency="USD"):
    """A snapshot carrying just enough for `reconcile` to work on."""
    return dd.DashboardSnapshot(
        as_of=datetime(2026, 8, 6, tzinfo=UTC),
        ledger=dd.LedgerSnapshot(currency, 0.0, 0.0, 0.0, 0.0, 0.0, unrealised, 0.0, 0.0),
        positions=positions,
    )


def _pos(symbol, upl, currency="USD"):
    """One position carrying only the fields reconciliation reads."""
    (out,) = dd.parse_positions(
        [{"ticker": symbol, "position": 1.0, "unrealizedPnl": upl, "currency": currency}]
    )
    return out


def test_reconcile_agrees_on_the_live_figures():
    """Measured live 2026-08-04: positions summed -11,618.31 vs ledger -11,618.32."""
    rec = dd.reconcile(
        _snapshot_for_reconcile(
            (_pos("GLD", -458.66), _pos("CL", -11584.72), _pos("IGV", 425.07)), -11618.32
        )
    )
    assert rec.checked
    assert rec.positions_total == pytest.approx(-11618.31)
    assert rec.delta == pytest.approx(0.01)
    assert rec.agrees


def test_reconcile_rounds_to_cents_before_comparing():
    """Binary float made an exactly-five-cent delta measure as 0.0500000000001819.

    Against a tolerance of 0.05 that trips by 1.8e-13 — a spurious integrity alarm on
    money that reconciles perfectly. The same trap `opening_status` documents.
    """
    rec = dd.reconcile(
        _snapshot_for_reconcile((_pos("A", -1152.43), _pos("B", -2486.08)), -3638.56)
    )
    assert rec.positions_total == pytest.approx(-3638.51)
    assert rec.delta == 0.05  # exactly, not 0.0500000000001819


def test_reconcile_fails_past_the_tolerance():
    """A gap beyond the tolerance is reported as a real disagreement, with the tolerance pinned."""
    rec = dd.reconcile(_snapshot_for_reconcile((_pos("CL", -1000.0),), -2000.0))
    assert rec.checked and not rec.agrees
    assert rec.delta == pytest.approx(1000.0)
    assert dd.RECONCILE_TOLERANCE == 250.00


def test_reconcile_flags_a_cross_currency_book_rather_than_summing_it():
    """IGV once priced a US ETF in MXN — a cross-currency sum is a confident wrong number."""
    rec = dd.reconcile(_snapshot_for_reconcile((_pos("AAPL", 10.0), _pos("SAP", -4.0, "EUR")), 6.0))
    assert rec.mixed_currency
    assert not rec.agrees  # the delta happens to be 0.00, and that proves nothing


def test_an_unrun_check_is_never_a_pass():
    """No ledger or no positions: `checked` False and `agrees` False, not a green tick."""
    no_ledger = dd.DashboardSnapshot(
        as_of=datetime(2026, 8, 6, tzinfo=UTC), positions=(_pos("A", 1.0),)
    )
    assert not dd.reconcile(no_ledger).checked
    assert not dd.reconcile(no_ledger).agrees

    no_positions = _snapshot_for_reconcile((), -100.0)
    assert not dd.reconcile(no_positions).checked
    assert not dd.reconcile(no_positions).agrees


# ── parse_orders (2026-08-05) ─────────────────────────────────────────────────


def test_parse_orders_reads_a_working_order():
    """A working order is typed, with nothing filled and ClaudIA attribution from the local id."""
    orders = dd.parse_orders(
        [
            {
                "orderId": 314390101,
                "ticker": "AAPL",
                "side": "BUY",
                "totalSize": 1,
                "remainingQuantity": 1,
                "price": 100.0,
                "orderType": "Limit",
                "timeInForce": "GTC",
                "status": "Submitted",
                "order_ref": "CLAUDIA-178594",
            }
        ]
    )
    assert len(orders) == 1
    o = orders[0]
    assert o.order_id == "314390101" and o.symbol == "AAPL"
    assert o.filled == 0.0 and o.quantity == 1.0
    assert o.is_claudia_staged is True


def test_a_blank_remaining_quantity_does_not_read_as_fully_filled():
    """Regression, caught in review 2026-08-05 before it shipped.

    `_as_float(None)` is 0.0, so reading `remainingQuantity` directly turned a missing
    field into "nothing remaining" and therefore filled == total — rendering an untouched
    resting order as fully filled. IBKR does serve lean rows with fields absent (measured
    on the positions endpoint). Unknown must mean 0 filled, not complete.
    """
    for blank in (None, ""):
        orders = dd.parse_orders(
            [
                {
                    "orderId": "1",
                    "ticker": "CL",
                    "side": "SELL",
                    "totalSize": 2,
                    "remainingQuantity": blank,
                    "status": "PreSubmitted",
                }
            ]
        )
        assert orders[0].filled == 0.0, f"blank {blank!r} read as filled"

    # absent entirely — same answer
    orders = dd.parse_orders([{"orderId": "1", "ticker": "CL", "totalSize": 2}])
    assert orders[0].filled == 0.0


def test_a_partial_fill_is_reported_as_such():
    """Filled quantity is total minus remaining."""
    orders = dd.parse_orders(
        [
            {
                "orderId": "1",
                "ticker": "CL",
                "totalSize": 5,
                "remainingQuantity": 2,
            }
        ]
    )
    assert orders[0].filled == 3.0


def test_rows_without_an_order_id_are_skipped():
    """IBKR's order feed carries non-order rows; one with no id cannot be acted on or
    even named, so it must not occupy a line in the book."""
    orders = dd.parse_orders([{"ticker": "AAPL"}, None, "junk", {"orderId": "7"}])
    assert [o.order_id for o in orders] == ["7"]


def test_an_external_order_is_not_attributed_to_claudia():
    """An order with no ClaudIA local id is reported as external."""
    orders = dd.parse_orders([{"orderId": "1", "ticker": "CL", "order_ref": ""}])
    assert orders[0].is_claudia_staged is False


def test_fetch_orders_returns_none_when_the_lookup_fails(monkeypatch):
    """None is "unknown", () is "nothing resting" — the whole point of the field."""

    class _Boom:
        """A client whose order lookup always fails."""

        def get_live_orders(self):
            """Fail the way a downed brokerage session does."""
            raise RuntimeError("no bridge")

    assert dd.fetch_orders(_Boom()) is None


# ── Contract multiplier: obtained from IBKR, never assumed ───────────────────


def test_equities_report_multiplier_zero_and_must_normalise_to_one():
    """IBKR sends `multiplier: 0.0` on equities — measured live 2026-08-06.

    GLD and IGV both reported 0.0 while ES SEP2026 reported 50.0. `parse_positions`
    relies on 0.0 being falsy to fall through to the `avgCost / avgPrice` ratio. This
    pins that behaviour, because the obvious tidy-up — `if raw_multiplier is not None` —
    would take every equity position to a zero multiplier and silence its money figures.
    """
    rows = [
        {
            "conid": 1,
            "ticker": "GLD",
            "contractDesc": "GLD",
            "assetClass": "STK",
            "position": 50.0,
            "multiplier": 0.0,
            "avgPrice": 383.215004,
            "avgCost": 383.215004,
            "mktPrice": 391.4,
            "mktValue": 19570.0,
            "unrealizedPnl": 0.0,
            "realizedPnl": 0.0,
            "currency": "USD",
        }
    ]
    assert dd.parse_positions(rows)[0].multiplier == 1.0


def test_a_futures_multiplier_is_taken_from_ibkrs_own_field():
    """ES SEP2026 reported 50.0 live. The value is obtained, never looked up in a table.

    A hardcoded multiplier table would be a second, drifting definition of a contract
    property IBKR already publishes.
    """
    rows = [
        {
            "conid": 2,
            "ticker": "ES",
            "contractDesc": "ES  SEP2026",
            "assetClass": "FUT",
            "position": -1.0,
            "multiplier": 50.0,
            "avgPrice": 7754.9552,
            "avgCost": 387747.76,
            "mktPrice": 7755.0,
            "mktValue": -387750.0,
            "unrealizedPnl": -20.23,
            "realizedPnl": 945.52,
            "currency": "USD",
        }
    ]
    assert dd.parse_positions(rows)[0].multiplier == 50.0


def test_the_multiplier_falls_back_to_the_cost_price_ratio():
    """`avgCost / avgPrice` is the second independent route, and it agreed on all three
    live positions on 2026-08-06 (ES 50, GLD 1, IGV 1)."""
    rows = [
        {
            "conid": 3,
            "ticker": "CL",
            "contractDesc": "CL  SEP2026",
            "assetClass": "FUT",
            "position": 1.0,  # multiplier field absent entirely
            "avgPrice": 80.84,
            "avgCost": 80840.0,
            "mktPrice": 75.0,
            "mktValue": 75000.0,
            "unrealizedPnl": 0.0,
            "realizedPnl": 0.0,
            "currency": "USD",
        }
    ]
    assert dd.parse_positions(rows)[0].multiplier == 1000.0


# -- realised_by_type: the FUT/STK breakdown ----------------------------------


def _breakdown_db(tmp_path, with_wash_sales=True):
    """A store with FUT and STK activity, plus an OPT lot that realised nothing.

    The STK figures carry a wash sale, as this account's 2026 does (measured read-only
    2026-10-06: trades −3,432.25, lots −16,041.50, `flex_wash_sale` +12,609.25 — to the
    cent, month by month): the trade is the lot plus the deferred loss. A store written
    before the wash-sale table existed has no such table (`with_wash_sales=False`).
    """
    path = tmp_path / "bd.db"
    with sqlite3.connect(path) as w:
        w.execute(
            "CREATE TABLE flex_trade (trade_date_iso TEXT, source TEXT,"
            " asset_category TEXT, currency TEXT, fifo_pnl_realized REAL)"
        )
        w.execute(
            "CREATE TABLE flex_lot (trade_date TEXT, asset_category TEXT, fifo_pnl_realized REAL)"
        )
        if with_wash_sales:
            w.execute(
                "CREATE TABLE flex_wash_sale (trade_date TEXT, asset_category TEXT, fifo_pnl_realized REAL)"
            )
            w.executemany(
                "INSERT INTO flex_wash_sale VALUES (?,?,?)",
                [
                    (
                        "20260804",
                        "STK",
                        1000.0,
                    ),  # the deferred loss: lot −3,249.70 → trade −2,249.70
                    ("20260701", "STK", 777.0),  # outside the window
                ],
            )
        w.executemany(
            "INSERT INTO flex_trade VALUES (?,?,?,?,?)",
            [
                ("2026-08-03", "flex", "FUT", "USD", -3516.98),
                ("2026-08-04", "flex", "FUT", "USD", 590.80),
                (
                    "2026-08-04",
                    "flex",
                    "STK",
                    "USD",
                    -2249.70,
                ),  # the lot's −3,249.70 after the wash sale
                ("2026-08-04", "live", "FUT", "USD", 999999.0),  # live rows are excluded
                ("2026-07-01", "flex", "FUT", "USD", 111.0),  # outside the window
            ],
        )
        w.executemany(
            "INSERT INTO flex_lot VALUES (?,?,?)",
            [
                ("20260803", "FUT", -3516.98),
                ("20260804", "FUT", 1945.28),
                ("20260804", "FUT", -1354.48),
                ("20260804", "STK", -3249.70),
                ("20260804", "OPT", 0.0),  # a scratch: neither won nor lost
            ],
        )
    return dd.connect(path)


def test_breakdown_splits_by_asset_class(tmp_path):
    """The FUT/STK split the requirement asks for, from one window."""
    rows = dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 3), date(2026, 8, 6))
    by = {r.asset_class: r for r in rows}
    assert by["FUT"].net == pytest.approx(-2926.18, abs=0.005)
    assert by["STK"].net == pytest.approx(-2249.70, abs=0.005)


def test_breakdown_takes_money_from_trades_and_counts_from_lots(tmp_path):
    """The two-source rule, pinned.

    `flex_lot` is pre-wash-sale detail (`Trade == Lot + WashSale`); summing it as the
    money figure overstates losses. So `net` must come from `flex_trade` even when the
    lot subtotals are available and look usable.
    """
    fut = next(
        r
        for r in dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 3), date(2026, 8, 6))
        if r.asset_class == "FUT"
    )
    assert fut.net == pytest.approx(-2926.18, abs=0.005)  # flex_trade
    assert fut.gross_win == pytest.approx(1945.28, abs=0.005)  # flex_lot
    assert fut.gross_loss == pytest.approx(-4871.46, abs=0.005)  # flex_lot
    assert fut.winners == 1 and fut.losers == 2


def test_breakdown_reconciles_net_to_lots_plus_wash_sales_on_every_row(tmp_path):
    """Gap #92 (operator 2026-10-06: "a transparent and correct calculation is the
    requirement"). The 2026 YTD table read STK Net −3,432.25 against Gross win + Gross loss
    = −16,041.49, and the 12,609.24 between them looked broken. It is IBKR's wash-sale
    deferral, `flex_wash_sale`, windowed by its `trade_date` like the lots: with it on the
    row, Net = Gross win + Gross loss + Wash sales holds for every asset class — STK with a
    deferral, FUT with none (Section 1256), OPT with none."""
    rows = dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 3), date(2026, 8, 6))
    by = {r.asset_class: r for r in rows}
    assert by["STK"].wash_sale == pytest.approx(1000.0, abs=0.005)
    assert by["FUT"].wash_sale == 0.0
    for r in rows:
        assert r.net == pytest.approx(r.gross_win + r.gross_loss + r.wash_sale, abs=0.005), r


def test_breakdown_without_a_wash_sale_table_reports_no_deferral(tmp_path):
    """A store from before the wash-sale table existed: the column is 0.0, nothing fails, and
    the identity is simply not claimed for it."""
    rows = dd.realised_by_type(
        _breakdown_db(tmp_path, with_wash_sales=False), date(2026, 8, 3), date(2026, 8, 6)
    )
    assert all(r.wash_sale == 0.0 for r in rows)


def test_breakdown_excludes_live_rows_and_other_windows(tmp_path):
    """`source='live'` carries no realised P&L, and a 999,999 row must not leak in."""
    rows = dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 3), date(2026, 8, 6))
    assert all(abs(r.net) < 10000 for r in rows)


def test_only_asset_classes_that_traded_appear(tmp_path):
    """No zero rows for classes never traded — "do not over-engineer, keep it clean"."""
    rows = dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 3), date(2026, 8, 3))
    assert [r.asset_class for r in rows] == ["FUT"]


def test_a_class_that_only_scratched_still_appears(tmp_path):
    """OPT closed a lot at exactly 0.00 — activity with no money is still activity."""
    rows = dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 4), date(2026, 8, 4))
    opt = next(r for r in rows if r.asset_class == "OPT")
    assert opt.closed_lots == 1 and opt.scratches == 1 and opt.net == 0.0


def test_scratches_are_excluded_from_the_win_rate(tmp_path):
    """A lot realising exactly 0.00 is neither won nor lost.

    Counting it as a loss would understate the rate; `win_rate` is None when nothing was
    decided, so the UI renders an em dash rather than a 0% that reads like a disaster.
    """
    rows = dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 4), date(2026, 8, 4))
    assert next(r for r in rows if r.asset_class == "OPT").win_rate is None
    assert next(r for r in rows if r.asset_class == "FUT").win_rate == pytest.approx(50.0)


def test_win_loss_ratio_is_none_rather_than_infinite(tmp_path):
    """A window with no losing lot has no ratio; rendering one invites a false comparison."""
    path = tmp_path / "w.db"
    with sqlite3.connect(path) as w:
        w.execute(
            "CREATE TABLE flex_trade (trade_date_iso TEXT, source TEXT,"
            " asset_category TEXT, currency TEXT, fifo_pnl_realized REAL)"
        )
        w.execute(
            "CREATE TABLE flex_lot (trade_date TEXT, asset_category TEXT, fifo_pnl_realized REAL)"
        )
        w.execute("INSERT INTO flex_trade VALUES ('2026-08-04','flex','FUT','USD',100.0)")
        w.execute("INSERT INTO flex_lot VALUES ('20260804','FUT',100.0)")
    row = dd.realised_by_type(dd.connect(path), date(2026, 8, 4), date(2026, 8, 4))[0]
    assert row.win_loss_ratio is None
    assert row.win_rate == pytest.approx(100.0)


def test_rows_are_ordered_by_how_much_money_moved(tmp_path):
    """The class that moved the account most is read first, sign-independent."""
    rows = dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 3), date(2026, 8, 6))
    # FUT net −2,926.18 against STK −2,249.70 (the STK trade is the lot after its wash sale).
    assert [r.asset_class for r in rows][:2] == ["FUT", "STK"]


def test_an_empty_window_returns_nothing(tmp_path):
    """A quiet day must render "nothing realised", never a row of zeros."""
    assert dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 5), date(2026, 8, 5)) == ()


def test_average_win_and_loss_expose_what_the_win_rate_hides(tmp_path):
    """Count and money can tell opposite stories; the UI needs both.

    Modelled on the case the requirement names: one large win against several small
    losses is a poor win RATE and a good result. A surface showing only the rate would
    report it as a bad week.
    """
    path = tmp_path / "avg.db"
    with sqlite3.connect(path) as w:
        w.execute(
            "CREATE TABLE flex_trade (trade_date_iso TEXT, source TEXT,"
            " asset_category TEXT, currency TEXT, fifo_pnl_realized REAL)"
        )
        w.execute(
            "CREATE TABLE flex_lot (trade_date TEXT, asset_category TEXT, fifo_pnl_realized REAL)"
        )
        w.execute("INSERT INTO flex_trade VALUES ('2026-08-04','flex','FUT','USD',2400.0)")
        w.executemany(
            "INSERT INTO flex_lot VALUES ('20260804','FUT',?)",
            [(3000.0,), (-120.0,), (-120.0,), (-120.0,), (-120.0,), (-120.0,)],
        )
    row = dd.realised_by_type(dd.connect(path), date(2026, 8, 4), date(2026, 8, 4))[0]

    assert row.win_rate == pytest.approx(16.67, abs=0.01)  # reads as a disaster
    assert row.net == pytest.approx(2400.0)  # was in fact a good day
    assert row.average_win == pytest.approx(3000.0)
    assert row.average_loss == pytest.approx(-120.0)
    assert row.win_loss_ratio == pytest.approx(5.0)


def test_averages_are_none_rather_than_zero_when_absent(tmp_path):
    """A window with no losses has no average loss; 0.0 would read as break-even trades."""
    rows = dd.realised_by_type(_breakdown_db(tmp_path), date(2026, 8, 4), date(2026, 8, 4))
    opt = next(r for r in rows if r.asset_class == "OPT")
    assert opt.average_win is None and opt.average_loss is None


# -- Pending: the executions Flex has not settled, decided by id (gap #69) ------


def _keyed_db(tmp_path, keys):
    """A store whose flex_trade holds `keys` as settled executions, plus one live row."""
    path = tmp_path / "keyed.db"
    with sqlite3.connect(path) as w:
        w.execute("CREATE TABLE flex_trade (execution_key TEXT, source TEXT)")
        w.executemany("INSERT INTO flex_trade VALUES (?, 'flex')", [(k,) for k in keys])
        w.execute("INSERT INTO flex_trade VALUES ('live-only', 'live')")
    return dd.connect(path)


def test_settled_ids_are_the_ones_flex_has(tmp_path):
    """Exactly the requested ids present as `source='flex'` keys: nothing else."""
    conn = _keyed_db(tmp_path, ["a", "b"])
    assert dd.settled_execution_ids(conn, ["a", "c"]) == frozenset({"a"})


def test_a_stored_live_row_does_not_settle_an_execution(tmp_path):
    """A `source='live'` row is our own placeholder, not IBKR's statement."""
    conn = _keyed_db(tmp_path, ["a"])
    assert dd.settled_execution_ids(conn, ["live-only"]) == frozenset()


def test_no_ids_asks_nothing(tmp_path):
    """An empty fill window is answered without a query, and answered empty."""
    assert dd.settled_execution_ids(_keyed_db(tmp_path, ["a"]), []) == frozenset()


def _es_raw(eid, side, price, hms, day="20260921"):
    """One raw ES execution, as `/iserver/account/trades` sends it."""
    return {
        "execution_id": eid,
        "conid": 1,
        "symbol": "ES",
        "sec_type": "FUT",
        "side": side,
        "size": 1,
        "price": str(price),
        "net_amount": price * 50,
        "commission": "2.24",
        "trade_time": f"{day}-{hms}",
    }


def _es_reconstruction(ibkr_position=0.0, day="20260921"):
    """Two ES round trips: +495.52 closed by `c1`, -504.48 closed by `c2`."""
    from claudia.live_realised import parse_fills, reconstruct

    fills = parse_fills(
        [
            _es_raw("o1", "S", 7000.0, "14:00:00", day),
            _es_raw("c1", "B", 6990.0, "15:00:00", day),
            _es_raw("o2", "S", 7000.0, "16:00:00", day),
            _es_raw("c2", "B", 7010.0, "22:30:00", day),
        ]
    )
    return reconstruct(fills, {1: ibkr_position})


def test_the_pending_window_holds_what_flex_has_not_settled(tmp_path):
    """Flex has the first round trip; the second (closed 18:30 EDT) is pending."""
    w = dd.pending_window(_keyed_db(tmp_path, ["o1", "c1", "o2"]), _es_reconstruction())
    assert w is not None
    fut = w.for_type("FUT")
    assert fut is not None
    assert fut.net == pytest.approx(-504.48, abs=0.005)
    assert (fut.winners, fut.losers) == (0, 1)
    assert w.incomplete is False


def test_nothing_settled_puts_every_round_trip_in_pending(tmp_path):
    """A store with none of these executions: the whole reconstruction is pending."""
    w = dd.pending_window(_keyed_db(tmp_path, []), _es_reconstruction())
    assert w is not None
    assert w.net == pytest.approx(495.52 - 504.48, abs=0.005)


def test_everything_settled_leaves_an_empty_pending_window(tmp_path):
    """Once Flex has every execution, pending is empty: known, and nothing in it."""
    w = dd.pending_window(_keyed_db(tmp_path, ["o1", "c1", "o2", "c2"]), _es_reconstruction())
    assert w is not None
    assert w.rows == ()


def test_a_declined_contract_with_a_pending_execution_marks_pending_incomplete(tmp_path):
    """IBKR says 2 where the fills rebuild 0: ES is declined, so pending is a floor."""
    w = dd.pending_window(_keyed_db(tmp_path, []), _es_reconstruction(ibkr_position=2.0))
    assert w is not None
    assert w.incomplete is True
    assert w.declined == ("ES",)
    assert w.rows == ()


def test_pending_rows_have_a_stable_order_when_nets_tie(tmp_path):
    """Largest absolute net first, then by asset class: the same data always renders the
    same table. Built from a set, equal nets could swap places between polls."""
    from types import SimpleNamespace

    from claudia.live_realised import PendingRealised

    pending = PendingRealised(realised={"STK": 10.0, "FUT": -10.0, "OPT": 10.0})
    rec = SimpleNamespace(fills=(), pending=lambda settled: pending)
    w = dd.pending_window(_keyed_db(tmp_path, []), rec)
    assert w is not None
    assert [r.asset_class for r in w.rows] == ["FUT", "OPT", "STK"]


def test_no_reconstruction_means_the_pending_window_is_unknown(tmp_path):
    """None, not an empty window: the executions could not be read."""
    assert dd.pending_window(_keyed_db(tmp_path, []), None) is None


# ── The executions themselves (gap #68, the Fills tab) ─────────────────────────


def test_the_pending_window_carries_the_pending_executions_newest_first(tmp_path):
    """The Fills tab lists the executions not yet on a statement: the same membership
    rule as the figures above them — by execution id, never by a date — newest first,
    because the fill a trader is looking for is the one that just happened."""
    w = dd.pending_window(_keyed_db(tmp_path, ["o1", "c1"]), _es_reconstruction())
    assert w is not None
    assert [f.execution_id for f in w.fills] == ["c2", "o2"]


def test_an_empty_pending_window_lists_no_executions(tmp_path):
    """Everything on a statement: known, and nothing to list."""
    w = dd.pending_window(_keyed_db(tmp_path, ["o1", "c1", "o2", "c2"]), _es_reconstruction())
    assert w is not None
    assert w.fills == ()


def test_a_declined_contracts_executions_are_still_listed(tmp_path):
    """Declining a contract withdraws its FIGURES, not the fact that it filled. IBKR
    reports the execution, so the tab lists it while the P&L rows stay empty."""
    w = dd.pending_window(_keyed_db(tmp_path, []), _es_reconstruction(ibkr_position=2.0))
    assert w is not None
    assert w.rows == ()
    assert len(w.fills) == 4


def test_two_fills_in_the_same_second_keep_a_stable_order(tmp_path):
    """Newest first by IBKR's time, then by execution id, so a re-poll never reorders
    two fills that share a second."""
    from claudia.live_realised import parse_fills, reconstruct

    fills = parse_fills(
        [
            _es_raw("b", "B", 7000.0, "15:00:00"),
            _es_raw("a", "S", 7000.0, "15:00:00"),
        ]
    )
    w = dd.pending_window(_keyed_db(tmp_path, []), reconstruct(fills, {1: 0.0}))
    assert w is not None
    assert [f.execution_id for f in w.fills] == ["b", "a"]


def test_the_flex_windows_ignore_pending_fills_entirely(tmp_path):
    """A dated window is Flex alone whatever is pending: nothing is placed by a guessed day.

    The reconstruction holds two ES round trips on 2026-08-05, none of which Flex has.
    The old bridge added them to the week by their UTC date; now they are pending only.
    """
    _breakdown_db(tmp_path).close()
    with sqlite3.connect(tmp_path / "bd.db") as w:
        w.execute("ALTER TABLE flex_trade ADD COLUMN execution_key TEXT")
    conn = dd.connect(tmp_path / "bd.db")
    rows = dd.realised_by_type(conn, date(2026, 8, 3), date(2026, 8, 6))
    s = dd.build_flex_sections(conn, date(2026, 8, 6), _es_reconstruction(day="20260805"))
    assert s["breakdowns"]["week"].rows == rows
    assert s["series"] == dd.realised_series(conn, date(2026, 1, 1), date(2026, 8, 6))
    assert s["pending"] is not None
    assert s["pending"].net == pytest.approx(495.52 - 504.48, abs=0.005)


# -- Live quotes: /iserver/marketdata/snapshot --------------------------------


def test_a_quote_parses_the_three_fields_we_render():
    """31 Last, 82 Change, 83 Change % — IBKR returns them as strings."""
    q = dd.parse_quotes(
        [{"conid": 8314, "31": "398.87", "82": "+9.33", "83": "2.39", "6509": "RivB"}]
    )[8314]
    assert (q.last, q.change, q.change_pct) == (398.87, 9.33, 2.39)
    assert q.is_live is True


def test_a_C_prefixed_last_is_the_prior_close_not_a_trade():
    """IBKR documents 31 as possibly prefixed: C = previous day's closing price.

    Rendering that as a live last would report yesterday's close as today's price on a
    quiet or pre-open instrument, which is exactly the staleness this whole change is
    fixing. The number is kept and flagged, never silently promoted.
    """
    q = dd.parse_quotes([{"conid": 1, "31": "C398.87", "6509": "RivB"}])[1]
    assert q.last == 398.87
    assert q.last_is_close is True


def test_an_H_prefixed_last_records_the_halt():
    """H = trading halted. A price during a halt is not a tradeable level."""
    q = dd.parse_quotes([{"conid": 1, "31": "H12.50"}])[1]
    assert q.last == 12.50 and q.halted is True


def test_the_preflight_response_yields_no_prices_and_does_not_pretend_otherwise():
    """The FIRST snapshot call for a conid returns only the conid — it opens the stream.

    Documented at ibkrcampus web-api/trading/market-data/top-of-book-snapshots. The
    poller does not sleep-and-retry inside a poll; the next 15s tick carries the data.
    """
    q = dd.parse_quotes([{"conid": 265598, "conidEx": "265598"}])[265598]
    assert q.last is None and q.change is None and q.change_pct is None


def test_a_delayed_or_unsubscribed_feed_is_not_reported_as_live():
    """6509 first char: R=RealTime, D=Delayed, N=NotSubscribed, Z=Frozen.

    A delayed price rendered as live is a wrong number on a trading surface; the flag is
    what lets the UI say which it is instead of guessing.
    """
    assert dd.parse_quotes([{"conid": 1, "31": "5", "6509": "DZ"}])[1].is_live is False
    assert dd.parse_quotes([{"conid": 1, "31": "5", "6509": "NB"}])[1].is_live is False
    assert dd.parse_quotes([{"conid": 1, "31": "5"}])[1].is_live is False


def test_an_unparseable_field_blanks_that_field_and_keeps_the_rest():
    """One malformed value must not discard the whole quote."""
    q = dd.parse_quotes([{"conid": 1, "31": "398.87", "82": "", "83": "n/a", "6509": "RivB"}])[1]
    assert q.last == 398.87 and q.change is None and q.change_pct is None


def test_with_quotes_attaches_by_conid_and_leaves_unquoted_rows_alone():
    """A position with no quote keeps its IBKR fields — blank beats wrong."""
    pos = dd.parse_positions(
        [
            {
                "conid": 1,
                "ticker": "A",
                "contractDesc": "A",
                "assetClass": "STK",
                "position": 1,
                "avgCost": 10.0,
                "avgPrice": 10.0,
                "multiplier": 1,
                "mktPrice": 11.0,
                "mktValue": 11.0,
                "unrealizedPnl": 1.0,
                "realizedPnl": 0,
                "currency": "USD",
            },
            {
                "conid": 2,
                "ticker": "B",
                "contractDesc": "B",
                "assetClass": "STK",
                "position": 1,
                "avgCost": 20.0,
                "avgPrice": 20.0,
                "multiplier": 1,
                "mktPrice": 21.0,
                "mktValue": 21.0,
                "unrealizedPnl": 1.0,
                "realizedPnl": 0,
                "currency": "USD",
            },
        ]
    )
    out = dd.with_quotes(
        pos, {1: dd.Quote(conid=1, last=11.5, change=0.5, change_pct=4.5, status="RivB")}
    )
    assert out[0].quote is not None and out[0].quote.last == 11.5
    assert out[1].quote is None
    assert out[1].market_price == 21.0


# ── outsideRTH on the order book (2026-09-04) ────────────────────────────────
#
# Measured the same day on the live account: /iserver/account/orders carries `outsideRTH`
# (not in IBKR's doc) — False on a resting AAPL GTC limit, None on a resting ES Sep-26 GTC
# limit. Three states on the read side, and None must stay None: an unreported attribute
# rendered as "No" would be a negative claim IBKR never made.


@pytest.mark.parametrize("raw, expected", [(True, True), (False, False), (None, None)])
def test_parse_orders_reads_outside_rth_as_three_states(raw, expected):
    """True/False verbatim, None (or absent) stays None."""
    orders = dd.parse_orders([{"orderId": "1", "ticker": "ES", "totalSize": 1, "outsideRTH": raw}])
    assert orders[0].outside_rth is expected


def test_parse_orders_outside_rth_absent_or_junk_is_none():
    """Only a real boolean is a claim; anything else is 'not reported'."""
    absent = dd.parse_orders([{"orderId": "1", "ticker": "ES", "totalSize": 1}])
    junk = dd.parse_orders([{"orderId": "2", "ticker": "ES", "totalSize": 1, "outsideRTH": "yes"}])
    assert absent[0].outside_rth is None
    assert junk[0].outside_rth is None


def test_parse_orders_reads_the_stop_price_from_ibkr_s_stop_fields():
    """Live 2026-09-04: a resting ES stop came back with price '' and the stop in
    `auxPrice` / `stop_price` (7735.00). The book must read it, or a stop shows no price."""
    orders = dd.parse_orders(
        [
            {
                "orderId": "853170745",
                "ticker": "ES",
                "totalSize": 1,
                "orderType": "Stop",
                "price": "",
                "auxPrice": "7735.00",
                "stop_price": "7735.00",
            }
        ]
    )
    assert orders[0].price is None
    assert orders[0].stop_price == 7735.0
    plain = dd.parse_orders([{"orderId": "1", "ticker": "AAPL", "totalSize": 1, "price": 150.0}])
    assert plain[0].stop_price is None


def test_parse_positions_reads_full_name():
    """IBKR's `fullName` carries the contract month for a future (`ES Sep18'26`)."""
    pos = dd.parse_positions([_position_row(fullName="ES Sep18'26", name="E-mini S&P 500")])[0]
    assert pos.full_name == "ES Sep18'26" and pos.name == "E-mini S&P 500"


def test_parse_orders_reads_conid_sec_type_company_name_and_description1():
    """The live-order row's identity fields, measured 2026-09-10: `companyName` on every
    asset class, `description1` `Sep18'26(50)` on a future."""
    order = dd.parse_orders(
        [
            {
                "orderId": 1217252288,
                "conid": 649180671,
                "secType": "FUT",
                "ticker": "ES",
                "companyName": "E-mini S&P 500",
                "description1": "Sep18'26(50)",
                "side": "BUY",
                "totalSize": 1,
                "remainingQuantity": 1,
                "orderType": "Stop",
                "timeInForce": "GTC",
                "status": "PreSubmitted",
            }
        ]
    )[0]
    assert order.conid == 649180671 and order.sec_type == "FUT"
    assert order.company_name == "E-mini S&P 500" and order.description1 == "Sep18'26(50)"


def test_parse_orders_without_identity_fields_leaves_them_empty():
    """A lean row keeps parsing: no conid → None, the strings blank."""
    order = dd.parse_orders([{"orderId": 1, "ticker": "AAPL", "side": "BUY", "totalSize": 1}])[0]
    assert order.conid is None and order.sec_type == ""
    assert order.company_name == "" and order.description1 == ""


def _identity(conid=649180671, local_symbol="ESU6"):
    """A ContractIdentity as `contract_identity` would cache it."""
    from claudia.contract_identity import ContractIdentity

    return ContractIdentity(
        conid, local_symbol, "SEP26", "2026-09-18", "E-mini S&P 500", 50.0, "USD"
    )


def test_position_display_name_appends_the_month_for_a_future():
    """`E-mini S&P 500 · Sep18'26`: IBKR's name and the tail of IBKR's fullName after the ticker."""
    pos = dd.parse_positions(
        [_position_row(assetClass="FUT", name="E-mini S&P 500", fullName="ES Sep18'26")]
    )[0]
    assert dd.position_display_name(pos) == "E-mini S&P 500 · Sep18'26"
    cl = dd.parse_positions(
        [_position_row(assetClass="FUT", name="Light Sweet Crude Oil", fullName="CL Sep'26")]
    )[0]
    assert dd.position_display_name(cl) == "Light Sweet Crude Oil · Sep'26"


def test_position_display_name_is_the_plain_name_for_a_stock_and_blank_stays_blank():
    """A stock's fullName is its ticker, so nothing is appended; missing fields add nothing."""
    stk = dd.parse_positions(
        [_position_row(assetClass="STK", ticker="F", name="Ford Motor Co", fullName="F")]
    )[0]
    assert dd.position_display_name(stk) == "Ford Motor Co"
    lean = dd.parse_positions([_position_row(assetClass="FUT", name="", fullName="")])[0]
    assert dd.position_display_name(lean) == ""
    month_only = dd.parse_positions(
        [_position_row(assetClass="FUT", name="", fullName="ES Sep18'26")]
    )[0]
    assert dd.position_display_name(month_only) == "Sep18'26"


def test_order_display_name_drops_the_bracketed_multiplier():
    """`companyName · description1` without IBKR's `(50)` suffix; a stock is the company name."""
    fut = dd.LiveOrder(
        "1",
        "ES",
        "BUY",
        1.0,
        0.0,
        None,
        "STP",
        "GTC",
        "PreSubmitted",
        sec_type="FUT",
        company_name="E-mini S&P 500",
        description1="Sep18'26(50)",
    )
    assert dd.order_display_name(fut) == "E-mini S&P 500 · Sep18'26"
    stk = dd.LiveOrder(
        "2",
        "AAPL",
        "BUY",
        1.0,
        0.0,
        150.0,
        "LMT",
        "GTC",
        "Submitted",
        sec_type="STK",
        company_name="APPLE INC",
        description1="AAPL",
    )
    assert dd.order_display_name(stk) == "APPLE INC"
    lean = dd.LiveOrder("3", "ES", "BUY", 1.0, 0.0, None, "STP", "GTC", "x", sec_type="FUT")
    assert dd.order_display_name(lean) == ""


def test_display_symbol_prefers_the_local_symbol_for_a_known_future():
    """`ESU6` once the identity is known; the row's own symbol otherwise, and always for a stock."""
    identities = {649180671: _identity()}
    assert dd.display_symbol("ES", "FUT", 649180671, identities) == "ESU6"
    assert dd.display_symbol("ES", "FUT", 111, identities) == "ES"
    assert dd.display_symbol("ES", "FUT", None, identities) == "ES"
    assert dd.display_symbol("F", "STK", 9, {9: _identity(9, "F")}) == "F"


def test_snapshot_carries_identities_and_defaults_to_none_known():
    """`DashboardSnapshot.identities` is a mapping keyed by conid; empty by default."""
    assert dict(dd.empty_snapshot().identities) == {}


def test_parse_orders_keeps_a_mapping_that_is_not_a_dict():
    """ibkr_core_mcp's typed returns (2026-09-17) are `IBKRResponse` models: mappings over
    IBKR's payload that are not dicts. Measured that day against rows built from its live
    fixture, `get_live_orders()` handed this parser 1 row and it kept 0 — the live-orders
    table empty, this suite green because every mock here is a dict. A `MappingProxyType` is
    the same shape without importing the model."""
    from types import MappingProxyType

    row = MappingProxyType(
        {
            "orderId": 314390101,
            "ticker": "AAPL",
            "side": "BUY",
            "totalSize": 1,
            "remainingQuantity": 1,
            "price": 100.0,
            "orderType": "Limit",
            "timeInForce": "GTC",
            "status": "Submitted",
        }
    )

    orders = dd.parse_orders([row])

    assert len(orders) == 1 and orders[0].order_id == "314390101"


# -- The curve reads the same source as the table beside it ---------------------
#
# Found on screen 2026-09-23: the table was Flex plus a reconstruction while the curve was
# Flex alone, so they reported different money for one window. Since gap #69 both are
# Flex alone (pending fills are their own line), so they agree by construction; this pins
# it so a future change to one cannot leave the other behind.


def test_the_series_total_equals_the_table_it_is_drawn_beside(tmp_path):
    """Same window, same money: the invariant that binds the curve to the table."""
    conn = _breakdown_db(tmp_path)
    s = dd.build_flex_sections(conn, date(2026, 8, 6), None)
    week = s["breakdowns"]["week"]
    pts = [p for p in s["series"] if date(2026, 8, 3) <= p.day <= date(2026, 8, 6)]
    assert sum(p.realised for p in pts) == pytest.approx(week.net, abs=0.005)


# -- weekly_series: one resolution per view -----------------------------------
#
# The YTD pane drew 131 daily bars in a few hundred pixels — hairlines, unreadable
# (screenshot 2026-09-23). Aggregating only the bars was rejected by the operator, and
# rightly: "the logic answer is to be consistent, so in yearly view, data points are
# weekly on both sides, line and histogram." Two rows at different resolutions on one
# shared x-axis would be harder to read than either.
#
# Buckets open on the ISO week's Monday so a week is a week regardless of which day
# traded, and the running total is rebuilt over the buckets — so a week's point is the
# cumulative through the END of that week, exactly as a day's point is through the end of
# that day.


def test_weekly_buckets_sum_the_days_inside_them():
    """Nothing is created or lost by regrouping — only the granularity changes."""
    pts = tuple(
        dd.RealisedPoint(day=d, realised=r, cumulative=0.0)
        for d, r in [
            (date(2026, 9, 1), 100.0),  # Tue, week of Aug 31
            (date(2026, 9, 3), -40.0),  # Thu, same week
            (date(2026, 9, 8), 250.0),  # Tue, week of Sep 7
        ]
    )
    weekly = dd.weekly_series(pts, date(2026, 9, 1), date(2026, 9, 8))
    assert [p.day for p in weekly] == [date(2026, 8, 31), date(2026, 9, 7)]
    assert [p.realised for p in weekly] == pytest.approx([60.0, 250.0])


def test_the_weekly_total_equals_the_daily_total():
    """The invariant that lets a view change resolution without changing the money."""
    pts = tuple(
        dd.RealisedPoint(day=date(2026, 9, d), realised=float(r), cumulative=0.0)
        for d, r in [(1, 100), (3, -40), (8, 250), (21, -900), (23, 2922)]
    )
    weekly = dd.weekly_series(pts, date(2026, 9, 1), date(2026, 9, 23))
    assert sum(p.realised for p in weekly) == pytest.approx(sum(p.realised for p in pts))
    assert weekly[-1].cumulative == pytest.approx(sum(p.realised for p in pts))


def test_the_running_total_is_rebuilt_over_the_buckets():
    """A week's point is the cumulative through the END of that week."""
    pts = tuple(
        dd.RealisedPoint(day=date(2026, 9, d), realised=float(r), cumulative=0.0)
        for d, r in [(1, 100), (3, -40), (8, 250)]
    )
    weekly = dd.weekly_series(pts, date(2026, 9, 1), date(2026, 9, 8))
    assert [p.cumulative for p in weekly] == pytest.approx([60.0, 310.0])


def test_every_week_of_the_window_has_a_point_the_untraded_ones_at_zero():
    """Operator 2026-12-16 (gap #130): one bar per week; a week without trading is 0 in the
    realised row and level with the week before in the cumulative one. The first week is the
    one 1 January falls in, so it opens on a Monday of the year before."""
    pts = (
        dd.RealisedPoint(date(2026, 1, 13), 100.0, 100.0),
        dd.RealisedPoint(date(2026, 1, 28), -40.0, 60.0),
    )
    weekly = dd.weekly_series(pts, date(2026, 1, 1), date(2026, 2, 4))
    assert [(p.day, p.realised, p.cumulative) for p in weekly] == [
        (date(2025, 12, 29), 0.0, 0.0),
        (date(2026, 1, 5), 0.0, 0.0),
        (date(2026, 1, 12), 100.0, 100.0),
        (date(2026, 1, 19), 0.0, 100.0),
        (date(2026, 1, 26), -40.0, 60.0),
        (date(2026, 2, 2), 0.0, 60.0),
    ]


def test_an_empty_series_stays_empty():
    """Nothing realised and nothing pending: the pane says so in words, not in zero bars."""
    assert dd.weekly_series((), date(2026, 1, 1), date(2026, 9, 8)) == ()


# ── Time in force from order status, never from the live-orders row (gap #70, 2026-09-24) ──
#
# Measured 2026-09-24 on order 177522083 (BUY 1 F LMT, sent DAY), same minute:
# `/iserver/account/orders` `timeInForce` = "CLOSE" (undocumented, in no enum) while its own
# `orderDesc` says ", Day" and `/iserver/account/order/status` `tif` = "DAY" (documented:
# "Returns the time in force of the order"). The Orders tab showed CLOSE. The TIF must come
# from the documented field; an unknown renders as blank, never as the raw row value.

_F_DAY_ROW = {
    "orderId": 177522083,
    "ticker": "F",
    "side": "BUY",
    "totalSize": 1,
    "remainingQuantity": 1,
    "price": "5.10",
    "orderType": "Limit",
    "timeInForce": "CLOSE",
    "orderDesc": "Buy 1 F Limit 5.10, Day",
    "status": "Submitted",
    "order_ref": "CLAUDIA-1790262226913",
}


class _StatusSource:
    """`/iserver/account/order/status` stand-in, as strict as the real one: it answers only
    the ids it knows, returns IBKR's `tif` key, counts calls, and can be told to fail."""

    def __init__(
        self, tifs: dict[str, Any], fail: bool = False, words: dict[str, str] | None = None
    ) -> None:
        """`tifs` maps order id -> the `tif` value IBKR reports (None = key absent); `words`
        maps order id -> IBKR's `order_status` word (`Submitted` when not given)."""
        self.tifs = tifs
        self.fail = fail
        self.words = words or {}
        self.calls: list[str] = []

    def get_order_status(self, order_id: str) -> dict[str, Any]:
        """Return a status payload for `order_id`, or raise when configured to fail."""
        self.calls.append(order_id)
        if self.fail:
            raise ConnectionError("HTTP 503")
        tif = self.tifs[order_id]
        return {"order_id": order_id, "order_status": self.words.get(order_id, "Submitted")} | (
            {} if tif is None else {"tif": tif}
        )


def test_parse_orders_never_takes_the_tif_from_the_live_orders_row():
    """The row's `timeInForce` is not the TIF (it read CLOSE for a DAY order): parse leaves
    the TIF unknown and keeps IBKR's own description for the resolver."""
    order = dd.parse_orders([_F_DAY_ROW])[0]
    assert order.tif == ""
    assert order.description == "Buy 1 F Limit 5.10, Day"


def test_the_tif_comes_from_order_status():
    """The measured case: row says CLOSE, order status says DAY, the tab shows DAY."""
    source = _StatusSource({"177522083": "DAY"})
    orders = dd.TifCache().resolve(dd.parse_orders([_F_DAY_ROW]), source, now=0.0)
    assert orders[0].tif == "DAY"
    assert source.calls == ["177522083"]


def test_a_known_order_is_not_read_again_while_its_description_is_unchanged():
    """One status read per order, not one per 15 s poll: order/status has 503'd under load."""
    cache, source = dd.TifCache(), _StatusSource({"177522083": "DAY"})
    for t in (0.0, 15.0, 30.0, 45.0):
        orders = cache.resolve(dd.parse_orders([_F_DAY_ROW]), source, now=t)
    assert orders[0].tif == "DAY"
    assert source.calls == ["177522083"]


def test_a_changed_description_reads_the_tif_again():
    """A modify — from ClaudIA, TWS or mobile — changes IBKR's description; the TIF may have
    changed with it, so the cached value is not trusted across it."""
    cache, source = dd.TifCache(), _StatusSource({"177522083": "DAY"})
    cache.resolve(dd.parse_orders([_F_DAY_ROW]), source, now=0.0)
    source.tifs["177522083"] = "GTC"
    modified = dict(_F_DAY_ROW, orderDesc="Buy 1 F Limit 5.10, GTC")
    orders = cache.resolve(dd.parse_orders([modified]), source, now=15.0)
    assert orders[0].tif == "GTC"
    assert source.calls == ["177522083", "177522083"]


def test_a_failed_status_read_shows_unknown_and_retries_no_more_than_once_a_minute():
    """A failed read is unknown — blank, never the raw CLOSE — and is not hammered."""
    cache, source = dd.TifCache(), _StatusSource({}, fail=True)
    rows = dd.parse_orders([_F_DAY_ROW])
    assert cache.resolve(rows, source, now=0.0)[0].tif == ""
    assert cache.resolve(rows, source, now=30.0)[0].tif == ""
    assert source.calls == ["177522083"], "retried inside the minute"

    source.fail, source.tifs = False, {"177522083": "DAY"}
    assert cache.resolve(rows, source, now=dd.TIF_RETRY_SECONDS)[0].tif == "DAY"
    assert source.calls == ["177522083", "177522083"]


def test_a_status_without_a_tif_is_unknown_and_is_retried_like_a_failure():
    """IBKR answered but named no TIF: unknown, and not cached as if it were an answer."""
    cache, source = dd.TifCache(), _StatusSource({"177522083": None})
    rows = dd.parse_orders([_F_DAY_ROW])
    assert cache.resolve(rows, source, now=0.0)[0].tif == ""
    source.tifs["177522083"] = "DAY"
    assert cache.resolve(rows, source, now=dd.TIF_RETRY_SECONDS)[0].tif == "DAY"


@pytest.mark.parametrize("raw", ["CLOSE", "GTC", "DAY", "", None, "whatever"])
def test_the_live_orders_row_value_never_reaches_the_tif(raw):
    """Whatever the row's `timeInForce` says, the TIF is order status's value or unknown."""
    row = dict(_F_DAY_ROW, timeInForce=raw)
    assert (
        dd.TifCache()
        .resolve(dd.parse_orders([row]), _StatusSource({"177522083": "DAY"}), now=0.0)[0]
        .tif
        == "DAY"
    )
    assert (
        dd.TifCache().resolve(dd.parse_orders([row]), _StatusSource({}, fail=True), now=0.0)[0].tif
        == ""
    )


def test_orders_that_left_the_book_are_dropped_from_the_cache():
    """The cache holds only what is on the book, so it cannot grow for a whole session."""
    cache, source = dd.TifCache(), _StatusSource({"177522083": "DAY", "9": "GTC"})
    other = dict(_F_DAY_ROW, orderId=9, orderDesc="Buy 1 AAPL Limit 150.00, GTC")
    cache.resolve(dd.parse_orders([_F_DAY_ROW, other]), source, now=0.0)
    cache.resolve(dd.parse_orders([other]), source, now=15.0)
    assert cache.cached_order_ids() == {"9"}


# ── What IBKR reports of a parent that left the book (gap #105, operator 2026-11-06) ────


def _children_of(parent_id: int, *child_ids: int) -> list[dict[str, Any]]:
    """Live-order rows of attached children, as the feed carries them: `parentId`, no ref."""
    return [dict(_F_DAY_ROW, orderId=c, parentId=parent_id, order_ref=None) for c in child_ids]


def test_a_parent_that_left_the_book_is_read_once_and_its_final_word_kept():
    """A parent leaves the book when it fills and when it is cancelled, so the absence says
    nothing: IBKR's own status read of that parent does. One read serves every child, a final
    word is kept, a parent still in the book is never asked about, and a parent no child
    refers to any more is forgotten."""
    cache, source = dd.ParentStatusCache(), _StatusSource({"1": "DAY"}, words={"1": "Filled"})
    orphans = dd.parse_orders(_children_of(1, 2, 3))
    assert [o.parent_status for o in cache.resolve(orphans, source, now=0.0)] == ["Filled"] * 2
    assert [o.parent_status for o in cache.resolve(orphans, source, now=15.0)] == ["Filled"] * 2
    assert source.calls == ["1"]

    in_book = dd.parse_orders([dict(_F_DAY_ROW, orderId=1), *_children_of(1, 2)])
    quiet = _StatusSource({"1": "DAY"}, words={"1": "Filled"})
    assert [o.parent_status for o in dd.ParentStatusCache().resolve(in_book, quiet, now=0.0)] == [
        "",
        "",
    ]
    assert quiet.calls == []

    cache.resolve(dd.parse_orders([_F_DAY_ROW]), source, now=30.0)
    assert cache.cached_parent_ids() == set()


@pytest.mark.parametrize("fail", [True, False])
def test_a_parent_with_no_final_word_is_asked_again_only_after_the_spacing(fail):
    """A failed read, or a parent IBKR still reports as working, gives no word — the child
    keeps "" and the tab says "not in the book" — and the read is spaced, not repeated on
    every 15 s poll (IBKR's limits are per endpoint)."""
    cache = dd.ParentStatusCache()
    source = _StatusSource({"1": "DAY"}, fail=fail, words={"1": "Submitted"})
    orphans = dd.parse_orders(_children_of(1, 2))
    assert cache.resolve(orphans, source, now=0.0)[0].parent_status == ""
    assert cache.resolve(orphans, source, now=15.0)[0].parent_status == ""
    assert source.calls == ["1"]
    source.fail, source.words = False, {"1": "Cancelled"}
    later = cache.resolve(orphans, source, now=dd.PARENT_STATUS_RETRY_SECONDS)
    assert later[0].parent_status == "Cancelled"
    assert source.calls == ["1", "1"]


# ── The Fills tab's Name column (gap #68, operator 2026-09-25) ─────────────────


def _named_fill(symbol, asset, description=""):
    """A `LiveFill` with just the fields the display name reads."""
    from claudia.live_realised import LiveFill

    return LiveFill(
        execution_id="x",
        conid=1,
        symbol=symbol,
        asset_class=asset,
        signed_quantity=1.0,
        price=1.0,
        commission=0.0,
        multiplier=1.0,
        trade_time="20260925-15:53:23",
        description=description,
    )


def _named_identity(name, month=None, currency="USD"):
    """A contract identity as IBKR's contract info gives it, for conid 1."""
    from claudia.contract_identity import ContractIdentity

    return ContractIdentity(
        conid=1,
        local_symbol="X",  # a stand-in; the display name never reads it
        month=month,
        expires=None,
        name=name,
        multiplier=None,
        currency=currency,
    )


def test_a_fill_is_named_by_ibkrs_contract_info_for_its_conid():
    """Operator 2026-09-25: "Ford's name and currency by conid — the correct source". The
    name is IBKR's own for the contract that traded, read by conid, so "F should be Ford"
    is checked against something other than the trades row's own ticker."""
    assert (
        dd.fill_display_name(_named_fill("F", "STK"), _named_identity("FORD MOTOR CO"))
        == "FORD MOTOR CO"
    )


def test_the_name_is_ibkrs_long_name_for_any_instrument_not_only_a_company():
    """IBKR calls the field `company_name`, and it carries the instrument's long name for an
    ETF and a future too (measured: "SPDR GOLD SHARES", "E-mini S&P 500", "Light Sweet
    Crude Oil") — operator 2026-09-25: "any name, not only a company's"."""
    assert (
        dd.fill_display_name(_named_fill("GLD", "STK"), _named_identity("SPDR GOLD SHARES"))
        == "SPDR GOLD SHARES"
    )
    cl = dd.fill_display_name(
        _named_fill("CL", "FUT", "Nov'26"), _named_identity("Light Sweet Crude Oil")
    )
    assert cl == "Light Sweet Crude Oil · Nov'26"


def test_a_futures_fill_carries_its_contract_month_after_the_name():
    """The contract's name by conid · IBKR's `contract_description_1` on the execution
    ("Dec18 '26", measured 2026-09-25) — the Orders tab's shape; the month is never inferred."""
    es = _named_fill("ES", "FUT", "Dec18 '26")
    assert (
        dd.fill_display_name(es, _named_identity("E-mini S&P 500")) == "E-mini S&P 500 · Dec18 '26"
    )


def test_a_missing_half_of_a_futures_name_is_simply_absent():
    """Whichever half is known is shown; never a filler for the other."""
    assert (
        dd.fill_display_name(_named_fill("ES", "FUT", "Dec18 '26"), _named_identity(""))
        == "Dec18 '26"
    )
    assert (
        dd.fill_display_name(_named_fill("ES", "FUT", ""), _named_identity("E-mini S&P 500"))
        == "E-mini S&P 500"
    )


def test_no_identity_means_no_name_not_the_rows_own_ticker():
    """Unread contract info gives an empty name: the row's own strings would defeat the
    by-conid check, so they are not substituted."""
    assert dd.fill_display_name(_named_fill("F", "STK"), None) == ""
    assert dd.fill_display_name(_named_fill("ES", "FUT", "Dec18 '26"), None) == ""


# ── The Daily line's book: Flex executions as the reconstruction's own rows (gap #82) ──


@pytest.fixture
def book_store(tmp_path):
    """A store whose flex_trade carries the columns the Daily book is built from.

    Rows: CLX6's 09-22 open, its 09-23 close and Monday's two-lot open; one `source='live'`
    placeholder that is NOT a statement row; one row without a multiplier, which cannot yield
    a money figure; one ESZ6 row so grouping by contract is visible.
    """
    path = tmp_path / "book.db"
    with sqlite3.connect(path) as w:
        w.execute(
            "CREATE TABLE flex_trade (execution_key TEXT, conid INTEGER, symbol TEXT,"
            " asset_category TEXT, quantity REAL, trade_price REAL, ib_commission REAL,"
            " multiplier REAL, trade_date TEXT, date_time TEXT, date_time_iso TEXT, source TEXT)"
        )
        w.executemany(
            "INSERT INTO flex_trade VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            [
                (
                    "a.1",
                    304037511,
                    "CLX6",
                    "FUT",
                    1.0,
                    89.69,
                    -2.36,
                    1000.0,
                    "20260922",
                    "20260922;160323",
                    "2026-09-22T16:03:23",
                    "flex",
                ),
                (
                    "a.2",
                    304037511,
                    "CLX6",
                    "FUT",
                    -1.0,
                    90.50,
                    -2.36,
                    1000.0,
                    "20260923",
                    "20260923;043804",
                    "2026-09-23T04:38:04",
                    "flex",
                ),
                (
                    "a.3",
                    304037511,
                    "CLX6",
                    "FUT",
                    2.0,
                    92.59,
                    -4.72,
                    1000.0,
                    "20260928",
                    "20260928;150214",
                    "2026-09-28T15:02:14",
                    "flex",
                ),
                (
                    "a.4",
                    304037511,
                    "CLX6",
                    "FUT",
                    1.0,
                    92.00,
                    -2.36,
                    None,
                    "20260928",
                    "20260928;160000",
                    "2026-09-28T16:00:00",
                    "flex",
                ),
                (
                    "a.9",
                    304037511,
                    "CLX6",
                    "FUT",
                    1.0,
                    1.00,
                    0.0,
                    1000.0,
                    "20260928",
                    "20260928;170000",
                    "2026-09-28T17:00:00",
                    "live",
                ),
                (
                    "b.1",
                    515416632,
                    "ESZ6",
                    "FUT",
                    -1.0,
                    7772.25,
                    -2.24,
                    50.0,
                    "20260928",
                    "20260928;123143",
                    "2026-09-28T12:31:43",
                    "flex",
                ),
            ],
        )
    conn = dd.connect(path)
    yield conn
    conn.close()


def test_flex_fills_reads_a_contracts_statement_rows_as_live_fill_rows(book_store):
    """Statement order, live placeholder excluded, multiplier-less row dropped, commission positive."""
    fills = dd.flex_fills(book_store, [304037511])
    assert [f.execution_id for f in fills] == ["a.1", "a.2", "a.3"]
    first = fills[0]
    assert (first.conid, first.symbol, first.asset_class) == (304037511, "CLX6", "FUT")
    assert (first.signed_quantity, first.price, first.multiplier) == (1.0, 89.69, 1000.0)
    assert first.commission == 2.36  # Flex stores it negative; the FIFO charges a positive cost
    assert first.trade_time == "2026-09-22T16:03:23"  # display only — never an ordering key


def test_flex_fills_groups_by_contract_in_statement_order(book_store):
    """Rows come back grouped by contract, each contract in statement order."""
    fills = dd.flex_fills(book_store, [515416632, 304037511])
    assert [(f.conid, f.execution_id) for f in fills] == [
        (304037511, "a.1"),
        (304037511, "a.2"),
        (304037511, "a.3"),
        (515416632, "b.1"),
    ]


def test_flex_fills_is_empty_for_an_unknown_contract_and_for_no_contracts(book_store):
    """An unknown conid and an empty request both yield nothing, never an error."""
    assert dd.flex_fills(book_store, [1]) == ()
    assert dd.flex_fills(book_store, []) == ()


# ── Week to date: settled plus pending, both parts visible (operator rule 2026-09-29) ──


def _wk(total, count=3, by_asset=None):
    """A RealisedWindow over the 2026-09-28 week with the fields these tests pin."""
    return dd.RealisedWindow(
        start=date(2026, 9, 28),
        end=date(2026, 9, 29),
        total=total,
        trade_count=count,
        by_asset=by_asset or {"FUT": total},
        currencies=("USD",),
    )


def _lf(i):
    """A pending fill with only an id — the week counts fills, it does not read them."""
    return LiveFill(
        execution_id=f"p.{i}",
        conid=7,
        symbol="T",
        asset_class="FUT",
        signed_quantity=-1.0,
        price=1.0,
        commission=0.0,
        multiplier=1.0,
        trade_time="20260929-12:00:00",
    )


def _pw(net=1868.58, wins=3, losses=0, declined=(), fills=5):
    """A pending window with one FUT row and `fills` real fill objects, ids only."""
    row = dd.TypeBreakdown("FUT", net, net, 0.0, wins, losses, 0)
    return dd.PendingWindow(
        rows=(row,), declined=tuple(declined), fills=tuple(_lf(i) for i in range(fills))
    )


def test_window_to_date_is_settled_plus_pending():
    """The 2026-09-29 morning: −3,382.55 settled + 1,868.58 pending = −1,513.97, rows and counts merged."""
    w = dd.WindowToDate(
        settled=_wk(-3382.55, count=11, by_asset={"FUT": -3175.90, "STK": -206.65}),
        breakdown=dd.BreakdownWindow(
            rows=(
                dd.TypeBreakdown("FUT", -3175.90, 458.02, -3633.92, 1, 3, 0),
                dd.TypeBreakdown("STK", -206.65, 32.72, -239.37, 1, 6, 0),
            )
        ),
        pending=_pw(),
        through=date(2026, 9, 28),
    )
    assert w.total == pytest.approx(-1513.97)
    assert w.net == w.total
    assert w.pending_net == pytest.approx(1868.58)
    assert w.incomplete is False
    assert [(r.asset_class, r.winners, r.losers) for r in w.rows] == [("FUT", 4, 3), ("STK", 1, 6)]
    assert w.rows[0].net == pytest.approx(-1307.32)
    assert (w.executions, w.closed_lots, w.winners, w.losers) == (16, 14, 5, 9)
    assert w.gross_win == pytest.approx(490.74 + 1868.58)
    assert w.gross_loss == pytest.approx(-3873.29)
    assert w.win_rate == pytest.approx(35.7)


def test_window_to_date_without_readable_pending_is_the_settled_figure_and_says_so():
    """Pending None is "could not be read": the total is the settled figure and pending_net is None."""
    w = dd.WindowToDate(
        settled=_wk(-3382.55),
        breakdown=dd.BreakdownWindow(),
        pending=None,
        through=date(2026, 9, 28),
    )
    assert w.total == pytest.approx(-3382.55)
    assert w.pending_net is None
    assert w.incomplete is False
    assert w.executions == 3


def test_window_to_date_carries_the_pending_windows_incomplete_flag():
    """A declined contract in the pending part makes the week a floor, and it says so."""
    w = dd.WindowToDate(
        settled=_wk(-3382.55),
        breakdown=dd.BreakdownWindow(),
        pending=_pw(declined=("CL",)),
        through=date(2026, 9, 28),
    )
    assert w.incomplete is True


def test_build_flex_sections_returns_every_dated_window_to_date(store):
    """One rule for week, month and YTD (operator 2026-09-29): each carries its settled
    window and the same pending part, named by the same statement date."""
    sections = dd.build_flex_sections(store, date(2026, 8, 6), reconstruction=None)
    to_date = sections["to_date"]
    assert set(to_date) == {"week", "month", "ytd"}
    for key in ("week", "month", "ytd"):
        assert isinstance(to_date[key], dd.WindowToDate)
        assert to_date[key].settled == sections[key]
        assert to_date[key].breakdown == sections["breakdowns"][key]
        assert to_date[key].pending is None
        assert to_date[key].through == sections["coverage"].through
    assert "week_to_date" not in sections


# ── Gain %: gross wins over gross wins plus gross losses (operator 2026-09-29) ─────────


@pytest.mark.parametrize(
    ("gross_win", "gross_loss", "expected"),
    [
        (500.0, -500.0, 50.0),  # 9 wins of 500 against 1 loss of 500: 90% win rate, 50% gain
        (300.0, 0.0, 100.0),
        (0.0, -120.0, 0.0),
        (0.0, 0.0, None),
    ],
)
def test_gain_pct_is_the_share_of_the_gross_traded_amount_that_was_gains(
    gross_win, gross_loss, expected
):
    """The win rate counts lots; this weighs them. Nothing traded either way has no rate."""
    row = dd.TypeBreakdown("FUT", 0.0, gross_win, gross_loss, 1, 1, 0)
    assert row.gain_pct == expected


def test_gain_pct_over_rows_is_computed_on_the_summed_gross_figures():
    """The Total row: 800 of gains against 500 of losses is 61.5%, not the mean of the rows."""
    rows = (
        dd.TypeBreakdown("FUT", 0.0, 500.0, -500.0, 9, 1, 0),
        dd.TypeBreakdown("STK", 300.0, 300.0, 0.0, 2, 0, 0),
    )
    assert dd.gain_pct_over(rows) == pytest.approx(61.5)
    assert dd.gain_pct_over(()) is None


# ── The curve's last point: the part not yet on a statement (operator 2026-09-29) ──────


def test_with_pending_step_appends_one_point_at_the_windows_end_carrying_the_pending_part():
    """The graph must end at the window's to-date figure: one more point, at the window's
    end, carrying the pending part, in the same shape as every settled point."""
    settled = (dd.RealisedPoint(date(2026, 9, 28), -3382.55, -3382.55),)
    wtd = dd.WindowToDate(
        settled=_wk(-3382.55),
        breakdown=dd.BreakdownWindow(),
        pending=_pw(net=3307.92),
        through=date(2026, 9, 28),
    )
    out = dd.with_pending_step(settled, wtd, date(2026, 9, 29))
    assert out[:-1] == settled
    last = out[-1]
    assert (last.day, last.realised) == (date(2026, 9, 29), 3307.92)
    assert last.cumulative == pytest.approx(-74.63)


def test_with_pending_step_leaves_the_settled_points_alone_when_the_pending_part_is_unreadable():
    """Pending None is \"could not be read\": nothing is appended and the curve ends settled."""
    settled = (dd.RealisedPoint(date(2026, 9, 28), -3382.55, -3382.55),)
    wtd = dd.WindowToDate(
        settled=_wk(-3382.55), breakdown=dd.BreakdownWindow(), pending=None, through=None
    )
    assert dd.with_pending_step(settled, wtd, date(2026, 9, 29)) == settled
    assert dd.with_pending_step(settled, None, date(2026, 9, 29)) == settled


def test_with_pending_step_on_an_empty_window_is_the_pending_point_alone():
    """A window with no settled day yet still has its pending part to show."""
    wtd = dd.WindowToDate(
        settled=_wk(0.0, count=0, by_asset={}),
        breakdown=dd.BreakdownWindow(),
        pending=_pw(net=108.02),
        through=date(2026, 9, 28),
    )
    out = dd.with_pending_step((), wtd, date(2026, 9, 29))
    assert [(p.day, p.realised, p.cumulative) for p in out] == [(date(2026, 9, 29), 108.02, 108.02)]


# ── Brackets on the book (gap #36, 2026-10-18) ───────────────────────────────


def test_a_child_row_carries_its_parent_and_inherits_its_origin():
    """Measured 2026-10-18 (core session A5, case (a)): a child's feed row carries `parentId`
    and `order_ref` sits on the parent only — so a child's origin is ITS parent's, found by
    id, never the first ClaudIA order on the same symbol (the decoy row)."""
    rows = dd.parse_orders(
        [
            {
                "orderId": 9,
                "ticker": "F",
                "side": "BUY",
                "totalSize": 1,
                "status": "Submitted",
                "order_ref": "CLAUDIA-1",
            },
            {
                "orderId": 1,
                "ticker": "F",
                "side": "BUY",
                "totalSize": 1,
                "orderType": "LMT",
                "price": 5.0,
                "status": "Submitted",
                "order_ref": "CLAUDIA-7",
            },
            {
                "orderId": 2,
                "ticker": "F",
                "side": "SELL",
                "totalSize": 1,
                "orderType": "LMT",
                "price": 9.0,
                "status": "PreSubmitted",
                "parentId": 1,
            },
        ]
    )
    decoy, parent, child = rows
    assert decoy.parent_order_id is None and parent.parent_order_id is None
    assert child.parent_order_id == "1"
    assert child.origin == "CLAUDIA-7" and child.is_claudia_staged
