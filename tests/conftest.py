"""Shared test fixtures: the real config, a throwaway database, a quick way to add rows."""
from pathlib import Path

import pytest
import yaml

import db

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def cfg():
    return yaml.safe_load((ROOT / "config.yaml").read_text())


@pytest.fixture
def conn():
    """An in-memory database with every table, and a run for rows to belong to."""
    connection = db.connect(":memory:")
    connection.execute("INSERT INTO run_log (run_id, started_at, mode, status) "
                       "VALUES (1, '2026-12-30 07:00:00', 'daily', 'running')")
    yield connection
    connection.close()


@pytest.fixture
def add(conn):
    """add([(date, instrument, value), ...], source) puts rows straight into yields."""
    def add_rows(rows, source):
        conn.executemany(
            "INSERT OR REPLACE INTO yields (date, instrument, value, source, run_id) VALUES (?, ?, ?, ?, 1)",
            [(day, instrument, value, source) for day, instrument, value in rows])
        conn.commit()
    return add_rows
