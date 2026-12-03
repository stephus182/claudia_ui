"""External candlestick chart pane for the Panel UI (Task 10.1).

A self-contained component the user drives independently of the conversation:
symbol / period / bar controls + a Load button that fetches OHLCV (Drive-cache
first, IBKR on miss) and renders a HoloViews candlestick. STK only, regular hours only.
The title and the status say what the bars are — the listing, its exchange and currency,
the bar, the period, the hours — from the cache's own row (gap #65). Every failure path
(IBKR offline, empty DataFrame, unknown symbol, unexpected exception) surfaces an honest
status message and never crashes the session.

Data flow (verified 2026-07-24 — research doc
docs/panel/2026-07-24-candlestick-chart-pane-research.md):
  toolkit._cache.check / load / entry(symbol, bar.upper(), period, end, outside_rth=False)
  return whether the bars are cached, the OHLCV DataFrame (DatetimeIndex + lowercase
  open/high/low/close/volume columns — ibkr_core_mcp indicators.py:11,42) and the row
  recorded with them (the listing, the hours; the hours are part of the key). On a
  cache miss, `record_and_execute(toolkit, "fetch_market_data", …)` fetches from IBKR (leaving a
  `tool` row under the session, gap #21) and
  populates the parquet cache, returning only a human-readable SUMMARY string
  (claude_tools.py:1142) — the raw bars are read back from the cache.

`build_chart_object` (this module) builds the chart with `hvplot` from two separate
calls — `.hvplot.ohlc()` for the price row (wick Segments + body Rectangles; measured
2026-08-03: `type(df.hvplot.ohlc(...))` is an `Overlay` of exactly those two elements,
nothing else) and `.hvplot.bar()` for the volume row below — into a single `holoviews.Layout`. The
`import hvplot.pandas` below is load-bearing (see the comment at the import site for
why); `build_chart_pane` renders the resulting Layout through `pn.pane.HoloViews`,
whose `object` the tests assert against directly rather than poking Bokeh glyph
renderers. Design rationale for the hvplot/HoloViews rewrite
and the decisions cited by name in this module (D2, the 300px price-row height, the
linked_axes/shared_axes distinction): local plan archive,
docs/plans/archive/pnl-dashboard/2026-08-03-holoviews-charting-layer-design.md (git-ignored, not in this
repo — see CLAUDE.md Conventions).

`_get_toolkit` is imported lazily inside `_on_load` to avoid a panel_app <->
panel_chart import cycle: panel_app imports `build_chart_pane` at module top for its
session-root composition, so this module must never import panel_app at module top.
"""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Mapping
from datetime import date
from typing import Any

# Imported for its side effects; MUST NOT be removed as an unused import. Two distinct
# effects, both measured 2026-08-03: importing `hvplot` at all registers the bokeh
# renderer (hv.Store.renderers, a dict, goes {} -> {'bokeh': BokehRenderer(...)}), which
# is why no hv.extension() call appears in this module; the `.pandas` suffix is what adds
# the DataFrame/Series `.hvplot` accessor used below — `import hvplot` alone does not.
import holoviews as hv
import hvplot.pandas  # noqa: F401
import pandas as pd
import panel as pn
from bokeh.models import NumeralTickFormatter

from claudia.palette import DOWN_COLOR, UP_COLOR
from claudia.panel_markdown import escape_markup, safe_markdown
from claudia.tool_record import UI_BUTTON_ORIGIN, record_and_execute

log = logging.getLogger(__name__)


# Regular trading hours, said on every call rather than left to the core's defaults: the hours
# are part of the cache key since core 2.2.0, so the read and the fetch must agree on them.
_OUTSIDE_RTH = False

# Passed to hvplot.ohlc()'s bar_width= for the candle bodies only (build_chart_object) --
# the volume bars are a separate .hvplot.bar() call that takes no bar_width and uses
# hv.Bars' own 0.8 default instead (verified by reading both call sites, 2026-08-03).
# hvplot multiplies this fraction by np.min(np.diff(x)) -- the data's own minimum bar
# gap -- so 0.7 always leaves a visible gap between candles regardless of the selected
# bar size (1d/1h). hvplot derives this from the data directly; no caller in this
# module computes a width itself.
_BODY_WIDTH_FRACTION = 0.7

