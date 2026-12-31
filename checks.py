"""Checks: run after every load, each writing one row to check_results.

FAIL holds the release: nothing goes out until the cause is fixed and the
pipeline rerun. FLAG asks a person to look but doesn't block, because what it
spots can be real: rates do jump on big news, and feeds do pause over Christmas.
"""
from collections import namedtuple
from datetime import date, timedelta

from reference import isin_is_valid

PASS, FLAG, FAIL = "PASS", "FLAG", "FAIL"
CheckResult = namedtuple("CheckResult", "name result details")


def check_complete(conn, cfg, duplicates):
    """Every instrument has a value for its feed's latest date, and no file repeated a row."""
    problems = []
    for name, latest in latest_by_feed(conn, cfg).items():
        feed = cfg["feeds"][name]
        if latest is None:
            problems.append(f"{name} has no data")
            continue
        have = {instrument for (instrument,) in conn.execute(
            "SELECT instrument FROM yields WHERE source = ? AND date = ?", (feed["source"], latest))}
        missing = [i for i in feed["instruments"].values() if i not in have]
        if missing:
            problems.append(f"{name} has no {', '.join(missing)} on {latest}")
    for name, count in duplicates.items():
        if count:
            problems.append(f"{name}'s file repeated {count} rows")
    if problems:
        return CheckResult("complete", FAIL, "; ".join(problems))
    return CheckResult("complete", PASS, f"all {len(cfg['feeds'])} feeds have every instrument on their latest date")


def check_fresh(conn, cfg, today):
    """No feed has fallen more than max_lag_days business days behind."""
    limit = cfg["checks"]["max_lag_days"]
    late = []
    for name, latest in latest_by_feed(conn, cfg).items():
        if latest is None:
            continue   # check_complete already fails a feed with no data
        lag = business_days_between(date.fromisoformat(latest), today)
        if lag > limit:
            late.append(f"{name} last has {latest}, {lag} business days ago")
    if late:
        return CheckResult("fresh", FLAG, "; ".join(late) + f" (limit {limit})")
    return CheckResult("fresh", PASS, f"every feed is within {limit} business days")


def check_valid(conn, cfg, today):
    """Yields within range, no future dates, every ISIN well formed."""
    low, high = cfg["checks"]["min_yield"], cfg["checks"]["max_yield"]
    out_of_range = conn.execute(
        "SELECT date, instrument, source, value FROM yields WHERE value < ? OR value > ? ORDER BY date DESC",
        (low, high)).fetchall()
    future = conn.execute(
        "SELECT date, instrument, source, value FROM yields WHERE date > ? ORDER BY date",
        (today.isoformat(),)).fetchall()
    isins = [isin for (isin,) in conn.execute("SELECT isin FROM securities ORDER BY isin")]
    bad_isins = [isin for isin in isins if not (isin.startswith("GB") and isin_is_valid(isin))]

    problems = []
    if out_of_range:
        problems.append(f"{len(out_of_range)} values outside {low} to {high}: "
                        + sample(out_of_range, lambda r: f"{r[1]} {r[2]} {r[0]} = {r[3]}"))
    if future:
        problems.append(f"{len(future)} future dates: " + sample(future, lambda r: f"{r[1]} {r[2]} {r[0]}"))
    if bad_isins:
        problems.append(f"{len(bad_isins)} badly formed ISINs: " + sample(bad_isins, str))
    if problems:
        return CheckResult("valid", FAIL, "; ".join(problems))
    count = conn.execute("SELECT COUNT(*) FROM yields").fetchone()[0]
    isin_note = f"{len(isins)} ISINs well formed" if isins else "no ISINs to check yet"
    return CheckResult("valid", PASS, f"{count:,} values in range, no future dates, {isin_note}")


def check_big_moves(conn, cfg, since, until):
    """Day-on-day changes bigger than max_daily_move. Flagged, not failed: they can be real."""
    limit = cfg["checks"]["max_daily_move"]
    rows = conn.execute("""
        WITH moves AS (
            SELECT date, instrument, source,
                   value - LAG(value) OVER (PARTITION BY instrument, source ORDER BY date) AS change
            FROM yields
        )
        SELECT date, instrument, source, ROUND(change, 4) FROM moves
        WHERE date BETWEEN ? AND ? AND ABS(change) > ? + 0.000001
        ORDER BY ABS(change) DESC
    """, (since.isoformat(), until.isoformat(), limit)).fetchall()
    if rows:
        return CheckResult("big_moves", FLAG, f"{len(rows)} moves over {limit}: "
                           + sample(rows, lambda r: f"{r[1]} {r[2]} {r[0]} {r[3]:+}"))
    return CheckResult("big_moves", PASS, f"no day-on-day move over {limit}")


