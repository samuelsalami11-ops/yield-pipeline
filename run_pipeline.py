"""Run the pipeline: every feed, then the reference data, checks and reconciliation.

    python run_pipeline.py                      daily run, what cron calls at 7am
    python run_pipeline.py --start 2024-01-01   backfill from a date to today, or to --end
    python run_pipeline.py --checks-only        rerun the checks on what's loaded, downloading nothing
    python run_pipeline.py --status             show the last few runs and the latest checks

The exit code tells a scheduler what happened:
    0  released: every check passed and the golden data went out
    1  held: a check failed, so nothing was released
    2  failed: a download or file couldn't be processed, so the run stopped
"""
import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

import yaml

import checks
import db
import extract
import load
import reconcile
import reference

BASE = Path(__file__).resolve().parent
log = logging.getLogger("pipeline")


def main(argv=None, today=None):
    args = parse_args(argv)
    cfg = yaml.safe_load(args.config.read_text())
    setup_logging(BASE / cfg["log_file"])
    read_env(BASE / ".env")
    conn = db.connect(BASE / cfg["database"])
    if args.status:
        show_status(conn)
        return 0

    today = today or date.today()
    mode = "checks-only" if args.checks_only else "backfill" if args.start else "daily"
    run_id = start_run(conn, mode)
    log.info("run %d started (%s)", run_id, mode)
    since, until = args.start, args.end or today
    stats = {"rows": 0, "new": 0, "changed": 0}
    status, code, message = "failed", 2, "stopped before it finished"
    try:
        if args.checks_only:
            # the same dates a daily run would load and check
            since = since or min(feed_window(conn, cfg, feed, args, today)[0] for feed in cfg["feeds"].values())
            duplicates, volume = {}, None
        else:
            session = extract.make_session()
            since, duplicates = load_feeds(conn, cfg, session, run_id, args, today, stats)
            volume = refresh_reference(conn, cfg, session, today)
        if not args.start:
            # Dates loaded by a run that was held or failed were never released,
            # so check and release them now too.
            since = min(since, first_unreleased(conn) or since)

        results = [
            checks.check_complete(conn, cfg, duplicates),
            checks.check_fresh(conn, cfg, today),
            checks.check_valid(conn, cfg, today),
            checks.check_big_moves(conn, cfg, since, until),
            checks.check_stale(conn, cfg, since, until),
            reconcile.check_reconciliation(conn, cfg, since, until),
        ]
        if volume:
            results.append(volume)
        results.append(checks.check_reference_data(conn, today))
        checks.save_results(conn, run_id, results)

        failed = [r.name for r in results if r.result == checks.FAIL]
        if failed:
            status, code = "held", 1
            message = f"{', '.join(failed)} failed, so nothing was released"
        else:
            path, count = reconcile.release(conn, cfg, run_id, since, until, BASE / cfg["output_dir"], today)
            status, code = "released", 0
            message = f"released {count:,} golden values to {path.name}"
    except (extract.DownloadError, load.FormatError, OSError) as e:
        message = str(e)
        log.error("run %d failed: %s", run_id, e)
    except Exception as e:
        message = f"unexpected error: {e!r}"
        log.exception("run %d failed with an unexpected error", run_id)
    finally:
        conn.rollback()   # a step that failed halfway leaves nothing half-written
        finish_run(conn, run_id, status, message, since, until, stats)
    report(conn, run_id)
    conn.close()
    return code


def load_feeds(conn, cfg, session, run_id, args, today, stats):
    """Extract, clean and save every feed in config.yaml, in order. Any failure
    stops the run, so a half-loaded day is never checked or released."""
    raw_dir, timeout = BASE / cfg["raw_dir"], cfg["http"]["timeout_seconds"]
    starts, duplicates = [], {}
    for name, feed in cfg["feeds"].items():
        start, end = feed_window(conn, cfg, feed, args, today)
        files = extract.extract_feed(session, name, feed, start, end, raw_dir, timeout, today)
        rows = load.clean_feed(feed, files)
        rows = rows[(rows["date"] >= start.isoformat()) & (rows["date"] <= end.isoformat())]
        duplicates[name] = load.count_duplicates(rows)
        rows = rows.drop_duplicates(["date", "instrument", "source"], keep="last")
        saved = load.save_yields(conn, rows, run_id)
        log.info("%s: %d values from %s to %s, %d new, %d revised",
                 name, saved["rows"], start, end, saved["new"], saved["changed"])
        for key in stats:
            stats[key] += saved[key]
        starts.append(start)
    return min(starts), duplicates


def feed_window(conn, cfg, feed, args, today):
    """The dates to load for one feed.

    A backfill uses the dates it's given. A daily run starts lookback_days before
    the feed's latest date, so late data and revisions get picked up. If any of
    the feed's instruments has no data yet, it loads history_years of history.
    """
    if args.start:
        return args.start, args.end or today
    instruments = list(feed["instruments"].values())
    marks = ",".join("?" * len(instruments))
    latest = conn.execute(
        f"SELECT instrument, MAX(date) FROM yields WHERE source = ? AND instrument IN ({marks}) "
        f"GROUP BY instrument", [feed["source"], *instruments]).fetchall()
    if len(latest) < len(instruments):
        return today - timedelta(days=365 * cfg["history_years"]), today
    oldest = min(date.fromisoformat(last) for _, last in latest)
    return oldest - timedelta(days=cfg["lookback_days"]), today


