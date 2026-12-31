-- One SQLite database, five tables. The primary keys stop duplicates at the
-- door, and every row records where it came from.

-- Daily values from every feed, exactly as each source reported them.
CREATE TABLE IF NOT EXISTS yields (
    date        TEXT NOT NULL,                  -- YYYY-MM-DD
    instrument  TEXT NOT NULL,                  -- e.g. UST_10Y, GILT_10Y, SONIA
    value       REAL NOT NULL,                  -- percent, e.g. 4.25
    source      TEXT NOT NULL,                  -- fred, treasury or boe
    run_id      INTEGER,                        -- the run that last loaded it
    loaded_at   TEXT DEFAULT CURRENT_TIMESTAMP, -- UTC
    PRIMARY KEY (date, instrument, source)
);

-- The one agreed value per date and instrument. Only written when every check passes.
CREATE TABLE IF NOT EXISTS golden_yields (
    date        TEXT NOT NULL,
    instrument  TEXT NOT NULL,
    value       REAL NOT NULL,
    source      TEXT NOT NULL,                  -- which source the value came from
    run_id      INTEGER,                        -- the run that released it
    PRIMARY KEY (date, instrument)
);

-- The security master: every gilt in issue from the DMO, with its FIGI from OpenFIGI.
CREATE TABLE IF NOT EXISTS securities (
    isin            TEXT PRIMARY KEY,
    name            TEXT NOT NULL,              -- e.g. 4 1/8% Treasury Gilt 2027
    instrument_type TEXT,                       -- Conventional, or Index-linked with its lag
    coupon          REAL,                       -- percent, parsed from the name
    maturity        TEXT,                       -- redemption date, YYYY-MM-DD
    amount_in_issue REAL,                       -- £ millions nominal
    figi            TEXT,                       -- from OpenFIGI, e.g. BBG019Y0YBQ1
    ticker          TEXT,                       -- from OpenFIGI, e.g. UKT 4.125 01/29/27
    figi_count      INTEGER,                    -- matches OpenFIGI returned; should be 1
    in_issue        INTEGER NOT NULL DEFAULT 1, -- 0 once it leaves the DMO list
    as_of           TEXT,                       -- close-of-business date of the DMO file
    updated_at      TEXT DEFAULT CURRENT_TIMESTAMP
);

-- One row per run, written when it starts and updated when it ends.
CREATE TABLE IF NOT EXISTS run_log (
    run_id        INTEGER PRIMARY KEY AUTOINCREMENT,
    started_at    TEXT NOT NULL,                -- local time
    finished_at   TEXT,
    mode          TEXT NOT NULL,                -- daily, backfill or checks-only
    window_start  TEXT,                         -- the dates loaded and checked
    window_end    TEXT,
    rows_loaded   INTEGER DEFAULT 0,
    rows_new      INTEGER DEFAULT 0,
    rows_changed  INTEGER DEFAULT 0,            -- values a source revised since the last load
    status        TEXT NOT NULL,                -- running, released, held or failed
    message       TEXT
);

-- One row per check per run.
CREATE TABLE IF NOT EXISTS check_results (
    run_id      INTEGER NOT NULL REFERENCES run_log (run_id),
    check_name  TEXT NOT NULL,
    result      TEXT NOT NULL,                  -- PASS, FLAG or FAIL
    details     TEXT,
    PRIMARY KEY (run_id, check_name)
);
