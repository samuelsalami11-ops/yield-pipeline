"""End to end, offline: the whole pipeline against fake sources that serve files
in each source's real layout, so it runs anywhere, including GitHub Actions."""
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import parse_qs, urlparse

import pytest
import requests
import yaml

import extract
import run_pipeline

ROOT = Path(__file__).resolve().parents[1]
FIXTURES = Path(__file__).resolve().parent / "fixtures"
TODAY = date(2026, 12, 30)
BASES = {"UST_2Y": 4.20, "UST_5Y": 4.40, "UST_10Y": 4.60, "UST_30Y": 4.90,
         "GILT_5Y": 4.10, "GILT_10Y": 4.50, "GILT_20Y": 5.00, "SONIA": 3.97}


def made_up_yield(instrument, day):
    """Steady made-up yields: small daily changes, never the same three days running."""
    if instrument == "SONIA":
        return BASES["SONIA"]
    return round(BASES[instrument] + 0.01 * (day.toordinal() % 7), 4)


def business_days(start, end):
    day = start
    while day <= end:
        if day.weekday() < 5:
            yield day
        day += timedelta(days=1)


class FakeResponse:
    def __init__(self, body=b"", status=200, data=None):
        self.content = body.encode() if isinstance(body, str) else body
        self.status_code = status
        self.headers = {}
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}")


class FakeSources:
    """Stands in for FRED, the Treasury, the Bank of England, the DMO and OpenFIGI."""

    FRED = {"DGS2": "UST_2Y", "DGS5": "UST_5Y", "DGS10": "UST_10Y", "DGS30": "UST_30Y"}
    TREASURY = {"2 Yr": "UST_2Y", "5 Yr": "UST_5Y", "10 Yr": "UST_10Y", "30 Yr": "UST_30Y"}
    BOE = {"IUDSNPY": "GILT_5Y", "IUDMNPY": "GILT_10Y", "IUDLNPY": "GILT_20Y", "IUDSOIA": "SONIA"}

    def __init__(self):
        self.today = TODAY
        self.overrides = {}        # (source, instrument, "YYYY-MM-DD"): value, to plant a problem
        self.offline = False       # Wi-Fi off
        self.boe_page = None       # an HTML page instead of a CSV
        self.gilts_until = None    # the last day of the gilt curve, to imitate the Christmas pause
        self.dmo_xml = (FIXTURES / "dmo_d1a.xml").read_bytes()

    def value(self, source, instrument, day):
        return self.overrides.get((source, instrument, day.isoformat()), made_up_yield(instrument, day))

    def get(self, url, headers=None, timeout=None):
        if self.offline:
            raise requests.ConnectionError("Wi-Fi is off")
        parsed, query = urlparse(url), parse_qs(urlparse(url).query)
        if "fred.stlouisfed.org" in url:
            code = query["id"][0]
            start, end = date.fromisoformat(query["cosd"][0]), date.fromisoformat(query["coed"][0])
            last = min(end, self.today - timedelta(days=1))     # FRED publishes a day after the Treasury
            lines = [f"observation_date,{code}"]
            lines += [f"{d},{self.value('fred', self.FRED[code], d)}" for d in business_days(start, last)]
            return FakeResponse("\n".join(lines) + "\n")
        if "home.treasury.gov" in url:
            year = int(parsed.path.split("/")[-2])
            if year > self.today.year:
                return FakeResponse("<html>Page not found</html>", status=404)
            days = sorted(business_days(date(year, 1, 1), min(date(year, 12, 31), self.today)), reverse=True)
            lines = ['Date,"1 Mo","1.5 Month","2 Yr","5 Yr","10 Yr","30 Yr"']
            lines += [f"{d:%m/%d/%Y},4.33,4.43," + ",".join(
                str(self.value("treasury", instrument, d)) for instrument in self.TREASURY.values()) for d in days]
            return FakeResponse("\n".join(lines) + "\n")
        if "bankofengland.co.uk" in url:
            if self.boe_page:
                return FakeResponse(self.boe_page)
            codes = query["SeriesCodes"][0].split(",")
            start = datetime.strptime(query["Datefrom"][0], "%d/%b/%Y").date()
            end = min(datetime.strptime(query["Dateto"][0], "%d/%b/%Y").date(), self.today - timedelta(days=1))
            if self.gilts_until and "IUDSOIA" not in codes:
                end = min(end, self.gilts_until)
            lines = ["DATE," + ",".join(codes)]
            lines += [f"{d:%d %b %Y}," + ",".join(str(self.value("boe", self.BOE[c], d)) for c in codes)
                      for d in business_days(start, end)]
            return FakeResponse("\r\n".join(lines) + "\r\n")
        if "dmo.gov.uk" in url:
            return FakeResponse(self.dmo_xml)
        raise AssertionError(f"unexpected URL {url}")

    def post(self, url, json=None, headers=None, timeout=None):
        if self.offline:
            raise requests.ConnectionError("Wi-Fi is off")
        return FakeResponse(data=[{"data": [{"figi": "BBG0" + job["idValue"][4:], "ticker": "UKT"}]} for job in json])


