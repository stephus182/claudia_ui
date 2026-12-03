"""Tests for claudia/flex_sync.py — session-start dataset validation and the
fingerprint that says whether the dataset changed.

Two rules drive this module, both set by the user on 2026-08-05 after a live session
found the Drive backup silently stale:

1. **A pull that does not refresh the backup is incomplete.** The backup used to hang
   off panel_app's *startup* sync only, so a `sync_flex_trades` triggered any other way
   updated the local store and left `account_data/store.db` on Drive at its previous
   version, with nothing said.
2. **But do not add weight.** Flex is T+1 data — one pull per session is the whole
   refresh budget, and re-uploading 53 MB that did not change is pure cost. So the
   upload is conditional on the data actually moving, which is what `dataset_fingerprint`
   decides.

Since core 2.2.0 both rules hold inside the core's pull, for every caller, and ClaudIA no
longer uploads. Here the fingerprint keys the day's validation verdict.

The validation exists because the opening line has always *claimed* "integrity
validated" without anything having checked. These tests pin the claim to real checks.
"""

import sqlite3

import pytest

from claudia.flex_sync import dataset_fingerprint, validate_dataset

# ── fixtures ──────────────────────────────────────────────────────────────────


def _make_db(path, *, trades=1, lots=True, wash=True) -> None:
    """A miniature but structurally faithful store.db.

    The realised identity below is IBKR's documented behaviour and the one invariant
    CLAUDE.md names outright: Trade == Lot + WashSale.
    """
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE flex_trade (
            execution_key TEXT, source TEXT, fifo_pnl_realized REAL, trade_date_iso TEXT
        );
        CREATE TABLE flex_lot (fifo_pnl_realized REAL);
        CREATE TABLE flex_wash_sale (fifo_pnl_realized REAL);
        CREATE TABLE trades (execution_id TEXT);
        """
    )
    for i in range(trades):
        conn.execute(
            "INSERT INTO flex_trade VALUES (?, 'flex', ?, ?)",
            (f"key-{i}", -100.0, "2026-08-04"),
        )
    if lots:
        conn.executemany("INSERT INTO flex_lot VALUES (?)", [(-250.0,)] * trades)
    if wash:
        conn.executemany("INSERT INTO flex_wash_sale VALUES (?)", [(150.0,)] * trades)
    conn.commit()
    conn.close()


@pytest.fixture
def good_db(tmp_path):
    """Path to a throwaway store holding a sound Flex dataset."""
    path = tmp_path / "store.db"
    _make_db(path)
    return str(path)


# ── validate_dataset ──────────────────────────────────────────────────────────


def test_a_sound_dataset_passes_every_check(good_db):
    """A sound dataset passes, is not flagged empty, and really ran every check."""
    validity = validate_dataset(good_db)
    assert validity.ok is True
    assert validity.empty is False
    assert validity.failures == ()
    assert len(validity.checks) >= 4


def test_duplicate_execution_keys_fail(good_db):
    """The exact defect that produced 75 duplicate rows before the merge fix."""
    conn = sqlite3.connect(good_db)
    conn.execute("INSERT INTO flex_trade VALUES ('key-0', 'flex', -100.0, '2026-08-04')")
    conn.commit()
    conn.close()

    validity = validate_dataset(good_db)
    assert validity.ok is False
    assert any("execution_key" in f.name for f in validity.failures)


def test_null_execution_key_fails(good_db):
    """A NULL execution key fails validation — it is the row's identity."""
    conn = sqlite3.connect(good_db)
    conn.execute("INSERT INTO flex_trade VALUES (NULL, 'flex', -100.0, '2026-08-04')")
    conn.commit()
    conn.close()

    validity = validate_dataset(good_db)
    assert validity.ok is False


def test_realised_identity_breaking_fails(good_db):
    """Trade == Lot + WashSale. Summing flex_lot instead of flex_trade is the trap
    CLAUDE.md warns about; if the relationship breaks, the dataset is not usable for
    the realised windows the dashboard reports."""
    conn = sqlite3.connect(good_db)
    conn.execute("INSERT INTO flex_lot VALUES (-9999.0)")
    conn.commit()
    conn.close()

    validity = validate_dataset(good_db)
    assert validity.ok is False
    assert any("realised" in f.name.lower() for f in validity.failures)


