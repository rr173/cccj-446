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

-- ---------------------------------------------------------------------------
-- Cross-station trailer handover
--
-- Every station runs its own process and database.  Station identity and peer
-- trust (shared HMAC keys) are configured in advance.  Transfer orders,
-- receipts and meter-clip credentials travel as signed envelopes that staff
-- can carry between stations, so no central service is required.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS station_config (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS station_peers (
    station_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    hmac_key TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS trailer_custody (
    trailer_id TEXT PRIMARY KEY REFERENCES trailers(id),
    -- local: this station may run normal business; handing_over: an outbound
    -- order is open and every new commitment is blocked; away: another station
    -- currently holds the trailer.
    state TEXT NOT NULL,
    home_station_id TEXT NOT NULL,
    current_station_id TEXT NOT NULL,
    active_segment_id TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cross_handovers (
    doc_id TEXT PRIMARY KEY,
    trailer_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    -- outbound: created by this station; inbound: signed by a peer.
    direction TEXT NOT NULL,
    from_station TEXT NOT NULL,
    to_station TEXT NOT NULL,
    handover_at TEXT NOT NULL,
    remaining_kwh INTEGER NOT NULL,
    meter_id TEXT NOT NULL,
    meter_reading INTEGER NOT NULL,
    witness1 TEXT NOT NULL,
    witness2 TEXT NOT NULL,
    -- proposed | received | accepted | rejected | returned | cancelled | stale
    state TEXT NOT NULL,
    order_envelope_json TEXT NOT NULL,
    receipt_envelope_json TEXT,
    sent_at TEXT,
    expires_at TEXT,
    note TEXT NOT NULL DEFAULT '',
    event_id TEXT UNIQUE,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS inbound_documents (
    doc_id TEXT NOT NULL,
    envelope_type TEXT NOT NULL,
    from_station TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    -- processed | duplicate | stale | untrusted | bad_signature
    disposition TEXT NOT NULL,
    detail TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    PRIMARY KEY (doc_id, envelope_type)
);

CREATE TABLE IF NOT EXISTS ledger_segments (
    id TEXT PRIMARY KEY,
    trailer_id TEXT NOT NULL,
    station_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    -- legacy: pre-feature books of the home station; inbound_accept: opened by
    -- a signed cross-station handover.
    started_via TEXT NOT NULL,
    opening_balance INTEGER,
    opening_meter_id TEXT,
    opening_reading INTEGER,
    started_at TEXT NOT NULL,
    closed_at TEXT,
    close_reason TEXT NOT NULL DEFAULT '',
    prior_segment_id TEXT,
    cross_handover_doc TEXT,
    UNIQUE(trailer_id, station_id, seq)
);

-- ---------------------------------------------------------------------------
-- Linework / repair work-permit subsystem
--
-- The whole subsystem state (topology, switch commands, reports, work
-- permits, trailer catalog and occupancies) is persisted as one versioned
-- JSON snapshot, rewritten atomically inside the same BEGIN IMMEDIATE
-- transaction that mutates it, so a restart continues with every issued
-- command, report, permit and occupancy.
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS app_kv_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# Columns added to existing evidence tables so every new row is attributed to
# the ledger segment active when it was written.
SEGMENT_COLUMNS = {
    "energy_supplies": "segment_id TEXT",
    "sessions": "segment_id TEXT",
    "trailer_handovers": "segment_id TEXT",
}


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
                "INSERT OR IGNORE INTO schema_meta(key,value) VALUES('schema_version','2')"
            )
            self._migrate_segment_columns()

    def _migrate_segment_columns(self) -> None:
        """Add the segment_id column to older databases (SQLite has no ADD COLUMN IF)."""
        for table, column_def in SEGMENT_COLUMNS.items():
            existing = {row["name"] for row in self.conn.execute(
                f"PRAGMA table_info({table})"
            ).fetchall()}
            column_name = column_def.split()[0]
            if column_name not in existing:
                self.conn.execute(f"ALTER TABLE {table} ADD COLUMN {column_def}")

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
