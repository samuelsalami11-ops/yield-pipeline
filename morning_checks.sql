-- Morning checks. From the project folder, run:
--
--   sqlite3 data/db/pipeline.db < morning_checks.sql
--
-- Top to bottom: did last night's run work, what did the checks say, what's
-- the latest value for each instrument, what moved, and do the two US sources agree.

.headers on
.mode column --wrap 70 --wordwrap on

.print
.print 1. The last five runs. The newest should say released.
SELECT run_id, started_at, mode, status, rows_new AS new, rows_changed AS revised, message
FROM run_log
ORDER BY run_id DESC
LIMIT 5;

.print
.print 2. The last run's checks. FAIL holds the data; FLAG asks for a look.
SELECT result, check_name, details
FROM check_results
WHERE run_id = (SELECT MAX(run_id) FROM run_log)
ORDER BY CASE result WHEN 'FAIL' THEN 1 WHEN 'FLAG' THEN 2 ELSE 3 END, rowid;

.print
.print 3. The latest released value for each instrument.
SELECT instrument, date, value, source
FROM (
    SELECT *, ROW_NUMBER() OVER (PARTITION BY instrument ORDER BY date DESC) AS rn
    FROM golden_yields
)
WHERE rn = 1
ORDER BY instrument;

.print
.print 4. What moved in the last week, biggest day-on-day changes first.
WITH moves AS (
    SELECT date, instrument, value,
           ROUND(value - LAG(value) OVER (PARTITION BY instrument ORDER BY date), 4) AS change
    FROM golden_yields
)
SELECT date, instrument, value, change
FROM moves
WHERE date >= date('now', '-7 days') AND change IS NOT NULL
ORDER BY ABS(change) DESC
LIMIT 10;

.print
.print 5. FRED against the Treasury over the last 30 days, biggest gaps first. All zeros means they agree.
SELECT f.date, f.instrument, f.value AS fred, t.value AS treasury,
       ROUND(f.value - t.value, 4) AS diff
FROM yields f
JOIN yields t ON t.date = f.date AND t.instrument = f.instrument AND t.source = 'treasury'
WHERE f.source = 'fred' AND f.date >= date('now', '-30 days')
ORDER BY ABS(f.value - t.value) DESC, f.date DESC
LIMIT 5;