@pytest.fixture
def pipeline(tmp_path, monkeypatch):
    """The real pipeline, pointed at the fake sources, with its files in a temporary folder."""
    cfg = yaml.safe_load((ROOT / "config.yaml").read_text())
    cfg.update(database=str(tmp_path / "pipeline.db"), raw_dir=str(tmp_path / "raw"),
               output_dir=str(tmp_path / "output"), log_file=str(tmp_path / "pipeline.log"), history_years=1)
    config = tmp_path / "config.yaml"
    config.write_text(yaml.safe_dump(cfg))
    sources = FakeSources()
    monkeypatch.setattr(extract, "make_session", lambda: sources)

    def run(*args):
        return run_pipeline.main(["--config", str(config), *args], today=TODAY)

    def query(sql, *params):
        with closing(sqlite3.connect(cfg["database"])) as conn:
            return conn.execute(sql, params).fetchall()

    def execute(sql, *params):
        with closing(sqlite3.connect(cfg["database"])) as conn:
            conn.execute(sql, params)
            conn.commit()

    return SimpleNamespace(run=run, query=query, execute=execute, sources=sources, folder=tmp_path)


def check_results(pipeline, run_id):
    return dict(pipeline.query("SELECT check_name, result FROM check_results WHERE run_id = ?", run_id))


def test_first_run_loads_history_checks_it_and_releases(pipeline):
    assert pipeline.run() == 0
    assert pipeline.query("SELECT status FROM run_log WHERE run_id = 1") == [("released",)]
    assert set(check_results(pipeline, 1).values()) == {"PASS"}

    golden = dict(((d, i), s) for d, i, s in pipeline.query(
        "SELECT date, instrument, source FROM golden_yields WHERE date >= '2026-12-29'"))
    assert golden[("2026-12-29", "UST_10Y")] == "fred"
    assert golden[("2026-12-30", "UST_10Y")] == "treasury"     # only the Treasury has published 30 Dec
    assert golden[("2026-12-29", "GILT_10Y")] == "boe"
    assert (pipeline.folder / "output" / "golden_yields_2026-12-30.csv").exists()
    assert pipeline.query("SELECT COUNT(*) FROM securities WHERE figi IS NOT NULL") == [(4,)]


def test_a_rerun_adds_nothing(pipeline):
    pipeline.run()
    rows = pipeline.query("SELECT COUNT(*) FROM yields")
    assert pipeline.run() == 0
    assert pipeline.query("SELECT COUNT(*) FROM yields") == rows
    assert pipeline.query("SELECT rows_new, rows_changed FROM run_log WHERE run_id = 2") == [(0, 0)]


def test_a_reconciliation_break_holds_the_data(pipeline):
    pipeline.run()
    released = pipeline.query("SELECT value FROM golden_yields WHERE date = '2026-12-29' AND instrument = 'UST_10Y'")
    pipeline.sources.overrides[("fred", "UST_10Y", "2026-12-29")] = released[0][0] + 0.05

    assert pipeline.run() == 1
    assert pipeline.query("SELECT status FROM run_log WHERE run_id = 2") == [("held",)]
    assert check_results(pipeline, 2)["reconciliation"] == "FAIL"
    assert pipeline.query("SELECT value FROM golden_yields WHERE date = '2026-12-29' "
                          "AND instrument = 'UST_10Y'") == released          # nothing went out


