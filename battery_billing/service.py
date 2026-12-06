"""Application service: evidence ingestion, feasible ranges, and billing lifecycle."""

from __future__ import annotations

import hashlib
import json
import uuid
from typing import Any, Mapping, Optional

from .analysis import compute_trailer_total, derive_submeter_range
from .solver import solve_usage_ranges
from .storage import Store
from .timeutil import now_iso, parse_dt

CONFIRMED_STATUSES = {
    "confirmed_unpaid",
    "paid",
    "adjustment_due",
    "refund_pending",
}
UNCERTAIN_STATUSES = {"frozen_unpaid", "pending_review"}


class ServiceError(Exception):
    def __init__(self, status: int = 400, code: str = "bad_request", message: str = "",
                 payload: Optional[Mapping[str, Any]] = None):
        super().__init__(message or code)
        self.status = status
        self.code = code
        self.message = message or code
        self.payload = payload


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def as_integer(value: Any, field: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ServiceError(422, "integer_required", f"{field} must be an integer")
    return value


def as_dict(row: Any) -> dict[str, Any]:
    return dict(row) if row is not None else {}


class Service:
    def __init__(self, store: Store):
        self.store = store
        # Set by CrossStationService when cross-station handover is configured.
        self.cross: Any = None

    # ------------------------------------------------------------------ helpers
    def _latest_evidence_seq(self, conn: Any) -> int:
        """Monotonic global audit sequence for evidence-bearing writes.

        Per-table arrival sequences use separate AUTOINCREMENT counters, so the
        global audit log is used to decide whether independent evidence arrived
        after a credential was frozen.
        """
        row = conn.execute(
            """
            SELECT COALESCE(MAX(seq), 0) AS seq FROM audit_log
            WHERE entity_type IN ('submeter_record', 'trailer_handover', 'permit',
                                  'energy_supply')
            """
        ).fetchone()
        return int(row["seq"])

    def _audit(
        self,
        conn: Any,
        entity_type: str,
        entity_id: str,
        action: str,
        payload: Mapping[str, Any],
        event_id: Optional[str] = None,
    ) -> None:
        conn.execute(
            """
            INSERT INTO audit_log(event_id, entity_type, entity_id, action, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (
                event_id or new_id("evt"),
                entity_type,
                entity_id,
                action,
                Store.json_dumps(dict(payload)),
                now_iso(),
            ),
        )

    @staticmethod
    def _digest(payload: Mapping[str, Any]) -> str:
        raw = Store.json_dumps(dict(payload)).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def _require_trailer(self, conn: Any, trailer_id: str) -> Any:
        row = conn.execute("SELECT * FROM trailers WHERE id=?", (trailer_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "trailer_not_found", f"trailer {trailer_id} does not exist")
        return row

    def _require_session(self, conn: Any, session_id: str) -> Any:
        row = conn.execute("SELECT * FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "session_not_found", f"session {session_id} does not exist")
        return row

    def _current_permit(self, conn: Any, session_id: str) -> Optional[Any]:
        return conn.execute(
            "SELECT * FROM permit_revisions WHERE session_id=? ORDER BY revision DESC LIMIT 1",
            (session_id,),
        ).fetchone()

    def _reserved_total(self, conn: Any, trailer_id: str) -> int:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(p.permit_kwh), 0) AS total
            FROM permit_revisions p
            JOIN sessions s ON s.id = p.session_id
            WHERE s.trailer_id = ?
              AND p.revision = (
                  SELECT MAX(revision) FROM permit_revisions WHERE session_id = p.session_id
              )
              AND p.state = 'reserved'
            """,
            (trailer_id,),
        ).fetchone()
        return int(row["total"])

    def _current_balance(self, conn: Any, trailer_id: str) -> int:
        supply = conn.execute(
            "SELECT COALESCE(SUM(delta_kwh), 0) AS total FROM energy_supplies WHERE trailer_id=?",
            (trailer_id,),
        ).fetchone()["total"]
        discharge = conn.execute(
            """
            SELECT COALESCE(SUM(end_reading - start_reading), 0) AS total
            FROM trailer_handovers
            WHERE trailer_id=? AND kind='interval' AND status='active'
            """,
            (trailer_id,),
        ).fetchone()["total"]
        return int(supply) - int(discharge)

    def _balance_at(self, conn: Any, trailer_id: str, moment: str) -> int:
        """Energy balance immediately before ``moment`` from known evidence."""
        moment_dt = parse_dt(moment)
        supplies = conn.execute(
            "SELECT delta_kwh, at FROM energy_supplies WHERE trailer_id=?",
            (trailer_id,),
        ).fetchall()
        supply = sum(int(r["delta_kwh"]) for r in supplies if parse_dt(r["at"]) <= moment_dt)
        handovers = conn.execute(
            """
            SELECT interval_end, end_reading, start_reading
            FROM trailer_handovers
            WHERE trailer_id=? AND kind='interval' AND status='active'
            """,
            (trailer_id,),
        ).fetchall()
        discharge = sum(
            int(h["end_reading"]) - int(h["start_reading"])
            for h in handovers
            if parse_dt(h["interval_end"]) <= moment_dt
        )
        return int(supply) - int(discharge)

    # ------------------------------------------------- cross-station custody/segments
    def _custody_row(self, conn: Any, trailer_id: str) -> Optional[Any]:
        return conn.execute(
            "SELECT * FROM trailer_custody WHERE trailer_id=?", (trailer_id,)
        ).fetchone()

    def _active_segment(self, conn: Any, trailer_id: str) -> Optional[str]:
        """The ledger segment that new local evidence belongs to.

        Returns ``None`` when cross-station custody is not configured, which
        keeps every legacy database behaving exactly as before.
        """
        if self.cross is None:
            return None
        custody = self._custody_row(conn, trailer_id)
        if custody is None:
            return None
        return custody["active_segment_id"]

    def _gate_local_commitment(self, conn: Any, trailer_id: str, action: str) -> None:
        """Block new local promises while a handover is open or the trailer is away."""
        if self.cross is None:
            return
        custody = self._custody_row(conn, trailer_id)
        if custody is None:
            return
        if custody["state"] == "handing_over":
            raise ServiceError(
                409, "trailer_handing_over",
                f"trailer {trailer_id} is pending cross-station handover; the trailer can "
                "either leave or stay performing, but no new power commitment is accepted",
            )
        if custody["state"] == "away":
            raise ServiceError(
                409, "trailer_at_other_station",
                f"trailer {trailer_id} is currently held by another station; {action} is refused",
            )

    def segment_balance(self, conn: Any, trailer_id: str) -> int:
        """Measured balance of the segment currently open at this station.

        Legacy stations without custody keep the original whole-ledger balance.
        A segment opened by an inbound handover starts from the signed handover
        balance; only supplies/discharges attributed to that segment move it, so
        later corrections of old-segment books cannot change the new segment.
        """
        if self.cross is None:
            return self._current_balance(conn, trailer_id)
        custody = self._custody_row(conn, trailer_id)
        if custody is None:
            return self._current_balance(conn, trailer_id)
        seg_id = custody["active_segment_id"]
        seg = conn.execute("SELECT * FROM ledger_segments WHERE id=?", (seg_id,)).fetchone()
        if seg is None or seg["started_via"] == "legacy":
            return self._current_balance(conn, trailer_id)
        opening = int(seg["opening_balance"])
        supplies = conn.execute(
            "SELECT COALESCE(SUM(delta_kwh),0) AS t FROM energy_supplies "
            "WHERE trailer_id=? AND segment_id=?",
            (trailer_id, seg_id),
        ).fetchone()["t"]
        discharge = conn.execute(
            "SELECT COALESCE(SUM(end_reading - start_reading),0) AS t FROM trailer_handovers "
            "WHERE trailer_id=? AND segment_id=? AND kind='interval' AND status='active'",
            (trailer_id, seg_id),
        ).fetchone()["t"]
        return opening + int(supplies) - int(discharge)

    def _balance_at_scoped(self, conn: Any, trailer_id: str, moment: str) -> int:
        seg_id = self._active_segment(conn, trailer_id)
        if seg_id is None:
            return self._balance_at(conn, trailer_id, moment)
        seg = conn.execute("SELECT * FROM ledger_segments WHERE id=?", (seg_id,)).fetchone()
        if seg is None or seg["started_via"] == "legacy":
            return self._balance_at(conn, trailer_id, moment)
        moment_dt = parse_dt(moment)
        opening = int(seg["opening_balance"])
        supplies = conn.execute(
            "SELECT delta_kwh, at FROM energy_supplies WHERE trailer_id=? AND segment_id=?",
            (trailer_id, seg_id),
        ).fetchall()
        supply = sum(int(r["delta_kwh"]) for r in supplies if parse_dt(r["at"]) <= moment_dt)
        handovers = conn.execute(
            """
            SELECT interval_end, end_reading, start_reading FROM trailer_handovers
            WHERE trailer_id=? AND segment_id=? AND kind='interval' AND status='active'
            """,
            (trailer_id, seg_id),
        ).fetchall()
        discharge = sum(
            int(h["end_reading"]) - int(h["start_reading"])
            for h in handovers if parse_dt(h["interval_end"]) <= moment_dt
        )
        return opening + supply - discharge

    # ------------------------------------------------------------- setup APIs
    def create_trailer(self, data: Mapping[str, Any]) -> dict[str, Any]:
        tid = data.get("id") or new_id("TRL")
        name = str(data.get("name") or tid)
        with self.store.tx() as conn:
            if conn.execute("SELECT 1 FROM trailers WHERE id=?", (tid,)).fetchone():
                raise ServiceError(409, "trailer_exists", f"trailer {tid} already exists")
            conn.execute(
                "INSERT INTO trailers(id,name,created_at) VALUES(?,?,?)",
                (tid, name, now_iso()),
            )
            self._audit(conn, "trailer", tid, "trailer.created", {"name": name}, data.get("event_id"))
            if self.cross is not None:
                self.cross.attach_new_trailer(conn, tid)
        return self.get_trailer(tid)

    def create_site(self, data: Mapping[str, Any]) -> dict[str, Any]:
        sid = data.get("id") or new_id("SITE")
        trailer_id = data["trailer_id"]
        with self.store.tx() as conn:
            self._require_trailer(conn, trailer_id)
            if conn.execute("SELECT 1 FROM sites WHERE id=?", (sid,)).fetchone():
                raise ServiceError(409, "site_exists", f"site {sid} already exists")
            conn.execute(
                "INSERT INTO sites(id,trailer_id,name,location,created_at) VALUES(?,?,?,?,?)",
                (sid, trailer_id, data.get("name", sid), data.get("location", ""), now_iso()),
            )
            self._audit(conn, "site", sid, "site.created", dict(data), data.get("event_id"))
        return as_dict(self.store.fetchone("SELECT * FROM sites WHERE id=?", (sid,)))

    def add_energy_supply(self, data: Mapping[str, Any]) -> dict[str, Any]:
        eid = data.get("id") or new_id("ENG")
        trailer_id = data["trailer_id"]
        delta = as_integer(data["delta_kwh"], "delta_kwh")
        if delta <= 0:
            raise ServiceError(422, "invalid_energy_supply", "delta_kwh must be positive")
        at = data.get("at") or now_iso()
        with self.store.tx() as conn:
            self._require_trailer(conn, trailer_id)
            self._gate_local_commitment(conn, trailer_id, "energy supply")
            segment_id = self._active_segment(conn, trailer_id)
            conn.execute(
                """
                INSERT INTO energy_supplies(id,trailer_id,delta_kwh,at,note,event_id,created_at,
                    segment_id)
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (eid, trailer_id, delta, at, data.get("note", ""), data.get("event_id"),
                 now_iso(), segment_id),
            )
            self._audit(conn, "energy_supply", eid, "energy.supply",
                        {**dict(data), "segment_id": segment_id}, data.get("event_id"))
        return as_dict(self.store.fetchone("SELECT * FROM energy_supplies WHERE id=?", (eid,)))

    def create_session(self, data: Mapping[str, Any]) -> dict[str, Any]:
        sid = data.get("id") or new_id("SES")
        trailer_id = data["trailer_id"]
        site_id = data.get("site_id")
        price = as_integer(data["unit_price"], "unit_price")
        if price < 0:
            raise ServiceError(422, "invalid_price", "unit_price must be non-negative")
        start = data["period_start"]
        end = data["period_end"]
        if parse_dt(end) <= parse_dt(start):
            raise ServiceError(422, "invalid_period", "period_end must be after period_start")
        permit = data.get("permit_kwh", data.get("permit"))
        if permit is not None:
            permit = as_integer(permit, "permit_kwh")
        with self.store.tx() as conn:
            self._require_trailer(conn, trailer_id)
            self._gate_local_commitment(conn, trailer_id, "session creation")
            segment_id = self._active_segment(conn, trailer_id)
            if site_id:
                site = conn.execute("SELECT * FROM sites WHERE id=?", (site_id,)).fetchone()
                if site is None or site["trailer_id"] != trailer_id:
                    raise ServiceError(422, "site_mismatch", "site does not belong to trailer")
            if conn.execute("SELECT 1 FROM sessions WHERE id=?", (sid,)).fetchone():
                raise ServiceError(409, "session_exists", f"session {sid} already exists")
            conn.execute(
                """
                INSERT INTO sessions(id,event_name,township,site_id,trailer_id,unit_price,
                                    period_start,period_end,status,created_at,updated_at,segment_id)
                VALUES(?,?,?,?,?,?,?,?, 'open', ?, ?, ?)
                """,
                (
                    sid, data["event_name"], data.get("township", ""), site_id, trailer_id, price,
                    start, end, now_iso(), now_iso(), segment_id,
                ),
            )
            self._audit(conn, "session", sid, "session.created",
                        {**dict(data), "segment_id": segment_id}, data.get("event_id"))
            if permit is not None:
                self._insert_permit(
                    conn, sid, int(permit), data.get("permit_reason", "initial power permit"),
                    data.get("permit_event_id"), data.get("permit_id"),
                )
        return self.get_session(sid)

    def _insert_permit(
        self,
        conn: Any,
        session_id: str,
        new_permit: int,
        reason: str,
        event_id: Optional[str] = None,
        permit_id: Optional[str] = None,
    ) -> dict[str, Any]:
        if new_permit < 0:
            raise ServiceError(422, "invalid_permit", "permit_kwh must be non-negative")
        if isinstance(new_permit, bool) or not isinstance(new_permit, int):
            raise ServiceError(422, "integer_required", "permit_kwh must be an integer")
        latest = self._current_permit(conn, session_id)
        revision = int(latest["revision"]) + 1 if latest else 1
        old_permit = int(latest["permit_kwh"]) if latest else 0

        if latest is None or latest["state"] == "reserved":
            new_state = "reserved"
        elif new_permit <= old_permit:
            # A lowering/correction of an already settled allocation is evidence,
            # not a new energy promise.
            new_state = "settled"
        else:
            new_state = "reserved"

        if new_state == "reserved":
            trailer_id = self._session_trailer(conn, session_id)
            self._gate_local_commitment(conn, trailer_id, "power permit")
            balance = self.segment_balance(conn, trailer_id)
            reserved_now = self._reserved_total(conn, trailer_id)
            if latest is not None and latest["state"] == "reserved":
                reserved_after = reserved_now - old_permit + new_permit
            else:
                reserved_after = reserved_now + new_permit
            if reserved_after > balance:
                raise ServiceError(
                    409,
                    "negative_energy_margin",
                    f"permit {new_permit} would make committed energy {reserved_after} "
                    f"exceed available balance {balance}; no new commitment accepted",
                )

        pid = permit_id or new_id("PRM")
        conn.execute(
            """
            INSERT INTO permit_revisions(id,session_id,permit_kwh,revision,state,reason,
                                          replaces_id,event_id,created_at)
            VALUES(?,?,?,?,?,?,?,?,?)
            """,
            (
                pid, session_id, new_permit, revision, new_state, reason,
                latest["id"] if latest else None, event_id, now_iso(),
            ),
        )
        if latest is not None and latest["state"] == "reserved":
            conn.execute("UPDATE permit_revisions SET state='superseded' WHERE id=?", (latest["id"],))
        self._audit(
            conn, "permit", pid, "permit.revised",
            {"session_id": session_id, "permit_kwh": new_permit, "revision": revision,
             "state": new_state, "replaces": latest["id"] if latest else None, "reason": reason},
            event_id,
        )
        return as_dict(conn.execute("SELECT * FROM permit_revisions WHERE id=?", (pid,)).fetchone())

    def _session_trailer(self, conn: Any, session_id: str) -> str:
        row = conn.execute("SELECT trailer_id FROM sessions WHERE id=?", (session_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "session_not_found", f"session {session_id} does not exist")
        return row["trailer_id"]

    def revise_permit(self, session_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        with self.store.tx() as conn:
            self._require_session(conn, session_id)
            permit = self._insert_permit(
                conn,
                session_id,
                as_integer(data["permit_kwh"], "permit_kwh"),
                str(data.get("reason", "permit revision")),
                data.get("event_id"),
                data.get("id"),
            )
        return {"permit": permit, "session": self.get_session(session_id)}

    # ------------------------------------------------------------- evidence
    def add_submeter_record(self, session_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        rid = data.get("id") or new_id("SUB")
        kind = str(data.get("kind", "reading"))
        if kind not in {"reading", "lost", "rollback", "supplement", "correction"}:
            raise ServiceError(422, "invalid_submeter_kind", f"unknown kind {kind}")
        effective_at = data.get("effective_at") or now_iso()
        recorded_at = data.get("recorded_at") or now_iso()
        fields = {
            "reading": data.get("reading"),
            "reading_min": data.get("reading_min"),
            "reading_max": data.get("reading_max"),
            "increment_min": data.get("increment_min"),
            "increment_max": data.get("increment_max"),
        }
        for key, value in fields.items():
            if value is not None:
                fields[key] = as_integer(value, key)
        with self.store.tx() as conn:
            self._require_session(conn, session_id)
            corrects_id = data.get("corrects_id")
            if corrects_id:
                old = conn.execute(
                    "SELECT id FROM submeter_records WHERE id=? AND session_id=?",
                    (corrects_id, session_id),
                ).fetchone()
                if old is None:
                    raise ServiceError(404, "submeter_record_not_found", corrects_id)
                conn.execute("UPDATE submeter_records SET status='superseded' WHERE id=?", (corrects_id,))
            conn.execute(
                """
                INSERT INTO submeter_records(id,session_id,kind,effective_at,recorded_at,reading,
                    reading_min,reading_max,increment_min,increment_max,status,corrects_id,note,
                    event_id,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,?, 'active', ?, ?, ?, ?)
                """,
                (
                    rid, session_id, kind, effective_at, recorded_at, fields["reading"],
                    fields["reading_min"], fields["reading_max"], fields["increment_min"],
                    fields["increment_max"], corrects_id, data.get("note", ""),
                    data.get("event_id"), now_iso(),
                ),
            )
            self._audit(
                conn, "submeter_record", rid, "submeter.recorded",
                {"session_id": session_id, "kind": kind, **fields, "corrects_id": corrects_id},
                data.get("event_id"),
            )
        return as_dict(self.store.fetchone("SELECT * FROM submeter_records WHERE id=?", (rid,)))

    def _normalize_handover(self, data: Mapping[str, Any], old: Optional[Any] = None) -> dict[str, Any]:
        kind = data.get("kind") or (old["kind"] if old else "interval")
        witnesses = data.get("witnesses")
        if isinstance(witnesses, list) and len(witnesses) == 2:
            w1, w2 = witnesses
        else:
            w1 = data.get("witness1") or (old["witness1"] if old else None)
            w2 = data.get("witness2") or (old["witness2"] if old else None)
        if not w1 or not w2 or str(w1).strip() == str(w2).strip():
            raise ServiceError(422, "witnesses_required", "two distinct confirmed witnesses are required")

        if kind == "meter_replacement":
            moment = data.get("at") or data.get("interval_start") or (
                old["interval_start"] if old else None
            )
            if not moment:
                raise ServiceError(422, "missing_replacement_time", "meter replacement requires at")
            values = {
                "kind": "meter_replacement",
                "interval_start": moment,
                "interval_end": moment,
                "meter_id": data.get("new_meter_id") or (old["new_meter_id"] if old else ""),
                "old_meter_id": data.get("old_meter_id") or (old["old_meter_id"] if old else None),
                "old_end_reading": data.get("old_end_reading", old["old_end_reading"] if old else None),
                "new_meter_id": data.get("new_meter_id") or (old["new_meter_id"] if old else None),
                "new_start_reading": data.get("new_start_reading", old["new_start_reading"] if old else None),
                "start_reading": None,
                "end_reading": None,
            }
            if values["old_end_reading"] is None or values["new_start_reading"] is None:
                raise ServiceError(
                    422, "meter_change_readings_required",
                    "meter replacement needs old_end_reading and new_start_reading",
                )
            values["old_end_reading"] = as_integer(values["old_end_reading"], "old_end_reading")
            values["new_start_reading"] = as_integer(values["new_start_reading"], "new_start_reading")
        else:
            values = {
                "kind": "interval",
                "interval_start": data.get("interval_start", old["interval_start"] if old else None),
                "interval_end": data.get("interval_end", old["interval_end"] if old else None),
                "meter_id": data.get("meter_id", old["meter_id"] if old else ""),
                "start_reading": data.get("start_reading", old["start_reading"] if old else None),
                "end_reading": data.get("end_reading", old["end_reading"] if old else None),
                "old_meter_id": None,
                "old_end_reading": None,
                "new_meter_id": None,
                "new_start_reading": None,
            }
            if not values["interval_start"] or not values["interval_end"]:
                raise ServiceError(422, "interval_required", "handover needs interval_start/end")
            if values["start_reading"] is None or values["end_reading"] is None:
                raise ServiceError(422, "readings_required", "handover needs integer start/end readings")
            values["start_reading"] = as_integer(values["start_reading"], "start_reading")
            values["end_reading"] = as_integer(values["end_reading"], "end_reading")
        values["witness1"] = str(w1).strip()
        values["witness2"] = str(w2).strip()
        values["reason"] = str(data.get("reason") or (old["reason"] if old else "") or "")
        return values

    def add_handover(self, trailer_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        hid = data.get("id") or new_id("HO")
        normalized = self._normalize_handover(data)
        with self.store.tx() as conn:
            self._require_trailer(conn, trailer_id)
            custody = self._custody_row(conn, trailer_id) if self.cross is not None else None
            if custody is not None and custody["state"] == "away":
                raise ServiceError(
                    409, "trailer_at_other_station",
                    f"trailer {trailer_id} is held by another station; meter evidence is refused",
                )
            if conn.execute("SELECT 1 FROM trailer_handovers WHERE id=?", (hid,)).fetchone():
                raise ServiceError(409, "handover_exists", f"handover {hid} already exists")
            segment_id = self._active_segment(conn, trailer_id)
            conn.execute(
                """
                INSERT INTO trailer_handovers(id,trailer_id,kind,meter_id,interval_start,interval_end,
                    start_reading,end_reading,old_meter_id,old_end_reading,new_meter_id,
                    new_start_reading,witness1,witness2,status,corrects_id,reason,event_id,
                    created_at,segment_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',NULL,?,?,?,?)
                """,
                (
                    hid, trailer_id, normalized["kind"], normalized["meter_id"],
                    normalized["interval_start"], normalized["interval_end"],
                    normalized["start_reading"], normalized["end_reading"],
                    normalized["old_meter_id"], normalized["old_end_reading"],
                    normalized["new_meter_id"], normalized["new_start_reading"],
                    normalized["witness1"], normalized["witness2"], normalized["reason"],
                    data.get("event_id"), now_iso(), segment_id,
                ),
            )
            self._audit(conn, "trailer_handover", hid, "trailer.handover_recorded",
                        {"trailer_id": trailer_id, **normalized, "segment_id": segment_id},
                        data.get("event_id"))
        return self.get_handover(hid)

    def correct_handover(self, handover_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        with self.store.tx() as conn:
            old = conn.execute("SELECT * FROM trailer_handovers WHERE id=?", (handover_id,)).fetchone()
            if old is None:
                raise ServiceError(404, "handover_not_found", handover_id)
            normalized = self._normalize_handover(data, old)
            new_handover_id = data.get("id") or new_id("HOC")
            conn.execute("UPDATE trailer_handovers SET status='superseded' WHERE id=?", (handover_id,))
            conn.execute(
                """
                INSERT INTO trailer_handovers(id,trailer_id,kind,meter_id,interval_start,interval_end,
                    start_reading,end_reading,old_meter_id,old_end_reading,new_meter_id,
                    new_start_reading,witness1,witness2,status,corrects_id,reason,event_id,
                    created_at,segment_id)
                VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,'active',?,?,?,?,?)
                """,
                (
                    new_handover_id, old["trailer_id"], normalized["kind"], normalized["meter_id"],
                    normalized["interval_start"], normalized["interval_end"],
                    normalized["start_reading"], normalized["end_reading"],
                    normalized["old_meter_id"], normalized["old_end_reading"],
                    normalized["new_meter_id"], normalized["new_start_reading"],
                    normalized["witness1"], normalized["witness2"], handover_id,
                    normalized["reason"], data.get("event_id"), now_iso(),
                    old["segment_id"] if "segment_id" in old.keys() else None,
                ),
            )
            self._audit(conn, "trailer_handover", new_handover_id, "trailer.handover_corrected",
                        {"corrects_id": handover_id, **normalized}, data.get("event_id"))
        return self.get_handover(new_handover_id)

    def get_handover(self, handover_id: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT * FROM trailer_handovers WHERE id=?", (handover_id,))
        if row is None:
            raise ServiceError(404, "handover_not_found", handover_id)
        return as_dict(row)

    # ------------------------------------------------------------- evaluation
    def evaluate(self, data: Mapping[str, Any]) -> dict[str, Any]:
        trailer_id = data["trailer_id"]
        start = data["period_start"]
        end = data["period_end"]
        session_ids = list(data.get("session_ids") or [])
        if not session_ids:
            raise ServiceError(422, "session_ids_required", "at least one session is required")
        if parse_dt(end) <= parse_dt(start):
            raise ServiceError(422, "invalid_period", "period_end must be after period_start")

        residual = data.get("residual") or [0, 0]
        if isinstance(residual, Mapping):
            residual = [residual.get("low", 0), residual.get("high", 0)]
        residual_range = (
            as_integer(residual[0], "residual_low"),
            as_integer(residual[1], "residual_high"),
        )

        evaluation_id = new_id("EVAL")
        with self.store.tx() as conn:
            self._require_trailer(conn, trailer_id)
            handover_rows = conn.execute(
                "SELECT * FROM trailer_handovers WHERE trailer_id=? ORDER BY arrival_seq",
                (trailer_id,),
            ).fetchall()
            total_analysis = compute_trailer_total([dict(h) for h in handover_rows], start, end)
            trailer_period_coverage = any(
                item.get("coverage") in {"full", "partial"} for item in total_analysis.items
            )

            available = data.get("available_kwh")
            if available is None:
                available = self._balance_at_scoped(conn, trailer_id, start)
            else:
                available = as_integer(available, "available_kwh")

            bounds: dict[str, tuple[int, int]] = {}
            contexts: list[dict[str, Any]] = []
            for sid in session_ids:
                session = self._require_session(conn, sid)
                record_rows = conn.execute(
                    "SELECT * FROM submeter_records WHERE session_id=? ORDER BY arrival_seq",
                    (sid,),
                ).fetchall()
                sub = derive_submeter_range([dict(r) for r in record_rows], start, end)
                permit = self._current_permit(conn, sid)
                permit_kwh = int(permit["permit_kwh"]) if permit else 0
                low = max(0, sub.low)
                high = min(sub.high if sub.high is not None else 10**18, permit_kwh)
                bounds[sid] = (low, high)
                has_active_submeter = any(r["status"] == "active" for r in record_rows)
                contexts.append(
                    {
                        "session": as_dict(session),
                        "permit": as_dict(permit),
                        "submeter": {
                            "low": sub.low,
                            "high": sub.high,
                            "basis": sub.basis,
                            "warnings": sub.warnings,
                            "valid": sub.valid,
                        },
                        "bounds": [low, high],
                        "actual_supply_evidence": has_active_submeter and trailer_period_coverage,
                    }
                )

            solved = solve_usage_ranges(
                session_ids,
                bounds,
                (total_analysis.low, total_analysis.high),
                residual=residual_range,
                available_kwh=available,
            )
            # A billable period needs a confirmed master-meter interval covering
            # it; otherwise q=0 from empty evidence is not an actual supply.
            closure_ok = bool(
                solved.feasible and total_analysis.valid and trailer_period_coverage
            )

            evidence_seq = self._latest_evidence_seq(conn)

            input_snapshot = {
                "trailer_id": trailer_id,
                "period_start": start,
                "period_end": end,
                "session_ids": session_ids,
                "available_kwh": available,
                "residual": list(residual_range),
                "bounds": {k: list(v) for k, v in bounds.items()},
                "total": {
                    "low": total_analysis.low,
                    "high": total_analysis.high,
                    "exact": total_analysis.exact,
                    "valid": total_analysis.valid,
                },
            }
            result_snapshot = {
                "solver": solved.to_dict(),
                "trailer": {
                    "low": total_analysis.low,
                    "high": total_analysis.high,
                    "exact": total_analysis.exact,
                    "items": total_analysis.items,
                    "replacements": total_analysis.replacements,
                    "warnings": total_analysis.warnings,
                    "anomalies": total_analysis.anomalies,
                    "valid": total_analysis.valid,
                },
                "sessions": [
                    {
                        "session_id": c["session"]["id"],
                        "event_name": c["session"]["event_name"],
                        "unit_price": c["session"]["unit_price"],
                        "bounds": c["bounds"],
                        "submeter": c["submeter"],
                        "actual_supply_evidence": c["actual_supply_evidence"],
                        "range": list(solved.ranges.get(c["session"]["id"], (None, None))),
                        "unique": c["session"]["id"] in solved.unique,
                    }
                    for c in contexts
                ],
            }
            conn.execute(
                """
                INSERT INTO evaluation_runs(id,trailer_id,period_start,period_end,session_ids_json,
                                            input_json,result_json,closure_ok,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (
                    evaluation_id, trailer_id, start, end, Store.json_dumps(session_ids),
                    Store.json_dumps(input_snapshot), Store.json_dumps(result_snapshot),
                    1 if closure_ok else 0, now_iso(),
                ),
            )

            credential_reports = self._apply_credentials(
                conn, evaluation_id, contexts, solved, closure_ok, evidence_seq
            )

            reconciliation = self._reconcile_conn(conn, trailer_id)
            report = {
                "evaluation_id": evaluation_id,
                "trailer_id": trailer_id,
                "period_start": start,
                "period_end": end,
                "closure_ok": closure_ok,
                "available_kwh": available,
                "residual_range": list(residual_range),
                "trailer_total": result_snapshot["trailer"],
                "solver": solved.to_dict(),
                "sessions": result_snapshot["sessions"],
                "credentials": credential_reports,
                "reconciliation": reconciliation,
                "evidence_seq": evidence_seq,
            }
            self._audit(
                conn, "evaluation", evaluation_id, "evaluation.completed",
                {"closure_ok": closure_ok, "unique": list(solved.unique),
                 "feasible": solved.feasible},
            )
        return report

    def _apply_credentials(
        self,
        conn: Any,
        evaluation_id: str,
        contexts: list[dict[str, Any]],
        solved: Any,
        closure_ok: bool,
        evidence_seq: int,
    ) -> list[dict[str, Any]]:
        reports: list[dict[str, Any]] = []
        for ctx in contexts:
            sid = ctx["session"]["id"]
            session = ctx["session"]
            cred_row = conn.execute(
                "SELECT * FROM credentials WHERE session_id=?", (sid,)
            ).fetchone()
            unique_q = solved.ranges[sid][0] if solved.feasible and sid in solved.unique else None

            if cred_row is None:
                if unique_q is not None and closure_ok and ctx.get("actual_supply_evidence"):
                    self._issue_credential(conn, evaluation_id, session, unique_q, solved, ctx)
            else:
                cred = dict(cred_row)
                status = cred["current_status"]
                if unique_q is None or not closure_ok:
                    if status in CONFIRMED_STATUSES:
                        new_status = "pending_review" if int(cred["paid_amount"]) > 0 else "frozen_unpaid"
                        conn.execute(
                            """
                            UPDATE credentials
                            SET current_status=?, frozen_at=?, freeze_seq=?, updated_at=?
                            WHERE id=?
                            """,
                            (new_status, now_iso(), evidence_seq, now_iso(), cred["id"]),
                        )
                        self._audit(
                            conn, "credential", cred["id"], "credential.uncertain",
                            {"session_id": sid, "new_status": new_status,
                             "evaluation_id": evaluation_id, "reason": solved.errors or "range not unique"},
                        )
                else:
                    q = int(unique_q)
                    if status in UNCERTAIN_STATUSES:
                        freeze_seq = cred.get("freeze_seq")
                        if freeze_seq is not None and evidence_seq <= int(freeze_seq):
                            # Same evidence cannot provide independent new proof.
                            reports.append(self.credential_dict(conn, cred["id"]))
                            continue
                        self._restore_credential(
                            conn, cred, evaluation_id, session, q,
                            "independent evidence restored a unique feasible usage",
                        )
                    elif q != int(cred["current_quantity"]):
                        self._restore_credential(
                            conn, cred, evaluation_id, session, q,
                            "new evidence produced a different unique usage; difference settlement",
                        )
                    elif status == "confirmed_unpaid" and int(cred["paid_amount"]) > 0:
                        conn.execute(
                            "UPDATE credentials SET current_status='paid', updated_at=? WHERE id=?",
                            (now_iso(), cred["id"]),
                        )
            cred_id_row = conn.execute(
                "SELECT id FROM credentials WHERE session_id=?", (sid,)
            ).fetchone()
            reports.append(
                self.credential_dict(conn, cred_id_row["id"]) if cred_id_row else {
                    "session_id": sid,
                    "credential": None,
                    "range": list(solved.ranges.get(sid, (None, None))),
                    "unique": unique_q is not None,
                }
            )
        return reports

    def _evidence_snapshot(self, evaluation_id: str, solved: Any, ctx: dict[str, Any], q: int) -> dict[str, Any]:
        return {
            "evaluation_id": evaluation_id,
            "quantity": q,
            "range": list(solved.ranges.get(ctx["session"]["id"], (q, q))),
            "solver": solved.to_dict(),
            "submeter": ctx["submeter"],
            "permit_kwh": ctx["permit"]["permit_kwh"] if ctx.get("permit") else None,
        }

    def _issue_credential(
        self, conn: Any, evaluation_id: str, session: Mapping[str, Any], q: int,
        solved: Any, ctx: dict[str, Any],
    ) -> str:
        cid = new_id("CRD")
        price = int(session["unit_price"])
        amount = q * price
        snapshot = self._evidence_snapshot(evaluation_id, solved, ctx, q)
        digest = self._digest(snapshot)
        ts = now_iso()
        conn.execute(
            """
            INSERT INTO credentials(id,session_id,current_version,current_status,current_quantity,
                                   current_amount,paid_amount,created_at,updated_at)
            VALUES(?,?,1,'confirmed_unpaid',?,?,0,?,?)
            """,
            (cid, session["id"], q, amount, ts, ts),
        )
        conn.execute(
            """
            INSERT INTO credential_versions(credential_id,version,quantity,unit_price,amount,status,
                reason,evaluation_id,snapshot_json,evidence_digest,delta_quantity,delta_amount,created_at)
            VALUES(?,1,?,?,?,'confirmed_unpaid','auto_confirmed_unique_range',?,?,?,0,0,?)
            """,
            (cid, q, price, amount, evaluation_id, Store.json_dumps(snapshot), digest, ts),
        )
        conn.execute(
            """
            UPDATE permit_revisions SET state='settled'
            WHERE id=(SELECT id FROM permit_revisions WHERE session_id=? ORDER BY revision DESC LIMIT 1)
            """,
            (session["id"],),
        )
        conn.execute("UPDATE sessions SET status='confirmed', updated_at=? WHERE id=?", (ts, session["id"]))
        self._audit(
            conn, "credential", cid, "credential.confirmed",
            {"session_id": session["id"], "quantity": q, "unit_price": price, "amount": amount,
             "evaluation_id": evaluation_id, "evidence_digest": digest},
        )
        return cid

    def _restore_credential(
        self, conn: Any, cred: Mapping[str, Any], evaluation_id: str,
        session: Mapping[str, Any], q: int, reason: str,
    ) -> None:
        cid = cred["id"]
        old_version_row = conn.execute(
            "SELECT * FROM credential_versions WHERE credential_id=? ORDER BY version DESC LIMIT 1",
            (cid,),
        ).fetchone()
        old_version = int(old_version_row["version"])
        new_version = old_version + 1
        price = int(old_version_row["unit_price"])
        amount = q * price
        old_q = int(old_version_row["quantity"])
        old_amount = int(old_version_row["amount"])
        dq = q - old_q
        da = amount - old_amount
        snapshot = {"evaluation_id": evaluation_id, "restored_quantity": q, "reason": reason,
                    "previous_version": old_version, "delta_quantity": dq, "delta_amount": da}
        digest = self._digest(snapshot)
        ts = now_iso()

        conn.execute(
            """
            INSERT INTO credential_versions(credential_id,version,quantity,unit_price,amount,status,
                reason,evaluation_id,snapshot_json,evidence_digest,delta_quantity,delta_amount,created_at)
            VALUES(?,?,?,?,?,'restored',?,?,?,?,?,?,?)
            """,
            (cid, new_version, q, price, amount, reason, evaluation_id,
             Store.json_dumps(snapshot), digest, dq, da, ts),
        )

        adj_id = new_id("ADJ")
        paid_amount = int(cred["paid_amount"])
        if paid_amount > 0:
            if da > 0:
                credential_status = "adjustment_due"
                adj_status = "open"
            elif da < 0:
                credential_status = "refund_pending"
                adj_status = "open"
            else:
                credential_status = "paid"
                adj_status = "no_difference"
            conn.execute(
                """
                INSERT INTO settlement_adjustments(id,credential_id,from_version,to_version,old_amount,
                    new_amount,delta_quantity,delta_amount,status,settlement_amount,note,event_id,created_at)
                VALUES(?,?,?,?,?,?,?,?,?,0,?,NULL,?)
                """,
                (adj_id, cid, old_version, new_version, old_amount, amount, dq, da,
                 adj_status, reason, ts),
            )
        else:
            # The unpaid old version is retained but replaced as the payable
            # current credential; the delta is the audited correction bridge.
            credential_status = "confirmed_unpaid"
            conn.execute(
                """
                INSERT INTO settlement_adjustments(id,credential_id,from_version,to_version,old_amount,
                    new_amount,delta_quantity,delta_amount,status,settlement_amount,note,event_id,created_at)
                VALUES(?,?,?,?,?,?,?,?, 'replaced_unpaid',0,?,NULL,?)
                """,
                (adj_id, cid, old_version, new_version, old_amount, amount, dq, da, reason, ts),
            )

        conn.execute(
            """
            UPDATE credentials SET current_version=?, current_status=?, current_quantity=?,
                                   current_amount=?, updated_at=? WHERE id=?
            """,
            (new_version, credential_status, q, amount, ts, cid),
        )
        conn.execute("UPDATE sessions SET status='confirmed', updated_at=? WHERE id=?",
                     (ts, session["id"]))
        self._audit(
            conn, "credential", cid, "credential.restored",
            {"session_id": session["id"], "from_version": old_version, "to_version": new_version,
             "old_quantity": old_q, "new_quantity": q, "delta_quantity": dq,
             "old_amount": old_amount, "new_amount": amount, "delta_amount": da,
             "credential_status": credential_status, "adjustment_id": adj_id,
             "evaluation_id": evaluation_id, "evidence_digest": digest},
        )

    # ------------------------------------------------------------- payments
    def record_payment(self, credential_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        with self.store.tx() as conn:
            cred = conn.execute("SELECT * FROM credentials WHERE id=?", (credential_id,)).fetchone()
            if cred is None:
                raise ServiceError(404, "credential_not_found", credential_id)
            if cred["current_status"] in UNCERTAIN_STATUSES:
                raise ServiceError(409, "credential_frozen", "the old account is frozen pending independent evidence")
            if cred["current_status"] == "adjustment_due":
                raise ServiceError(409, "use_adjustment_settlement", "settle the open difference adjustment")
            due = int(cred["current_amount"]) - int(cred["paid_amount"])
            amount = as_integer(data.get("amount", due), "amount")
            if amount <= 0 or amount > due:
                raise ServiceError(422, "invalid_payment_amount", f"payment must be between 1 and {due}")
            pid = data.get("id") or new_id("PAY")
            at = data.get("at") or now_iso()
            conn.execute(
                """
                INSERT INTO payments(id,credential_id,amount,method,at,note,event_id,created_at)
                VALUES(?,?,?,?,?,?,?,?)
                """,
                (pid, credential_id, amount, data.get("method", "cash"), at,
                 data.get("note", ""), data.get("event_id"), now_iso()),
            )
            paid = int(cred["paid_amount"]) + amount
            status = "paid" if paid >= int(cred["current_amount"]) else "confirmed_unpaid"
            conn.execute(
                "UPDATE credentials SET paid_amount=?, current_status=?, updated_at=? WHERE id=?",
                (paid, status, now_iso(), credential_id),
            )
            self._audit(conn, "payment", pid, "payment.recorded",
                        {"credential_id": credential_id, "amount": amount, "method": data.get("method", "cash")},
                        data.get("event_id"))
        return self.get_credential(credential_id)

    def settle_adjustment(self, adjustment_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        with self.store.tx() as conn:
            adj = conn.execute("SELECT * FROM settlement_adjustments WHERE id=?", (adjustment_id,)).fetchone()
            if adj is None:
                raise ServiceError(404, "adjustment_not_found", adjustment_id)
            if adj["status"] not in {"open"}:
                raise ServiceError(409, "adjustment_not_open", f"adjustment is {adj['status']}")
            delta = int(adj["delta_amount"])
            amount = as_integer(data.get("amount", abs(delta)), "amount")
            if amount != abs(delta) or amount <= 0:
                raise ServiceError(422, "invalid_adjustment_amount",
                                   f"difference settlement must equal {abs(delta)}")
            sid = data.get("id") or new_id("SET")
            at = data.get("at") or now_iso()
            direction = "payment" if delta > 0 else "refund"
            conn.execute(
                """
                INSERT INTO adjustment_settlements(id,adjustment_id,amount,direction,method,at,note,
                                                    event_id,created_at)
                VALUES(?,?,?,?,?,?,?,?,?)
                """,
                (sid, adjustment_id, amount, direction, data.get("method", "cash"), at,
                 data.get("note", ""), data.get("event_id"), now_iso()),
            )
            new_status = "settled" if delta > 0 else "refunded"
            conn.execute(
                "UPDATE settlement_adjustments SET status=?, settlement_amount=?, settled_at=? WHERE id=?",
                (new_status, amount, now_iso(), adjustment_id),
            )
            cred = conn.execute("SELECT * FROM credentials WHERE id=?", (adj["credential_id"],)).fetchone()
            if delta > 0:
                paid = int(cred["paid_amount"]) + amount
                status = "paid" if paid >= int(cred["current_amount"]) else "adjustment_due"
                conn.execute(
                    "UPDATE credentials SET paid_amount=?, current_status=?, updated_at=? WHERE id=?",
                    (paid, status, now_iso(), cred["id"]),
                )
            else:
                conn.execute(
                    "UPDATE credentials SET current_status='settled_with_refund', updated_at=? WHERE id=?",
                    (now_iso(), cred["id"]),
                )
            self._audit(conn, "adjustment", adjustment_id, "adjustment.settled",
                        {"amount": amount, "direction": direction}, data.get("event_id"))
        return self.get_adjustment(adjustment_id)

    # ------------------------------------------------------------- reads
    def get_trailer(self, trailer_id: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT * FROM trailers WHERE id=?", (trailer_id,))
        if row is None:
            raise ServiceError(404, "trailer_not_found", trailer_id)
        result = as_dict(row)
        result["sites"] = [as_dict(r) for r in self.store.fetchall(
            "SELECT * FROM sites WHERE trailer_id=? ORDER BY created_at", (trailer_id,))]
        result["energy"] = self._reconcile_trailer(trailer_id)
        return result

    def list_sessions(self, trailer_id: Optional[str] = None) -> list[dict[str, Any]]:
        if trailer_id:
            rows = self.store.fetchall("SELECT * FROM sessions WHERE trailer_id=? ORDER BY created_at", (trailer_id,))
        else:
            rows = self.store.fetchall("SELECT * FROM sessions ORDER BY created_at")
        return [self.get_session(r["id"]) for r in rows]

    def get_session(self, session_id: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT * FROM sessions WHERE id=?", (session_id,))
        if row is None:
            raise ServiceError(404, "session_not_found", session_id)
        result = as_dict(row)
        permit = self.store.fetchone(
            "SELECT * FROM permit_revisions WHERE session_id=? ORDER BY revision DESC LIMIT 1",
            (session_id,),
        )
        result["current_permit"] = as_dict(permit)
        result["permit_revisions"] = [as_dict(r) for r in self.store.fetchall(
            "SELECT * FROM permit_revisions WHERE session_id=? ORDER BY revision", (session_id,))]
        result["submeter_records"] = [as_dict(r) for r in self.store.fetchall(
            "SELECT * FROM submeter_records WHERE session_id=? ORDER BY arrival_seq", (session_id,))]
        cred = self.store.fetchone("SELECT id FROM credentials WHERE session_id=?", (session_id,))
        result["credential_id"] = cred["id"] if cred else None
        return result

    def credential_dict(self, conn: Any, credential_id: str) -> dict[str, Any]:
        cred = conn.execute("SELECT * FROM credentials WHERE id=?", (credential_id,)).fetchone()
        if cred is None:
            raise ServiceError(404, "credential_not_found", credential_id)
        return {
            **dict(cred),
            "versions": [dict(r) for r in conn.execute(
                "SELECT * FROM credential_versions WHERE credential_id=? ORDER BY version", (credential_id,))],
            "payments": [dict(r) for r in conn.execute(
                "SELECT * FROM payments WHERE credential_id=? ORDER BY created_at", (credential_id,))],
            "adjustments": [dict(r) for r in conn.execute(
                "SELECT * FROM settlement_adjustments WHERE credential_id=? ORDER BY created_at",
                (credential_id,))],
        }

    def get_credential(self, credential_id: str) -> dict[str, Any]:
        with self.store.tx() as conn:
            return self.credential_dict(conn, credential_id)

    def get_adjustment(self, adjustment_id: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT * FROM settlement_adjustments WHERE id=?", (adjustment_id,))
        if row is None:
            raise ServiceError(404, "adjustment_not_found", adjustment_id)
        result = as_dict(row)
        result["settlements"] = [as_dict(r) for r in self.store.fetchall(
            "SELECT * FROM adjustment_settlements WHERE adjustment_id=? ORDER BY created_at",
            (adjustment_id,))]
        return result

    def get_evaluation(self, evaluation_id: str) -> dict[str, Any]:
        row = self.store.fetchone("SELECT * FROM evaluation_runs WHERE id=?", (evaluation_id,))
        if row is None:
            raise ServiceError(404, "evaluation_not_found", evaluation_id)
        result = as_dict(row)
        for key in ("session_ids_json", "input_json", "result_json"):
            result[key.removesuffix("_json")] = json.loads(result.pop(key))
        return result

    def audit_timeline(self, entity_type: Optional[str] = None, entity_id: Optional[str] = None,
                       limit: int = 500) -> list[dict[str, Any]]:
        sql = "SELECT * FROM audit_log WHERE 1=1"
        params: list[Any] = []
        if entity_type:
            sql += " AND entity_type=?"
            params.append(entity_type)
        if entity_id:
            sql += " AND entity_id=?"
            params.append(entity_id)
        sql += " ORDER BY seq DESC LIMIT ?"
        params.append(limit)
        rows = self.store.fetchall(sql, tuple(params))
        import json
        result = []
        for r in reversed(rows):
            item = as_dict(r)
            item["payload"] = json.loads(item.pop("payload_json"))
            result.append(item)
        return result

    def _reconcile_trailer(self, trailer_id: str) -> dict[str, Any]:
        with self.store.tx() as conn:
            return self._reconcile_conn(conn, trailer_id)

    def _reconcile_conn(self, conn: Any, trailer_id: str) -> dict[str, Any]:
        trailer = self._require_trailer(conn, trailer_id)
        supplies = conn.execute(
            "SELECT * FROM energy_supplies WHERE trailer_id=? ORDER BY at", (trailer_id,)
        ).fetchall()
        handovers = conn.execute(
            "SELECT * FROM trailer_handovers WHERE trailer_id=? ORDER BY arrival_seq", (trailer_id,)
        ).fetchall()
        active_intervals = [h for h in handovers if h["kind"] == "interval" and h["status"] == "active"]
        meter_total = sum(int(h["end_reading"]) - int(h["start_reading"]) for h in active_intervals)
        supply_total = sum(int(s["delta_kwh"]) for s in supplies)
        balance = supply_total - meter_total
        # When the trailer runs inside an inbound ledger segment, the committable
        # balance starts from the signed handover balance and only this segment's
        # evidence moves it; old-segment corrections stay out of it.
        segment_balance = self.segment_balance(conn, trailer_id)
        reserved = self._reserved_total(conn, trailer_id)
        custody_view: Optional[dict[str, Any]] = None
        segments: list[dict[str, Any]] = []
        if self.cross is not None:
            custody_row = self._custody_row(conn, trailer_id)
            if custody_row is not None:
                custody_view = as_dict(custody_row)
            segments = [as_dict(r) for r in conn.execute(
                "SELECT * FROM ledger_segments WHERE trailer_id=? ORDER BY seq", (trailer_id,)
            ).fetchall()]

        sessions = conn.execute("SELECT * FROM sessions WHERE trailer_id=? ORDER BY created_at", (trailer_id,)).fetchall()
        credential_rows = conn.execute(
            """
            SELECT c.*, s.event_name, s.township, s.unit_price
            FROM credentials c JOIN sessions s ON s.id=c.session_id
            WHERE s.trailer_id=? ORDER BY c.created_at
            """,
            (trailer_id,),
        ).fetchall()
        credentials = [self.credential_dict(conn, c["id"]) for c in credential_rows]

        effective_statuses = {"confirmed_unpaid", "paid", "adjustment_due", "refund_pending",
                              "settled_with_refund"}
        attributed_qty = sum(
            int(c["current_quantity"])
            for c in credential_rows
            if c["current_status"] in effective_statuses and c["current_quantity"] is not None
        )
        uncertain_qty = sum(
            int(c["current_quantity"])
            for c in credential_rows
            if c["current_status"] in UNCERTAIN_STATUSES and c["current_quantity"] is not None
        )
        billed_amount = sum(int(c["current_amount"] or 0) for c in credential_rows if c["current_status"] in effective_statuses)
        paid_amount = sum(int(c["paid_amount"]) for c in credential_rows)
        open_adjustments = conn.execute(
            """
            SELECT a.* FROM settlement_adjustments a
            JOIN credentials c ON c.id=a.credential_id
            JOIN sessions s ON s.id=c.session_id
            WHERE s.trailer_id=? AND a.status='open'
            """,
            (trailer_id,),
        ).fetchall()
        anomalies = compute_trailer_total([dict(h) for h in handovers], "1900-01-01T00:00:00+00:00",
                                          "2999-12-31T23:59:59+00:00").anomalies

        physical_gap = meter_total - attributed_qty
        checks = {
            "master_meter_conservation": physical_gap == 0,
            "energy_balance_nonnegative": segment_balance >= 0,
            "commitment_margin_nonnegative": segment_balance - reserved >= 0,
            "no_open_adjustment": len(open_adjustments) == 0,
            "evidence_anomalies": not anomalies,
        }
        return {
            "trailer_id": trailer_id,
            "trailer_name": trailer["name"],
            "custody": custody_view,
            "ledger_segments": segments,
            "physical": {
                "active_handover_count": len(active_intervals),
                "replacement_count": sum(1 for h in handovers if h["kind"] == "meter_replacement"),
                "meter_total_kwh": meter_total,
                "evidence_total_kwh_including_superseded": sum(
                    int(h["end_reading"]) - int(h["start_reading"])
                    for h in handovers if h["kind"] == "interval"
                ),
                "anomalies": anomalies,
            },
            "energy_balance": {
                "supply_kwh": supply_total,
                "meter_discharge_kwh": meter_total,
                "available_balance_kwh": balance,
                "segment_balance_kwh": segment_balance,
                "reserved_permit_kwh": reserved,
                "free_to_commit_kwh": segment_balance - reserved,
            },
            "financial_attribution": {
                "session_count": len(sessions),
                "credential_count": len(credentials),
                "attributed_quantity_kwh": attributed_qty,
                "uncertain_quantity_kwh": uncertain_qty,
                "physical_gap_kwh": physical_gap,
                "current_billed_amount": billed_amount,
                "paid_amount": paid_amount,
                "open_adjustment_delta": sum(int(a["delta_amount"]) for a in open_adjustments),
            },
            "checks": checks,
            "all_checks_ok": all(checks.values()),
            "credentials": credentials,
        }