def test_an_empty_dataset_is_not_a_corrupt_one(tmp_path):
    """A fresh install has no trades. That must read as 'nothing to validate', not as
    a failure — otherwise every first run opens with a false integrity alarm."""
    path = tmp_path / "store.db"
    _make_db(path, trades=0, lots=False, wash=False)

    validity = validate_dataset(str(path))
    assert validity.empty is True
    assert validity.ok is True
    assert validity.failures == ()


def test_a_database_without_flex_tables_is_empty_not_broken(tmp_path):
    """No Flex tables means empty, not broken: a fresh install has nothing to validate yet."""
    path = tmp_path / "store.db"
    sqlite3.connect(path).close()

    validity = validate_dataset(str(path))
    assert validity.empty is True
    assert validity.ok is True


def test_a_missing_file_reports_honestly_instead_of_raising(tmp_path):
    """A missing file reports a failure with a reason rather than crashing startup."""
    validity = validate_dataset(str(tmp_path / "nope.db"))
    assert validity.ok is False
    assert validity.failures  # says what happened rather than crashing startup


def test_a_damaged_file_fails_validation(tmp_path):
    """A damaged file must never pass — this is the risk the WAL-safe snapshot upload
    exists to prevent, so the check that would notice it has to be real.

    The dataset is grown past a single page first: a scribble into a small database's
    free space leaves `PRAGMA integrity_check` reporting `ok`, which made an earlier
    version of this test pass vacuously.

    Which branch catches it is deliberately not asserted, because it is not stable:
    this scribble makes SQLite *raise* `DatabaseError: database disk image is malformed`
    while running the pragma, rather than return a non-`ok` string from it. Both paths
    lead to the same verdict, and both are covered — asserting the mechanism here would
    pin behaviour that belongs to SQLite.
    """
    path = tmp_path / "store.db"
    _make_db(path, trades=2000)
    assert path.stat().st_size > 4096 * 8  # enough pages that the write lands on data
    with open(path, "r+b") as fh:
        fh.seek(4096 * 4)
        fh.write(b"\xde\xad\xbe\xef" * 1024)

    validity = validate_dataset(str(path))
    assert validity.ok is False
    assert validity.empty is False  # damaged is not "nothing here yet"


def test_summary_line_names_the_first_failure(good_db):
    """The one-line summary names the check that failed, so the log is actionable."""
    conn = sqlite3.connect(good_db)
    conn.execute("INSERT INTO flex_trade VALUES ('key-0', 'flex', -100.0, '2026-08-04')")
    conn.commit()
    conn.close()

    line = validate_dataset(good_db).summary
    assert "execution_key" in line


# ── dataset_fingerprint — "has the dataset changed?", the day's verdict's key ───


def test_fingerprint_is_stable_when_nothing_changes(good_db):
    """An unchanged dataset fingerprints identically — that is what lets the day's verdict stand."""
    assert dataset_fingerprint(good_db) == dataset_fingerprint(good_db)


def test_fingerprint_moves_when_a_trade_lands(good_db):
    """A new trade moves the fingerprint, so the day's verdict follows the data."""
    before = dataset_fingerprint(good_db)
    conn = sqlite3.connect(good_db)
    conn.execute("INSERT INTO flex_trade VALUES ('key-new', 'flex', -1.0, '2026-08-05')")
    conn.commit()
    conn.close()

    assert dataset_fingerprint(good_db) != before


def test_fingerprint_moves_when_a_live_row_is_merged_into_flex(good_db):
    """The 2026-08-05 case: row COUNT was unchanged (1,110 before and after) because
    the Flex statement merged onto the nine live rows via execution_key. A count-only
    fingerprint would have called that 'no change' and skipped the backup, losing the
    settled statement figures. The source mix has to be part of the fingerprint."""
    conn = sqlite3.connect(good_db)
    conn.execute("INSERT INTO flex_trade VALUES ('key-live', 'live', -1.0, '2026-08-05')")
    conn.commit()
    conn.close()
    before = dataset_fingerprint(good_db)

    conn = sqlite3.connect(good_db)
    conn.execute("UPDATE flex_trade SET source='flex' WHERE execution_key='key-live'")
    conn.commit()
    conn.close()

    assert dataset_fingerprint(good_db) != before


