"""Each check, triggered on purpose: the automated version of breaking it by hand."""
from datetime import date

import pandas as pd
import pytest

import checks
import reconcile

TODAY = date(2026, 12, 30)
SINCE = date(2026, 12, 1)
DAYS = ["2026-12-22", "2026-12-23", "2026-12-24", "2026-12-28", "2026-12-29"]
US = ["UST_2Y", "UST_5Y", "UST_10Y", "UST_30Y"]
UK = ["GILT_5Y", "GILT_10Y", "GILT_20Y"]


@pytest.fixture
def healthy(conn, add):
    """A small, healthy database: every feed has every instrument on every day,
    FRED and the Treasury agree, and nothing repeats except SONIA."""
    for n, day in enumerate(DAYS):
        us = [(day, instrument, round(4.0 + 0.3 * k + 0.02 * n, 4)) for k, instrument in enumerate(US)]
        add(us, "fred")
        add(us, "treasury")
        add([(day, instrument, round(4.5 + 0.4 * k + 0.03 * n, 4)) for k, instrument in enumerate(UK)], "boe")
        add([(day, "SONIA", 3.97)], "boe")
    return conn


def set_value(conn, source, instrument, day, value):
    conn.execute("UPDATE yields SET value = ? WHERE source = ? AND instrument = ? AND date = ?",
                 (value, source, instrument, day))


def test_a_healthy_database_passes(healthy, cfg):
    results = [
        checks.check_complete(healthy, cfg, {}),
        checks.check_fresh(healthy, cfg, TODAY),
        checks.check_valid(healthy, cfg, TODAY),
        checks.check_big_moves(healthy, cfg, SINCE, TODAY),
        checks.check_stale(healthy, cfg, SINCE, TODAY),            # SONIA repeats, but it's ignored
        reconcile.check_reconciliation(healthy, cfg, SINCE, TODAY),
    ]
    assert [r.result for r in results] == ["PASS"] * 6, results


def test_a_yield_of_99_fails_valid(healthy, cfg):
    set_value(healthy, "fred", "UST_10Y", "2026-12-29", 99)
    result = checks.check_valid(healthy, cfg, TODAY)
    assert result.result == "FAIL"
    assert "UST_10Y fred 2026-12-29 = 99.0" in result.details


def test_a_future_date_fails_valid(healthy, add, cfg):
    add([("2027-01-04", "UST_10Y", 5.1)], "fred")
    assert checks.check_valid(healthy, cfg, TODAY).result == "FAIL"


def test_a_wrong_isin_check_digit_fails_valid(healthy, cfg):
    healthy.execute("INSERT INTO securities (isin, name) VALUES ('GB00BL6C7721', 'Fake gilt')")
    result = checks.check_valid(healthy, cfg, TODAY)
    assert result.result == "FAIL" and "GB00BL6C7721" in result.details


def test_a_big_move_is_flagged_not_failed(healthy, cfg):
    set_value(healthy, "fred", "UST_10Y", "2026-12-29", 4.98)   # 28 Dec was 4.66, so +0.32
    result = checks.check_big_moves(healthy, cfg, SINCE, TODAY)
    assert result.result == "FLAG" and "UST_10Y fred 2026-12-29" in result.details


def test_a_move_of_exactly_25bp_is_not_flagged(healthy, cfg):
    set_value(healthy, "fred", "UST_10Y", "2026-12-29", 4.91)   # +0.25 exactly
    assert checks.check_big_moves(healthy, cfg, SINCE, TODAY).result == "PASS"


def test_three_identical_days_are_flagged(healthy, cfg):
    for day in DAYS[-3:]:
        set_value(healthy, "treasury", "UST_5Y", day, 4.35)
    result = checks.check_stale(healthy, cfg, SINCE, TODAY)
    assert result.result == "FLAG" and "UST_5Y treasury 2026-12-29 = 4.35" in result.details


