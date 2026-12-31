# yield-pipeline

A daily data pipeline for UK and US government bond yields. It pulls yields from three public sources, keeps a small security master of gilts mapped to FIGIs through OpenFIGI, reconciles the two US sources against each other, and releases data only once every check has passed. Anything else is held and logged until the cause is fixed and the run repeated.

```mermaid
flowchart LR
    cron["cron, 7am weekdays"] --> sources
    subgraph sources [Sources]
        FRED["FRED<br>US Treasury yields"]
        UST["US Treasury<br>par yield curve"]
        BOE["Bank of England<br>gilt yields, SONIA"]
        DMO["DMO + OpenFIGI<br>gilts in issue"]
    end
    sources --> raw[("data/raw<br>files as received")]
    raw --> load["Clean and load"]
    load --> checks{"Checks and<br>reconciliation pass?"}
    checks -- yes --> released["Released<br>golden_yields and the day's file"]
    checks -- no --> held["Held<br>logged in run_log"]
    held -. fix the cause, rerun .-> load
```

## Run it

Needs Python 3.10 or later. On Ubuntu or WSL:

```bash
sudo apt install python3-venv
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python run_pipeline.py            # the first run loads five years of history, about a minute
python run_pipeline.py --status   # what happened
```

| Command | What it does |
|---|---|
| `python run_pipeline.py` | Daily run: reloads the last 10 days of every feed, checks them, then releases or holds |
| `python run_pipeline.py --start 2024-01-01 --end 2024-12-31` | Backfills a date range, for example after fixing a bad load |
| `python run_pipeline.py --checks-only` | Reruns the checks on what's already loaded, downloading nothing |
| `python run_pipeline.py --status` | Shows the last five runs and the latest checks |

The exit code is 0 when the data was released, 1 when it was held and 2 when the run failed. An OpenFIGI API key in `.env` (copy `.env.example`) makes the first run faster, but isn't needed.

## Sources

| Feed | Source | Format | What it gives |
|---|---|---|---|
| fred_ust | FRED, St. Louis Fed | CSV, one series per file | US Treasury yields at 2, 5, 10 and 30 years |
| treasury_ust | US Treasury | CSV, one file per year, maturities as columns | The same yields, straight from the Treasury |
| boe_gilts | Bank of England database | CSV, dates like 01 Dec 2026 | Gilt nominal par yields at 5, 10 and 20 years |
| boe_sonia | Bank of England database | CSV | SONIA |
| reference | UK Debt Management Office | XML, report D1A | Every gilt in issue: ISIN, name, maturity |
| reference | OpenFIGI | JSON API | Each gilt's FIGI and Bloomberg ticker |

Most of the work is in each source's quirks:

- The Bank of England refuses Python's default user agent, while FRED stalls on user agents it doesn't recognise, so each feed sets its own.
- The Treasury added a 1.5 Month column in 2025, so columns are picked by name, never by position.
- FRED marks holidays with blanks. The Bank of England pauses its gilt curve over Christmas, so the gilts can trail SONIA by a week or more.
- The Treasury's file for a new year doesn't exist until that year has data, so its address returns 404 in the first days of January.
- The DMO's instrument types end with a stray space, and coupons are written as "4 1/8%", "3¾%" and even "1¼ %".

## Data model

One SQLite database, five tables:

| Table | What it holds | Key |
|---|---|---|
| yields | Every value from every feed, as each source reported it | date, instrument, source |
| golden_yields | One agreed value per date and instrument, and the source it came from | date, instrument |
| securities | Each gilt: ISIN, FIGI, ticker, coupon, maturity, whether it's still in issue | isin |
| run_log | One row per run: when, how many rows were new or revised, released or held, and why | run_id |
| check_results | One row per check per run, with the result and details | run_id, check_name |

The primary keys make reloads safe: rerunning a day replaces its rows rather than adding new ones. Every run reloads the last 10 days, so late data and revisions are picked up, and a value a source changes after the fact is counted as revised in run_log. Gilts that leave the DMO list are marked as no longer in issue, never deleted.

## Checks

