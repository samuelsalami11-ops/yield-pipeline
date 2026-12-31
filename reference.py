"""Reference data: a small security master of gilts.

The DMO's Gilts in Issue list (report D1A) gives every gilt with its ISIN,
name and maturity. The coupon comes out of the name, each ISIN's check digit
is verified, and OpenFIGI, Bloomberg's free identifier service, gives each
gilt its FIGI and Bloomberg ticker.
"""
import json
import logging
import re
import time
import unicodedata
import xml.etree.ElementTree as ET
from pathlib import Path

import pandas as pd
import requests

from load import FormatError

log = logging.getLogger("reference")

# The coupon at the start of a gilt's name: "4 1/8%", "3¾%", "6%", even "1¼ %"
COUPON = re.compile(r"^\s*(\d+)?\s*(?:(\d+)/(\d+)|([¼½¾⅛⅜⅝⅞]))?\s*%")


def parse_coupon(name):
    """'4 1/8% Treasury Gilt 2027' gives 4.125, '3¾% Treasury Gilt 2027' gives 3.75.
    None if the name doesn't start with a coupon."""
    match = COUPON.match(name or "")
    if not match or not any(match.groups()):
        return None
    whole, numerator, denominator, symbol = match.groups()
    coupon = float(whole or 0)
    if numerator:
        coupon += int(numerator) / int(denominator)
    if symbol:
        coupon += unicodedata.numeric(symbol)   # ¾ is 0.75
    return coupon


def isin_is_valid(isin):
    """True if isin is 12 characters, starts with two letters and has the right check digit."""
    if not isinstance(isin, str) or not re.fullmatch(r"[A-Z]{2}[A-Z0-9]{9}[0-9]", isin):
        return False
    # Letters become numbers (A=10, B=11 ... Z=35); digits stay as they are.
    digits = "".join(str(int(ch, 36)) for ch in isin[:-1])
    # The Luhn algorithm: from the right, double every other digit, starting with
    # the last one, and take 9 off any result over 9. The check digit is whatever
    # brings the total up to a multiple of 10.
    total = 0
    for position, ch in enumerate(reversed(digits)):
        n = int(ch)
        if position % 2 == 0:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return (10 - total % 10) % 10 == int(isin[-1])


def parse_dmo(xml_bytes):
    """One row per gilt from the DMO's D1A report."""
    start = xml_bytes.lstrip()[:300].lower()
    if start.startswith((b"<!doctype html", b"<html", b"<head")) or b"captcha" in start:
        raise FormatError("got a web page instead of the DMO's XML, probably the site's bot check; try again later")
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError as e:
        raise FormatError(f"the DMO file isn't valid XML: {e}") from e
    rows = []
    for gilt in root.iter("View_GILTS_IN_ISSUE"):
        a = gilt.attrib
        amount = a.get("TOTAL_AMOUNT_IN_ISSUE")
        rows.append({
            "isin": a.get("ISIN_CODE", "").strip(),
            "name": a.get("INSTRUMENT_NAME", "").strip(),
            "instrument_type": a.get("INSTRUMENT_TYPE", "").strip(),  # arrives as "Conventional " with a space
            "maturity": a.get("REDEMPTION_DATE", "")[:10] or None,    # "2027-01-29T00:00:00" becomes "2027-01-29"
            "amount_in_issue": float(amount) if amount else None,     # £ millions nominal
            "as_of": a.get("CLOSE_OF_BUSINESS_DATE", "")[:10] or None,
        })
    if not rows:
        raise FormatError("no gilts in the DMO file; it may be empty, or its layout may have changed")
    gilts = pd.DataFrame(rows)
    gilts["coupon"] = gilts["name"].map(parse_coupon)
    return gilts