def test_fingerprint_of_a_missing_file_is_not_an_error(tmp_path):
    """Read at every session start; it must never be the thing that breaks startup."""
    assert dataset_fingerprint(str(tmp_path / "nope.db")) is None


# ── "already updated today — do not check again" (user rule, 2026-08-05) ──────
#
# Flex is T+1 and the store is pulled once a day. Re-running the checks on a byte-identical
# dataset every time a session starts is work that cannot produce a new answer, and it puts
# an unqualified "integrity validated" on screen with no indication of *when* anything was
# actually established. So the verdict is cached with the fingerprint it was computed
# against, and reused for the rest of the day — the UI then states the time it was proven
# rather than implying it happened just now.

from datetime import UTC, datetime, timedelta  # noqa: E402
from pathlib import Path  # noqa: E402
from unittest.mock import patch  # noqa: E402

from claudia.flex_sync import last_import, validate_dataset_daily  # noqa: E402

_NOW = datetime(2026, 8, 5, 14, 30, tzinfo=UTC)


def _import_log(path, when: datetime, filename: str = "flex_U1234567_2026-08-05.xml") -> None:
    """Write one `flex_import_log` row stamped at `when`, creating the table if needed."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS flex_import_log ("
        "id INTEGER PRIMARY KEY, filename TEXT, sha256 TEXT, trade_id_count INTEGER,"
        "raw_trade_count INTEGER, source TEXT, imported_at TEXT, verified_at TEXT)"
    )
    conn.execute(
        "INSERT INTO flex_import_log (filename, trade_id_count, raw_trade_count, source,"
        " imported_at, verified_at) VALUES (?, 105, 105, 'auto', ?, ?)",
        (filename, when.isoformat(), when.isoformat()),
    )
    conn.commit()
    conn.close()


def test_the_first_run_of_the_day_actually_validates(good_db):
    """The day's first run really validates and reports when it proved it."""
    outcome = validate_dataset_daily(good_db, now=_NOW)
    assert outcome.reused is False
    assert outcome.validity.ok is True
    assert outcome.validated_at == _NOW


def test_the_second_run_reuses_the_verdict_without_rechecking(good_db):
    """The second run does no work, and reports when the verdict was proven, not when asked."""
    validate_dataset_daily(good_db, now=_NOW)
    with patch("claudia.flex_sync.validate_dataset") as never:
        outcome = validate_dataset_daily(good_db, now=_NOW + timedelta(hours=2))
    never.assert_not_called()  # the whole point: no work, not merely a fast path
    assert outcome.reused is True
    assert outcome.validity.ok is True
    assert outcome.validated_at == _NOW  # reports when it was PROVEN, not when it was asked


def test_a_changed_dataset_is_revalidated_the_same_day(good_db):
    """A pull that changed the data invalidates the cached verdict, same day or not."""
    validate_dataset_daily(good_db, now=_NOW)
    conn = sqlite3.connect(good_db)
    conn.execute("INSERT INTO flex_trade VALUES ('key-new', 'flex', -1.0, '2026-08-05')")
    conn.commit()
    conn.close()

    outcome = validate_dataset_daily(good_db, now=_NOW + timedelta(minutes=1))
    assert outcome.reused is False  # a pull landed; the old verdict no longer describes it


def test_yesterdays_verdict_is_not_reused_today(good_db):
    """A verdict does not survive the day boundary."""
    validate_dataset_daily(good_db, now=_NOW - timedelta(days=1))
    outcome = validate_dataset_daily(good_db, now=_NOW)
    assert outcome.reused is False


def test_a_failed_verdict_is_never_reused(good_db):
    """A failure is re-measured every time, never cached forward."""
    conn = sqlite3.connect(good_db)
    conn.execute("INSERT INTO flex_trade VALUES ('key-0', 'flex', -100.0, '2026-08-04')")
    conn.commit()
    conn.close()

    first = validate_dataset_daily(good_db, now=_NOW)
    assert first.validity.ok is False
    second = validate_dataset_daily(good_db, now=_NOW + timedelta(minutes=1))
    assert second.reused is False  # a failure must be re-measured, never cached forward


