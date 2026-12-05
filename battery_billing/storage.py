"""SQLite persistence for the battery trailer billing backend.

All evidence tables are append-only in spirit: corrections insert a new row and
mark the prior row ``superseded``; no evidence row is physically deleted.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from contextlib import contextmanager
from typing import Any, Iterator, Optional


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS schema_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trailers (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sites (
    id TEXT PRIMARY KEY,
    trailer_id TEXT NOT NULL REFERENCES trailers(id),
    name TEXT NOT NULL,
    location TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS energy_supplies (
    id TEXT PRIMARY KEY,
    trailer_id TEXT NOT NULL REFERENCES trailers(id),
    delta_kwh INTEGER NOT NULL CHECK (delta_kwh > 0),
    at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    event_id TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    event_name TEXT NOT NULL,
    township TEXT NOT NULL,
    site_id TEXT REFERENCES sites(id),
    trailer_id TEXT NOT NULL REFERENCES trailers(id),
    unit_price INTEGER NOT NULL CHECK (unit_price >= 0),
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS permit_revisions (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    permit_kwh INTEGER NOT NULL CHECK (permit_kwh >= 0),
    revision INTEGER NOT NULL,
    state TEXT NOT NULL DEFAULT 'reserved',
    reason TEXT NOT NULL DEFAULT '',
    replaces_id TEXT,
    event_id TEXT UNIQUE,
    created_at TEXT NOT NULL,
    UNIQUE(session_id, revision)
);

CREATE TABLE IF NOT EXISTS submeter_records (
    id TEXT NOT NULL UNIQUE,
    session_id TEXT NOT NULL REFERENCES sessions(id),
    kind TEXT NOT NULL,
    effective_at TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    reading INTEGER,
    reading_min INTEGER,
    reading_max INTEGER,
    increment_min INTEGER,
    increment_max INTEGER,
    status TEXT NOT NULL DEFAULT 'active',
    corrects_id TEXT,
    note TEXT NOT NULL DEFAULT '',
    event_id TEXT UNIQUE,
    arrival_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trailer_handovers (
    id TEXT NOT NULL UNIQUE,
    trailer_id TEXT NOT NULL REFERENCES trailers(id),
    kind TEXT NOT NULL DEFAULT 'interval',
    meter_id TEXT NOT NULL DEFAULT '',
    interval_start TEXT NOT NULL,
    interval_end TEXT NOT NULL,
    start_reading INTEGER,
    end_reading INTEGER,
    old_meter_id TEXT,
    old_end_reading INTEGER,
    new_meter_id TEXT,
    new_start_reading INTEGER,
    witness1 TEXT NOT NULL,
    witness2 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'active',
    corrects_id TEXT,
    reason TEXT NOT NULL DEFAULT '',
    event_id TEXT UNIQUE,
    arrival_seq INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS evaluation_runs (
    id TEXT PRIMARY KEY,
    trailer_id TEXT NOT NULL,
    period_start TEXT NOT NULL,
    period_end TEXT NOT NULL,
    session_ids_json TEXT NOT NULL,
    input_json TEXT NOT NULL,
    result_json TEXT NOT NULL,
    closure_ok INTEGER NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS credentials (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL UNIQUE REFERENCES sessions(id),
    current_version INTEGER NOT NULL DEFAULT 1,
    current_status TEXT NOT NULL,
    current_quantity INTEGER,
    current_amount INTEGER,
    paid_amount INTEGER NOT NULL DEFAULT 0,
    frozen_at TEXT,
    freeze_seq INTEGER,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS credential_versions (
    credential_id TEXT NOT NULL REFERENCES credentials(id),
    version INTEGER NOT NULL,
    quantity INTEGER NOT NULL,
    unit_price INTEGER NOT NULL,
    amount INTEGER NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL DEFAULT '',
    evaluation_id TEXT,
    snapshot_json TEXT NOT NULL,
    evidence_digest TEXT NOT NULL,
    delta_quantity INTEGER NOT NULL DEFAULT 0,
    delta_amount INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    PRIMARY KEY (credential_id, version)
);

CREATE TABLE IF NOT EXISTS payments (
    id TEXT PRIMARY KEY,
    credential_id TEXT NOT NULL REFERENCES credentials(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    method TEXT NOT NULL DEFAULT 'cash',
    at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    event_id TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settlement_adjustments (
    id TEXT PRIMARY KEY,
    credential_id TEXT NOT NULL REFERENCES credentials(id),
    from_version INTEGER NOT NULL,
    to_version INTEGER NOT NULL,
    old_amount INTEGER NOT NULL,
    new_amount INTEGER NOT NULL,
    delta_quantity INTEGER NOT NULL,
    delta_amount INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'open',
    settlement_amount INTEGER NOT NULL DEFAULT 0,
    settled_at TEXT,
    note TEXT NOT NULL DEFAULT '',
    event_id TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS adjustment_settlements (
    id TEXT PRIMARY KEY,
    adjustment_id TEXT NOT NULL REFERENCES settlement_adjustments(id),
    amount INTEGER NOT NULL CHECK (amount > 0),
    direction TEXT NOT NULL,
    method TEXT NOT NULL DEFAULT 'cash',
    at TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT '',
    event_id TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    event_id TEXT UNIQUE,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    action TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);

-- ---------------------------------------------------------------------------
-- Emergency dispatch (integer time-slot rounds under mutually exclusive
-- road-closure scenarios)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS dispatch_rounds (
    id TEXT PRIMARY KEY,
    state TEXT NOT NULL,
    first_slot INTEGER NOT NULL,
    last_slot INTEGER NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    reveal_slot INTEGER NOT NULL,
    cursor_slot INTEGER NOT NULL DEFAULT 0,
    locations_json TEXT NOT NULL,
    lines_json TEXT NOT NULL,
    chargers_json TEXT NOT NULL,
    scenarios_json TEXT NOT NULL,
    actual_scenario_id TEXT,
    revealed_at TEXT,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dispatch_pool (
    round_id TEXT NOT NULL REFERENCES dispatch_rounds(id),
    trailer_id TEXT NOT NULL REFERENCES trailers(id),
    start_location TEXT NOT NULL,
    opening_balance INTEGER NOT NULL,
    battery_cap INTEGER NOT NULL,
    released_at TEXT,
    handover_id TEXT,
    release_note TEXT NOT NULL DEFAULT '',
    PRIMARY KEY (round_id, trailer_id)
);

CREATE TABLE IF NOT EXISTS dispatch_requests (
    id TEXT PRIMARY KEY,
    round_id TEXT NOT NULL REFERENCES dispatch_rounds(id),
    location TEXT NOT NULL,
    earliest_slot INTEGER NOT NULL,
    latest_slot INTEGER NOT NULL,
    duration_slots INTEGER NOT NULL,
    energy_kwh INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'accepted',
    reject_reason TEXT NOT NULL DEFAULT '',
    event_id TEXT UNIQUE,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dispatch_commands (
    id TEXT PRIMARY KEY,
    round_id TEXT NOT NULL REFERENCES dispatch_rounds(id),
    slot INTEGER NOT NULL,
    trailer_id TEXT NOT NULL,
    type TEXT NOT NULL,
    line_id TEXT,
    charger_id TEXT,
    order_id TEXT,
    energy_kwh INTEGER,
    duration_slots INTEGER,
    location TEXT,
    event_id TEXT UNIQUE,
    content_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(round_id, slot, trailer_id)
);

CREATE TABLE IF NOT EXISTS dispatch_events (
    id TEXT PRIMARY KEY,
    round_id TEXT NOT NULL REFERENCES dispatch_rounds(id),
    event_id TEXT UNIQUE,
    action TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    result_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self.lock = threading.RLock()
        self.conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys=ON")
        self.init_schema()

    def init_schema(self) -> None:
        with self.lock:
            self.conn.executescript(SCHEMA)
            self.conn.execute(
                "INSERT OR IGNORE INTO schema_meta(key,value) VALUES('schema_version','1')"
            )

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def fetchone(self, sql: str, params: tuple[Any, ...] = ()) -> Optional[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def fetchall(self, sql: str, params: tuple[Any, ...] = ()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def execute(self, sql: str, params: tuple[Any, ...] = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    @staticmethod
    def json_dumps(value: Any) -> str:
        return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    def close(self) -> None:
        with self.lock:
            self.conn.close()
