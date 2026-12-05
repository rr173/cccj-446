"""Cross-station trailer handover.

Two neighboring stations run as fully independent processes with separate
SQLite databases.  Station identity and peer trust are configured in advance as
shared HMAC keys.  Transfer orders, accept/reject receipts and meter-clip
credentials are *signed envelopes* that staff can physically carry between
stations (outbox/inbox), so no central service and no direct network link is
required; a local relay may also POST envelopes between processes.

Reliability model
-----------------
* Every transfer order has a per-trailer monotonic ``seq`` and a globally
  unique ``doc_id``; every envelope is content-signed.
* Inbox imports are idempotent.  Re-delivered documents are recognized, an
  older sequence for a trailer already known at a higher sequence is rejected
  as ``stale`` without changing any state, so a late old handover can never
  pull a returned trailer back into an old state.
* The origin station stops all new commitments when an order is opened and
  only marks the handover finished after a *persistent signed acceptance
  receipt* exists.  Without that evidence the order stays pending forever;
  timeouts and missing replies never return or duplicate the trailer.
* A signed rejection receipt is the durable evidence that allows rollback;
  orders that have never left the station may simply be cancelled.
* On acceptance the receiver opens a fresh ledger segment seeded with the
  handover balance and meter position.  Old segments stay at the origin and
  their later corrections cannot touch the new segment's available energy.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from typing import Any, Mapping, Optional

from .service import Service, ServiceError, as_dict, as_integer, new_id
from .storage import Store
from .timeutil import now_iso, parse_dt

ENVELOPE_TYPES = {
    "transfer_order",
    "acceptance_receipt",
    "rejection_receipt",
    "meter_clip",
}

# Outbound document states.
OUTBOUND_OPEN_STATES = {"proposed", "received"}
TERMINAL_STATES = {"accepted", "rejected", "returned", "cancelled", "stale"}


def canonical(payload: Any) -> bytes:
    return Store.json_dumps(payload).encode("utf-8")


def sign_payload(payload: Mapping[str, Any], key: str) -> str:
    return hmac.new(key.encode("utf-8"), canonical(payload), hashlib.sha256).hexdigest()


class CrossStationService:
    def __init__(self, store: Store, billing: Service):
        self.store = store
        self.billing = billing
        billing.cross = self

    # ------------------------------------------------------------ identity
    @property
    def local_station_id(self) -> Optional[str]:
        row = self.store.fetchone(
            "SELECT value FROM station_config WHERE key='local_station_id'"
        )
        return row["value"] if row else None

    def configure_station(self, data: Mapping[str, Any]) -> dict[str, Any]:
        station_id = str(data["station_id"])
        name = str(data.get("name") or station_id)
        signing_key = str(data.get("signing_key") or "")
        if not signing_key:
            raise ServiceError(422, "signing_key_required",
                               "the local station needs an HMAC signing key shared with peers")
        with self.store.tx() as conn:
            existing = conn.execute(
                "SELECT value FROM station_config WHERE key='local_station_id'"
            ).fetchone()
            if existing is not None and existing["value"] != station_id:
                raise ServiceError(
                    409, "station_identity_conflict",
                    f"this database already belongs to station {existing['value']}",
                )
            conn.execute(
                "INSERT OR REPLACE INTO station_config(key,value) VALUES('local_station_id',?)",
                (station_id,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO station_config(key,value) VALUES('local_station_name',?)",
                (name,),
            )
            conn.execute(
                "INSERT OR REPLACE INTO station_config(key,value) VALUES('local_signing_key',?)",
                (signing_key,),
            )
            self._audit(conn, "station", station_id, "station.configured",
                        {"station_id": station_id, "name": name}, data.get("event_id"))
        return self.status()

    def add_peer(self, data: Mapping[str, Any]) -> dict[str, Any]:
        station_id = str(data["station_id"])
        local = self.local_station_id
        if local is None:
            raise ServiceError(409, "station_not_configured",
                               "configure the local station identity before adding peers")
        if station_id == local:
            raise ServiceError(422, "self_peer", "a station cannot be its own peer")
        key = str(data.get("hmac_key") or "")
        if not key:
            raise ServiceError(422, "hmac_key_required", "every peer needs a shared HMAC key")
        with self.store.tx() as conn:
            conn.execute(
                """
                INSERT INTO station_peers(station_id,name,hmac_key,created_at)
                VALUES(?,?,?,?)
                ON CONFLICT(station_id) DO UPDATE SET name=excluded.name, hmac_key=excluded.hmac_key
                """,
                (station_id, str(data.get("name") or station_id), key, now_iso()),
            )
            self._audit(conn, "station_peer", station_id, "peer.trusted",
                        {"station_id": station_id}, data.get("event_id"))
        return self.status()

    def _peer(self, conn: Any, station_id: str) -> Any:
        row = conn.execute(
            "SELECT * FROM station_peers WHERE station_id=?", (station_id,)
        ).fetchone()
        if row is None:
            raise ServiceError(403, "untrusted_station",
                               f"station {station_id} is not in the local trust list")
        return row

    def _require_local(self, conn: Any) -> str:
        local = self.local_station_id
        if local is None:
            raise ServiceError(409, "station_not_configured",
                               "configure the local station identity first")
        return local

    def _sign(self, conn: Any, envelope_type: str, from_station: str,
              to_station: str, payload: Mapping[str, Any]) -> dict[str, Any]:
        key = self._signing_key(conn, from_station)
        body = dict(payload)
        envelope = {
            "envelope_type": envelope_type,
            "from_station": from_station,
            "to_station": to_station,
            "alg": "HMAC-SHA256",
            "payload": body,
        }
        envelope["sig"] = sign_payload(body, key)
        return envelope

    def _signing_key(self, conn: Any, from_station: str) -> str:
        """Key used when *this* station signs as ``from_station``."""
        local = self._require_local(conn)
        if from_station != local:
            raise ServiceError(422, "signer_mismatch",
                               f"this station is {local}, cannot sign as {from_station}")
        cfg = conn.execute(
            "SELECT value FROM station_config WHERE key='local_signing_key'"
        ).fetchone()
        if cfg is not None:
            return cfg["value"]
        raise ServiceError(409, "signing_key_missing",
                           "configure a local signing key (shared with peers) first")

    def _verify(self, conn: Any, envelope: Mapping[str, Any]) -> dict[str, Any]:
        etype = str(envelope.get("envelope_type") or "")
        if etype not in ENVELOPE_TYPES:
            raise ServiceError(422, "unknown_envelope_type", etype)
        from_station = str(envelope.get("from_station") or "")
        peer = self._peer(conn, from_station)
        local = self._require_local(conn)
        if envelope.get("to_station") != local:
            raise ServiceError(
                422, "envelope_wrong_recipient",
                f"envelope is addressed to {envelope.get('to_station')}, not {local}",
            )
        payload = envelope.get("payload")
        if not isinstance(payload, dict):
            raise ServiceError(422, "envelope_payload_required", "payload must be an object")
        expected = sign_payload(payload, peer["hmac_key"])
        if not hmac.compare_digest(expected, str(envelope.get("sig") or "")):
            raise ServiceError(403, "bad_signature",
                               f"envelope from {from_station} failed signature verification")
        return dict(payload)

    # ------------------------------------------------------------ audit
    def _audit(self, conn: Any, entity_type: str, entity_id: str, action: str,
               payload: Mapping[str, Any], event_id: Optional[str] = None) -> None:
        conn.execute(
            """
            INSERT INTO audit_log(event_id, entity_type, entity_id, action, payload_json, created_at)
            VALUES(?, ?, ?, ?, ?, ?)
            """,
            (event_id or new_id("evt"), entity_type, entity_id, action,
             Store.json_dumps(dict(payload)), now_iso()),
        )

    # ------------------------------------------------------------ custody/segments
    def _custody(self, conn: Any, trailer_id: str) -> Optional[Any]:
        return conn.execute(
            "SELECT * FROM trailer_custody WHERE trailer_id=?", (trailer_id,)
        ).fetchone()

    def ensure_legacy_segment(self, conn: Any, trailer_id: str) -> str:
        """Attach (once) the legacy segment covering a station's existing books."""
        local = self._require_local(conn)
        row = conn.execute(
            "SELECT id FROM ledger_segments WHERE trailer_id=? AND station_id=? ORDER BY seq",
            (trailer_id, local),
        ).fetchall()
        if row:
            return row[0]["id"]
        trailer = conn.execute("SELECT created_at FROM trailers WHERE id=?", (trailer_id,)).fetchone()
        if trailer is None:
            raise ServiceError(404, "trailer_not_found", trailer_id)
        seg_id = f"SEG-{trailer_id}-LEGACY"
        conn.execute(
            """
            INSERT INTO ledger_segments(id,trailer_id,station_id,seq,started_via,opening_balance,
                opening_meter_id,opening_reading,started_at,closed_at,prior_segment_id,
                cross_handover_doc)
            VALUES(?,?,?,0,'legacy',NULL,NULL,NULL,?,NULL,NULL,NULL)
            """,
            (seg_id, trailer_id, local, trailer["created_at"]),
        )
        return seg_id

    def attach_new_trailer(self, conn: Any, trailer_id: str) -> None:
        """Create custody + legacy segment for a trailer registered at this station."""
        local = self.local_station_id
        if local is None:
            return
        if self._custody(conn, trailer_id) is not None:
            return
        seg_id = self.ensure_legacy_segment(conn, trailer_id)
        conn.execute(
            """
            INSERT INTO trailer_custody(trailer_id,state,home_station_id,current_station_id,
                active_segment_id,updated_at)
            VALUES(?, 'local', ?, ?, ?, ?)
            """,
            (trailer_id, local, local, seg_id, now_iso()),
        )

    def _open_inbound_segment(self, conn: Any, order: Mapping[str, Any]) -> str:
        local = self._require_local(conn)
        prev = conn.execute(
            "SELECT id FROM ledger_segments WHERE trailer_id=? AND station_id=? ORDER BY seq DESC LIMIT 1",
            (order["trailer_id"], local),
        ).fetchone()
        seq = 0
        if prev is not None:
            last = conn.execute(
                "SELECT MAX(seq) AS m FROM ledger_segments WHERE trailer_id=? AND station_id=?",
                (order["trailer_id"], local),
            ).fetchone()["m"]
            seq = int(last) + 1
        seg_id = new_id("SEG")
        conn.execute(
            """
            INSERT INTO ledger_segments(id,trailer_id,station_id,seq,started_via,opening_balance,
                opening_meter_id,opening_reading,started_at,closed_at,prior_segment_id,
                cross_handover_doc)
            VALUES(?,?,?,?,'inbound_accept',?,?,?,?,NULL,?,?)
            """,
            (seg_id, order["trailer_id"], local, seq, int(order["remaining_kwh"]),
             order["meter_id"], int(order["meter_reading"]), order["handover_at"],
             prev["id"] if prev else None, order["doc_id"]),
        )
        return seg_id

    def _next_seq(self, conn: Any, trailer_id: str) -> int:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM cross_handovers WHERE trailer_id=?",
            (trailer_id,),
        ).fetchone()
        return int(row["m"]) + 1

    # ------------------------------------------------------------ outbound order
    def create_transfer(self, data: Mapping[str, Any]) -> dict[str, Any]:
        local = self.local_station_id
        if local is None:
            raise ServiceError(409, "station_not_configured",
                               "configure the local station identity first")
        trailer_id = str(data["trailer_id"])
        to_station = str(data["to_station"])
        handover_at = str(data["handover_at"])
        parse_dt(handover_at)
        remaining = as_integer(data["remaining_kwh"], "remaining_kwh")
        if remaining < 0:
            raise ServiceError(422, "invalid_remaining", "remaining_kwh must be non-negative")
        meter_id = str(data["meter_id"])
        reading = as_integer(data["meter_reading"], "meter_reading")
        w1 = str(data.get("witness1") or "").strip()
        w2 = str(data.get("witness2") or "").strip()
        if not w1 or not w2 or w1 == w2:
            raise ServiceError(422, "witnesses_required",
                               "two distinct on-site witnesses must confirm the handover")
        doc_id = data.get("doc_id") or new_id("XHO")
        with self.store.tx() as conn:
            self._peer(conn, to_station)
            trailer = conn.execute("SELECT * FROM trailers WHERE id=?", (trailer_id,)).fetchone()
            if trailer is None:
                raise ServiceError(404, "trailer_not_found", trailer_id)
            custody = self._custody(conn, trailer_id)
            if custody is None:
                # Managed mode starts here: build the legacy view of existing books.
                self.attach_new_trailer(conn, trailer_id)
                custody = self._custody(conn, trailer_id)
            if custody["state"] != "local":
                raise ServiceError(
                    409, "trailer_not_committable",
                    f"trailer {trailer_id} custody is {custody['state']}; cannot open a transfer",
                )
            open_order = conn.execute(
                "SELECT doc_id FROM cross_handovers WHERE trailer_id=? AND state IN ('proposed','received')",
                (trailer_id,),
            ).fetchone()
            if open_order is not None:
                raise ServiceError(409, "handover_already_open",
                                   f"transfer {open_order['doc_id']} is still pending")
            # Business blockers: unreleased emergency pool entry or reserved permits.
            pooled = conn.execute(
                "SELECT round_id FROM dispatch_pool WHERE trailer_id=? AND released_at IS NULL",
                (trailer_id,),
            ).fetchone()
            if pooled is not None:
                raise ServiceError(409, "trailer_in_emergency_pool",
                                   f"trailer is still held by dispatch round {pooled['round_id']}")
            reserved = self.billing._reserved_total(conn, trailer_id)
            if reserved > 0:
                raise ServiceError(
                    409, "outstanding_permit",
                    f"trailer still commits {reserved} kWh of reserved permits; release them first",
                )
            measured = self.billing.segment_balance(conn, trailer_id)
            if measured != remaining:
                raise ServiceError(
                    422, "remaining_mismatch",
                    f"on-site remaining {remaining} does not match ledger balance {measured}",
                )
            seq = self._next_seq(conn, trailer_id)
            payload = {
                "doc_id": doc_id,
                "trailer_id": trailer_id,
                "seq": seq,
                "from_station": local,
                "to_station": to_station,
                "handover_at": handover_at,
                "remaining_kwh": remaining,
                "meter_id": meter_id,
                "meter_reading": reading,
                "witness1": w1,
                "witness2": w2,
                "commitments_stopped": True,
                "note": str(data.get("note") or ""),
                "created_at": now_iso(),
            }
            envelope = self._sign(conn, "transfer_order", local, to_station, payload)
            ts = now_iso()
            conn.execute(
                """
                INSERT INTO cross_handovers(doc_id,trailer_id,seq,direction,from_station,to_station,
                    handover_at,remaining_kwh,meter_id,meter_reading,witness1,witness2,state,
                    order_envelope_json,receipt_envelope_json,sent_at,expires_at,note,event_id,
                    created_at,updated_at)
                VALUES(?,?,?, 'outbound', ?,?,?,?,?,?,?,?, 'proposed', ?,NULL,NULL,?,?,?, ?,?)
                """,
                (doc_id, trailer_id, seq, local, to_station, handover_at, remaining, meter_id,
                 reading, w1, w2, Store.json_dumps(envelope), data.get("expires_at"),
                 payload["note"], data.get("event_id"), ts, ts),
            )
            conn.execute(
                "UPDATE trailer_custody SET state='handing_over', updated_at=? WHERE trailer_id=?",
                (ts, trailer_id),
            )
            self._audit(conn, "cross_handover", doc_id, "cross.transfer_proposed",
                        {"trailer_id": trailer_id, "to_station": to_station, "seq": seq},
                        data.get("event_id"))
        return self.get_handover(doc_id)

    def mark_sent(self, doc_id: str, data: Optional[Mapping[str, Any]] = None) -> dict[str, Any]:
        with self.store.tx() as conn:
            doc = self._require_doc(conn, doc_id)
            if doc["direction"] != "outbound":
                raise ServiceError(422, "not_an_outbound_order", doc_id)
            if doc["state"] == "proposed":
                conn.execute(
                    "UPDATE cross_handovers SET state='received', sent_at=?, updated_at=? WHERE doc_id=?",
                    (now_iso(), now_iso(), doc_id),
                )
                self._audit(conn, "cross_handover", doc_id, "cross.order_carried_out",
                            {"to_station": doc["to_station"]})
            elif doc["sent_at"] is None:
                conn.execute("UPDATE cross_handovers SET sent_at=? WHERE doc_id=?",
                             (now_iso(), doc_id))
        return self.get_handover(doc_id)

    def cancel_transfer(self, doc_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        with self.store.tx() as conn:
            doc = self._require_doc(conn, doc_id)
            if doc["state"] != "proposed" or doc["sent_at"] is not None:
                raise ServiceError(
                    409, "transfer_not_cancellable",
                    "only an order that has never left the station can be cancelled; a sent "
                    "order needs a signed rejection receipt and rollback",
                )
            ts = now_iso()
            conn.execute(
                "UPDATE cross_handovers SET state='cancelled', updated_at=? WHERE doc_id=?",
                (ts, doc_id),
            )
            conn.execute(
                "UPDATE trailer_custody SET state='local', updated_at=? WHERE trailer_id=?",
                (ts, doc["trailer_id"]),
            )
            self._audit(conn, "cross_handover", doc_id, "cross.transfer_cancelled",
                        {"reason": data.get("reason", "")}, data.get("event_id"))
        return self.get_handover(doc_id)

    def rollback_transfer(self, doc_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        """Return the trailer to local use after a durable signed rejection."""
        with self.store.tx() as conn:
            doc = self._require_doc(conn, doc_id)
            if doc["state"] not in {"rejected"}:
                raise ServiceError(
                    409, "rollback_requires_rejection",
                    f"document state is {doc['state']}; a persisted rejection receipt is the "
                    "only evidence that allows rollback (timeouts stay pending)",
                )
            receipt = json.loads(doc["receipt_envelope_json"])
            if receipt.get("envelope_type") != "rejection_receipt":
                raise ServiceError(409, "rollback_requires_rejection", "stored receipt is not a rejection")
            ts = now_iso()
            seg = conn.execute(
                "SELECT id FROM ledger_segments WHERE trailer_id=? AND station_id=? "
                "ORDER BY seq DESC LIMIT 1",
                (doc["trailer_id"], self._require_local(conn)),
            ).fetchone()
            conn.execute(
                "UPDATE cross_handovers SET state='returned', updated_at=? WHERE doc_id=?",
                (ts, doc_id),
            )
            conn.execute(
                """
                UPDATE trailer_custody SET state='local', active_segment_id=?, updated_at=?
                WHERE trailer_id=?
                """,
                (seg["id"] if seg else None, ts, doc["trailer_id"]),
            )
            conn.execute(
                "UPDATE ledger_segments SET closed_at=NULL, close_reason='' WHERE id=?",
                (seg["id"],),
            )
            self._audit(conn, "cross_handover", doc_id, "cross.transfer_rolled_back",
                        {"receipt_from": receipt.get("from_station")}, data.get("event_id"))
        return self.get_handover(doc_id)

    # ------------------------------------------------------------ inbox
    def import_envelope(self, envelope: Mapping[str, Any]) -> dict[str, Any]:
        """Generic staff-carried / relayed envelope intake (idempotent)."""
        # Verify first: untrusted or malformed envelopes are recorded but never applied.
        with self.store.tx() as conn:
            local = self._require_local(conn)
            etype = str(envelope.get("envelope_type") or "")
            from_station = str(envelope.get("from_station") or "")
            try:
                payload = self._verify(conn, envelope)
                verified = True
                error: Optional[ServiceError] = None
            except ServiceError as exc:
                verified = False
                error = exc
                payload = envelope.get("payload") if isinstance(envelope.get("payload"), dict) else {}
            doc_id = str(payload.get("doc_id") or new_id("ENV"))
            seen = conn.execute(
                "SELECT * FROM inbound_documents WHERE doc_id=? AND envelope_type=?",
                (doc_id, etype),
            ).fetchone()
            if seen is not None:
                if seen["content_hash"] != self._hash(envelope):
                    # Same document id but different bytes: a re-signed or
                    # tampered replay must never overwrite or bypass the first
                    # durably processed envelope.
                    raise ServiceError(
                        409, "inbound_content_conflict",
                        f"{etype} {doc_id} was already processed with different content",
                    )
                return self._inbox_result(conn, seen, duplicate=True)
            if not verified:
                disposition = "untrusted_station" if error.code == "untrusted_station" else "bad_signature"  # type: ignore[union-attr]
                conn.execute(
                    """
                    INSERT INTO inbound_documents(doc_id,envelope_type,from_station,content_hash,
                        disposition,detail,created_at)
                    VALUES(?,?,?,?,?,?,?)
                    """,
                    (doc_id, etype, from_station, self._hash(envelope), disposition,
                     error.message, now_iso()),  # type: ignore[union-attr]
                )
                self._audit(conn, "inbound_document", doc_id, "cross.inbound_rejected",
                            {"envelope_type": etype, "from_station": from_station,
                             "disposition": disposition})
                raise error  # type: ignore[misc]
            handler = {
                "transfer_order": self._import_order,
                "acceptance_receipt": self._import_acceptance,
                "rejection_receipt": self._import_rejection,
                "meter_clip": self._import_meter_clip,
            }[etype]
            result = handler(conn, envelope, payload)
            conn.execute(
                """
                INSERT INTO inbound_documents(doc_id,envelope_type,from_station,content_hash,
                    disposition,detail,created_at)
                VALUES(?,?,?,?, 'processed', ?,?)
                """,
                (doc_id, etype, from_station, self._hash(envelope),
                 Store.json_dumps({"result": result.get("state")}), now_iso()),
            )
            self._audit(conn, "inbound_document", doc_id, "cross.inbound_processed",
                        {"envelope_type": etype, "from_station": from_station,
                         "state": result.get("state")})
            return result

    def _inbox_result(self, conn: Any, row: Any, duplicate: bool) -> dict[str, Any]:
        result = as_dict(row)
        result["duplicate"] = duplicate
        if duplicate:
            doc = conn.execute(
                "SELECT doc_id, state FROM cross_handovers WHERE doc_id=?", (row["doc_id"],)
            ).fetchone()
            if doc is not None:
                result["current_state"] = doc["state"]
                result["state"] = doc["state"]
        return result

    @staticmethod
    def _hash(envelope: Mapping[str, Any]) -> str:
        return hashlib.sha256(canonical(envelope)).hexdigest()

    def _is_stale(self, conn: Any, trailer_id: str, seq: int, doc_id: str) -> bool:
        row = conn.execute(
            "SELECT COALESCE(MAX(seq), 0) AS m FROM cross_handovers WHERE trailer_id=?",
            (trailer_id,),
        ).fetchone()
        if int(row["m"]) >= seq:
            # Same document is a replay, not stale; callers handle duplicates first.
            existing = conn.execute(
                "SELECT doc_id FROM cross_handovers WHERE doc_id=?", (doc_id,)
            ).fetchone()
            return existing is None
        return False

    def _import_order(self, conn: Any, envelope: Mapping[str, Any],
                      payload: Mapping[str, Any]) -> dict[str, Any]:
        doc_id = str(payload["doc_id"])
        trailer_id = str(payload["trailer_id"])
        seq = as_integer(payload["seq"], "seq")
        existing = conn.execute(
            "SELECT * FROM cross_handovers WHERE doc_id=?", (doc_id,)
        ).fetchone()
        if existing is not None:
            return as_dict(existing)
        if self._is_stale(conn, trailer_id, seq, doc_id):
            ts = now_iso()
            conn.execute(
                """
                INSERT INTO cross_handovers(doc_id,trailer_id,seq,direction,from_station,to_station,
                    handover_at,remaining_kwh,meter_id,meter_reading,witness1,witness2,state,
                    order_envelope_json,receipt_envelope_json,sent_at,note,created_at,updated_at)
                VALUES(?,?,?, 'inbound', ?,?,?,?,?,?,?,?, 'stale', ?,NULL,?, '', ?,?)
                """,
                (doc_id, trailer_id, seq, payload["from_station"], payload["to_station"],
                 payload["handover_at"], int(payload["remaining_kwh"]), payload["meter_id"],
                 int(payload["meter_reading"]), payload["witness1"], payload["witness2"],
                 Store.json_dumps(envelope), ts, ts, ts),
            )
            self._audit(conn, "cross_handover", doc_id, "cross.inbound_stale",
                        {"trailer_id": trailer_id, "seq": seq})
            return self._doc_view(conn, self._require_doc(conn, doc_id))
        if not payload.get("commitments_stopped"):
            raise ServiceError(422, "commitments_not_stopped",
                               "the origin station must declare that new commitments stopped")
        ts = now_iso()
        conn.execute(
            """
            INSERT INTO cross_handovers(doc_id,trailer_id,seq,direction,from_station,to_station,
                handover_at,remaining_kwh,meter_id,meter_reading,witness1,witness2,state,
                order_envelope_json,receipt_envelope_json,sent_at,note,created_at,updated_at)
            VALUES(?,?,?, 'inbound', ?,?,?,?,?,?,?,?, 'received', ?,NULL,?, ?, ?,?)
            """,
            (doc_id, trailer_id, seq, payload["from_station"], payload["to_station"],
             payload["handover_at"], int(payload["remaining_kwh"]), payload["meter_id"],
             int(payload["meter_reading"]), payload["witness1"], payload["witness2"],
             Store.json_dumps(envelope), ts, str(payload.get("note") or ""), ts, ts),
        )
        self._audit(conn, "cross_handover", doc_id, "cross.order_received",
                    {"trailer_id": trailer_id, "from_station": payload["from_station"], "seq": seq})
        return self._doc_view(conn, self._require_doc(conn, doc_id))

    def accept_inbound(self, doc_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        with self.store.tx() as conn:
            local = self._require_local(conn)
            doc = self._require_doc(conn, doc_id)
            if doc["direction"] != "inbound":
                raise ServiceError(422, "not_an_inbound_order", doc_id)
            if doc["state"] == "accepted":
                return self._doc_view(conn, doc)  # idempotent re-accept
            if doc["state"] != "received":
                raise ServiceError(409, "order_not_acceptable",
                                   f"inbound order is {doc['state']}")
            custody = self._custody(conn, doc["trailer_id"])
            if custody is not None and custody["state"] not in {"away"}:
                raise ServiceError(
                    409, "trailer_already_local",
                    f"trailer custody at this station is {custody['state']}",
                )
            trailer = conn.execute(
                "SELECT id FROM trailers WHERE id=?", (doc["trailer_id"],)
            ).fetchone()
            created = trailer is None
            if created:
                conn.execute(
                    "INSERT INTO trailers(id,name,created_at) VALUES(?,?,?)",
                    (doc["trailer_id"], f"接车 {doc['trailer_id']}", now_iso()),
                )
            seg_id = self._open_inbound_segment(conn, doc)
            ts = now_iso()
            conn.execute(
                "UPDATE cross_handovers SET state='accepted', updated_at=? WHERE doc_id=?",
                (ts, doc_id),
            )
            home = doc["from_station"] if created or custody is None else custody["home_station_id"]
            conn.execute(
                """
                INSERT INTO trailer_custody(trailer_id,state,home_station_id,current_station_id,
                    active_segment_id,updated_at)
                VALUES(?, 'local', ?, ?, ?, ?)
                ON CONFLICT(trailer_id) DO UPDATE SET state='local',
                    current_station_id=excluded.current_station_id,
                    active_segment_id=excluded.active_segment_id, updated_at=excluded.updated_at
                """,
                (doc["trailer_id"], home, local, seg_id, ts),
            )
            receipt_payload = {
                "doc_id": doc_id,
                "trailer_id": doc["trailer_id"],
                "seq": int(doc["seq"]),
                "decision": "accepted",
                "from_station": local,
                "to_station": doc["from_station"],
                "accepted_at": ts,
                "segment_id": seg_id,
                "note": str(data.get("note") or ""),
            }
            receipt = self._sign(conn, "acceptance_receipt", local, doc["from_station"],
                                 receipt_payload)
            conn.execute(
                "UPDATE cross_handovers SET receipt_envelope_json=? WHERE doc_id=?",
                (Store.json_dumps(receipt), doc_id),
            )
            self._audit(conn, "cross_handover", doc_id, "cross.inbound_accepted",
                        {"trailer_id": doc["trailer_id"], "segment_id": seg_id,
                         "home_station": home}, data.get("event_id"))
        return self.get_handover(doc_id)

    def reject_inbound(self, doc_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        with self.store.tx() as conn:
            local = self._require_local(conn)
            doc = self._require_doc(conn, doc_id)
            if doc["direction"] != "inbound":
                raise ServiceError(422, "not_an_inbound_order", doc_id)
            if doc["state"] == "rejected":
                return self._doc_view(conn, doc)  # idempotent
            if doc["state"] != "received":
                raise ServiceError(409, "order_not_rejectable",
                                   f"inbound order is {doc['state']}")
            ts = now_iso()
            reason = str(data.get("reason") or "rejected by receiving station")
            conn.execute(
                "UPDATE cross_handovers SET state='rejected', updated_at=? WHERE doc_id=?",
                (ts, doc_id),
            )
            receipt_payload = {
                "doc_id": doc_id,
                "trailer_id": doc["trailer_id"],
                "seq": int(doc["seq"]),
                "decision": "rejected",
                "from_station": local,
                "to_station": doc["from_station"],
                "rejected_at": ts,
                "reason": reason,
            }
            receipt = self._sign(conn, "rejection_receipt", local, doc["from_station"],
                                 receipt_payload)
            conn.execute(
                "UPDATE cross_handovers SET receipt_envelope_json=? WHERE doc_id=?",
                (Store.json_dumps(receipt), doc_id),
            )
            self._audit(conn, "cross_handover", doc_id, "cross.inbound_relayed",
                        {"reason": reason}, data.get("event_id"))
        return self.get_handover(doc_id)

    def _import_acceptance(self, conn: Any, envelope: Mapping[str, Any],
                           payload: Mapping[str, Any]) -> dict[str, Any]:
        doc = self._require_doc(conn, str(payload["doc_id"]))
        if doc["direction"] != "outbound":
            raise ServiceError(422, "receipt_for_foreign_document", payload["doc_id"])
        if payload.get("decision") != "accepted":
            raise ServiceError(422, "receipt_decision_mismatch", "expected accepted")
        if doc["state"] == "accepted":
            return self._doc_view(conn, self._require_doc(conn, doc["doc_id"]))  # idempotent replay
        if doc["state"] not in OUTBOUND_OPEN_STATES:
            raise ServiceError(409, "receipt_state_conflict",
                               f"document is {doc['state']}")
        ts = now_iso()
        conn.execute(
            """
            UPDATE cross_handovers SET state='accepted', receipt_envelope_json=?, updated_at=?
            WHERE doc_id=?
            """,
            (Store.json_dumps(envelope), ts, doc["doc_id"]),
        )
        conn.execute(
            "UPDATE trailer_custody SET state='away', active_segment_id=NULL, updated_at=? "
            "WHERE trailer_id=?",
            (ts, doc["trailer_id"]),
        )
        conn.execute(
            "UPDATE ledger_segments SET closed_at=?, close_reason='cross_station_handover' "
            "WHERE id=(SELECT id FROM ledger_segments WHERE trailer_id=? AND station_id=? "
            "ORDER BY seq DESC LIMIT 1)",
            (doc["handover_at"], doc["trailer_id"], doc["from_station"]),
        )
        self._audit(conn, "cross_handover", doc["doc_id"], "cross.acceptance_recorded",
                    {"receiver": payload["from_station"], "segment_id": payload.get("segment_id")})
        return self._doc_view(conn, self._require_doc(conn, doc["doc_id"]))

    def _import_rejection(self, conn: Any, envelope: Mapping[str, Any],
                          payload: Mapping[str, Any]) -> dict[str, Any]:
        doc = self._require_doc(conn, str(payload["doc_id"]))
        if doc["direction"] != "outbound":
            raise ServiceError(422, "receipt_for_foreign_document", payload["doc_id"])
        if payload.get("decision") != "rejected":
            raise ServiceError(422, "receipt_decision_mismatch", "expected rejected")
        if doc["state"] in {"rejected", "returned"}:
            return self._doc_view(conn, self._require_doc(conn, doc["doc_id"]))  # idempotent replay
        if doc["state"] not in OUTBOUND_OPEN_STATES:
            raise ServiceError(409, "receipt_state_conflict",
                               f"document is {doc['state']}")
        conn.execute(
            """
            UPDATE cross_handovers SET state='rejected', receipt_envelope_json=?, updated_at=?
            WHERE doc_id=?
            """,
            (Store.json_dumps(envelope), now_iso(), doc["doc_id"]),
        )
        # Custody stays 'handing_over' until an explicit rollback: the durable
        # rejection is now on record, but staff must still reclaim the trailer.
        self._audit(conn, "cross_handover", doc["doc_id"], "cross.rejection_recorded",
                    {"receiver": payload["from_station"], "reason": payload.get("reason")})
        return self._doc_view(conn, self._require_doc(conn, doc["doc_id"]))

    # ------------------------------------------------------------ meter split
    def split_meter_interval(self, trailer_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        """Split a master-meter interval crossing the handover moment.

        The joint reading at ``handover_at`` splits the confirmed interval into
        a left piece (origin segment) and a right piece.  The right piece is
        emitted as a signed ``meter_clip`` credential for the receiver; the
        handover reading itself creates no discharge on either side.
        """
        handover_id = str(data["handover_id"])
        with self.store.tx() as conn:
            local = self._require_local(conn)
            doc_id = str(data["doc_id"])
            doc = self._require_doc(conn, doc_id)
            if doc["trailer_id"] != trailer_id or doc["direction"] != "outbound":
                raise ServiceError(422, "handover_doc_mismatch", doc_id)
            if doc["state"] not in OUTBOUND_OPEN_STATES | {"accepted"}:
                raise ServiceError(409, "split_not_allowed",
                                   f"document is {doc['state']}")
            original = conn.execute(
                "SELECT * FROM trailer_handovers WHERE id=?", (handover_id,)
            ).fetchone()
            if original is None:
                raise ServiceError(404, "handover_not_found", handover_id)
            if original["kind"] != "interval" or original["status"] != "active":
                raise ServiceError(422, "handover_not_splittable", handover_id)
            if original["meter_id"] != doc["meter_id"]:
                raise ServiceError(422, "meter_mismatch",
                                   "interval meter does not match the handover meter")
            moment = parse_dt(doc["handover_at"])
            hs, he = parse_dt(original["interval_start"]), parse_dt(original["interval_end"])
            if not (hs < moment < he):
                raise ServiceError(422, "interval_not_crossing",
                                   "the handover moment must lie strictly inside the interval")
            split_reading = as_integer(data.get("split_reading", doc["meter_reading"]),
                                       "split_reading")
            if split_reading != int(doc["meter_reading"]):
                raise ServiceError(
                    422, "split_reading_mismatch",
                    "the split reading must equal the joint handover meter reading",
                )
            start_reading, end_reading = int(original["start_reading"]), int(original["end_reading"])
            if not (start_reading <= split_reading <= end_reading):
                raise ServiceError(422, "split_reading_out_of_range",
                                   f"need {start_reading} <= split <= {end_reading}")
            # The left piece always belongs to this station's last segment for
            # the trailer, even when acceptance already closed it (late split).
            last_seg = conn.execute(
                "SELECT id FROM ledger_segments WHERE trailer_id=? AND station_id=? "
                "ORDER BY seq DESC LIMIT 1",
                (trailer_id, local),
            ).fetchone()
            segment_id = last_seg["id"] if last_seg is not None else None
            ts = now_iso()
            left_id = new_id("HO-L")
            right_id = new_id("HO-R")
            conn.execute("UPDATE trailer_handovers SET status='superseded' WHERE id=?",
                         (handover_id,))
            left = {
                "id": left_id, "kind": "interval", "meter_id": original["meter_id"],
                "interval_start": original["interval_start"], "interval_end": doc["handover_at"],
                "start_reading": start_reading, "end_reading": split_reading,
                "witness1": original["witness1"], "witness2": original["witness2"],
                "segment_id": segment_id, "status": "active",
            }
            right = {
                "id": right_id, "kind": "interval", "meter_id": original["meter_id"],
                "interval_start": doc["handover_at"], "interval_end": original["interval_end"],
                "start_reading": split_reading, "end_reading": end_reading,
                "witness1": original["witness1"], "witness2": original["witness2"],
                "segment_id": None, "status": "awaiting_peer",
            }
            for piece in (left, right):
                conn.execute(
                    """
                    INSERT INTO trailer_handovers(id,trailer_id,kind,meter_id,interval_start,
                        interval_end,start_reading,end_reading,witness1,witness2,status,
                        corrects_id,reason,event_id,created_at,segment_id)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,NULL,?,NULL,?,?)
                    """,
                    (piece["id"], trailer_id, piece["kind"], piece["meter_id"],
                     piece["interval_start"], piece["interval_end"], piece["start_reading"],
                     piece["end_reading"], piece["witness1"], piece["witness2"], piece["status"],
                     f"split from {handover_id} for {doc_id}", ts, piece["segment_id"]),
                )
            clip_payload = {
                "doc_id": doc_id,
                "trailer_id": trailer_id,
                "seq": int(doc["seq"]),
                "from_station": local,
                "to_station": doc["to_station"],
                "right_interval": {
                    "id": right_id,
                    "meter_id": right["meter_id"],
                    "interval_start": right["interval_start"],
                    "interval_end": right["interval_end"],
                    "start_reading": right["start_reading"],
                    "end_reading": right["end_reading"],
                    "witness1": right["witness1"],
                    "witness2": right["witness2"],
                },
                "left_interval_id": left_id,
                "split_at": doc["handover_at"],
                "created_at": ts,
            }
            envelope = self._sign(conn, "meter_clip", local, doc["to_station"], clip_payload)
            self._audit(conn, "trailer_handover", handover_id, "cross.meter_interval_split",
                        {"doc_id": doc_id, "left": left_id, "right": right_id,
                         "split_reading": split_reading}, data.get("event_id"))
            return {
                "doc_id": doc_id,
                "left": self.billing.get_handover(left_id),
                "right_pending_id": right_id,
                "clip_envelope": envelope,
            }

    def _import_meter_clip(self, conn: Any, envelope: Mapping[str, Any],
                          payload: Mapping[str, Any]) -> dict[str, Any]:
        doc = self._require_doc(conn, str(payload["doc_id"]))
        if doc["state"] != "accepted":
            raise ServiceError(409, "clip_before_acceptance",
                               "the transfer order must be accepted before its meter clip lands")
        right = payload["right_interval"]
        custody = self._custody(conn, doc["trailer_id"])
        if custody is None or custody["active_segment_id"] is None:
            raise ServiceError(409, "no_active_segment", "accept the handover before importing clips")
        existing = conn.execute(
            "SELECT id FROM trailer_handovers WHERE id=?", (right["id"],)
        ).fetchone()
        if existing is not None:
            return as_dict(existing)
        # Meter continuity: the clip must continue exactly at the handover
        # meter position recorded when this segment opened.
        if right["meter_id"] != doc["meter_id"] or \
                int(right["start_reading"]) != int(doc["meter_reading"]):
            raise ServiceError(422, "clip_meter_discontinuity",
                               "the right interval must start at the handover meter position")
        ts = now_iso()
        conn.execute(
            """
            INSERT INTO trailer_handovers(id,trailer_id,kind,meter_id,interval_start,interval_end,
                start_reading,end_reading,witness1,witness2,status,corrects_id,reason,event_id,
                created_at,segment_id)
            VALUES(?,?, 'interval', ?,?,?,?,?,?,?, 'active', NULL, ?, NULL, ?, ?)
            """,
            (right["id"], doc["trailer_id"], right["meter_id"], right["interval_start"],
             right["interval_end"], int(right["start_reading"]), int(right["end_reading"]),
             right["witness1"], right["witness2"],
             f"cross-station meter clip from {payload['from_station']} ({payload['doc_id']})",
             ts, custody["active_segment_id"]),
        )
        self._audit(conn, "trailer_handover", right["id"], "cross.clip_registered",
                    {"doc_id": payload["doc_id"], "segment_id": custody["active_segment_id"]})
        return as_dict(conn.execute(
            "SELECT * FROM trailer_handovers WHERE id=?", (right["id"],)).fetchone())

    # ------------------------------------------------------------ reads
    def _require_doc(self, conn: Any, doc_id: str) -> Any:
        row = conn.execute("SELECT * FROM cross_handovers WHERE doc_id=?", (doc_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "cross_handover_not_found", doc_id)
        return row

    def get_handover(self, doc_id: str) -> dict[str, Any]:
        with self.store.tx() as conn:
            return self._doc_view(conn, self._require_doc(conn, doc_id))

    def _doc_view(self, conn: Any, row: Any) -> dict[str, Any]:
        view = as_dict(row)
        view["order_envelope"] = json.loads(view.pop("order_envelope_json"))
        if view.get("receipt_envelope_json"):
            view["receipt_envelope"] = json.loads(view.pop("receipt_envelope_json"))
        else:
            view.pop("receipt_envelope_json", None)
            view["receipt_envelope"] = None
        view["waiting_on"] = self._waiting_on(view)
        return view

    @staticmethod
    def _waiting_on(view: Mapping[str, Any]) -> str:
        state = view["state"]
        if state in TERMINAL_STATES:
            return "none"
        if view["direction"] == "outbound":
            if state == "proposed":
                return "staff_carry_to_receiver"
            return "receiver_decision_or_receipt"
        return "local_accept_or_reject"

    def list_handovers(self, trailer_id: Optional[str] = None) -> list[dict[str, Any]]:
        sql = "SELECT doc_id FROM cross_handovers"
        params: tuple[Any, ...] = ()
        if trailer_id:
            sql += " WHERE trailer_id=?"
            params = (trailer_id,)
        sql += " ORDER BY created_at"
        rows = self.store.fetchall(sql, params)
        return [self.get_handover(r["doc_id"]) for r in rows]

    def list_segments(self, trailer_id: str) -> list[dict[str, Any]]:
        rows = self.store.fetchall(
            "SELECT * FROM ledger_segments WHERE trailer_id=? ORDER BY seq", (trailer_id,)
        )
        return [as_dict(r) for r in rows]

    def list_inbox(self) -> list[dict[str, Any]]:
        return [as_dict(r) for r in self.store.fetchall(
            "SELECT * FROM inbound_documents ORDER BY created_at")]

    def outbox(self, doc_id: Optional[str] = None) -> list[dict[str, Any]]:
        """Signed envelopes waiting to be physically carried / relayed to peers."""
        if doc_id is not None:
            doc = self.get_handover(doc_id)
            items = [doc["order_envelope"]]
            if doc["receipt_envelope"] is not None and doc["direction"] == "inbound":
                items.append(doc["receipt_envelope"])
            return items
        result: list[dict[str, Any]] = []
        for doc in self.list_handovers():
            result.append(doc["order_envelope"])
            if doc["direction"] == "inbound" and doc["receipt_envelope"] is not None \
                    and doc["state"] in {"accepted", "rejected"}:
                result.append(doc["receipt_envelope"])
        return result

    def status(self) -> dict[str, Any]:
        local = self.local_station_id
        peers = [{"station_id": r["station_id"], "name": r["name"]}
                 for r in self.store.fetchall(
                     "SELECT station_id,name FROM station_peers ORDER BY station_id")]
        custody_rows = self.store.fetchall(
            "SELECT * FROM trailer_custody ORDER BY updated_at")
        custody = []
        for row in custody_rows:
            item = as_dict(row)
            item["can_run_local_business"] = row["state"] == "local"
            item["can_accept_inbound"] = row["state"] == "away"
            custody.append(item)
        pending = [
            {
                "doc_id": d["doc_id"],
                "trailer_id": d["trailer_id"],
                "direction": d["direction"],
                "state": d["state"],
                "waiting_on": self._waiting_on(as_dict(d)),
                "peer": d["to_station"] if d["direction"] == "outbound" else d["from_station"],
            }
            for d in self.store.fetchall(
                "SELECT * FROM cross_handovers WHERE state NOT IN "
                "('accepted','returned','cancelled','stale') ORDER BY created_at"
            )
        ]
        name_row = self.store.fetchone(
            "SELECT value FROM station_config WHERE key='local_station_name'")
        return {
            "station_id": local,
            "station_name": name_row["value"] if (local and name_row) else None,
            "trusted_peers": peers,
            "trailer_custody": custody,
            "pending_handovers": pending,
            "can_accept_new_orders": local is not None,
        }