# Volume subplot height in px. The price row above has no explicit height set here, so it
# renders at holoviews' own ElementPlot default of 300px (measured 2026-08-03 via
# hv.render(...).select({"type": bokeh.plotting.figure})) rather than the 360px the old
# hand-built Bokeh figure used -- deliberate, user decision 2026-08-03, taking
# 300 + 120 = 420px total over restoring 360 for the price row.
# Row heights in pixels. The operator called the 120 px volume row too small (2026-09-25,
# gap #75: "make the volume proportion a better fit"); 150 under a 340 px price row is the
# stated proportion, a knob to tune by looking, not a derived value.
_PRICE_HEIGHT = 340
_VOLUME_HEIGHT = 150
# One width for both rows (operator, 2026-09-25: "Volume chart should = candle chart
# length"). hvplot's own default is 700; HoloViews' `hv.Bars` default is 300, which is how
# the first render of #75 drew a volume row less than half the candles' length.
_CHART_WIDTH = 700

# Ticks asked of the volume axis. Its labels are `1.2m` / `450.0k` (a Bokeh
# `NumeralTickFormatter`, format `0.0a`, from numeral.js — the installed 3.9.2's own table
# gives `1230974 '0.0a' 1.2m`); the old default printed `3.000e+5` stacked into a short row,
# which the operator read as a log scale. The axis is linear and always was.
_VOLUME_TICKS = 3

# Most tick labels on the bar-sequence axis (gap #76). Every label is a real bar's own date;
# when more month (or day) starts exist than this, every k-th is kept — never interpolated.
_MAX_TICKS = 8


def _is_intraday(index: pd.DatetimeIndex) -> bool:
    """True when the bars are finer than a day (median spacing below 24 h)."""
    if len(index) < 2:
        return False
    return bool(pd.Series(index).diff().median() < pd.Timedelta(days=1))


def _plot_frame(df: pd.DataFrame) -> pd.DataFrame:
    """The frame the chart is drawn from: `bar` (0…n−1) as x, the date as TEXT, OHLCV.

    Gap #76 (2026-09-25): candles sit on the bar sequence, so a weekend, a holiday or an
    overnight is nothing on the axis rather than an empty stretch — the industry's
    convention, and what the operator asked for ("continuous candles, matching industry
    standards"). hvplot's `ohlc` takes any column as `x` ("If not specified, the index is
    used"; scraped 2026-09-25), and sizes bodies from the minimum x spacing, which is now a
    constant one bar. The date travels as a string column for the hover tooltip because
    Bokeh prints a raw datetime column as epoch milliseconds. The caller keeps the
    `DatetimeIndex` frame for `_infer_bar_label`, which reads the index spacing.
    """
    fmt = "%Y-%m-%d %H:%M" if _is_intraday(df.index) else "%Y-%m-%d"
    frame = df[["open", "high", "low", "close", "volume"]].reset_index(drop=True)
    frame.insert(0, "bar", range(len(frame)))
    frame["date"] = [ts.strftime(fmt) for ts in df.index]
    # The colour each candle's body gets, computed ONCE here and worn by the volume bar
    # beneath it (gap #75). The rule is hvplot's own for `ohlc` — converter.py (0.12.2,
    # read 2026-09-25): `(dim(open) > dim(close)).categorize({True: neg_color, False:
    # pos_color})` — so a doji (open == close) is positive in both rows. A second rule here
    # would be a second place for the two rows to disagree; this is the one.
    frame["colour"] = [
        DOWN_COLOR if o > c else UP_COLOR
        for o, c in zip(frame["open"], frame["close"], strict=True)
    ]
    return frame