def test_a_missing_instrument_on_the_latest_day_fails_complete(healthy, cfg):
    healthy.execute("DELETE FROM yields WHERE source = 'treasury' AND instrument = 'UST_30Y' AND date = '2026-12-29'")
    result = checks.check_complete(healthy, cfg, {})
    assert result.result == "FAIL" and "treasury_ust has no UST_30Y on 2026-12-29" in result.details


def test_a_file_with_repeated_rows_fails_complete(healthy, cfg):
    result = checks.check_complete(healthy, cfg, {"fred_ust": 2})
    assert result.result == "FAIL" and "repeated 2 rows" in result.details


def test_a_feed_that_stops_updating_is_flagged(healthy, cfg):
    result = checks.check_fresh(healthy, cfg, date(2027, 1, 8))
    assert result.result == "FLAG" and "8 business days ago" in result.details


def test_business_days_between():
    assert checks.business_days_between(date(2026, 12, 29), date(2026, 12, 29)) == 0
    assert checks.business_days_between(date(2026, 12, 18), date(2026, 12, 21)) == 1   # Friday to Monday
    assert checks.business_days_between(date(2026, 12, 24), date(2026, 12, 29)) == 3   # over Christmas


def test_a_5bp_gap_between_fred_and_the_treasury_is_a_break(healthy, cfg):
    set_value(healthy, "treasury", "UST_10Y", "2026-12-29", 4.73)   # FRED has 4.68
    result = reconcile.check_reconciliation(healthy, cfg, SINCE, TODAY)
    assert result.result == "FAIL"
    assert "UST_10Y 2026-12-29 fred 4.68 vs treasury 4.73 (-0.05)" in result.details


def test_a_1bp_gap_is_within_tolerance(healthy, cfg):
    set_value(healthy, "treasury", "UST_10Y", "2026-12-29", 4.69)
    assert reconcile.check_reconciliation(healthy, cfg, SINCE, TODAY).result == "PASS"


def test_dates_only_one_source_has_are_counted_not_failed(healthy, add, cfg):
    add([("2026-12-30", instrument, 4.5) for instrument in US], "treasury")   # FRED publishes a day later
    result = reconcile.check_reconciliation(healthy, cfg, SINCE, TODAY)
    assert result.result == "PASS" and "4 values only in treasury" in result.details


def test_a_shrinking_gilt_list_fails_the_volume_check(conn, cfg):
    conn.executemany("INSERT INTO securities (isin, name) VALUES (?, ?)",
                     [(f"GB00000000{n:02d}", f"Gilt {n}") for n in range(100)])
    assert checks.check_reference_volume(conn, 94, cfg).result == "FAIL"
    assert checks.check_reference_volume(conn, 101, cfg).result == "PASS"


def test_unmapped_and_matured_gilts_are_flagged(conn):
    conn.executemany("INSERT INTO securities (isin, name, maturity, figi_count) VALUES (?, ?, ?, ?)", [
        ("GB00BL6C7720", "4 1/8% Treasury Gilt 2027", "2027-01-29", 1),
        ("GB00BPSNB460", "3¾% Treasury Gilt 2027", "2027-03-07", 0),
        ("GB00B16NNR78", "4¼% Treasury Gilt 2026", "2026-12-07", 1),
    ])
    result = checks.check_reference_data(conn, TODAY)
    assert result.result == "FLAG"
    assert "GB00BPSNB460 has 0 FIGIs" in result.details
    assert "GB00B16NNR78 matured on 2026-12-07" in result.details


def test_golden_takes_fred_then_the_treasury_and_records_the_source(healthy, add, cfg, tmp_path):
    add([("2026-12-30", instrument, 4.5) for instrument in US], "treasury")
    path, count = reconcile.release(healthy, cfg, 1, SINCE, TODAY, tmp_path, TODAY)
    golden = pd.read_csv(path)
    source = {(row.date, row.instrument): row.source for row in golden.itertuples()}
    assert source[("2026-12-29", "UST_10Y")] == "fred"
    assert source[("2026-12-30", "UST_10Y")] == "treasury"      # FRED hasn't published it yet
    assert source[("2026-12-29", "GILT_10Y")] == "boe"
    assert count == len(DAYS) * 8 + 4
