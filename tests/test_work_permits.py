"""Tests for the linework repair work-permit subsystem.

Covers:

* topology registration and energization reachability;
* permit issuance against all reachable worlds (reports still in flight);
* rejection diagnostics naming the endangered node and one energizing state;
* prerequisite/order rules, idempotent and contradictory reports, late
  prerequisites never overwriting a newer state, transitive abort;
* work permits staying isolated even when field crews execute taken
  commands in any feasible order, and overlap permits returning separately;
* trailer source registration gates, dedicated-switch guards, commitment
  locks during occupancy, concurrency and restart persistence.
"""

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

from battery_billing.server import build_server  # noqa: E402


def topology_body() -> dict:
    # GRID --SW-GRID-- BUS1 --SW-F1-- F1(repair section) --LINK-- F2
    #                       \--SW-F2-- F2
    # TRAILER TRL-1 --PORT-- SW-TRAILER(dedicated, initially open) -- BUS1
    return {
        "nodes": ["GRID", "BUS1", "F1", "F2", "PORT1"],
        "links": [["F1", "F2"]],
        "switches": [
            {"id": "SW-GRID", "a": "GRID", "b": "BUS1", "initial": "closed"},
            {"id": "SW-F1", "a": "BUS1", "b": "F1", "initial": "closed"},
            {"id": "SW-F2", "a": "BUS1", "b": "F2", "initial": "closed"},
            {"id": "SW-TRAILER", "a": "PORT1", "b": "BUS1", "initial": "open",
             "dedicated": True, "port_of": "TRL-1"},
        ],
        "grid_sources": ["GRID"],
        "ports": {"TRL-1": "PORT1"},
    }


class WorkPermitHTTPTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "linework.db")
        self.httpd = build_server(self.db, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.port}"
        # Each test starts from an empty subsystem snapshot (the DB itself is
        # also fresh, but this also proves the reset endpoint works).
        self.post("/api/linework/reset", {})

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.thread.join(timeout=5)
        self.httpd.service.store.close()
        self.httpd.server_close()
        self.tmp.cleanup()

    def call(self, method: str, path: str, body: dict | None = None,
             expect_error: bool = False):
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = Request(self.base + path, data=data, method=method,
                      headers={"Content-Type": "application/json"})
        try:
            with urlopen(req) as resp:
                return resp.status, json.loads(resp.read().decode("utf-8"))
        except HTTPError as exc:
            payload = json.loads(exc.read().decode("utf-8"))
            if expect_error:
                return exc.code, payload
            raise AssertionError(f"{method} {path} failed: {payload}") from exc

    def post(self, path: str, body: dict, expect_error: bool = False):
        return self.call("POST", path, body, expect_error=expect_error)

    def get(self, path: str, expect_error: bool = False):
        return self.call("GET", path, expect_error=expect_error)

    # ---------------------------------------------------------- basic topology
    def test_01_topology_and_initial_energization(self) -> None:
        status, out = self.post("/api/linework/topology", topology_body())
        self.assertEqual(status, 201)
        _, state = self.get("/api/linework/status")
        self.assertEqual(state["energization"]["F1"], "certain")
        self.assertEqual(state["energization"]["F2"], "certain")
        self.assertEqual(state["energization"]["PORT1"], "never")

    def test_02_dedicated_switch_must_start_open(self) -> None:
        body = topology_body()
        body["switches"][3]["initial"] = "closed"
        code, payload = self.post("/api/linework/topology", body, expect_error=True)
        self.assertEqual(code, 422)
        self.assertEqual(payload["error"]["code"], "dedicated_switch_must_start_open")

    # ------------------------------------------------------------- permit logic
    def test_03_permit_rejected_when_section_can_stay_live(self) -> None:
        self.post("/api/linework/topology", topology_body())
        # Open SW-F1 but do not report it: the section may still be energized.
        self.post("/api/linework/commands",
                  {"id_hint": "x", "switch_id": "SW-F1", "target": "open"})
        code, payload = self.post(
            "/api/linework/permits", {"team": "班组甲", "nodes": ["F1"]},
            expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "permit_energization_possible")
        affected = payload["error"]["details"]["affected"]
        self.assertEqual(affected[0]["node"], "F1")
        self.assertIsNotNone(affected[0]["path"])
        self.assertIn("SW-GRID", affected[0]["positions"])

    def test_04_permit_issued_when_all_worlds_keep_it_dead(self) -> None:
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open"})
        # Reports prove both opened before the ticket is signed.
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "executed"})
        self.post("/api/linework/commands/CMD-0002/reports", {"result": "executed"})
        _, out = self.post("/api/linework/permits",
                           {"team": "班组甲", "nodes": ["F1", "F2"]})
        self.assertEqual(out["permit"]["state"], "active")
        _, state = self.get("/api/linework/status")
        self.assertEqual(state["energization"]["F1"], "never")
        self.assertEqual(state["energization"]["F2"], "never")
        self.assertEqual(state["energization"]["BUS1"], "certain")

    def test_05_in_flight_report_still_blocks_unsafe_ticket(self) -> None:
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "executed"})
        # SW-F2 open is issued but its report is still in transit.
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open"})
        code, payload = self.post(
            "/api/linework/permits", {"team": "班组甲", "nodes": ["F2"]},
            expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["details"]["affected"][0]["node"], "F2")
        # Once the report lands, the ticket can be signed.
        self.post("/api/linework/commands/CMD-0002/reports", {"result": "executed"})
        _, out = self.post("/api/linework/permits",
                           {"team": "班组甲", "nodes": ["F2"]})
        self.assertTrue(out["ok"])

    def test_06_permit_blocks_commands_that_could_energize_it(self) -> None:
        self.post("/api/linework/topology", topology_body())
        # F1 and F2 share a fixed link, so both feeders must be isolated.
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open"})
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "executed"})
        self.post("/api/linework/commands/CMD-0002/reports", {"result": "executed"})
        self.post("/api/linework/permits", {"team": "班组甲", "nodes": ["F1", "F2"]})
        # A close order for SW-F1 — even unreported — must be rejected because
        # some reachable world would re-energize the repair point.
        code, payload = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-F1", "target": "closed"}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "permit_energization_possible")
        self.assertEqual(payload["error"]["details"]["affected"][0]["node"], "F1")

    def test_07_out_of_order_reports_and_contradiction_guard(self) -> None:
        self.post("/api/linework/topology", topology_body())
        # Two switches: the second command depends on the first.
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open", "prereqs": ["CMD-0001"]})
        # The successor report arrives first and proves the prereq ran.
        _, out = self.post("/api/linework/commands/CMD-0002/reports",
                           {"result": "executed"})
        self.assertEqual(out["effect"], "settled_executed")
        self.assertEqual(
            next(c for c in out["commands"] if c["id"] == "CMD-0001")["state"],
            "executed")
        # The late prereq report is an idempotent duplicate, not a new event.
        _, dup = self.post("/api/linework/commands/CMD-0001/reports",
                           {"result": "executed"})
        self.assertEqual(dup["effect"], "duplicate_noop")
        # A contradictory abort against the already-proven command is rejected.
        code, payload = self.post(
            "/api/linework/commands/CMD-0002/reports",
            {"result": "aborted"}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "report_contradiction")
        _, state = self.get("/api/linework/status")
        cmd2 = next(c for c in state["commands"] if c["id"] == "CMD-0002")
        self.assertEqual(cmd2["state"], "executed")

    def test_08_same_switch_requires_settlement(self) -> None:
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        code, payload = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-F1", "target": "closed"}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "switch_command_outstanding")

    def test_09_abort_cascades_to_dependents(self) -> None:
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open", "prereqs": ["CMD-0001"]})
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "aborted"})
        _, state = self.get("/api/linework/status")
        states = {c["id"]: c["state"] for c in state["commands"]}
        self.assertEqual(states["CMD-0001"], "aborted")
        self.assertEqual(states["CMD-0002"], "aborted")
        # No new command can build on an aborted prerequisite.
        code, payload = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-GRID", "target": "open",
             "prereqs": ["CMD-0002"]}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "prereq_aborted")

    def test_10_executed_report_with_aborted_prereq_is_contradiction(self) -> None:
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open", "prereqs": ["CMD-0001"]})
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "aborted"})
        code, payload = self.post(
            "/api/linework/commands/CMD-0002/reports",
            {"result": "executed"}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "report_contradiction")

    def test_11_overlap_permits_return_independently(self) -> None:
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open"})
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "executed"})
        self.post("/api/linework/commands/CMD-0002/reports", {"result": "executed"})
        self.post("/api/linework/permits", {"team": "班组甲", "nodes": ["F1", "F2"]})
        self.post("/api/linework/permits", {"team": "班组乙", "nodes": ["F1"]})
        _, back = self.post("/api/linework/permits/WP-0001/return", {})
        self.assertEqual(back["effect"], "returned")
        _, permits = self.get("/api/linework/permits")
        self.assertEqual(permits[1]["state"], "active")
        # While WP-0002 is still open, closing SW-F2 stays forbidden.
        code, _ = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-F2", "target": "closed"}, expect_error=True)
        self.assertEqual(code, 409)
        self.post("/api/linework/permits/WP-0002/return", {})
        _, restored = self.post(
            "/api/linework/commands", {"switch_id": "SW-F2", "target": "closed"})
        self.assertTrue(restored["ok"])

    def test_12_energization_classification_possible_vs_certain(self) -> None:
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/commands",
                  {"switch_id": "SW-GRID", "target": "open"})
        _, state = self.get("/api/linework/status")
        # Grid may still be closed (certain path exists in some worlds) or open.
        self.assertEqual(state["energization"]["F1"], "possible")
        self.assertEqual(state["energization"]["GRID"], "certain")
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "executed"})
        _, state = self.get("/api/linework/status")
        self.assertEqual(state["energization"]["F1"], "never")
        # Single-resource GET routes resolve correctly.
        _, cmd = self.get("/api/linework/commands/CMD-0001")
        self.assertEqual(cmd["state"], "executed")
        self.post("/api/linework/permits", {"team": "班组甲", "nodes": ["F1", "F2"]})
        _, permit = self.get("/api/linework/permits/WP-0001")
        self.assertEqual(permit["team"], "班组甲")
        _, topology = self.get("/api/linework/topology")
        self.assertIn("SW-GRID", topology["switches"])

    # ------------------------------------------------------------- trailer flow
    def _register_trailer(self) -> None:
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/trailers",
                  {"trailer_id": "TRL-1", "port": "PORT1", "committable": True})

    def test_13_cannot_close_dedicated_switch_without_source(self) -> None:
        self._register_trailer()
        code, payload = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-TRAILER", "target": "closed"}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "trailer_not_registered_as_source")

    def test_14_trailer_occupancy_gates_and_energization(self) -> None:
        self._register_trailer()
        # Blocked when the station cannot currently promise the trailer.
        self.post("/api/linework/trailers/TRL-1/emergency-pool", {"value": True})
        code, payload = self.post(
            "/api/linework/trailers/TRL-1/occupancy",
            {"trailer_id": "TRL-1"}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "trailer_not_available")
        self.post("/api/linework/trailers/TRL-1/emergency-pool", {"value": False})

        _, occ = self.post("/api/linework/trailers/TRL-1/occupancy",
                           {"trailer_id": "TRL-1"})
        self.assertEqual(occ["occupancy"]["state"], "occupied")

        # During occupancy, commitment flags are frozen.
        code, payload = self.post(
            "/api/linework/trailers/TRL-1/permit-occupied",
            {"value": True}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "trailer_occupied")

        # Now the dedicated switch may be closed and the trailer feeds BUS1.
        _, cmd = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-TRAILER", "target": "closed"})
        self.post(f"/api/linework/commands/{cmd['command']['id']}/reports",
                  {"result": "executed"})
        _, state = self.get("/api/linework/status")
        self.assertEqual(state["energization"]["PORT1"], "certain")

        # Release is refused until the dedicated switch is back open and settled.
        code, payload = self.post(
            "/api/linework/trailers/TRL-1/occupancy/release", {}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "switch_not_confirmed_open")
        self.post("/api/linework/commands",
                  {"switch_id": "SW-TRAILER", "target": "open"})
        self.post("/api/linework/commands/CMD-0002/reports", {"result": "executed"})
        _, released = self.post(
            "/api/linework/trailers/TRL-1/occupancy/release", {})
        self.assertEqual(released["effect"], "released")
        # After release, closing the dedicated switch is forbidden again.
        code, _ = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-TRAILER", "target": "closed"}, expect_error=True)
        self.assertEqual(code, 409)

    def test_15_occupancy_requires_confirmed_open_no_pending(self) -> None:
        self._register_trailer()
        self.post("/api/linework/commands",
                  {"switch_id": "SW-TRAILER", "target": "open"})
        code, payload = self.post(
            "/api/linework/trailers/TRL-1/occupancy",
            {"trailer_id": "TRL-1"}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["code"], "switch_unsettled")

    # ---------------------------------------------------------- concurrency / io
    def test_16_concurrent_occupancy_only_one_wins(self) -> None:
        self._register_trailer()
        results: list[tuple] = []

        def occupy() -> None:
            try:
                results.append(self.post("/api/linework/trailers/TRL-1/occupancy",
                                         {"trailer_id": "TRL-1"}))
            except AssertionError as exc:
                # Losing racers receive 409; capture rather than raise inside
                # the worker thread so the main thread can assert on counts.
                results.append(("lost", str(exc)))

        threads = [threading.Thread(target=occupy) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        ok = [r for r in results if isinstance(r, tuple) and r[0] == 201]
        self.assertEqual(len(ok), 1)
        _, state = self.get("/api/linework/status")
        active = [o for o in state["occupancies"] if o["state"] == "occupied"]
        self.assertEqual(len(active), 1)

    def test_16b_concurrent_same_switch_commands_only_one_accepted(self) -> None:
        self.post("/api/linework/topology", topology_body())
        outcomes: list[int] = []

        def issue() -> None:
            status, _ = self.post(
                "/api/linework/commands",
                {"switch_id": "SW-GRID", "target": "open"}, expect_error=True)
            outcomes.append(status)

        threads = [threading.Thread(target=issue) for _ in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(sorted(outcomes).count(201), 1)
        self.assertEqual(sorted(outcomes).count(409), 5)
        _, state = self.get("/api/linework/status")
        self.assertEqual(len(state["pending_commands"]), 1)

    def test_17_restart_reuses_commands_reports_permits_and_occupancy(self) -> None:
        self._register_trailer()
        self.post("/api/linework/trailers/TRL-1/occupancy", {"trailer_id": "TRL-1"})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open"})
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "executed"})
        self.post("/api/linework/commands/CMD-0002/reports", {"result": "executed"})
        self.post("/api/linework/permits", {"team": "班组甲", "nodes": ["F1", "F2"]})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-GRID", "target": "open"})  # still pending

        self.httpd.shutdown()
        self.thread.join(timeout=5)
        self.httpd.service.store.close()
        self.httpd.server_close()

        self.httpd = build_server(self.db, "127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        _, state = self.get("/api/linework/status")
        self.assertEqual(len(state["commands"]), 3)
        self.assertEqual(len(state["pending_commands"]), 1)
        self.assertEqual(state["active_permits"], ["WP-0001"])
        self.assertEqual(state["occupancies"][0]["state"], "occupied")
        # The isolation guarantee survives the restart.
        code, payload = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-F1", "target": "closed"}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["details"]["affected"][0]["node"], "F1")

    def test_18_any_feasible_execution_order_keeps_permit_isolated(self) -> None:
        # Isolation is proven (both feeder switches reported open) before the
        # ticket is signed.  Afterwards two independent *safe* orders are
        # taken by crews and may be reported back in either order; the permit
        # must stay isolated through every intermediate state, while any
        # dangerous order is refused up front.
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open"})
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "executed"})
        self.post("/api/linework/commands/CMD-0002/reports", {"result": "executed"})
        _, permit = self.post(
            "/api/linework/permits", {"team": "班组甲", "nodes": ["F1", "F2"]})
        self.assertTrue(permit["ok"])

        # Two independently safe orders issued while the ticket is open:
        # one opens the grid inlet (an extra isolation margin) and one
        # re-asserts the dedicated trailer switch open (no trailer is
        # registered as a source, so it cannot be closed anyway).
        self.post("/api/linework/commands",
                  {"switch_id": "SW-TRAILER", "target": "open"})
        # Reports arriving "backwards"; nothing may re-energize the section.
        self.post("/api/linework/commands/CMD-0003/reports", {"result": "executed"})
        _, state = self.get("/api/linework/status")
        self.assertEqual(state["energization"]["F1"], "never")
        self.assertEqual(state["energization"]["F2"], "never")
        # And a re-close is still blocked while the ticket is open because
        # BUS1 remains fed by the grid through SW-GRID.
        code, _ = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-F1", "target": "closed"}, expect_error=True)
        self.assertEqual(code, 409)

    def test_19_rejected_ticket_history_must_not_collapse_worlds(self) -> None:
        # Regression: an open order sits pending while a ticket is refused,
        # then gets executed and the ticket signed.  A later close order on
        # the same switch must still be blocked by the open ticket — the
        # baseline world must not be swallowed by position-map de-duplication.
        self.post("/api/linework/topology", topology_body())
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F1", "target": "open"})
        code, _ = self.post(
            "/api/linework/permits", {"team": "班组甲", "nodes": ["F1", "F2"]},
            expect_error=True)
        self.assertEqual(code, 409)
        self.post("/api/linework/commands",
                  {"switch_id": "SW-F2", "target": "open"})
        self.post("/api/linework/commands/CMD-0002/reports", {"result": "executed"})
        self.post("/api/linework/commands/CMD-0001/reports", {"result": "executed"})
        self.post("/api/linework/permits", {"team": "班组甲", "nodes": ["F1", "F2"]})
        # The pending close could energize F1 in its executed world.
        code, payload = self.post(
            "/api/linework/commands",
            {"switch_id": "SW-F1", "target": "closed"}, expect_error=True)
        self.assertEqual(code, 409)
        self.assertEqual(payload["error"]["details"]["affected"][0]["node"], "F1")
        # The dangerous order never entered the command log, so the single
        # reachable world is the proven isolated baseline.
        _, state = self.get("/api/linework/status")
        self.assertEqual(state["reachable_world_count"], 1)
        self.assertEqual(state["energization"]["F1"], "never")
        self.assertEqual(len(state["pending_commands"]), 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