def _date_ticks(index: pd.DatetimeIndex, max_ticks: int = _MAX_TICKS) -> list[tuple[int, str]]:
    """Tick positions on the bar axis, each labelled with that bar's own date (gap #76).

    Daily or coarser bars tick at the first bar of each month (`Jul 2026`); intraday bars at
    the first bar of each day (`Sep 25`). More boundaries than `max_ticks` are thinned by
    keeping every k-th — a thinned tick is still a real boundary. Fewer than two boundaries
    (a three-week chart inside one month, a single intraday day) fall back to evenly spaced
    real bars, labelled `Sep 02` / `Sep 02 09:30`. HoloViews takes the list as
    `xticks=[(position, label), …]` ("List of tick positions and labels", scraped
    2026-09-25) and renders a `FixedTicker` with `major_label_overrides`.
    """
    n = len(index)
    if n == 0:
        return []
    intraday = _is_intraday(index)
    if intraday:
        boundaries = [i for i in range(1, n) if index[i].date() != index[i - 1].date()]
        boundary_label = "%b %d"
    else:
        boundaries = [
            i
            for i in range(1, n)
            if (index[i].year, index[i].month) != (index[i - 1].year, index[i - 1].month)
        ]
        boundary_label = "%b %Y"
    if len(boundaries) >= 2:
        step = max(1, math.ceil(len(boundaries) / max_ticks))
        return [(pos, index[pos].strftime(boundary_label)) for pos in boundaries[::step]]
    count = min(max_ticks, n)
    positions = (
        sorted({round(i * (n - 1) / (count - 1)) for i in range(count)}) if count > 1 else [0]
    )
    even_label = "%b %d %H:%M" if intraday else "%b %d"
    return [(pos, index[pos].strftime(even_label)) for pos in positions]


def _infer_bar_label(index: pd.DatetimeIndex) -> str:
    """The bar size the data actually has, from its own median spacing.

    IBKR does not always return the bar size that was asked for. Measured live
    2026-08-03 across the fifteen period x bar combinations the UI then offered: a
    `1y` or `2y` request at `30m` came back as **daily** bars -- byte-identical index
    and closes to the same period at `1d`, on both AAPL and TSLA -- while both the
    fetch summary and the chart title still said `30M`. Nothing disclosed it.

    Read again 2026-12-02: `30m` is not a size IBKR offers -- its table spells
    30-minute bars `30min`, and `m` is a month (`1m`). What came back for it on
    2026-08-03 -- 30-minute bars at `1m`, a 2-hour and a 4-hour median at `3m` and
    `6m`, daily bars at `1y` and `2y` -- was IBKR's choice; the measurement does not
    show how IBKR read `30m`. Core 2.2.0 refuses `30m` before any request
    (`client._bar_problem`), and the menu no longer offers it. The label stays for a
    measured spacing.

    MEDIAN, not min: every `1h` request measured a 30-minute *minimum* gap (the
    half-hour bar at the RTH open) against a 60-minute median. A min-based rule
    would call all five of those "30m" and raise a false alarm on data that is
    genuinely hourly. Median is also unmoved by weekend gaps in daily data.

    Returns "" when the frame is too short to have a spacing, so the caller can
    skip the disclosure rather than guess.
    """
    if len(index) < 2:
        return ""
    minutes = float(pd.Series(index).diff().dropna().median() / pd.Timedelta(minutes=1))
    exact = {30.0: "30m", 60.0: "1h", 1440.0: "1d"}
    if minutes in exact:
        return exact[minutes]
    # Not one of the sizes named above -- report what it measured, marked approximate
    # so it cannot be mistaken for a selectable bar (live 2026-08-03, IBKR's answers to
    # 3m/30m and 6m/30m had a 120- and a 240-minute median).
    if minutes >= 60 and minutes % 60 == 0:
        return f"~{int(minutes // 60)}h"
    return f"~{minutes:.0f}m"


