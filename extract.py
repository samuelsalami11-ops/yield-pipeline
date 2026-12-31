"""Extract: download each feed and keep the file exactly as it arrived.

Files land in data/raw/<feed>/ with the run date in their name, so when a
number looks wrong there's always the original to check it against.
"""
import logging
from datetime import date
from pathlib import Path

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

log = logging.getLogger("extract")


class DownloadError(Exception):
    """A source couldn't be reached, or answered with an error."""

    def __init__(self, message, status=None):
        super().__init__(message)
        self.status = status


def make_session():
    """One session for every download. It retries brief outages, waiting a
    little longer each time, before giving up."""
    session = requests.Session()
    retries = Retry(total=3, backoff_factor=1, status_forcelist=[429, 500, 502, 503, 504])
    session.mount("https://", HTTPAdapter(max_retries=retries))
    return session


def download(session, url, dest, timeout, user_agent=None):
    """Fetch url and save the response, unchanged, to dest."""
    headers = {"User-Agent": user_agent} if user_agent else None
    try:
        response = session.get(url, headers=headers, timeout=timeout)
    except requests.RequestException as e:
        raise DownloadError(f"couldn't download {url}: {e}") from e
    if response.status_code != 200:
        raise DownloadError(f"{url} answered HTTP {response.status_code}", status=response.status_code)
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_bytes(response.content)
    log.info("saved %s (%s bytes)", dest.name, f"{len(response.content):,}")
    return dest


def extract_feed(session, name, feed, start, end, raw_dir, timeout, today):
    """Download one feed for the dates start to end. Returns the files saved."""
    folder = Path(raw_dir) / name
    stamp = today.isoformat()
    source = feed["source"]

    if source == "fred":
        # One series per file; cosd and coed limit it to the dates we need.
        files = []
        for code in feed["instruments"]:
            url = feed["url"].format(series=code, start=start.isoformat(), end=end.isoformat())
            files.append(download(session, url, folder / f"{code}_{stamp}.csv", timeout))
        return files

    if source == "treasury":
        # One file per calendar year, with every maturity as a column.
        files = []
        for year in range(start.year, end.year + 1):
            url = feed["url"].format(year=year)
            try:
                files.append(download(session, url, folder / f"treasury_{year}_{stamp}.csv", timeout))
            except DownloadError as e:
                # A year's file only exists once that year has data, so in the
                # first days of January the new year's address answers 404.
                if e.status == 404 and year == end.year and end <= date(year, 1, 10):
                    log.info("no Treasury file for %s yet", year)
                    continue
                raise
        return files

    if source == "boe":
        # All the feed's series in one file. The Bank wants dates like 01/Dec/2026.
        url = feed["url"].format(series=",".join(feed["instruments"]),
                                 start=start.strftime("%d/%b/%Y"), end=end.strftime("%d/%b/%Y"))
        return [download(session, url, folder / f"{name}_{stamp}.csv", timeout, feed.get("user_agent"))]

    raise ValueError(f"feed {name}: no extractor for source {source!r}")