def first_unreleased(conn):
    """The earliest date that was loaded but never released, if there is one."""
    found = conn.execute("""
        SELECT MIN(y.date) FROM yields y
        WHERE NOT EXISTS (SELECT 1 FROM golden_yields g WHERE g.date = y.date AND g.instrument = y.instrument)
    """).fetchone()[0]
    return date.fromisoformat(found) if found else None


def refresh_reference(conn, cfg, session, today):
    """Download the DMO's gilt list and apply it, but only if its size looks right.

    The gilt list is reference data, not what we release, so if it can't be had
    today the run carries on with the last list and the check flags it. A failed
    market data download, by contrast, stops the run.
    """
    raw_dir, timeout = BASE / cfg["raw_dir"], cfg["http"]["timeout_seconds"]
    try:
        path = extract.download(session, cfg["reference"]["dmo_url"],
                                raw_dir / "dmo" / f"D1A_{today.isoformat()}.xml", timeout)
        gilts = reference.parse_dmo(path.read_bytes())
    except (extract.DownloadError, load.FormatError) as e:
        log.warning("gilt list not refreshed, keeping the last one: %s", e)
        return checks.CheckResult("reference_volume", checks.FLAG,
                                  f"couldn't get today's DMO list, so the last one was kept: {e}")
    volume = checks.check_reference_volume(conn, len(gilts), cfg)
    if volume.result == checks.FAIL:
        log.warning("gilt list not applied: %s", volume.details)
        return volume
    reference.save_securities(conn, gilts)
    reference.map_new_isins(conn, session, cfg["reference"]["openfigi_url"],
                            os.environ.get("OPENFIGI_API_KEY"), raw_dir, timeout, today)
    return volume


def start_run(conn, mode):
    cursor = conn.execute("INSERT INTO run_log (started_at, mode, status) VALUES (?, ?, 'running')", (now(), mode))
    conn.commit()
    return cursor.lastrowid


def finish_run(conn, run_id, status, message, since, until, stats):
    conn.execute("""
        UPDATE run_log
        SET finished_at = ?, status = ?, message = ?, window_start = ?, window_end = ?,
            rows_loaded = ?, rows_new = ?, rows_changed = ?
        WHERE run_id = ?
    """, (now(), status, message, since and since.isoformat(), until and until.isoformat(),
          stats["rows"], stats["new"], stats["changed"], run_id))
    conn.commit()


def report(conn, run_id):
    """Log the run's outcome and every check, as a warning if it wasn't released."""
    status, message = conn.execute("SELECT status, message FROM run_log WHERE run_id = ?", (run_id,)).fetchone()
    lines = [f"run {run_id} {status.upper()}: {message}"]
    lines += [f"  {result:<4}  {name:<16}  {details}" for name, result, details in conn.execute(
        "SELECT check_name, result, details FROM check_results WHERE run_id = ? ORDER BY rowid", (run_id,))]
    log.log(logging.INFO if status == "released" else logging.WARNING, "\n".join(lines))


def show_status(conn, runs=5):
    """The last few runs, newest first, then the checks from the latest one."""
    rows = conn.execute("""
        SELECT run_id, started_at, mode, status, rows_new, rows_changed, message
        FROM run_log ORDER BY run_id DESC LIMIT ?""", (runs,)).fetchall()
    if not rows:
        print("No runs yet. Start one with: python run_pipeline.py")
        return
    print(f"{'run':>4}  {'started':<19}  {'mode':<11}  {'status':<8}  {'new':>6}  {'revised':>7}  message")
    for run_id, started, mode, status, new, changed, message in rows:
        print(f"{run_id:>4}  {started:<19}  {mode:<11}  {status:<8}  {new:>6}  {changed:>7}  {message or ''}")
    print(f"\nChecks from run {rows[0][0]}:")
    for name, result, details in conn.execute(
            "SELECT check_name, result, details FROM check_results WHERE run_id = ? ORDER BY rowid", (rows[0][0],)):
        print(f"  {result:<4}  {name:<16}  {details}")


def parse_args(argv):
    parser = argparse.ArgumentParser(description="Daily UK and US government bond yield pipeline.")
    parser.add_argument("--start", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="backfill from this date")
    parser.add_argument("--end", type=date.fromisoformat, metavar="YYYY-MM-DD",
                        help="backfill up to this date (default: today)")
    parser.add_argument("--checks-only", action="store_true",
                        help="rerun the checks on what's already loaded, downloading nothing")
    parser.add_argument("--status", action="store_true", help="show the last few runs and their checks")
    parser.add_argument("--config", type=Path, default=BASE / "config.yaml", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.end and not args.start:
        parser.error("--end needs --start")
    if args.start and args.end and args.start > args.end:
        parser.error("--start is after --end")
    return args


def setup_logging(path):
    """Log to logs/pipeline.log, and to the screen as well when run by hand."""
    path.parent.mkdir(parents=True, exist_ok=True)
    handlers = [logging.FileHandler(path, encoding="utf-8")]
    if sys.stdout.isatty():
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, handlers=handlers, force=True,
                        format="%(asctime)s %(levelname)-7s %(name)-9s %(message)s",
                        datefmt="%Y-%m-%d %H:%M:%S")


def read_env(path):
    """Put KEY=value lines from .env into the environment, as python-dotenv would."""
    if not path.exists():
        return
    for line in path.read_text().splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            key, value = line.split("=", 1)
            os.environ.setdefault(key.strip(), value.strip().strip("\"'"))


def now():
    return datetime.now().isoformat(sep=" ", timespec="seconds")


if __name__ == "__main__":
    sys.exit(main())