def build_chart_object(df: pd.DataFrame, title: str) -> Any:
    """Build the HoloViews chart object from an OHLCV DataFrame.

    Returns an `hv.Layout` of two stacked figures (`.cols(1)`): a price `hv.Overlay`
    of Segments (wicks) + Rectangles (bodies) on top, and a volume `hv.Bars` subplot
    below. **No indicator is drawn** (operator, 2026-09-23): a 20-period SMA used to be
    overlaid on every chart with no setting behind it; indicators return only once their
    setup is documented and chosen. The Segments/Rectangles shape measured 2026-08-03
    via `type(df.hvplot.ohlc(...))`. The `Any` return isn't caused by
    holoviews: `df: pd.DataFrame` is already `Any` here, because pandas itself sits on
    mypy's ignore_missing_imports list (pyproject.toml) — `reveal_type(df)` is `Any`
    before `.hvplot` is even reached, so `df.hvplot` and everything chained off it stay
    `Any` regardless of whether holoviews/hvplot ship stubs (verified 2026-08-03: a
    nonexistent method chained onto `df.hvplot` raises no mypy error). Keep this
    function small for that reason: anything reached through an untyped third-party
    object is `Any` here, so this function gets no type checking at all.

    `df` is indexed by a DatetimeIndex with lowercase open/high/low/close/volume columns.
    **The x axis is the bar sequence, not the date** (gap #76, 2026-09-25): `_plot_frame`
    numbers the bars 0…n−1 and `_date_ticks` labels chosen bars with their own dates, so
    weekends, holidays and overnights leave no gap. Candle bodies are sized by hvplot from
    the data's own bar spacing — specifically `np.min(np.diff(x)) * bar_width`
    (hvplot/converter.py, `ohlc()`) — which on the bar axis is a constant one bar, and is
    why this module does not compute a width itself. That is MIN, not the MEDIAN the old
    `_body_width_ms` helper used: the two agreed on uniform data and on the
    weekend-gap fixture that covered it, but diverged whenever the single smallest gap
    in the frame wasn't also the median gap (verified 2026-08-03, before deletion: three
    daily bars plus one trailing half-day bar gave hvplot ~30,240,000ms and
    `_body_width_ms` ~60,480,000ms — 2x apart). See commit a51b454 for the smear bug
    that made a hand-computed width necessary under raw Bokeh in the first place.
    (Several checked-in docs cite that fix as `794d7c0`; that hash is not a commit that
    exists in this repository — checked via `git cat-file -t` 2026-08-03. `a51b454` is
    what `git log -S _body_width_ms` actually finds.)
    """
    if len(df) == 1:
        # hvplot sizes candles from np.min(np.diff(x)); one row makes np.diff empty and
        # numpy raises "zero-size array to reduction operation minimum" (verified above,
        # 2026-08-03). Caught here so any caller gets an actionable message instead of a
        # numpy internals string. A 0-row frame does not reach this function either way --
        # _on_load's `df.empty` check returns before it calls any chart builder.
        raise ValueError("Cannot chart a single bar - need at least 2 bars.")
    frame = _plot_frame(df)
    ticks = _date_ticks(df.index)
    candles = frame.hvplot.ohlc(
        # x= is the bar sequence, not the date (gap #76): see `_plot_frame` / `_date_ticks`.
        x="bar",
        xticks=ticks,
        xlabel="date",
        hover_cols=["date"],
        # y= pins the OHLC columns BY NAME. Required, not decorative: hvplot 0.12.2's
        # own docstring (hvplot/plotting/core.py) says the default (y=None) is
        # ["open", "high", "low", "close"], but converter.py's `ohlc()` actually does
        # `o, h, l, c = [col for col in data.columns if col != x][:4]` when y is None —
        # POSITIONAL, not by name. Verified 2026-08-03: with y= omitted and `volume`
        # moved before `open` in the DataFrame's column order, this silently charted
        # volume-vs-low and colored every candle red — no error raised anywhere. Do not
        # delete this as "redundant" on the strength of that docstring line. The web
        # reference IS accurate where it explains the mechanism in prose ("the first four
        # non-datetime columns correspond to the O, H, L and C components", scraped
        # 2026-08-03); it is only the `y` parameter line, read alone, that reads as a
        # name-based guarantee.
        y=["open", "high", "low", "close"],
        bar_width=_BODY_WIDTH_FRACTION,
        pos_color=UP_COLOR,
        neg_color=DOWN_COLOR,
        height=_PRICE_HEIGHT,
        width=_CHART_WIDTH,
    )
    price = candles.opts(title=title)
    # .hvplot.bar keeps a continuous datetime axis (NOT a categorical FactorRange) -- a
    # categorical one would break x-range sharing with the price row regardless of which
    # knob is named for it (verified 2026-08-03: pairing a datetime element with a
    # categorical one under shared_axes=True yields distinct Range1d/FactorRange objects,
    # not a shared one).
    #
    # That sharing itself comes from HoloViews' own Layout `shared_axes` (default True),
    # NOT from Panel: `pn.pane.HoloViews(linked_axes=...)` makes no difference either way
    # (True and False both share; even a bare hv.render with no Panel pane at all shares),
    # while `.opts(shared_axes=False)` does turn it off (all verified 2026-08-03). Panel's
    # `linked_axes` links separate sibling panes within a Panel layout (its own param
    # doc) -- a mechanism this module never exercises, since only one HoloViews pane is
    # ever built here.
    #
    # Bar width verified 2026-08-03 at 0.8x the MINIMUM gap between x-values (bokeh
    # VBar.width via hv.render, checked on uniform 1D/1h/30min frames and an irregular
    # one) -- the same MIN-based pattern this function's own docstring above documents for
    # the candle bodies: hv.Bars' default `bar_width` style option is 0.8, scaled by
    # np.min(np.diff(x)) in holoviews/plotting/bokeh/chart.py's BarPlot.get_data. So the
    # volume row cannot smear the way the hand-built candle bodies once did.
    # Same integer `bar` key as the candles, so HoloViews' Layout `shared_axes` gives both
    # rows ONE numeric Range1d — measured 2026-09-25 (hvplot 0.12.2 / holoviews 1.23.1 /
    # bokeh 3.9.2): `hvplot.bar` and `hv.Bars` on the `bar` column share it, `hv.Rectangles`
    # does not (different dimension names). The 2026-08-03 warning above about a categorical
    # axis still stands: it is the dimension name and type that must match, and they do.
    #
    # `hv.Bars` rather than `frame.hvplot.bar` (gap #75) so that `color="colour"` names a
    # value dimension: HoloViews then renders the Bokeh `VBar` with `fill_color =
    # Field("color")`, each bar taking the hex code in its own row (executed 2026-09-25);
    # hvplot's `color=` would colormap a column instead. `bar_width` matches the candle
    # bodies so the rows line up; `hover_tooltips` names the day and the volume.
    volume = hv.Bars(frame, kdims=["bar"], vdims=["volume", "colour", "date"]).opts(
        color="colour",
        bar_width=_BODY_WIDTH_FRACTION,
        height=_VOLUME_HEIGHT,
        width=_CHART_WIDTH,
        xticks=ticks,
        xlabel="date",
        ylabel="volume",
        yformatter=NumeralTickFormatter(format="0.0a"),
        yticks=_VOLUME_TICKS,
        tools=["hover"],
        hover_tooltips=[("date", "@date"), ("volume", "@volume{0,0}")],
    )
    return (price + volume).cols(1)


