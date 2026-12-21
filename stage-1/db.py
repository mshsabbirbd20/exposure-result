from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any

DB_PATH = os.environ.get("DB_PATH", "/data/app.db")

PACKAGE_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,64}$")
VERSION_RE = re.compile(r"^(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})\.(0|[1-9]\d{0,8})$")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=FULL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS meta (
  k TEXT PRIMARY KEY,
  v TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS teams (
  team_id TEXT PRIMARY KEY,
  token TEXT NOT NULL UNIQUE
);
CREATE TABLE IF NOT EXISTS deployments (
  deployment_id TEXT PRIMARY KEY,
  team_id TEXT NOT NULL REFERENCES teams(team_id),
  base_criticality INTEGER NOT NULL,
  base_windows_json TEXT NOT NULL,
  criticality INTEGER NOT NULL,
  windows_json TEXT NOT NULL,
  packages_json TEXT NOT NULL DEFAULT '[]',
  last_scan_day INTEGER
);
CREATE TABLE IF NOT EXISTS tokens (
  role TEXT PRIMARY KEY, -- feed|scanner|ops|team:<team_id>
  token TEXT NOT NULL UNIQUE,
  team_id TEXT
);
CREATE TABLE IF NOT EXISTS token_history (
  token TEXT PRIMARY KEY
);
CREATE TABLE IF NOT EXISTS releases (
  ecosystem TEXT NOT NULL DEFAULT 'plain',
  package TEXT NOT NULL,
  version TEXT NOT NULL,
  version_norm TEXT NOT NULL,
  day INTEGER NOT NULL,
  yanked_day INTEGER,
  requires_json TEXT NOT NULL DEFAULT '[]',
  PRIMARY KEY (ecosystem, package, version_norm)
);
CREATE TABLE IF NOT EXISTS advisories (
  advisory_id TEXT PRIMARY KEY,
  ecosystem TEXT NOT NULL DEFAULT 'plain',
  package TEXT NOT NULL,
  ranges_json TEXT NOT NULL,
  severity INTEGER NOT NULL,
  likelihood INTEGER NOT NULL,
  published_day INTEGER NOT NULL,
  exploited_day INTEGER,
  amended_day INTEGER,
  withdrawn_day INTEGER
);
CREATE TABLE IF NOT EXISTS scans (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  deployment_id TEXT NOT NULL,
  day INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  packages_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS changes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  deployment_id TEXT NOT NULL,
  day INTEGER NOT NULL,
  seq INTEGER NOT NULL,
  criticality INTEGER,
  windows_json TEXT
);
CREATE TABLE IF NOT EXISTS plans (
  day INTEGER PRIMARY KEY,
  slots INTEGER NOT NULL,
  upgrades_json TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS freezes (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  deployment_id TEXT NOT NULL,
  from_day INTEGER NOT NULL,
  until_day INTEGER NOT NULL,
  day INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS acceptances (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  deployment_id TEXT NOT NULL,
  advisory_id TEXT NOT NULL,
  from_day INTEGER NOT NULL,
  until_day INTEGER NOT NULL,
  day INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS idempotency (
  caller TEXT NOT NULL,
  idem_key TEXT NOT NULL,
  method TEXT NOT NULL,
  path TEXT NOT NULL,
  body_hash TEXT NOT NULL,
  status INTEGER NOT NULL,
  response_json TEXT NOT NULL,
  created_seq INTEGER NOT NULL,
  PRIMARY KEY (caller, idem_key)
);
CREATE TABLE IF NOT EXISTS request_log (
  seq INTEGER PRIMARY KEY AUTOINCREMENT,
  day INTEGER,
  kind TEXT NOT NULL,
  payload_json TEXT NOT NULL
);
"""

_lock = threading.RLock()

def _connect() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=FULL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=30000")
    return conn

_conn = _connect()

def init_db() -> None:
    with _lock:
        _conn.executescript(SCHEMA)
        row = _conn.execute("SELECT v FROM meta WHERE k='highest_day'").fetchone()
        if row is None:
            _conn.execute("INSERT INTO meta(k,v) VALUES('highest_day','0')")
            _conn.execute("INSERT INTO meta(k,v) VALUES('seq','0')")

@contextmanager
def write_tx():
    with _lock:
        _conn.execute("BEGIN IMMEDIATE")
        try:
            yield _conn
            _conn.execute("COMMIT")
        except Exception:
            _conn.execute("ROLLBACK")
            raise

@contextmanager
def read_tx():
    with _lock:
        _conn.execute("BEGIN")
        try:
            yield _conn
            _conn.execute("COMMIT")
        except Exception:
            _conn.execute("ROLLBACK")
            raise

def get_meta(conn: sqlite3.Connection, key: str) -> str:
    row = conn.execute("SELECT v FROM meta WHERE k=?", (key,)).fetchone()
    if row is None:
        raise KeyError(key)
    return str(row["v"])

def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT INTO meta(k,v) VALUES(?,?) ON CONFLICT(k) DO UPDATE SET v=excluded.v", (key, value))

def next_seq(conn: sqlite3.Connection) -> int:
    seq = int(get_meta(conn, "seq")) + 1
    set_meta(conn, "seq", str(seq))
    return seq

def highest_day(conn: sqlite3.Connection) -> int:
    return int(get_meta(conn, "highest_day"))

def bump_day(conn: sqlite3.Connection, day: int) -> None:
    hd = highest_day(conn)
    if day > hd:
        set_meta(conn, "highest_day", str(day))

def jdump(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), ensure_ascii=False)

def jload(s: str) -> Any:
    return json.loads(s)