def check_stale(conn, cfg, since, until):
    """The same value stale_days days running, using LAG like the stale-price query.
    Flagged, not failed: a quiet market can repeat, but so does a feed stuck on an old file."""
    days = max(2, int(cfg["checks"]["stale_days"]))
    ignore = list(cfg["checks"].get("stale_ignore", []))
    # For 3 days this compares each value with the ones 1 and 2 observations before it
    lags = ", ".join(f"LAG(value, {k}) OVER w AS before_{k}" for k in range(1, days))
    same = " AND ".join(f"value = before_{k}" for k in range(1, days))
    skip = f"AND instrument NOT IN ({','.join('?' * len(ignore))})" if ignore else ""
    rows = conn.execute(f"""
        WITH history AS (
            SELECT date, instrument, source, value, {lags}
            FROM yields
            WINDOW w AS (PARTITION BY instrument, source ORDER BY date)
        )
        SELECT date, instrument, source, value FROM history
        WHERE date BETWEEN ? AND ? AND {same} {skip}
        ORDER BY date DESC
    """, [since.isoformat(), until.isoformat(), *ignore]).fetchall()
    if rows:
        return CheckResult("stale", FLAG, f"{len(rows)} values the same {days} days running: "
                           + sample(rows, lambda r: f"{r[1]} {r[2]} {r[0]} = {r[3]}"))
    return CheckResult("stale", PASS, f"no value repeated {days} days running")


def check_reference_volume(conn, incoming, cfg):
    """Today's gilt list is within max_reference_change_pct of the last one. A list
    that suddenly shrinks is far more likely a broken file than a wave of redemptions."""
    limit = cfg["checks"]["max_reference_change_pct"]
    current = conn.execute("SELECT COUNT(*) FROM securities WHERE in_issue = 1").fetchone()[0]
    if current == 0:
        return CheckResult("reference_volume", PASS, f"first load: {incoming} gilts")
    change = (incoming - current) / current * 100
    if abs(change) > limit:
        return CheckResult("reference_volume", FAIL,
                           f"the DMO list has {incoming} gilts against {current} last time "
                           f"({change:+.1f}%, limit {limit}%), so it wasn't applied")
    return CheckResult("reference_volume", PASS, f"{incoming} gilts against {current} last time ({change:+.1f}%)")


def check_reference_data(conn, today):
    """Every gilt in issue maps to exactly one FIGI and hasn't matured."""
    total = conn.execute("SELECT COUNT(*) FROM securities WHERE in_issue = 1").fetchone()[0]
    if total == 0:
        return CheckResult("reference_data", FLAG, "no gilts in the security master yet")
    rows = conn.execute("""
        SELECT isin, figi_count, maturity FROM securities
        WHERE in_issue = 1 AND (figi_count IS NULL OR figi_count <> 1 OR maturity < ?)
        ORDER BY isin
    """, (today.isoformat(),)).fetchall()

    def why(row):
        isin, count, maturity = row
        if maturity and maturity < today.isoformat():
            return f"{isin} matured on {maturity} but is still listed"
        if count is None:
            return f"{isin} hasn't been looked up on OpenFIGI"
        return f"{isin} has {count} FIGIs"

    if rows:
        return CheckResult("reference_data", FLAG, f"{len(rows)} of {total} gilts need a look: " + sample(rows, why))
    return CheckResult("reference_data", PASS, f"all {total} gilts in issue map to one FIGI and haven't matured")


def save_results(conn, run_id, results):
    """One row per check per run."""
    conn.executemany(
        "INSERT OR REPLACE INTO check_results (run_id, check_name, result, details) VALUES (?, ?, ?, ?)",
        [(run_id, r.name, r.result, r.details) for r in results])
    conn.commit()


def latest_by_feed(conn, cfg):
    """The latest date each feed has data for, or None if it has none yet."""
    latest = {}
    for name, feed in cfg["feeds"].items():
        instruments = list(feed["instruments"].values())
        marks = ",".join("?" * len(instruments))
        latest[name] = conn.execute(
            f"SELECT MAX(date) FROM yields WHERE source = ? AND instrument IN ({marks})",
            [feed["source"], *instruments]).fetchone()[0]
    return latest


def business_days_between(earlier, later):
    """Weekdays after earlier, up to and including later. Bank holidays count as
    weekdays here, which is why the lag limit has some slack in it."""
    days, day = 0, earlier
    while day < later:
        day += timedelta(days=1)
        if day.weekday() < 5:
            days += 1
    return days


def sample(rows, describe, limit=5):
    """The first few problem rows as text, for the details column."""
    text = "; ".join(describe(row) for row in rows[:limit])
    if len(rows) > limit:
        text += f"; and {len(rows) - limit} more"
    return text