def test_an_unwritable_location_still_validates(good_db):
    """Caching is an optimisation. Losing it must cost speed, never the check."""
    with patch("claudia.flex_sync.Path.write_text", side_effect=OSError("read-only fs")):
        outcome = validate_dataset_daily(good_db, now=_NOW)
    assert outcome.validity.ok is True
    assert outcome.reused is False


def test_a_corrupt_cache_file_is_ignored_rather_than_trusted(good_db):
    """An unreadable cache file causes a fresh validation rather than a trusted stale verdict."""
    validate_dataset_daily(good_db, now=_NOW)
    Path(f"{good_db}.validation.json").write_text("{not json")

    outcome = validate_dataset_daily(good_db, now=_NOW + timedelta(minutes=1))
    assert outcome.reused is False
    assert outcome.validity.ok is True


# ── last_import — when the store was actually updated ─────────────────────────


def test_last_import_reports_the_most_recent_pull(good_db):
    """The newest import row wins, by timestamp rather than insertion order."""
    _import_log(good_db, datetime(2026, 8, 4, 17, 59, tzinfo=UTC), "older.xml")
    _import_log(good_db, datetime(2026, 8, 5, 12, 18, 1, tzinfo=UTC), "newest.xml")

    record = last_import(good_db)
    assert record is not None
    assert record.filename == "newest.xml"
    assert record.at == datetime(2026, 8, 5, 12, 18, 1, tzinfo=UTC)


def test_last_import_counts_only_flex_pulls(good_db):
    """`flex_import_log` also registers hand-downloaded archive statements (source
    'manual', stamped when the archive check first sees them); that is not a Flex pull."""
    _import_log(good_db, datetime(2026, 9, 28, 14, 44, tzinfo=UTC), "flex_pull.xml")
    conn = sqlite3.connect(good_db)
    conn.execute(
        "INSERT INTO flex_import_log (filename, source, imported_at) VALUES (?, 'manual', ?)",
        ("ClaudIA_Full_Activity_123125.xml", "2026-09-28T15:00:00+00:00"),
    )
    conn.commit()
    conn.close()

    record = last_import(good_db)
    assert record is not None and record.filename == "flex_pull.xml"


def test_last_import_is_none_before_anything_was_ever_imported(good_db):
    """With no import history there is no last import to report."""
    assert last_import(good_db) is None


def test_last_import_survives_an_unparseable_timestamp(good_db):
    """An unparseable timestamp yields None — no time is better than a wrong time on screen."""
    conn = sqlite3.connect(good_db)
    conn.execute(
        "CREATE TABLE flex_import_log (id INTEGER PRIMARY KEY, filename TEXT, sha256 TEXT,"
        " trade_id_count INTEGER, raw_trade_count INTEGER, source TEXT, imported_at TEXT,"
        " verified_at TEXT)"
    )
    conn.execute(
        "INSERT INTO flex_import_log (filename, source, imported_at) VALUES ('x.xml', 'auto', 'never')"
    )
    conn.commit()
    conn.close()

    assert last_import(good_db) is None  # no time is better than a wrong time on screen


def test_last_import_reads_the_count_and_a_null_count_is_zero(good_db):
    """The count is what the pull recorded; a row with no count (NULL) recorded none."""
    _import_log(good_db, datetime(2026, 8, 5, 12, 18, tzinfo=UTC), "counted.xml")
    record = last_import(good_db)
    assert record is not None and record.trade_count == 105

    conn = sqlite3.connect(good_db)
    conn.execute("UPDATE flex_import_log SET trade_id_count = NULL")
    conn.commit()
    conn.close()
    record = last_import(good_db)
    assert record is not None and record.trade_count == 0


