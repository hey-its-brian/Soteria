"""SQLite storage. One connection shared by every thread behind a lock."""

import json
import sqlite3
import threading
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS systems (
  id TEXT PRIMARY KEY,
  enabled INTEGER NOT NULL DEFAULT 0,
  cron TEXT NOT NULL,
  keep_mode TEXT NOT NULL DEFAULT 'count',
  keep_count INTEGER NOT NULL DEFAULT 14,
  keep_days INTEGER NOT NULL DEFAULT 30,
  skip_unchanged INTEGER NOT NULL DEFAULT 0,
  config TEXT NOT NULL DEFAULT '{}',
  next_run REAL,
  overdue_alerted INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS runs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  system TEXT NOT NULL,
  trigger TEXT NOT NULL,
  status TEXT NOT NULL,
  queued REAL NOT NULL,
  started REAL,
  finished REAL,
  root TEXT,
  dir TEXT,
  size INTEGER NOT NULL DEFAULT 0,
  files INTEGER NOT NULL DEFAULT 0,
  message TEXT NOT NULL DEFAULT '',
  fingerprint TEXT
);
CREATE INDEX IF NOT EXISTS runs_system ON runs (system, id);
CREATE TABLE IF NOT EXISTS logs (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts REAL NOT NULL,
  level INTEGER NOT NULL,
  system TEXT,
  run INTEGER,
  message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS logs_level ON logs (level, id);
CREATE TABLE IF NOT EXISTS sessions (token TEXT PRIMARY KEY, expires REAL NOT NULL);
CREATE TABLE IF NOT EXISTS stopped_containers (id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS ssh_hosts (host TEXT PRIMARY KEY, keytype TEXT NOT NULL, key TEXT NOT NULL);
"""


class DB:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._con = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._con.row_factory = sqlite3.Row
        path.chmod(0o600)
        self._con.execute("PRAGMA journal_mode=WAL")
        self._con.execute("PRAGMA synchronous=NORMAL")
        self._con.executescript(SCHEMA)

    def all(self, sql: str, *args) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._con.execute(sql, args).fetchall()]

    def one(self, sql: str, *args) -> dict | None:
        with self._lock:
            row = self._con.execute(sql, args).fetchone()
            return dict(row) if row else None

    def run(self, sql: str, *args) -> int:
        """Execute a write. Returns the new row id for inserts."""
        with self._lock:
            return self._con.execute(sql, args).lastrowid

    def update(self, table: str, key: str, value, **cols) -> None:
        sets = ", ".join(f"{c} = ?" for c in cols)
        self.run(f"UPDATE {table} SET {sets} WHERE {key} = ?", *cols.values(), value)

    def get(self, key: str, default=None):
        row = self.one("SELECT value FROM settings WHERE key = ?", key)
        return json.loads(row["value"]) if row else default

    def set(self, key: str, value) -> None:
        self.run(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            key,
            json.dumps(value),
        )

    def close(self) -> None:
        with self._lock:
            self._con.close()