def _what_the_bars_are(row: object, bars: str) -> str:
    """`<exchange>, <currency> · <bars> · <hours> · <name>`, off the cache's own row (gap #65).

    A ticker is not a listing: the fetch once answered `ES` with Eversource Energy. What the
    row does not say is said to be unknown — a row saved before core 2.2.0 has neither. The
    name goes last: Bokeh cuts a title at the figure's edge without a sign (drawn 2026-11-24),
    and a fund's name alone can fill the line.

    Args:
        row: `GDriveCache.entry`'s manifest row, or None.
        bars: The bar size and the period, as the caller words them.
    """
    recorded = row if isinstance(row, Mapping) else {}
    listing = recorded.get("listing")
    if isinstance(listing, Mapping):
        fields = ("exchange", "currency", "name")
        exchange, currency, name = (str(listing.get(f) or f"{f} unknown") for f in fields)
        where, who = f"{exchange}, {currency}", f" · {name}"
    else:
        where, who = "listing not recorded", ""
    outside = recorded.get("outside_rth")
    hours = "hours not recorded"
    if isinstance(outside, bool):
        hours = "all hours" if outside else "regular hours"
    return f"{where} · {bars} · {hours}{who}"


def build_chart_pane(session_id: str | None = None) -> pn.Column:
    """Return the self-contained candlestick pane.

    Layout: a control Row (symbol / period / bar / Load), a Markdown status line,
    and a HoloViews pane (empty until the first successful load). The Load button
    drives an async handler that resolves the process toolkit, reads the OHLCV
    bars from the Drive cache (fetching from IBKR on a miss), and reassigns the
    HoloViews pane's `object` to a fresh Layout. The toolkit is resolved at click time
    (not construction): the process singleton is built by panel_app's background
    session init, which may not have finished when this pane is composed.
    """
    # label= (not name=): panel 1.9 PendingDeprecationWarns on Widget.name, which
    # would break the suite's 1-warning gate — label is its supported replacement.
    symbol = pn.widgets.TextInput(label="Symbol", value="AAPL")
    period = pn.widgets.Select(label="Period", options=["1m", "3m", "6m", "1y", "2y"], value="6m")
    # Sizes the core accepts (tests/test_panel_chart.py asks its own check). No `30m`: the core
    # spells 30-minute bars `30min`, `m` being a month — removed 2026-12-02, see _infer_bar_label.
    bar = pn.widgets.Select(label="Bar", options=["1d", "1h"], value="1d")
    load_btn = pn.widgets.Button(label="Load chart", color="primary")
    status = safe_markdown("STK only. Enter a symbol and click **Load chart**.")
    # pn.pane.HoloViews, not pn.pane.Bokeh: the pane's `object` is the declarative
    # HoloViews Layout, which tests assert against directly instead of poking Bokeh glyph
    # renderers, and the pane generates widgets for HoloMap/DynamicMap key dimensions --
    # which the planned live-streaming surfaces will need. Requires no pn.extension()
    # call: holoviews is not among panel's extension names (verified 2026-08-03).
    #
    # linked_axes is NOT why the price and volume rows share an x-range -- that is
    # holoviews' own Layout `shared_axes` (default True), which applies with no Panel pane
    # involved at all. Panel's linked_axes links axes ACROSS separate panes in a Panel
    # layout, which this module never does. Measured 2026-08-03; kept only because it is
    # the documented default and harmless.
    chart = pn.pane.HoloViews(None, linked_axes=True)
    # Title of whatever is currently drawn, or None before the first success. A failed
    # load deliberately leaves the previous chart up (losing a chart to a typo is worse),
    # which means the title and the symbol box can disagree -- observed live 2026-08-03 as
    # a chart reading "AAPL 30m (1m)" beside an input reading "ZZQQXX". This is what lets
    # the failure message say which of the two the user is actually looking at.
    shown_label: str | None = None

    async def _on_load(event: Any) -> None:
        """Load bars for the entered symbol and rebuild the candlestick figure.

        Checks the parquet cache first and fetches on a miss — a multi-second IBKR wait,
        hence the spinner, which is cleared in `finally` on every path. An empty result and
        a failure are both reported honestly in the status line, and a failure additionally
        names the chart still on screen so a stale title cannot be mistaken for the symbol
        that was just requested.
        """
        nonlocal shown_label
        # loading spinner first — the fetch-on-miss path is a multi-second IBKR wait
        # (actionable-buttons research). Always cleared in the finally.
        load_btn.loading = True
        fetch_summary: str | None = None
        try:
            # Deferred import breaks the panel_app <-> panel_chart cycle (module docstring).
            from claudia.panel_app import _get_toolkit, session_store

            toolkit = _get_toolkit()
            sym = (symbol.value or "").strip().upper()  # value is str | None
            tf = bar.value.upper()
            end = str(date.today())  # matches ibkr_core_mcp _TODAY(); keys the cache

            # Blocking Drive/IBKR calls go through to_thread so the event loop (and the
            # loading spinner) stay responsive.
            key = (sym, tf, period.value, end)
            if not await asyncio.to_thread(toolkit._cache.check, *key, outside_rth=_OUTSIDE_RTH):
                status.object = f"Fetching {sym}…"
                # execute returns (text_result, None) -- ClaudeToolkit.execute's declared
                # signature is `-> tuple[str, None]`, the second slot a legacy figure
                # field that is always None. The text is the ONLY explanation of a failed
                # fetch: an unresolvable symbol returns "Could not resolve conid for X
                # (as STK). Is IBKR connected?" while the cache stays empty, so the
                # `load` below then raises a CacheMissError naming an internal cache key.
                # Discarding this text is why an unknown symbol used to surface
                # "No cached file for ZZQQXX_30M_1M_2026-08-03" (found live 2026-08-03).
                # Through the recording seam, never `toolkit.execute` directly (gap #21,
                # 2026-09-25; tests/security/test_out_of_loop_tool_calls.py forbids the
                # direct call package-wide): a `tool` row stamped `ui_button` lands under
                # this session BEFORE the cache is read back, so a bar-cache entry can
                # always be explained. The store is resolved now, not at build time — it is
                # created by the session's background init. No session id (a pane built
                # alone, as in tests) or no store yet → the fetch runs and nothing is written.
                store = session_store(session_id) if session_id else None
                fetch_summary, _ = await record_and_execute(
                    toolkit,
                    "fetch_market_data",
                    {
                        "symbol": sym,
                        "period": period.value,
                        "bar": bar.value,
                        "outside_rth": _OUTSIDE_RTH,
                    },
                    store=store,
                    session_id=session_id,
                    origin=UI_BUTTON_ORIGIN,
                )
            df = await asyncio.to_thread(toolkit._cache.load, *key, outside_rth=_OUTSIDE_RTH)
            if df is None or df.empty:
                status.object = f"No data for {sym}."
                return
            # Title the chart with the bar size the data ACTUALLY has, not the one
            # that was requested -- see _infer_bar_label for the live evidence that
            # these diverge. When they disagree the title carries both, so a
            # screenshot cannot silently misreport its own timeframe.
            actual = _infer_bar_label(df.index)
            mismatched = bool(actual) and actual != bar.value
            bars = f"{actual if mismatched else bar.value} ({period.value})"
            row = await asyncio.to_thread(toolkit._cache.entry, *key, outside_rth=_OUTSIDE_RTH)
            asked = f" — requested {bar.value}" if mismatched else ""
            label = f"{sym} · {_what_the_bars_are(row, bars + asked)}"
            chart.object = build_chart_object(df, label)
            shown_label = label
            note = (
                f" ⚠ IBKR returned {actual} bars, not the {bar.value} requested."
                if mismatched
                else ""
            )
            # The listing's name is IBKR's text; the status line is rendered markup.
            said = escape_markup(_what_the_bars_are(row, bars))
            status.object = f"Loaded {len(df)} bars for {sym} — {said}.{note}"
        except Exception as exc:
            # symbol.value (not a try-local) so the message is safe even if the
            # failure fired before any local was bound (e.g. _get_toolkit raising).
            log.exception("Chart load failed for %s", symbol.value)
            failed = (symbol.value or "").strip().upper()
            # Attribute the fetch's own words rather than presenting them as the root
            # cause: when a fetch ran, its text is the most proximate explanation we have,
            # and in the pathological case where it reports success yet the load still
            # failed, quoting it makes that contradiction visible instead of hiding it.
            reason = f"fetch reported: {fetch_summary}" if fetch_summary else str(exc)
            # Both sources already punctuate their own sentences -- the fetch text ends
            # "Is IBKR connected?" and the 1-row guard ends "need at least 2 bars." --
            # so appending unconditionally produced "connected?." and "bars..".
            if not reason.endswith((".", "?", "!")):
                reason += "."
            still = f" Still showing {escape_markup(shown_label)}." if shown_label else ""
            status.object = f"✕ Could not load {failed} — {reason}{still}"
        finally:
            load_btn.loading = False

    load_btn.on_click(_on_load)

    return pn.Column(
        pn.Row(symbol, period, bar, load_btn),
        status,
        chart,
        sizing_mode="stretch_both",
    )
