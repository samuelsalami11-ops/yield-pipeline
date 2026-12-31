"""Reference data: coupons from names, ISIN check digits, the DMO file and OpenFIGI."""
from pathlib import Path

import pytest

import reference
from load import FormatError

FIXTURES = Path(__file__).resolve().parent / "fixtures"


@pytest.mark.parametrize("name, coupon", [
    ("4 1/8% Treasury Gilt 2027", 4.125),
    ("3¾% Treasury Gilt 2027", 3.75),
    ("0 1/8% Index-linked Treasury Gilt 2028", 0.125),
    ("1¼ % Treasury Gilt 2041", 1.25),        # the DMO list really has a space before the %
    ("6% Treasury Stock 2028", 6.0),
    ("0½% Treasury Gilt 2029", 0.5),
    ("4⅝% Treasury Gilt 2034", 4.625),
    ("Treasury Gilt 2030", None),
])
def test_parse_coupon(name, coupon):
    assert reference.parse_coupon(name) == coupon


@pytest.mark.parametrize("isin, valid", [
    ("GB00BL6C7720", True),     # 4 1/8% Treasury Gilt 2027
    ("US0378331005", True),     # Apple, the usual worked example
    ("GB00BL6C7721", False),    # wrong check digit
    ("GB00BL6C772", False),     # 11 characters
    ("gb00bl6c7720", False),    # lower case
    ("", False),
    (None, False),
])
def test_isin_check_digit(isin, valid):
    assert reference.isin_is_valid(isin) is valid


def test_parse_dmo():
    gilts = reference.parse_dmo((FIXTURES / "dmo_d1a.xml").read_bytes())
    assert len(gilts) == 4
    first = gilts.iloc[0]
    assert first["isin"] == "GB00BL6C7720"
    assert first["instrument_type"] == "Conventional"   # the trailing space is gone
    assert first["maturity"] == "2027-01-29"
    assert first["coupon"] == 4.125
    assert first["amount_in_issue"] == pytest.approx(32407.95)
    assert first["as_of"] == "2026-12-29"
    assert sorted(gilts["coupon"]) == [0.125, 1.25, 3.75, 4.125]


def test_an_empty_dmo_file_is_a_format_error():
    with pytest.raises(FormatError):
        reference.parse_dmo(b"<Data></Data>")


def test_saving_keeps_figis_and_marks_gilts_that_leave_the_list(conn):
    gilts = reference.parse_dmo((FIXTURES / "dmo_d1a.xml").read_bytes())
    reference.save_securities(conn, gilts)
    conn.execute("UPDATE securities SET figi = 'BBG019Y0YBQ1', figi_count = 1 WHERE isin = 'GB00BL6C7720'")

    reference.save_securities(conn, gilts.iloc[:2])    # next day, two gilts have gone
    in_issue = dict(conn.execute("SELECT isin, in_issue FROM securities").fetchall())
    assert len(in_issue) == 4 and sum(in_issue.values()) == 2   # marked, not deleted
    assert conn.execute("SELECT figi FROM securities WHERE isin = 'GB00BL6C7720'").fetchone()[0] == "BBG019Y0YBQ1"


class FakeResponse:
    status_code = 200
    headers = {}

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        pass


class FakeOpenFIGI:
    """Answers like OpenFIGI: a match for good ISINs, an error for a bad check digit."""

    def __init__(self):
        self.batches = []

    def post(self, url, json, headers, timeout):
        self.batches.append(len(json))
        return FakeResponse([
            {"data": [{"figi": "BBG0" + job["idValue"][4:], "ticker": "UKT"}]}
            if reference.isin_is_valid(job["idValue"]) else {"error": "Invalid idValue format."}
            for job in json])


def test_openfigi_matches_in_batches_of_ten_without_a_key(monkeypatch):
    monkeypatch.setattr(reference.time, "sleep", lambda seconds: None)
    openfigi = FakeOpenFIGI()
    isins = ["GB00BL6C7720"] * 11 + ["GB00BL6C7721"]
    matches, raw = reference.map_to_figi(openfigi, "https://api.openfigi.com/v3/mapping", isins, None, 30)
    assert openfigi.batches == [10, 2]
    assert matches["GB00BL6C7720"][0]["figi"] == "BBG0BL6C7720"
    assert matches["GB00BL6C7721"] == []                # no match, so no FIGI
