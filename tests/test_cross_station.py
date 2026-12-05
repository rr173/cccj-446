"""Automated checks for cross-station trailer handover.

Two stations are exercised as independent in-process services with separate
SQLite databases; envelopes are carried between them in-memory exactly the way
staff would carry a signed document, so no network or central service is part
of the trust model.
"""

from __future__ import annotations

import copy
import json
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from battery_billing.cross_station import CrossStationService, sign_payload  # noqa: E402
from battery_billing.dispatch_service import DispatchService  # noqa: E402
from battery_billing.server import build_server  # noqa: E402
from battery_billing.service import Service, ServiceError  # noqa: E402
from battery_billing.storage import Store  # noqa: E402

KEY_A = "secret-east-west"
T08 = "2026-12-05T08:00:00+08:00"
T12 = "2026-12-05T12:00:00+08:00"
T14 = "2026-12-05T14:00:00+08:00"
T18 = "2026-12-05T18:00:00+08:00"


def make_station(tmp: Path, name: str, station_id: str, peers: dict[str, str]):
    store = Store(str(tmp / f"{name}.db"))
    billing = Service(store)
    DispatchService(store, billing)
    cross = CrossStationService(store, billing)
    cross.configure_station({"station_id": station_id, "signing_key": KEY_A})
    for peer_id, key in peers.items():
        cross.add_peer({"station_id": peer_id, "hmac_key": key})
    return store, billing, cross


class TwoStationFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="cross-test-")
        self.tmp_path = Path(self.tmp.name)
        self.storeA, self.svcA, self.crossA = make_station(
            self.tmp_path, "east", "EAST", {"WEST": KEY_A})
        self.storeB, self.svcB, self.crossB = make_station(
            self.tmp_path, "west", "WEST", {"EAST": KEY_A})

    def tearDown(self) -> None:
        self.storeA.close()
        self.storeB.close()
        self.tmp.cleanup()

    def _seed_trailer(self, supply: int = 200) -> None:
        self.svcA.create_trailer({"id": "TRL-1", "name": "1号拖车"})
        self.svcA.add_energy_supply(
            {"trailer_id": "TRL-1", "delta_kwh": supply, "at": T08})

    def _open_and_carry(self, doc_id: str = "XHO-1", remaining: int = 200,
                        reading: int = 0, handover_at: str = T12,
                        meter_id: str = "METER-1") -> dict:
        order = self.crossA.create_transfer({
            "doc_id": doc_id, "trailer_id": "TRL-1", "to_station": "WEST",
            "handover_at": handover_at, "remaining_kwh": remaining,
            "meter_id": meter_id, "meter_reading": reading,
            "witness1": "甲", "witness2": "乙",
        })
        self.crossA.mark_sent(doc_id, {})
        inbound = self.crossB.import_envelope(order["order_envelope"])
        self.assertEqual(inbound["state"], "received")
        return order


class TrustTests(TwoStationFixture):
    def test_untrusted_station_and_bad_signature_rejected(self) -> None:
        self._seed_trailer()
        order = self.crossA.create_transfer({
            "doc_id": "XHO-1", "trailer_id": "TRL-1", "to_station": "WEST",
            "handover_at": T12, "remaining_kwh": 200, "meter_id": "M",
            "meter_reading": 0, "witness1": "a", "witness2": "b"})
        env = order["order_envelope"]
        bad = copy.deepcopy(env)
        bad["sig"] = "0" * 64
        with self.assertRaises(ServiceError) as ctx:
            self.crossB.import_envelope(bad)
        self.assertEqual(ctx.exception.code, "bad_signature")
        # A third, unconfigured station is refused even with a well-formed sig.
        storeC = Store(str(self.tmp_path / "north.db"))
        svcC = Service(storeC)
        crossC = CrossStationService(storeC, svcC)
        crossC.configure_station({"station_id": "NORTH", "signing_key": KEY_A})
        with self.assertRaises(ServiceError) as ctx:
            crossC.import_envelope(env)
        self.assertEqual(ctx.exception.code, "untrusted_station")
        storeC.close()

    def test_wrong_recipient_rejected(self) -> None:
        self._seed_trailer()
        order = self.crossA.create_transfer({
            "doc_id": "XHO-1", "trailer_id": "TRL-1", "to_station": "WEST",
            "handover_at": T12, "remaining_kwh": 200, "meter_id": "M",
            "meter_reading": 0, "witness1": "a", "witness2": "b"})
        env = copy.deepcopy(order["order_envelope"])
        env["to_station"] = "NORTH"
        env["sig"] = sign_payload(env["payload"], KEY_A)
        with self.assertRaises(ServiceError) as ctx:
            self.crossB.import_envelope(env)
        self.assertEqual(ctx.exception.code, "envelope_wrong_recipient")


