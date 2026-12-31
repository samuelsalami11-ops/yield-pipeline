# Runbook: yield pipeline

## Purpose

Loads daily UK and US government bond yields and the gilt security master, checks them, and releases the golden copy that everything downstream reads: the `golden_yields` table and `data/output/golden_yields_<date>.csv`. It runs at 7am on weekdays.

## Before you start

- Work in Ubuntu (WSL) as yourself, not root, from `~/yield-pipeline`, with the virtual environment active: `source .venv/bin/activate`
- WSL doesn't start cron by itself, and cron only fires while WSL is open: `sudo service cron start`
- Check there's disk space: `df -h ~`

## Steps

1. Run the morning checks: `sqlite3 data/db/pipeline.db < morning_checks.sql`. It shows the last runs, their checks, the latest values and what moved. For the runs alone, use `python run_pipeline.py --status`.
2. If it says **released**, there's nothing to fix. Read any FLAG lines and decide whether they need a look, using the table below.
3. If it says **held** or **failed**, find the cause in the table below, fix it, then rerun: `python run_pipeline.py`
4. To reload a past period after a fix: `python run_pipeline.py --start YYYY-MM-DD --end YYYY-MM-DD`
5. After correcting data by hand, recheck without downloading: `python run_pipeline.py --checks-only`

Never edit `golden_yields` by hand. Fix the cause and let a run release it.

## Check it worked

- `python run_pipeline.py --status` shows the newest run as released
- Today's file is there: `ls -l data/output/`
- No new errors: `grep -E "ERROR|WARNING" logs/pipeline.log | tail`
- One value spot-checked against the source's own website, such as the US 10-year on the Treasury's page

## If it fails

| What you see | Likely cause | What to do |
|---|---|---|
| failed: couldn't download ... | The network or the source is down | Open the URL from the log in a browser. If the source is down, rerun later; the next daily run catches up |
| failed: ... answered HTTP 403 | The source is refusing our user agent | Check the feed's `user_agent` in config.yaml, and try the URL with curl |
| failed: ... got a web page instead of a CSV | A wrong series code, or the source's error page | Open the URL from the log in a browser |
| failed: missing columns, values that aren't numbers, or dates in another format | The vendor changed its format | Compare today's file in `data/raw` with an older one, update the cleaner in load.py, then backfill |
| failed: Permission denied | A file's permissions changed, or a run as root left files you can't write | `ls -l` the file, `chmod 644` it, and run as yourself |
| held: complete failed | A feed is missing an instrument on its latest date | Usually a source part-way through publishing. Rerun later |
| held: valid failed | A value out of range, a future date or a bad ISIN | The details name the row. If the source sent it, wait for a correction and rerun |
| held: reconciliation failed | FRED and the Treasury disagree by more than 1 basis point | Compare both raw files for that date: one source has usually revised. Rerun once they agree, and escalate to the source if they don't |
| held: reference_volume failed | The DMO list changed size by more than 5% | Look at today's file in `data/raw/dmo`. A short file means a broken download, so rerun later |
| FLAG: reference_volume, couldn't get today's DMO list | The DMO site was down, or its bot check sent a web page instead of the XML | Nothing urgent: the last gilt list is kept and the next run tries again |
| FLAG: fresh | A feed hasn't updated | Expected over Christmas and bank holidays; otherwise check the source's website |
| FLAG: big_moves | A move over 25 basis points | Check the news and the other source. A real move needs no action |
| FLAG: stale | The same value three days running | Compare with the source's website. If the source is stuck, raise it with them |
| FLAG: reference_data | A gilt without exactly one FIGI, or one that has matured | Look the ISIN up on openfigi.com |
| No space left on device | Raw files and logs have grown | `df -h`, then `du -sh data/raw/* \| sort -h`, and archive old raw files |

## Owner

Sam Salami. Data problems go to the source: FRED, the US Treasury, the Bank of England or the DMO, each through its own website.
