"""Automated checks for emergency dispatch rounds and scenario planning."""

from __future__ import annotations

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

from battery_billing import dispatch as eng  # noqa: E402
from battery_billing.server import build_server  # noqa: E402
from battery_billing.service import Service, ServiceError  # noqa: E402
from battery_billing.dispatch_service import DispatchService  # noqa: E402
from battery_billing.storage import Store  # noqa: E402

T08 = "2026-12-05T08:00:00+08:00"
T15 = "2026-12-05T15:00:00+08:00"


def base_lines() -> list[dict]:
    return [
        {"id": "L-DE", "origin": "DEPOT", "destination": "EAST", "distance_slots": 2},
        {"id": "L-DW", "origin": "DEPOT", "destination": "WEST", "distance_slots": 2},
        {"id": "L-WE", "origin": "WEST", "destination": "EAST", "distance_slots": 2},
        {"id": "L-ED", "origin": "EAST", "destination": "DEPOT", "distance_slots": 1},
    ]


class EngineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.lines = [
            eng.Line(x["id"], x["origin"], x["destination"], x["distance_slots"])
            for x in base_lines()
        ]
        self.chargers = [eng.Charger("C1", "DEPOT", 3)]
        self.scenarios = [
            eng.Scenario("S1", frozenset({"L-DW", "L-WE"})),
            eng.Scenario("S2", frozenset({"L-DE"})),
        ]
        self.trailers = {"T1": ("DEPOT", 10, 10)}

    def test_each_scenario_gets_a_plan(self) -> None:
        orders = [eng.Order("REQ-E", "EAST", 2, 4, 1, 5)]
        out = eng.solve_all_scenarios(self.lines, self.chargers, self.scenarios,
                                      2, orders, self.trailers, 5)
        self.assertIsNotNone(out["S1"].plan)
        self.assertIsNotNone(out["S2"].plan)
        # S2 must leave before the reveal via the still-open direct line.
        self.assertTrue(all(int(a["at"]) < 2 for a in out["S2"].plan
                            if a["type"] == eng.ACTION_TOW))

    def test_closure_blocks_departure_at_reveal_but_in_transit_arrives(self) -> None:
        long_line = [eng.Line("L-DE", "DEPOT", "EAST", 3)]
        scenario = eng.Scenario("S2", frozenset({"L-DE"}))
        orders = [eng.Order("REQ-E", "EAST", 4, 5, 1, 5)]
        out = eng.solve_scenario(long_line, self.chargers, scenario, 2, orders,
                                 {"T1": ("DEPOT", 4, 10)}, 5)
        self.assertIsNotNone(out.plan)
        tow = next(a for a in out.plan if a["type"] == eng.ACTION_TOW)
        self.assertLess(int(tow["at"]), 2)  # departed before the reveal
        final = eng.replay({"T1": ("DEPOT", 4, 10)}, out.plan, long_line,
                           self.chargers, 5)["final"]["T1"]
        self.assertEqual(final["location"], "EAST")
        self.assertEqual(final["battery"], 2)  # 4 + 3 charge - 5 service

    def test_charger_one_trailer_per_slot(self) -> None:
        trailers = {"T1": ("DEPOT", 2, 10), "T2": ("DEPOT", 2, 10)}
        orders = [
            eng.Order("R1", "DEPOT", 0, 0, 1, 3),
            eng.Order("R2", "DEPOT", 0, 0, 1, 3),
        ]
        scenario = eng.Scenario("S1", frozenset())
        out = eng.solve_scenario(self.lines, self.chargers, scenario, 2, orders,
                                 trailers, 5)
        # Not enough energy and a single charger: infeasible to serve both at slot 0.
        self.assertIsNone(out.plan)

    def test_service_deducts_full_energy_up_front(self) -> None:
        orders = [eng.Order("R1", "DEPOT", 0, 0, 2, 4)]
        scenario = eng.Scenario("S1", frozenset())
        out = eng.solve_scenario([], [], scenario, 2, orders,
                                 {"T1": ("DEPOT", 4, 10)}, 3)
        self.assertIsNotNone(out.plan)
        final = eng.replay({"T1": ("DEPOT", 4, 10)}, out.plan, [], [], 3)["final"]["T1"]
        self.assertEqual(final["battery"], 0)


class DispatchServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="dispatch-test-")
        self.store = Store(str(Path(self.tmp.name) / "dispatch.db"))
        self.billing = Service(self.store)
        self.dispatch = DispatchService(self.store, self.billing)
        self.billing.create_trailer({"id": "T1", "name": "拖车1"})
        self.billing.add_energy_supply(
            {"trailer_id": "T1", "delta_kwh": 10, "at": T08})

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def _round(self, **overrides) -> dict:
        payload = {
            "id": "R1", "first_slot": 0, "last_slot": 5,
            "start_time": T08, "end_time": T15, "reveal_slot": 2,
            "locations": ["DEPOT", "EAST", "WEST"],
            "lines": base_lines(),
            "chargers": [{"id": "C1", "location": "DEPOT", "charge_per_slot": 3}],
            "scenarios": [
                {"id": "S1", "disabled_lines": ["L-DW", "L-WE"]},
                {"id": "S2", "disabled_lines": ["L-DE"]},
            ],
            "pool": [{"trailer_id": "T1", "start_location": "DEPOT", "battery_cap": 10}],
        }
        payload.update(overrides)
        return self.dispatch.create_round(payload)

    def test_pool_uses_measured_balance_and_rejects_old_permits(self) -> None:
        self.billing.create_session({
            "id": "SES-OLD", "event_name": "old", "trailer_id": "T1", "unit_price": 1,
            "period_start": T08, "period_end": T15, "permit_kwh": 4,
        })
        with self.assertRaises(ServiceError) as ctx:
            self._round()
        self.assertEqual(ctx.exception.code, "outstanding_permit")
        self.billing.revise_permit("SES-OLD", {"permit_kwh": 0, "reason": "release"})
        view = self._round()
        self.assertEqual(view["pool"][0]["opening_balance"], 10)

    def test_infeasible_reservation_is_rejected_but_kept(self) -> None:
        self._round()
        # In S2 the direct DEPOT->EAST line is closed at the reveal and the
        # DEPOT->WEST->EAST detour cannot finish within a tight slot-1 window.
        reject_payload = {
            "id": "REQ-X", "location": "EAST", "earliest_slot": 0, "latest_slot": 1,
            "duration_slots": 1, "energy_kwh": 5, "event_id": "EVT-REJ",
        }
        with self.assertRaises(ServiceError) as ctx:
            self.dispatch.add_request("R1", reject_payload)
        self.assertEqual(ctx.exception.code, "reservation_infeasible")
        stored = self.dispatch.get_round("R1")
        self.assertEqual(stored["requests"][0]["status"], "rejected")

        # Replaying the same event id with identical content returns the
        # original stored result instead of raising or inserting again.
        replayed = self.dispatch.add_request("R1", reject_payload)
        self.assertFalse(replayed["accepted"])
        self.assertEqual(replayed["request_id"], "REQ-X")
        rows = self.store.fetchall(
            "SELECT id FROM dispatch_requests WHERE id='REQ-X'")
        self.assertEqual(len(rows), 1)

    def test_feasible_reservation_returns_common_prefix_and_plans(self) -> None:
        self._round()
        result = self.dispatch.add_request("R1", {
            "id": "REQ-E", "location": "EAST", "earliest_slot": 2, "latest_slot": 4,
            "duration_slots": 1, "energy_kwh": 5,
        })
        self.assertTrue(result["accepted"])
        plans = result["feasibility"]["scenario_plans"]
        self.assertEqual(set(plans), {"S1", "S2"})
        for plan in plans.values():
            self.assertTrue(any(a["type"] == eng.ACTION_SERVE for a in plan))

    def test_commands_must_keep_every_scenario_feasible(self) -> None:
        self._round()
        self.dispatch.add_request("R1", {
            "id": "REQ-E", "location": "EAST", "earliest_slot": 2, "latest_slot": 4,
            "duration_slots": 1, "energy_kwh": 5,
        })
        # Driving west at slot 0 cannot preserve the EAST reservation in S1.
        with self.assertRaises(ServiceError) as ctx:
            self.dispatch.issue_commands("R1", {"slot": 0, "actions": [
                {"trailer_id": "T1", "type": "tow", "line_id": "L-DW"}]})
        self.assertEqual(ctx.exception.code, "commands_break_reservations")
        # Waiting is safe and advances the cursor.
        ok = self.dispatch.issue_commands("R1", {"slot": 0, "actions": []})
        self.assertEqual(ok["idle_trailers"], ["T1"])

    def test_reveal_requires_registration_then_only_realized_scenario_matters(self) -> None:
        self._round()
        self.dispatch.add_request("R1", {
            "id": "REQ-E", "location": "EAST", "earliest_slot": 2, "latest_slot": 4,
            "duration_slots": 1, "energy_kwh": 5,
        })
        self.dispatch.issue_commands("R1", {"slot": 0, "actions": []})
        self.dispatch.issue_commands("R1", {"slot": 1, "actions": []})
        with self.assertRaises(ServiceError) as ctx:
            self.dispatch.issue_commands("R1", {"slot": 2, "actions": [
                {"trailer_id": "T1", "type": "tow", "line_id": "L-DE"}]})
        self.assertEqual(ctx.exception.code, "scenario_not_registered")
        self.dispatch.register_scenario("R1", {"scenario_id": "S1"})
        self.dispatch.issue_commands("R1", {"slot": 2, "actions": [
            {"trailer_id": "T1", "type": "tow", "line_id": "L-DE"}]})
        # The line disabled in the realized scenario cannot be used afterwards.
        self.dispatch.issue_commands("R1", {"slot": 3, "actions": []})
        self.dispatch.issue_commands("R1", {"slot": 4, "actions": [
            {"trailer_id": "T1", "type": "serve", "order_id": "REQ-E"}]})
        self.dispatch.issue_commands("R1", {"slot": 5, "actions": []})
        state = self.dispatch.get_round("R1")
        self.assertEqual(state["requests"][0]["state"], "served")
        self.assertEqual(state["trailer_status"]["T1"]["battery"], 5)

    def test_idempotent_replay_and_content_conflict(self) -> None:
        self._round()
        first = self.dispatch.issue_commands("R1", {
            "slot": 0, "actions": [], "event_id": "EVT-1"})
        replay = self.dispatch.issue_commands("R1", {
            "slot": 0, "actions": [], "event_id": "EVT-1"})
        self.assertEqual(first["slot"], replay["slot"])
        with self.assertRaises(ServiceError) as ctx:
            self.dispatch.issue_commands("R1", {
                "slot": 0, "actions": [{"trailer_id": "T1", "type": "wait"}],
                "event_id": "EVT-1"})
        self.assertEqual(ctx.exception.code, "idempotency_conflict")

    def test_release_requires_handover_and_allows_next_round(self) -> None:
        self._round()
        # Advance slots 0 and 1, then register the scenario at the reveal slot.
        self.dispatch.issue_commands("R1", {"slot": 0, "actions": []})
        self.dispatch.issue_commands("R1", {"slot": 1, "actions": []})
        self.dispatch.register_scenario("R1", {"scenario_id": "S1"})
        for slot in range(2, 6):
            self.dispatch.issue_commands("R1", {"slot": slot, "actions": []})
        # Release accepts the actual measurement handover reference and blocks
        # busy trailers.
        handover = self.billing.add_handover("T1", {
            "id": "HO-1", "interval_start": T08, "interval_end": T15,
            "meter_id": "M1", "start_reading": 0, "end_reading": 0,
            "witness1": "A", "witness2": "B",
        })
        result = self.dispatch.release_trailer("R1", "T1", {"handover_id": handover["id"]})
        self.assertTrue(result["released"])
        self.assertEqual(result["round_state"], "closed")
        # Trailer is free to join a new round.
        new_round = self.dispatch.create_round({
            "id": "R2", "first_slot": 0, "last_slot": 2, "start_time": T08,
            "end_time": T15, "reveal_slot": 1, "locations": ["DEPOT"],
            "lines": [], "chargers": [],
            "scenarios": [{"id": "S1", "disabled_lines": []}],
            "pool": [{"trailer_id": "T1", "start_location": "DEPOT", "battery_cap": 10}],
        })
        self.assertEqual(new_round["state"], "open")

    def test_restart_resumes_from_persisted_state(self) -> None:
        self._round()
        self.dispatch.add_request("R1", {
            "id": "REQ-E", "location": "EAST", "earliest_slot": 2, "latest_slot": 4,
            "duration_slots": 1, "energy_kwh": 5,
        })
        self.dispatch.issue_commands("R1", {"slot": 0, "actions": [], "event_id": "EVT-0"})
        db_path = self.store.path
        self.store.close()
        reloaded = Store(db_path)
        dispatch = DispatchService(reloaded, Service(reloaded))
        state = dispatch.get_round("R1")
        self.assertEqual(state["cursor_slot"], 1)
        self.assertEqual(state["requests"][0]["status"], "accepted")
        # Replaying the same event id returns the stored result.
        replay = dispatch.issue_commands("R1", {
            "slot": 0, "actions": [], "event_id": "EVT-0"})
        self.assertEqual(replay["slot"], 0)
        reloaded.close()