def save_securities(conn, gilts):
    """Upsert today's gilts, and mark any that have left the list as no longer in issue.

    An upsert, not INSERT OR REPLACE: replacing a row would wipe the FIGI we
    already looked up. Gilts that leave the list are kept and marked, never deleted.
    """
    def number(x):
        return None if pd.isna(x) else float(x)

    conn.executemany("""
        INSERT INTO securities (isin, name, instrument_type, coupon, maturity, amount_in_issue, as_of, in_issue, updated_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, 1, CURRENT_TIMESTAMP)
        ON CONFLICT (isin) DO UPDATE SET
            name = excluded.name,
            instrument_type = excluded.instrument_type,
            coupon = excluded.coupon,
            maturity = excluded.maturity,
            amount_in_issue = excluded.amount_in_issue,
            as_of = excluded.as_of,
            in_issue = 1,
            updated_at = CURRENT_TIMESTAMP
    """, [(g.isin, g.name, g.instrument_type, number(g.coupon), g.maturity, number(g.amount_in_issue), g.as_of)
          for g in gilts.itertuples(index=False)])
    marks = ",".join("?" * len(gilts))
    left = conn.execute(
        f"UPDATE securities SET in_issue = 0, updated_at = CURRENT_TIMESTAMP "
        f"WHERE in_issue = 1 AND isin NOT IN ({marks})", list(gilts["isin"])).rowcount
    conn.commit()
    log.info("security master: %d gilts in issue, %d left the list", len(gilts), left)
    return left


def map_to_figi(session, url, isins, api_key, timeout):
    """Ask OpenFIGI for each ISIN's matches. Returns {isin: [matches]} and the raw answers.

    Without an API key OpenFIGI takes 10 ISINs per request and 25 requests a
    minute, so we pause between batches. With a key it takes 100 at a time.
    """
    batch_size, pause = (100, 0.5) if api_key else (10, 2.5)
    headers = {"X-OPENFIGI-APIKEY": api_key} if api_key else {}
    results, raw = {}, []
    for i in range(0, len(isins), batch_size):
        if i:
            time.sleep(pause)
        batch = isins[i:i + batch_size]
        jobs = [{"idType": "ID_ISIN", "idValue": isin} for isin in batch]
        response = session.post(url, json=jobs, headers=headers, timeout=timeout)
        if response.status_code == 429:   # over the rate limit: wait for it to reset, then try once more
            time.sleep(int(response.headers.get("ratelimit-reset", 60)) + 1)
            response = session.post(url, json=jobs, headers=headers, timeout=timeout)
        response.raise_for_status()
        answers = response.json()
        raw.append(answers)
        for isin, answer in zip(batch, answers):
            # Each answer is {"data": [matches]}, or {"warning": ...} / {"error": ...} when nothing matches
            results[isin] = answer.get("data", [])
    return results, raw


def map_new_isins(conn, session, url, api_key, raw_dir, timeout, today):
    """Look up FIGIs for gilts that don't have one yet.

    OpenFIGI is enrichment, not market data, so if it's down the run carries on:
    the gilts stay unmapped and the reference_data check flags them.
    """
    isins = [isin for (isin,) in conn.execute(
        "SELECT isin FROM securities WHERE in_issue = 1 AND (figi_count IS NULL OR figi_count = 0) ORDER BY isin")]
    if not isins:
        return 0
    try:
        matches, raw = map_to_figi(session, url, isins, api_key, timeout)
    except (requests.RequestException, ValueError) as e:
        log.warning("OpenFIGI unavailable, so %d gilts have no FIGI yet: %s", len(isins), e)
        return 0

    path = Path(raw_dir) / "openfigi" / f"openfigi_{today.isoformat()}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(raw, indent=1))
    for isin, found in matches.items():
        first = found[0] if found else {}
        conn.execute("UPDATE securities SET figi = ?, ticker = ?, figi_count = ? WHERE isin = ?",
                     (first.get("figi"), first.get("ticker"), len(found), isin))
    conn.commit()
    mapped = sum(1 for found in matches.values() if found)
    log.info("OpenFIGI: %d of %d gilts mapped to a FIGI", mapped, len(isins))
    return mapped