class GateTests(TwoStationFixture):
    def test_open_handover_blocks_every_new_commitment(self) -> None:
        self._seed_trailer()
        self.svcA.create_session({
            "id": "SES-1", "trailer_id": "TRL-1", "event_name": "集市",
            "unit_price": 10, "period_start": "2026-12-05T09:00:00+08:00",
            "period_end": "2026-12-05T10:00:00+08:00", "permit_kwh": 40})
        with self.assertRaises(ServiceError) as ctx:
            self._open_and_carry()
        self.assertEqual(ctx.exception.code, "outstanding_permit")
        # Lowering the permit to zero releases the reserved energy.
        self.svcA.revise_permit("SES-1", {"permit_kwh": 0})
        self._open_and_carry()
        custody = self.crossA.status()["trailer_custody"][0]
        self.assertEqual(custody["state"], "handing_over")
        for call, code in (
            (lambda: self.svcA.create_session({
                "id": "SES-2", "trailer_id": "TRL-1", "event_name": "x",
                "unit_price": 1, "period_start": "2026-12-05T13:00:00+08:00",
                "period_end": "2026-12-05T14:00:00+08:00", "permit_kwh": 1}),
             "trailer_handing_over"),
            (lambda: self.svcA.add_energy_supply(
                {"trailer_id": "TRL-1", "delta_kwh": 5, "at": T14}),
             "trailer_handing_over"),
            (lambda: self.svcA.revise_permit("SES-1", {"permit_kwh": 3}),
             "trailer_handing_over"),
        ):
            with self.assertRaises(ServiceError) as ctx:
                call()
            self.assertEqual(ctx.exception.code, code)

    def test_emergency_pool_blocks_handover_and_handover_blocks_pool(self) -> None:
        self._seed_trailer(supply=8)
        dispatchA = DispatchService(self.storeA, self.svcA)
        round_payload = {
            "id": "R1", "first_slot": 0, "last_slot": 3,
            "start_time": T08, "end_time": T14, "reveal_slot": 2,
            "locations": ["DEPOT", "EAST"],
            "lines": [{"id": "L1", "origin": "DEPOT", "destination": "EAST",
                       "distance_slots": 1}],
            "chargers": [],
            "scenarios": [{"id": "S1", "disabled_lines": []}],
            "pool": [{"trailer_id": "TRL-1", "start_location": "DEPOT",
                      "battery_cap": 10}],
        }
        dispatchA.create_round(round_payload)
        with self.assertRaises(ServiceError) as ctx:
            self.crossA.create_transfer({
                "doc_id": "XHO-1", "trailer_id": "TRL-1", "to_station": "WEST",
                "handover_at": T12, "remaining_kwh": 8, "meter_id": "M",
                "meter_reading": 0, "witness1": "a", "witness2": "b"})
        self.assertEqual(ctx.exception.code, "trailer_in_emergency_pool")
        # Release the pool, open the handover: entering another pool is refused.
        self.storeA.execute(
            "UPDATE dispatch_pool SET released_at=? WHERE round_id='R1'", (T12,))
        self.storeA.execute("UPDATE dispatch_rounds SET state='closed' WHERE id='R1'")
        self._open_and_carry(doc_id="XHO-1", remaining=8)
        with self.assertRaises(ServiceError) as ctx:
            dispatchA.create_round({**round_payload, "id": "R2"})
        self.assertEqual(ctx.exception.code, "trailer_handing_over")