A FAIL holds the release: nothing reaches golden_yields or the day's file until the cause is fixed and the pipeline rerun. A FLAG asks someone to look but doesn't block, because what it spots can be real. Every threshold is in `config.yaml`.

| Check | What it tests | Result | Why it exists |
|---|---|---|---|
| complete | Every instrument has a value for its feed's latest date, and no file repeated a row | FAIL | A partial file looks like a full one unless you count |
| fresh | No feed is more than 4 business days behind | FLAG | Late isn't wrong, and holding the rest wouldn't make it arrive sooner |
| valid | Yields between -1 and 20, no future dates, every ISIN well formed with a correct check digit | FAIL | Catches unit changes, such as basis points sent as percent, and bad identifiers |
| big_moves | No day-on-day move over 25 basis points | FLAG | Rates do jump on news, but so do bad prints |
| stale | No value repeated three days running, SONIA excepted | FLAG | A feed stuck on an old file looks just like a quiet market |
| reconciliation | FRED and the Treasury agree within 1 basis point | FAIL | Two vendors for the same number should agree |
| reference_volume | Today's gilt list is within 5% of the last one | FAIL | A list that suddenly shrinks is a broken file, not a wave of redemptions |
| reference_data | Every gilt in issue maps to exactly one FIGI and hasn't matured | FLAG | Reference data drifts quietly |

On five years of history the big-move flag lands on real events: the September 2022 mini-budget and the Bank of England's intervention on the 28th, when the 20-year gilt yield fell 66 basis points; the collapse of Silicon Valley Bank in March 2023, when the US 2-year fell 57; and each 50 or 75 basis point Bank Rate rise, through SONIA.

FRED's Treasury series are built from the Treasury's own curve, and across nearly 5,000 pairs over five years they never differ. So a break almost certainly means a loading problem rather than a market one. It also means they aren't independent sources: their agreement doesn't prove a value is right.

## What happens when it breaks

| If | Then |
|---|---|
| a yield is set to 99 and the checks rerun | valid and reconciliation fail and the run is held, exit 1. The next daily run reloads the day and releases |
| a duplicate row is inserted with a plain INSERT | SQLite refuses it: `UNIQUE constraint failed: yields.date, yields.instrument, yields.source` |
| three days in a row are made identical | stale flags it, and the run still releases |
| one Treasury value moves by 0.05 | reconciliation fails, e.g. `UST_5Y 2026-12-28 fred 4.87 vs treasury 4.92 (-0.05)`, and the run is held |
| a fake ISIN with a wrong check digit is added | valid fails. Delete it, rerun the checks, and the run releases |
| the internet is cut | the first download fails after three retries, and the run stops, marked failed, exit 2 |
| a raw file is set to `chmod 000` | the run fails with `[Errno 13] Permission denied`. After `chmod 644` it runs and releases |

The tests in `tests/` repeat most of these automatically.

## Operating it

Cron runs it at 7am on weekdays:

```
0 7 * * 1-5 cd ~/yield-pipeline && .venv/bin/python run_pipeline.py >> logs/cron.log 2>&1
```

The pipeline writes its own log to `logs/pipeline.log`, keeps every file as received in `data/raw/<feed>/`, and writes released data to `data/output/`. [RUNBOOK.md](RUNBOOK.md) covers what to do when a run is held or fails.

Each morning, one command shows the last five runs, the latest checks, the newest value for each instrument, the week's biggest moves and how closely FRED and the Treasury agree:

```bash
sqlite3 data/db/pipeline.db < morning_checks.sql
```

## At scale

This runs on one machine with free data. A production version would have:

- a scheduler such as Control-M or Airflow instead of cron, with dependencies between jobs, retries and alerting
- PostgreSQL or a warehouse instead of SQLite, with access control
- licensed feeds such as Bloomberg, reconciled against a second vendor that is genuinely independent
- an exchange holiday calendar, so the freshness check knows when no data is due
- alerts to email or Slack when a run is held or fails

## Tests

```bash
pip install pytest
pytest
```

The tests use fake sources that serve files in each source's real layout, so they run offline. GitHub Actions runs them on Python 3.10, 3.12 and 3.14 on every push.
