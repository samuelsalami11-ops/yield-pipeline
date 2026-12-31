"""Open the SQLite database and make sure every table exists."""
import sqlite3
from pathlib import Path

SCHEMA = Path(__file__).resolve().parent / "schema.sql"


def connect(path):
    """Connect to the database at path (":memory:" gives a throwaway one for tests)."""
    if str(path) != ":memory:":
        Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA.read_text())   # CREATE TABLE IF NOT EXISTS, so safe every time
    return conn