class DispatchHttpTests(unittest.TestCase):
    def test_dispatch_endpoints_over_http(self) -> None:
        httpd = build_server(":memory:", "127.0.0.1", 0)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        def call(method: str, path: str, payload: dict | None = None):
            data = json.dumps(payload, ensure_ascii=False).encode() if payload is not None else None
            req = Request(base + path, data=data,
                          headers={"Content-Type": "application/json"}, method=method)
            try:
                with urlopen(req, timeout=10) as response:
                    return response.status, json.loads(response.read().decode())
            except HTTPError as exc:
                return exc.code, json.loads(exc.read().decode())

        try:
            call("POST", "/api/trailers", {"id": "T1"})
            call("POST", "/api/energy-supplies",
                 {"trailer_id": "T1", "delta_kwh": 10, "at": T08})
            status, body = call("POST", "/api/dispatch/rounds", {
                "id": "R1", "first_slot": 0, "last_slot": 5,
                "start_time": T08, "end_time": T15, "reveal_slot": 2,
                "locations": ["DEPOT", "EAST"],
                "lines": [{"id": "L-DE", "origin": "DEPOT",
                           "destination": "EAST", "distance_slots": 2}],
                "chargers": [],
                "scenarios": [{"id": "S1", "disabled_lines": []}],
                "pool": [{"trailer_id": "T1", "start_location": "DEPOT",
                          "battery_cap": 10}],
            })
            self.assertEqual(status, 201)
            status, body = call("POST", "/api/dispatch/rounds/R1/requests", {
                "id": "REQ-E", "location": "EAST", "earliest_slot": 2,
                "latest_slot": 4, "duration_slots": 1, "energy_kwh": 5,
            })
            self.assertEqual(status, 201)
            self.assertTrue(body["accepted"])
            status, body = call("GET", "/api/dispatch/rounds/R1")
            self.assertEqual(status, 200)
            self.assertEqual(body["id"], "R1")
            status, body = call("GET", "/api/dispatch/rounds")
            self.assertEqual(status, 200)
            self.assertEqual(len(body), 1)
        finally:
            httpd.shutdown()
            httpd.service.store.close()
            httpd.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