@pytest.mark.parametrize("count", ["n/a", 9e999, 12.5], ids=["text", "infinite", "fraction"])
def test_last_import_is_none_rather_than_a_guess_when_the_count_is_not_an_integer(
    good_db, count, caplog
):
    """`int()` raised on the first two (`ValueError`, `OverflowError`) — out of a reader that
    promises never to — and truncated the third to 12. None rather than a guess, as for the
    timestamp (measured 2026-09-30, gap #89)."""
    _import_log(good_db, datetime(2026, 8, 5, 12, 18, tzinfo=UTC))
    conn = sqlite3.connect(good_db)
    conn.execute("UPDATE flex_import_log SET trade_id_count = ?", (count,))
    conn.commit()
    conn.close()

    assert last_import(good_db) is None
    assert "trade_id_count" in caplog.text


def test_an_unreadable_path_writes_no_sidecar_at_all(tmp_path, monkeypatch):
    """Regression, 2026-08-05: it used to write one anyway.

    `_write_record` fired even when the dataset could not be fingerprinted, so any caller
    with an unusable path left a file behind — and a unit test passing a `MagicMock`
    config wrote `<MagicMock name='mock._config.sqlite_path' id=…>.validation.json` into
    the repository root. Fourteen reached a commit. Such a record can never be reused
    (reuse requires a fingerprint match), so writing it was cost with no benefit.
    """
    monkeypatch.chdir(tmp_path)
    outcome = validate_dataset_daily(str(tmp_path / "does-not-exist.db"), now=_NOW)

    assert outcome.validity.ok is False  # still reports honestly
    assert outcome.reused is False
    assert list(tmp_path.glob("*.validation.json")) == []
    assert list(tmp_path.iterdir()) == []  # nothing dropped anywhere


def test_a_mock_shaped_path_leaves_the_working_directory_clean(tmp_path, monkeypatch):
    """The exact shape that littered the repo: a path that is not a path."""
    from unittest.mock import MagicMock

    monkeypatch.chdir(tmp_path)
    validate_dataset_daily(MagicMock(), now=_NOW)

    assert list(tmp_path.iterdir()) == []


# ---------------------------------------------------------------------------
# The startup pull rule (operator 2026-09-28, supersedes gap #72's "fruitful pull since
# midnight ET"): pull unless the store already holds the statement for the weekday before
# today (ET). Flex is T+1 and IBKR serves one statement per weekday — every one of our 29
# pulls, 2026-06-26 → 09-28, at any hour, came back through the previous weekday and never
# the same day — and a repeat pull on the same day returns the cached statement, so an
# extra pull costs one request and changes nothing.
# ---------------------------------------------------------------------------


def _nav_rows(path, *to_dates: str) -> None:
    """One `flex_change_in_nav` row per archived statement, as the core's archive stores it."""
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS flex_change_in_nav (row_uid TEXT, src_file TEXT,"
        " stmt_to_date TEXT)"
    )
    for i, to_date in enumerate(to_dates):
        conn.execute(
            "INSERT INTO flex_change_in_nav VALUES (?, ?, ?)", (f"r{i}", f"f{i}.xml", to_date)
        )
    conn.commit()
    conn.close()


def test_statement_through_is_the_newest_statement_the_store_holds(good_db):
    """The evidence is the statement's own `toDate`, not a trade date: a weekday with no
    trades still has a statement."""
    from datetime import date

    from claudia.flex_sync import statement_through

    _nav_rows(good_db, "20260923", "20260925", "20260924")
    assert statement_through(good_db) == date(2026, 9, 25)


def test_statement_through_is_none_when_nothing_can_be_read(good_db, tmp_path):
    """No archive table, an empty one, an unparseable date, a missing file: unknown, never
    a guess — and unknown makes the pull due."""
    from claudia.flex_sync import statement_through

    assert statement_through(good_db) is None  # table absent
    _nav_rows(good_db)
    assert statement_through(good_db) is None  # table empty
    _nav_rows(good_db, "not a date")
    assert statement_through(good_db) is None
    assert statement_through(str(tmp_path / "missing.db")) is None


