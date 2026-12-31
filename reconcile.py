"""Reconcile the two US sources, then build and release the golden copy.

FRED republishes the Treasury's own curve, so the two should agree to the
basis point. A gap bigger than the tolerance is a break, and a break holds the
release until someone has looked at it.
"""
import logging
from pathlib import Path

import pandas as pd

from checks import FAIL, PASS, CheckResult, sample

log = logging.getLogger("reconcile")


def check_reconciliation(conn, cfg, since, until):
    """Compare the primary and fallback source for every date and instrument they share."""
    primary, fallback = cfg["golden"]["primary"], cfg["golden"]["fallback"]
    tolerance = cfg["checks"]["recon_tolerance"]
    window = (since.isoformat(), until.isoformat())
    pairs = conn.execute("""
        SELECT a.date, a.instrument, a.value, b.value, ROUND(a.value - b.value, 4) AS diff
        FROM yields a
        JOIN yields b ON b.date = a.date AND b.instrument = a.instrument AND b.source = ?
        WHERE a.source = ? AND a.date BETWEEN ? AND ?
        ORDER BY a.date DESC, a.instrument
    """, (fallback, primary, *window)).fetchall()
    breaks = [p for p in pairs if abs(p[4]) > tolerance + 1e-9]
    if breaks:
        return CheckResult("reconciliation", FAIL, f"{len(breaks)} breaks over {tolerance}: " + sample(
            breaks, lambda b: f"{b[1]} {b[0]} {primary} {b[2]} vs {fallback} {b[3]} ({b[4]:+})"))
    only_primary = count_only_in(conn, primary, fallback, *window)
    only_fallback = count_only_in(conn, fallback, primary, *window)
    return CheckResult("reconciliation", PASS,
                       f"{len(pairs):,} {primary}/{fallback} pairs agree within {tolerance}; "
                       f"{only_fallback} values only in {fallback}, {only_primary} only in {primary}")


def count_only_in(conn, source, other, since, until):
    """Values one source has that the other doesn't (yet)."""
    return conn.execute("""
        SELECT COUNT(*) FROM yields y
        WHERE y.source = ? AND y.date BETWEEN ? AND ?
          AND NOT EXISTS (SELECT 1 FROM yields o
                          WHERE o.source = ? AND o.date = y.date AND o.instrument = y.instrument)
    """, (source, since, until, other)).fetchone()[0]


def release(conn, cfg, run_id, since, until, output_dir, today):
    """Build golden_yields for the window and write the day's file.
    Only called when every check has passed."""
    primary, fallback = cfg["golden"]["primary"], cfg["golden"]["fallback"]
    # ROW_NUMBER picks one row per date and instrument: the primary source if it
    # has a value, otherwise the fallback, otherwise the only source there is.
    conn.execute("""
        INSERT OR REPLACE INTO golden_yields (date, instrument, value, source, run_id)
        SELECT date, instrument, value, source, ?
        FROM (
            SELECT date, instrument, value, source,
                   ROW_NUMBER() OVER (
                       PARTITION BY date, instrument
                       ORDER BY CASE source WHEN ? THEN 1 WHEN ? THEN 2 ELSE 3 END
                   ) AS priority
            FROM yields
            WHERE date BETWEEN ? AND ?
        )
        WHERE priority = 1
    """, (run_id, primary, fallback, since.isoformat(), until.isoformat()))
    conn.commit()

    golden = pd.read_sql_query(
        "SELECT date, instrument, value, source FROM golden_yields WHERE date BETWEEN ? AND ? ORDER BY date, instrument",
        conn, params=(since.isoformat(), until.isoformat()))
    output_dir = Path(output_dir)
    output_dir.mkdir(parents=True, exist_ok=True)
    path = output_dir / f"golden_yields_{today.isoformat()}.csv"
    golden.to_csv(path, index=False)
    log.info("released %d golden values to %s", len(golden), path)
    return path, len(golden)
