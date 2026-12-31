"""Load: clean each source's file into one shape, then save it to the yields table.

Whatever the vendor's layout, every feed becomes the same four columns, date,
instrument, value and source, so the checks only have to understand one shape.
"""
import io
import logging
from pathlib import Path

import pandas as pd

log = logging.getLogger("load")

COLUMNS = ["date", "instrument", "value", "source"]
BLANKS = {"", ".", "NA", "N/A", "ND"}   # the ways sources write "no value for this day"


class FormatError(Exception):
    """A file isn't in the layout we expect: the vendor may have changed it."""


def clean_feed(feed, files):
    """Turn one feed's raw files into rows of date, instrument, value, source."""
    source = feed["source"]
    if source == "fred":
        # extract.py saves one file per series, in the order they're listed in config.yaml
        frames = [clean_fred(path, instrument)
                  for path, instrument in zip(files, feed["instruments"].values())]
    elif source == "treasury":
        frames = [clean_treasury(path, feed["instruments"]) for path in files]
    elif source == "boe":
        frames = [clean_boe(path, feed["instruments"]) for path in files]
    else:
        raise ValueError(f"no cleaner for source {source!r}")
    frames = [frame for frame in frames if not frame.empty]
    if not frames:
        return pd.DataFrame(columns=COLUMNS)
    return pd.concat(frames, ignore_index=True)


def clean_fred(path, instrument):
    """FRED: two columns, a date and a value, one series per file."""
    df = read_csv(path)
    if df.shape[1] != 2:
        raise FormatError(f"{Path(path).name}: expected 2 columns, found {df.shape[1]}")
    # FRED has renamed its date column before (DATE became observation_date),
    # so rename by position instead of trusting the header.
    df.columns = ["date", "value"]
    df["instrument"] = instrument
    return tidy(df, "fred", "%Y-%m-%d", path)


def clean_treasury(path, columns):
    """Treasury: one row per date, one column per maturity, dates like 12/30/2026."""
    df = read_csv(path)
    expect_columns(df, ["Date", *columns], path)
    # Wide to long: one row per date and maturity. Picking columns by name,
    # not position, means a new maturity (1.5 Month appeared in 2025) is harmless.
    df = df.melt(id_vars="Date", value_vars=list(columns), var_name="column", value_name="value")
    df["instrument"] = df["column"].map(columns)
    df = df.rename(columns={"Date": "date"})
    return tidy(df, "treasury", "%m/%d/%Y", path)


def clean_boe(path, codes):
    """Bank of England: one row per date, one column per series, dates like 01 Dec 2026."""
    df = read_csv(path)
    expect_columns(df, ["DATE", *codes], path)
    df = df.melt(id_vars="DATE", value_vars=list(codes), var_name="code", value_name="value")
    df["instrument"] = df["code"].map(codes)
    df = df.rename(columns={"DATE": "date"})
    return tidy(df, "boe", "%d %b %Y", path)


def read_csv(path):
    """Read a CSV with every column as text, refusing anything that's really a web page."""
    name = Path(path).name
    text = Path(path).read_text(encoding="utf-8-sig")   # -sig drops a byte-order mark if there is one
    if text.lstrip().startswith("<"):
        raise FormatError(f"{name}: got a web page instead of a CSV; check the URL and series codes")
    if not text.strip():
        raise FormatError(f"{name}: the file is empty")
    # Everything as text first, so nothing is converted until we decide how
    return pd.read_csv(io.StringIO(text), dtype=str, keep_default_na=False)


def expect_columns(df, needed, path):
    """Stop with a clear message if a column we rely on has gone."""
    missing = [column for column in needed if column not in df.columns]
    if missing:
        raise FormatError(f"{Path(path).name}: missing columns {missing}; found {list(df.columns)}")


def tidy(df, source, date_format, path):
    """The cleaning every feed shares: real numbers, ISO dates, no blanks, a source column."""
    name = Path(path).name
    text = df["value"].fillna("").astype(str).str.strip()
    blank = text.str.upper().isin(BLANKS)
    values = pd.to_numeric(text.where(~blank), errors="coerce")
    junk = values.isna() & ~blank
    if junk.any():
        # Blanks are normal: holidays, or days not published yet. Anything else
        # that isn't a number means the format has changed, so stop rather than guess.
        raise FormatError(f"{name}: {int(junk.sum())} values aren't numbers, e.g. {text[junk].iloc[0]!r}")
    df = df.assign(value=values)[~blank]

    try:
        dates = pd.to_datetime(df["date"], format=date_format)
    except (ValueError, TypeError) as e:
        raise FormatError(f"{name}: dates aren't in the expected format {date_format}") from e
    if dates.isna().any():
        raise FormatError(f"{name}: {int(dates.isna().sum())} rows have no date")

    df = df.assign(date=dates.dt.strftime("%Y-%m-%d"), source=source)
    if blank.any():
        log.info("%s: skipped %d blank values (holidays or not published yet)", name, int(blank.sum()))
    return df[COLUMNS].reset_index(drop=True)


def count_duplicates(df):
    """Rows that repeat a date and instrument already in the file."""
    return int(df.duplicated(["date", "instrument", "source"]).sum())


def save_yields(conn, df, run_id):
    """Save rows with INSERT OR REPLACE, so a rerun can never create duplicates.

    Returns how many rows were new and how many changed a value we already had,
    because a source quietly revising history is worth knowing about.
    """
    if df.empty:
        return {"rows": 0, "new": 0, "changed": 0}
    old = pd.read_sql_query(
        "SELECT date, instrument, source, value AS old_value FROM yields "
        "WHERE source = ? AND date BETWEEN ? AND ?",
        conn, params=(df["source"].iloc[0], df["date"].min(), df["date"].max()))
    both = df.merge(old, on=["date", "instrument", "source"], how="left")
    new = both["old_value"].isna()
    changed = (both["old_value"] - both["value"]).abs() > 1e-9
    for row in both[changed].head(5).itertuples():
        log.info("revised by %s: %s %s was %s, now %s", row.source, row.instrument, row.date, row.old_value, row.value)

    conn.executemany(
        "INSERT OR REPLACE INTO yields (date, instrument, value, source, run_id) VALUES (?, ?, ?, ?, ?)",
        [(r.date, r.instrument, float(r.value), r.source, run_id) for r in df.itertuples(index=False)])
    conn.commit()
    return {"rows": len(df), "new": int(new.sum()), "changed": int(changed.sum())}