class LifecycleTests(TwoStationFixture):
    def test_acceptance_receipt_closes_origin_and_opens_receiver_segment(self) -> None:
        self._seed_trailer()
        self._open_and_carry(remaining=200, reading=12)
        accepted = self.crossB.accept_inbound("XHO-1", {})
        self.assertEqual(accepted["state"], "accepted")
        # Re-accept is idempotent.
        self.assertEqual(self.crossB.accept_inbound("XHO-1", {})["state"], "accepted")
        origin = self.crossA.import_envelope(accepted["receipt_envelope"])
        self.assertEqual(origin["state"], "accepted")
        self.assertEqual(self.crossA.status()["trailer_custody"][0]["state"], "away")
        receiver_custody = self.crossB.status()["trailer_custody"][0]
        self.assertEqual(receiver_custody["state"], "local")
        segments = self.crossB.list_segments("TRL-1")
        self.assertEqual(len(segments), 1)
        seg = segments[0]
        self.assertEqual(seg["started_via"], "inbound_accept")
        self.assertEqual(seg["opening_balance"], 200)
        self.assertEqual(seg["opening_meter_id"], "METER-1")
        self.assertEqual(seg["opening_reading"], 12)
        # Re-delivering the same receipt at the origin changes nothing.
        again = self.crossA.import_envelope(accepted["receipt_envelope"])
        self.assertEqual(again["state"], "accepted")

    def test_rejection_is_the_only_rollback_evidence(self) -> None:
        self._seed_trailer()
        self._open_and_carry()
        # Timeout / missing receipt: the order stays pending, rollback refused.
        with self.assertRaises(ServiceError) as ctx:
            self.crossA.rollback_transfer("XHO-1", {})
        self.assertEqual(ctx.exception.code, "rollback_requires_rejection")
        self.assertEqual(self.crossA.get_handover("XHO-1")["state"], "received")
        rejected = self.crossB.reject_inbound("XHO-1", {"reason": "车位不足"})
        self.crossA.import_envelope(rejected["receipt_envelope"])
        self.assertEqual(self.crossA.get_handover("XHO-1")["state"], "rejected")
        rolled = self.crossA.rollback_transfer("XHO-1", {})
        self.assertEqual(rolled["state"], "returned")
        self.assertEqual(self.crossA.status()["trailer_custody"][0]["state"], "local")
        # After reclaiming, normal business resumes.
        self.svcA.add_energy_supply(
            {"trailer_id": "TRL-1", "delta_kwh": 10, "at": T14})

    def test_cancel_only_before_the_order_leaves(self) -> None:
        self._seed_trailer()
        order = self.crossA.create_transfer({
            "doc_id": "XHO-1", "trailer_id": "TRL-1", "to_station": "WEST",
            "handover_at": T12, "remaining_kwh": 200, "meter_id": "M",
            "meter_reading": 0, "witness1": "a", "witness2": "b"})
        cancelled = self.crossA.cancel_transfer("XHO-1", {"reason": "计划变更"})
        self.assertEqual(cancelled["state"], "cancelled")
        self.assertEqual(self.crossA.status()["trailer_custody"][0]["state"], "local")
        # Once carried out, cancellation is no longer possible.
        self._open_and_carry(doc_id="XHO-2")
        with self.assertRaises(ServiceError) as ctx:
            self.crossA.cancel_transfer("XHO-2", {})
        self.assertEqual(ctx.exception.code, "transfer_not_cancellable")

    def test_late_old_handover_cannot_revert_a_returned_trailer(self) -> None:
        self._seed_trailer()
        first = self._open_and_carry(doc_id="XHO-1", remaining=200, reading=10)
        acc1 = self.crossB.accept_inbound("XHO-1", {})
        self.crossA.import_envelope(acc1["receipt_envelope"])
        # Receiver runs a segment, then sends the trailer back.
        self.svcB.add_energy_supply(
            {"trailer_id": "TRL-1", "delta_kwh": 20, "at": "2026-12-05T13:00:00+08:00"})
        self.svcB.add_handover("TRL-1", {
            "id": "BH-1", "meter_id": "METER-1",
            "interval_start": "2026-12-05T13:00:00+08:00",
            "interval_end": "2026-12-05T14:00:00+08:00",
            "start_reading": 10, "end_reading": 25, "witness1": "w1", "witness2": "w2"})
        # 200 + 20 - 15 = 205.
        ret = self.crossB.create_transfer({
            "doc_id": "XHO-2", "trailer_id": "TRL-1", "to_station": "EAST",
            "handover_at": T18, "remaining_kwh": 205, "meter_id": "METER-1",
            "meter_reading": 25, "witness1": "r1", "witness2": "r2"})
        self.crossB.mark_sent("XHO-2", {})
        self.crossA.import_envelope(ret["order_envelope"])
        acc2 = self.crossA.accept_inbound("XHO-2", {})
        self.crossB.import_envelope(acc2["receipt_envelope"])
        # A newly forged document reusing an older sequence number is stale.
        forged = copy.deepcopy(first["order_envelope"])
        forged["payload"] = dict(first["order_envelope"]["payload"])
        forged["payload"]["doc_id"] = "XHO-LATE"
        forged["sig"] = sign_payload(forged["payload"], KEY_A)
        stale = self.crossB.import_envelope(forged)
        self.assertEqual(stale["state"], "stale")
        # Custody is untouched and the trailer stays back at EAST.
        self.assertEqual(self.crossA.status()["trailer_custody"][0]["state"], "local")
        self.assertEqual(
            self.crossA.status()["trailer_custody"][0]["active_segment_id"],
            self.crossA.list_segments("TRL-1")[-1]["id"])
        self.assertEqual(self.svcA.segment_balance(self.storeA, "TRL-1"), 205)