def test_held_history_is_released_once_fixed_and_backfilled(pipeline):
    # An old break holds the first run, so none of the history is released
    pipeline.sources.overrides[("fred", "UST_10Y", "2026-10-15")] = 9.99
    assert pipeline.run() == 1
    assert pipeline.query("SELECT COUNT(*) FROM golden_yields") == [(0,)]

    # The source corrects itself, but a daily run only reloads the last 10 days,
    # so the bad value is still loaded and the run is still held
    pipeline.sources.overrides.clear()
    assert pipeline.run() == 1

    # Backfilling October reloads the corrected value...
    assert pipeline.run("--start", "2026-10-01", "--end", "2026-10-31") == 0
    # ...and the next daily run checks and releases everything held back
    assert pipeline.run() == 0
    assert pipeline.query("SELECT MIN(date) FROM golden_yields") == pipeline.query("SELECT MIN(date) FROM yields")


def test_a_yield_of_99_is_caught_by_checks_only(pipeline):
    pipeline.run()
    pipeline.execute("UPDATE yields SET value = 99 WHERE source = 'fred' AND instrument = 'UST_10Y' "
                     "AND date = '2026-12-29'")
    assert pipeline.run("--checks-only") == 1
    assert check_results(pipeline, 2)["valid"] == "FAIL"
    assert pipeline.run() == 0          # the daily run reloads the last 10 days, which puts it right


def test_checks_only_looks_at_the_same_dates_as_a_daily_run(pipeline):
    pipeline.sources.gilts_until = date(2026, 12, 17)      # the gilt curve pauses for Christmas
    assert pipeline.run() == 0
    assert check_results(pipeline, 1)["fresh"] == "FLAG"
    pipeline.execute("UPDATE yields SET value = 4.95 WHERE instrument = 'GILT_10Y' "
                     "AND date BETWEEN '2026-12-15' AND '2026-12-17'")
    pipeline.run("--checks-only")
    stale = pipeline.query("SELECT result, details FROM check_results WHERE run_id = 2 AND check_name = 'stale'")
    assert stale[0][0] == "FLAG" and "GILT_10Y boe 2026-12-17" in stale[0][1]


def test_no_internet_fails_the_run_and_says_why(pipeline):
    pipeline.sources.offline = True
    assert pipeline.run() == 2
    status, message = pipeline.query("SELECT status, message FROM run_log")[0]
    assert status == "failed" and "Wi-Fi is off" in message


def test_a_web_page_from_the_bank_fails_the_run(pipeline):
    pipeline.sources.boe_page = "<!DOCTYPE html>\n<html><body>No series found</body></html>"
    assert pipeline.run() == 2
    assert "web page" in pipeline.query("SELECT message FROM run_log")[0][0]


def test_a_shrunken_gilt_list_is_not_applied(pipeline):
    pipeline.run()
    xml = pipeline.sources.dmo_xml.decode()
    first_gilt = xml[xml.index("<View_GILTS_IN_ISSUE"):xml.index("/>") + 2]
    pipeline.sources.dmo_xml = f"<Data>{first_gilt}</Data>".encode()
    assert pipeline.run() == 1
    assert check_results(pipeline, 2)["reference_volume"] == "FAIL"
    assert pipeline.query("SELECT COUNT(*) FROM securities WHERE in_issue = 1") == [(4,)]


def test_a_bot_check_page_from_the_dmo_keeps_the_last_gilt_list(pipeline):
    pipeline.run()
    pipeline.sources.dmo_xml = b"<head><title>ShieldSquare Captcha</title><script>...</script></head>"
    assert pipeline.run() == 0                      # the yields still go out
    result, details = pipeline.query(
        "SELECT result, details FROM check_results WHERE run_id = 2 AND check_name = 'reference_volume'")[0]
    assert result == "FLAG" and "bot check" in details
    assert pipeline.query("SELECT COUNT(*) FROM securities WHERE in_issue = 1") == [(4,)]


def test_a_backfill_reloads_the_dates_it_is_given(pipeline):
    pipeline.run()
    assert pipeline.run("--start", "2026-06-01", "--end", "2026-06-30") == 0
    assert pipeline.query("SELECT mode, window_start, window_end FROM run_log WHERE run_id = 2") == [
        ("backfill", "2026-06-01", "2026-06-30")]


def test_status_lists_the_runs(pipeline, capsys):
    pipeline.run()
    assert pipeline.run("--status") == 0
    assert "released" in capsys.readouterr().out
