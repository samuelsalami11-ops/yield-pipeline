"""Cleaning: every source's layout ends up as date, instrument, value, source."""
import sqlite3
from pathlib import Path

import pandas as pd
import pytest

import load
from load import FormatError

FIXTURES = Path(__file__).resolve().parent / "fixtures"


def test_fred_drops_holiday_blanks_and_names_the_instrument():
    df = load.clean_fred(FIXTURES / "fred_DGS10.csv", "UST_10Y")
    assert list(df.columns) == ["date", "instrument", "value", "source"]
    assert len(df) == 5                                  # six days, less the Christmas Day blank
    assert "2026-12-25" not in set(df["date"])
    assert df.iloc[-1].to_dict() == {"date": "2026-12-29", "instrument": "UST_10Y", "value": 5.07, "source": "fred"}


def test_fred_ignores_header_names(tmp_path):
    path = tmp_path / "old_header.csv"
    path.write_text("DATE,DGS10\n2026-12-28,5.04\n2026-12-29,.\n")   # FRED's old header, and its old "." blank
    df = load.clean_fred(path, "UST_10Y")
    assert df["date"].tolist() == ["2026-12-28"]


def test_fred_with_an_extra_column_is_a_format_error(tmp_path):
    path = tmp_path / "three_columns.csv"
    path.write_text("observation_date,DGS10,DGS2\n2026-12-29,5.07,4.85\n")
    with pytest.raises(FormatError, match="expected 2 columns"):
        load.clean_fred(path, "UST_10Y")


def test_treasury_picks_maturities_by_column_name(cfg):
    df = load.clean_treasury(FIXTURES / "treasury_2026.csv", cfg["feeds"]["treasury_ust"]["instruments"])
    assert len(df) == 3 * 4                              # three dates, four maturities
    ten_year = df[(df["instrument"] == "UST_10Y") & (df["date"] == "2026-12-30")]
    assert ten_year["value"].tolist() == [5.06]
    assert set(df["source"]) == {"treasury"}


def test_treasury_missing_a_column_is_a_format_error(tmp_path, cfg):
    path = tmp_path / "treasury.csv"
    path.write_text('Date,"2 Yr","5 Yr","10 Yr"\n12/30/2026,4.83,4.87,5.06\n')
    with pytest.raises(FormatError, match="30 Yr"):
        load.clean_treasury(path, cfg["feeds"]["treasury_ust"]["instruments"])


def test_boe_reads_its_date_format_and_skips_blank_days(cfg):
    df = load.clean_boe(FIXTURES / "boe_gilts.csv", cfg["feeds"]["boe_gilts"]["instruments"])
    assert sorted(set(df["date"])) == ["2026-12-16", "2026-12-17"]   # 18 Dec is blank: the Christmas pause
    ten_year = df[(df["instrument"] == "GILT_10Y") & (df["date"] == "2026-12-17")]
    assert ten_year["value"].tolist() == [5.0]


def test_a_web_page_instead_of_a_csv_is_a_format_error(tmp_path, cfg):
    path = tmp_path / "boe.csv"
    path.write_text("<!DOCTYPE html>\n<html><body>No series found</body></html>")
    with pytest.raises(FormatError, match="web page"):
        load.clean_boe(path, cfg["feeds"]["boe_gilts"]["instruments"])


def test_text_where_a_number_should_be_is_a_format_error(tmp_path):
    path = tmp_path / "fred.csv"
    path.write_text("observation_date,DGS10\n2026-12-28,5.04\n2026-12-29,5.07%\n")
    with pytest.raises(FormatError, match="aren't numbers"):
        load.clean_fred(path, "UST_10Y")


def test_dates_in_another_format_are_a_format_error(tmp_path):
    path = tmp_path / "fred.csv"
    path.write_text("observation_date,DGS10\n29/12/2026,5.07\n")
    with pytest.raises(FormatError, match="dates"):
        load.clean_fred(path, "UST_10Y")


def test_count_duplicates():
    df = pd.DataFrame({"date": ["2026-12-29", "2026-12-29", "2026-12-28"],
                       "instrument": ["UST_10Y"] * 3, "value": [5.07, 5.08, 5.04], "source": ["fred"] * 3})
    assert load.count_duplicates(df) == 1


def test_saving_counts_new_and_revised_values_and_never_duplicates(conn):
    df = load.clean_fred(FIXTURES / "fred_DGS10.csv", "UST_10Y")
    assert load.save_yields(conn, df, run_id=1) == {"rows": 5, "new": 5, "changed": 0}

    revised = df.copy()
    revised.loc[revised["date"] == "2026-12-29", "value"] = 5.08   # the source restates one day
    assert load.save_yields(conn, revised, run_id=1) == {"rows": 5, "new": 0, "changed": 1}
    assert conn.execute("SELECT COUNT(*) FROM yields").fetchone()[0] == 5
    assert conn.execute("SELECT value FROM yields WHERE date = '2026-12-29'").fetchone()[0] == 5.08


def test_the_primary_key_refuses_a_plain_duplicate_insert(conn):
    insert = "INSERT INTO yields (date, instrument, value, source) VALUES ('2026-12-29', 'UST_10Y', 5.07, 'fred')"
    conn.execute(insert)
    with pytest.raises(sqlite3.IntegrityError, match="UNIQUE"):
        conn.execute(insert)