class SegmentLedgerTests(TwoStationFixture):
    def test_new_segment_balance_isolated_from_old_segment_correction(self) -> None:
        self._seed_trailer()
        # Pre-handover discharge 20 kWh: measured balance becomes 180.
        self.svcA.add_handover("TRL-1", {
            "id": "AH-OLD", "meter_id": "METER-1",
            "interval_start": "2026-12-05T09:00:00+08:00",
            "interval_end": "2026-12-05T10:00:00+08:00",
            "start_reading": 0, "end_reading": 20, "witness1": "o1", "witness2": "o2"})
        self._open_and_carry(remaining=180, reading=20)
        acc = self.crossB.accept_inbound("XHO-1", {})
        self.crossA.import_envelope(acc["receipt_envelope"])
        # Receiver's own supply and discharge move the new segment only.
        self.svcB.add_energy_supply(
            {"trailer_id": "TRL-1", "delta_kwh": 30, "at": "2026-12-05T13:00:00+08:00"})
        self.svcB.add_handover("TRL-1", {
            "id": "BH-1", "meter_id": "METER-1",
            "interval_start": "2026-12-05T13:00:00+08:00",
            "interval_end": "2026-12-05T14:00:00+08:00",
            "start_reading": 20, "end_reading": 50, "witness1": "w1", "witness2": "w2"})
        # 180 opening + 30 supply - 30 discharge = 180.
        self.assertEqual(self.svcB.segment_balance(self.storeB, "TRL-1"), 180)
        # An old-segment correction at the origin cannot change the new segment.
        # Origin is 'away': new evidence is refused, but correction of a
        # pre-handover row is still allowed via the correction path (it never
        # references the receiver segment).
        self.svcA.correct_handover("AH-OLD", {
            "meter_id": "METER-1",
            "interval_start": "2026-12-05T09:00:00+08:00",
            "interval_end": "2026-12-05T10:00:00+08:00",
            "start_reading": 0, "end_reading": 18, "witness1": "o1", "witness2": "o2"})
        self.assertEqual(self.svcB.segment_balance(self.storeB, "TRL-1"), 180)
        recon = self.svcB._reconcile_trailer("TRL-1")
        self.assertEqual(recon["energy_balance"]["segment_balance_kwh"], 180)
        self.assertTrue(recon["custody"] is not None)
        self.assertEqual(len(recon["ledger_segments"]), 1)

    def test_meter_interval_split_and_clip_continuity(self) -> None:
        self._seed_trailer()
        # An interval measured across the handover moment.
        cross = self.svcA.add_handover("TRL-1", {
            "id": "HO-CROSS", "meter_id": "METER-1",
            "interval_start": "2026-12-05T10:00:00+08:00",
            "interval_end": "2026-12-05T14:00:00+08:00",
            "start_reading": 0, "end_reading": 40, "witness1": "w1", "witness2": "w2"})
        self._open_and_carry(remaining=160, reading=20)
        split = self.crossA.split_meter_interval("TRL-1", {
            "doc_id": "XHO-1", "handover_id": "HO-CROSS"})
        left, right_env = split["left"], split["clip_envelope"]
        self.assertEqual(left["end_reading"], 20)
        self.assertEqual(left["end_reading"] - left["start_reading"], 20)
        self.assertEqual(
            right_env["payload"]["right_interval"]["start_reading"], 20)
        self.assertEqual(
            right_env["payload"]["right_interval"]["end_reading"]
            - right_env["payload"]["right_interval"]["start_reading"], 20)
        # Original is superseded; the two pieces conserve the total delta.
        self.assertEqual(self.svcA.get_handover("HO-CROSS")["status"], "superseded")
        acc = self.crossB.accept_inbound("XHO-1", {})
        self.crossA.import_envelope(acc["receipt_envelope"])
        # Clip before acceptance would fail; now it registers at the receiver.
        registered = self.crossB.import_envelope(right_env)
        self.assertEqual(registered["status"], "active")
        # Re-delivery is a duplicate, not a second insert.
        dup = self.crossB.import_envelope(right_env)
        self.assertTrue(dup.get("duplicate"))
        rows = self.storeB.fetchall(
            "SELECT COUNT(*) AS c FROM trailer_handovers WHERE id=?",
            (right_env["payload"]["right_interval"]["id"],))
        self.assertEqual(rows[0]["c"], 1)
        # A tampered clip (re-signed but breaking meter continuity) is refused
        # at intake because the same document id already exists with different
        # content; the original clip remains the unique durable record.
        tampered = copy.deepcopy(right_env)
        tampered["payload"] = dict(right_env["payload"])
        tampered["payload"]["right_interval"] = dict(right_env["payload"]["right_interval"])
        tampered["payload"]["right_interval"]["start_reading"] = 99
        tampered["sig"] = sign_payload(tampered["payload"], KEY_A)
        with self.assertRaises(ServiceError) as ctx:
            self.crossB.import_envelope(tampered)
        self.assertEqual(ctx.exception.code, "inbound_content_conflict")
        # The failed tamper wrote nothing beyond the rejection audit.
        self.assertEqual(
            self.storeB.fetchall(
                "SELECT COUNT(*) AS c FROM trailer_handovers WHERE id=?",
                (right_env["payload"]["right_interval"]["id"],))[0]["c"], 1)

    def test_split_refuses_when_moment_is_not_inside_interval(self) -> None:
        self._seed_trailer()
        self.svcA.add_handover("TRL-1", {
            "id": "HO-EARLY", "meter_id": "METER-1",
            "interval_start": "2026-12-05T08:30:00+08:00",
            "interval_end": "2026-12-05T09:30:00+08:00",
            "start_reading": 0, "end_reading": 5, "witness1": "w1", "witness2": "w2"})
        self._open_and_carry(remaining=195, reading=5)
        with self.assertRaises(ServiceError) as ctx:
            self.crossA.split_meter_interval("TRL-1", {
                "doc_id": "XHO-1", "handover_id": "HO-EARLY"})
        self.assertEqual(ctx.exception.code, "interval_not_crossing")


class HttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="cross-http-")
        base = Path(self.tmp.name)
        self.httpd = build_server(str(base / "station.db"), "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.service.store.close()
        self.httpd.server_close()
        self.thread.join(timeout=2)
        self.tmp.cleanup()

    def _call(self, method: str, path: str, payload=None):
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = Request(f"http://127.0.0.1:{self.port}{path}", data=data,
                      headers=headers, method=method)
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))

    def test_station_status_inbox_and_routing(self) -> None:
        status, body = self._call("POST", "/api/station/config", {
            "station_id": "EAST", "signing_key": "k"})
        self.assertEqual(status, 201)
        status, body = self._call("POST", "/api/station/peers", {
            "station_id": "WEST", "hmac_key": "k"})
        self.assertEqual(status, 201)
        self.assertEqual(body["station_id"], "EAST")
        status, _ = self._call("POST", "/api/trailers", {"id": "TRL-H"})
        self.assertEqual(status, 201)
        status, _ = self._call("POST", "/api/energy-supplies", {
            "trailer_id": "TRL-H", "delta_kwh": 10, "at": T08})
        self.assertEqual(status, 201)
        status, order = self._call("POST", "/api/cross/transfers", {
            "doc_id": "XHO-H", "trailer_id": "TRL-H", "to_station": "WEST",
            "handover_at": T12, "remaining_kwh": 10, "meter_id": "M",
            "meter_reading": 0, "witness1": "a", "witness2": "b"})
        self.assertEqual(status, 201, order)
        status, view = self._call("GET", "/api/cross/handovers/XHO-H")
        self.assertEqual(status, 200)
        self.assertEqual(view["waiting_on"], "staff_carry_to_receiver")
        status, segments = self._call("GET", "/api/cross/trailers/TRL-H/segments")
        self.assertEqual(status, 200)
        self.assertEqual(segments[0]["started_via"], "legacy")
        status, inbox = self._call("GET", "/api/cross/inbox")
        self.assertEqual(status, 200)
        self.assertEqual(inbox, [])
        status, status_body = self._call("GET", "/api/station/status")
        self.assertEqual(status, 200)
        self.assertEqual(status_body["pending_handovers"][0]["doc_id"], "XHO-H")
        self.assertEqual(status_body["trailer_custody"][0]["state"], "handing_over")
        # A handover carried to a station that does not trust the sender is rejected.
        other_tmp = tempfile.TemporaryDirectory(prefix="cross-http2-")
        try:
            other = build_server(str(Path(other_tmp.name) / "other.db"),
                                 "127.0.0.1", 0)
            port2 = other.server_address[1]
            threading.Thread(target=other.serve_forever, daemon=True).start()
            req = Request(f"http://127.0.0.1:{port2}/api/station/config",
                          data=json.dumps({"station_id": "NORTH", "signing_key": "k"}).encode(),
                          headers={"Content-Type": "application/json"}, method="POST")
            urlopen(req, timeout=10).read()
            status, err = self._post_raw(port2, "/api/cross/inbox",
                                         {"envelope": order["order_envelope"]})
            self.assertEqual(status, 403)
            self.assertEqual(err["error"]["code"], "untrusted_station")
            other.shutdown()
            other.service.store.close()
            other.server_close()
        finally:
            other_tmp.cleanup()

    def _post_raw(self, port: int, path: str, payload):
        req = Request(f"http://127.0.0.1:{port}{path}",
                      data=json.dumps(payload).encode("utf-8"),
                      headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urlopen(req, timeout=10) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))