@pytest.mark.parametrize(
    ("now_utc", "through", "due", "why"),
    [
        ("2026-09-28T14:44:00+00:00", "2026-09-25", False, "Mon: Friday's statement is the newest"),
        ("2026-09-28T14:44:00+00:00", "2026-09-24", True, "Mon: Friday's is missing"),
        ("2026-09-29T12:00:00+00:00", "2026-09-25", True, "Tue: Monday's is missing"),
        ("2026-09-29T12:00:00+00:00", "2026-09-28", False, "Tue: Monday's is held"),
        ("2026-09-26T14:42:00+00:00", "2026-09-25", False, "Sat: Friday's is the newest"),
        ("2026-09-27T14:42:00+00:00", "2026-09-25", False, "Sun: Friday's is the newest"),
        ("2026-09-26T14:42:00+00:00", "2026-09-24", True, "Sat: Friday's is missing"),
        ("2026-09-28T14:44:00+00:00", None, True, "unknown is not current"),
        ("2026-09-29T03:30:00+00:00", "2026-09-25", False, "23:30 ET Mon is still Monday in ET"),
        ("2026-09-29T04:30:00+00:00", "2026-09-25", True, "00:30 ET Tue: Monday's can exist"),
    ],
)
def test_a_pull_is_due_unless_the_store_holds_the_previous_weekdays_statement(
    now_utc, through, due, why
):
    """The whole rule. Weekdays, not exchange days: the 07-06 pull came back through the
    07-03 US holiday. A pull made before IBKR publishes brings an older `toDate`, so the next
    start is still due — no clock in the rule."""
    from datetime import date, datetime

    from claudia.flex_sync import pull_due

    held = date.fromisoformat(through) if through else None
    assert pull_due(datetime.fromisoformat(now_utc), held) is due, why


def test_pull_due_refuses_a_naive_now():
    """A naive datetime has no ET date; refusing it is safer than assuming UTC."""
    from datetime import datetime

    from claudia.flex_sync import pull_due

    with pytest.raises(ValueError):
        pull_due(datetime(2026, 9, 28, 10, 44), None)


# ---------------------------------------------------------------------------
# The read-only opens (gap #83, 2026-09-30). SQLite reads a URI's query after the first `?`,
# its fragment after `#`, and decodes `%HH` in the path (https://www.sqlite.org/uri.html
# § 3.1). A hand-formatted `file:{path}?mode=ro` over a path holding `#` or `?` opened — and
# created — a different file beside the directory, read-write; `%41` failed to open
# (measured 2026-09-30). The readers open through `claudia.sqlite_read_only.connect_read_only`
# now (gap #89), and building a URI from a path can raise what formatting a string never did,
# so the never-raise contract is pinned here too.
# ---------------------------------------------------------------------------

import os  # noqa: E402
from datetime import date  # noqa: E402

from claudia.flex_sync import statement_through  # noqa: E402


def _full_store(path) -> None:
    """`_make_db` plus the two tables `last_import` and `statement_through` read."""
    _make_db(path)
    conn = sqlite3.connect(path)
    conn.executescript(
        """
        CREATE TABLE flex_import_log (
            id INTEGER PRIMARY KEY, filename TEXT, imported_at TEXT, trade_id_count INTEGER,
            source TEXT
        );
        INSERT INTO flex_import_log (filename, imported_at, trade_id_count, source)
            VALUES ('statement-20260804.xml', '2026-08-05T12:18:00+00:00', 1, 'auto');
        CREATE TABLE flex_change_in_nav (stmt_to_date TEXT);
        INSERT INTO flex_change_in_nav VALUES ('20260804');
        """
    )
    conn.commit()
    conn.close()


# Each reader, with what a real answer from `_full_store` looks like — so the comparison
# below cannot pass by both sides being "unreadable".
_READERS = [
    pytest.param(validate_dataset, lambda v: v.ok and not v.empty, id="validate_dataset"),
    pytest.param(
        dataset_fingerprint, lambda v: v == (1, 1, "2026-08-04"), id="dataset_fingerprint"
    ),
    pytest.param(last_import, lambda v: v.filename == "statement-20260804.xml", id="last_import"),
    pytest.param(statement_through, lambda v: v == date(2026, 8, 4), id="statement_through"),
]


@pytest.mark.parametrize(("read", "is_real"), _READERS)
def test_a_path_holding_uri_metacharacters_is_read_like_any_other(read, is_real, tmp_path):
    """The same store under `odd dir #1 ?x %41` gives the answer it gives on a plain path,
    and nothing appears beside the directory."""
    plain = tmp_path / "plain" / "store.db"
    odd = tmp_path / "odd dir #1 ?x %41" / "store.db"
    for path in (plain, odd):
        path.parent.mkdir()
        _full_store(path)
    before = sorted(p.name for p in tmp_path.iterdir())

    expected = read(plain)
    assert expected is not None and is_real(expected)
    assert read(odd) == expected
    assert sorted(p.name for p in tmp_path.iterdir()) == before, "an open created a file"


# Each reader, with its own "unreadable" answer.
_UNREADABLE = [
    pytest.param(
        validate_dataset,
        lambda v: [c.name for c in v.failures] == ["dataset unreadable"],
        id="validate_dataset",
    ),
    pytest.param(dataset_fingerprint, lambda v: v is None, id="dataset_fingerprint"),
    pytest.param(last_import, lambda v: v is None, id="last_import"),
    pytest.param(statement_through, lambda v: v is None, id="statement_through"),
]


@pytest.mark.parametrize(("read", "unreadable"), _UNREADABLE)
def test_a_value_that_is_no_path_is_unreadable_not_an_exception(read, unreadable):
    """Never raises: a test double or any other non-path value is an unreadable dataset.
    `Path(value)` raises `TypeError` for it, which `except sqlite3.Error` does not catch."""
    assert unreadable(read(object()))


@pytest.mark.parametrize(("read", "unreadable"), _UNREADABLE)
def test_a_relative_path_whose_working_directory_is_gone_is_unreadable(read, unreadable, tmp_path):
    """A relative path is made absolute from the working directory; once that directory is
    deleted, `os.getcwd()` raises `FileNotFoundError` — an unreadable dataset, not an error."""
    gone = tmp_path / "gone"
    gone.mkdir()
    home = os.getcwd()
    os.chdir(gone)
    try:
        gone.rmdir()
        result = read("store.db")
    finally:
        os.chdir(home)
    assert unreadable(result)


@pytest.mark.parametrize(("read", "is_real"), _READERS)
def test_a_relative_path_is_read_against_the_working_directory(
    read, is_real, tmp_path, monkeypatch
):
    """`absolute()` keeps what the hand-formatted form did with a relative path — SQLite
    resolved it against the working directory — so a relative `IBKR_SQLITE_PATH` still reads."""
    _full_store(tmp_path / "store.db")
    monkeypatch.chdir(tmp_path)
    assert is_real(read("store.db"))


@pytest.mark.parametrize(("read", "unreadable"), _UNREADABLE)
def test_an_unencodable_path_is_unreadable_not_an_exception(read, unreadable, tmp_path):
    """A lone surrogate cannot be encoded for the file system. Until 2026-09-30 it escaped these
    functions as a `ValueError`, breaking their promise never to raise (measured; gap #83)."""
    assert unreadable(read(tmp_path / "store\ud800.db"))


@pytest.mark.parametrize(("read", "unreadable"), _UNREADABLE)
def test_a_nul_in_the_path_is_unreadable_even_when_its_prefix_is_a_store(
    read, unreadable, tmp_path
):
    """A NUL names no file. The URI would carry it as `%00`, where SQLite ends the path — so the
    store built at the prefix here would be read in its place (measured 2026-09-30, gap #89).
    Before, this case passed only because nothing existed at the prefix."""
    _full_store(tmp_path / "store")
    assert unreadable(read(tmp_path / "store\x00.db"))


@pytest.mark.parametrize(("read", "is_real"), _READERS)
def test_every_reader_opens_through_the_one_read_only_opener(read, is_real, tmp_path, monkeypatch):
    """`mode=ro` is tested once, on `connect_read_only`; this holds each reader to it. A reader
    never writes, so a read-write open would show in no answer — a `mode=rw` mutant of the old
    per-module opener survived every test (2026-09-30, gap #89)."""
    from claudia import flex_sync
    from claudia.sqlite_read_only import connect_read_only

    opened = []

    def spy(path):
        """Record the path, then open it with the real opener."""
        opened.append(path)
        return connect_read_only(path)

    monkeypatch.setattr(flex_sync, "connect_read_only", spy)
    store = tmp_path / "store.db"
    _full_store(store)

    assert is_real(read(store))
    assert opened == [store]