class RestartTests(TwoStationFixture):
    def test_state_survives_process_restart(self) -> None:
        self._seed_trailer()
        self._open_and_carry(remaining=200, reading=7)
        acc = self.crossB.accept_inbound("XHO-1", {})
        # Simulate origin restart BEFORE the receipt is delivered: pending stays.
        del self.crossA
        storeA2 = Store(str(self.tmp_path / "east.db"))
        svcA2 = Service(storeA2)
        crossA2 = CrossStationService(storeA2, svcA2)
        self.assertEqual(crossA2.status()["station_id"], "EAST")
        pending = crossA2.status()["pending_handovers"]
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["state"], "received")
        # Still no new commitments while the outcome is unknown.
        with self.assertRaises(ServiceError) as ctx:
            svcA2.add_energy_supply(
                {"trailer_id": "TRL-1", "delta_kwh": 1, "at": T14})
        self.assertEqual(ctx.exception.code, "trailer_handing_over")
        # The durable acceptance receipt now arrives and finishes the handover.
        finished = crossA2.import_envelope(acc["receipt_envelope"])
        self.assertEqual(finished["state"], "accepted")
        self.assertEqual(crossA2.status()["trailer_custody"][0]["state"], "away")
        storeA2.close()


class ConcurrencyTests(TwoStationFixture):
    def test_concurrent_transfer_and_commitment_never_double_authorize(self) -> None:
        import threading
        self._seed_trailer()
        errors: list[str] = []
        barrier = threading.Barrier(8)

        def open_transfer() -> None:
            barrier.wait()
            try:
                self.crossA.create_transfer({
                    "doc_id": "XHO-C", "trailer_id": "TRL-1", "to_station": "WEST",
                    "handover_at": T12, "remaining_kwh": 200, "meter_id": "M",
                    "meter_reading": 0, "witness1": "a", "witness2": "b"})
            except ServiceError as exc:
                errors.append(f"transfer:{exc.code}")

        def add_supply() -> None:
            barrier.wait()
            try:
                self.svcA.add_energy_supply(
                    {"trailer_id": "TRL-1", "delta_kwh": 1, "at": T14})
            except ServiceError as exc:
                errors.append(f"supply:{exc.code}")

        threads = [threading.Thread(target=open_transfer)]
        threads += [threading.Thread(target=add_supply) for _ in range(7)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        docs = self.crossA.list_handovers("TRL-1")
        supplies = self.storeA.fetchall(
            "SELECT COUNT(*) AS c FROM energy_supplies WHERE trailer_id='TRL-1' AND at=?",
            (T14,))[0]["c"]
        custody_state = self.crossA.status()["trailer_custody"][0]["state"]

        if docs:
            # Outcome A: the handover transaction committed first.  Every later
            # supply lost to the gate; nothing was written and custody is gated.
            self.assertEqual(len(docs), 1)
            self.assertEqual(docs[0]["state"], "proposed")
            self.assertEqual(custody_state, "handing_over")
            self.assertEqual(supplies, 0)
            self.assertTrue(
                all(e == "supply:trailer_handing_over" for e in errors))
        else:
            # Outcome B: a supply committed first.  The transfer now sees a
            # changed measured balance and is refused, so no dangling handover
            # exists and the trailer stays locally usable to perform.
            self.assertEqual(custody_state, "local")
            self.assertGreaterEqual(supplies, 1)
            self.assertTrue(any(e.startswith("transfer:") for e in errors))
        # In neither outcome can a station both hold an open handover and have
        # accepted a new commitment on the same trailer.
        self.assertFalse(docs and supplies)


if __name__ == "__main__":
    unittest.main()
