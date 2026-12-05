"""Automated checks for the solver, lifecycle rules, and concurrent HTTP writes."""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from battery_billing.server import build_server  # noqa: E402
from battery_billing.service import Service, ServiceError  # noqa: E402
from battery_billing.solver import solve_usage_ranges  # noqa: E402
from battery_billing.storage import Store  # noqa: E402

T09 = "2026-12-05T09:00:00+08:00"
T12 = "2026-12-05T12:00:00+08:00"
T15 = "2026-12-05T15:00:00+08:00"


class SolverTests(unittest.TestCase):
    def test_partial_unique_session_can_be_confirmed(self) -> None:
        result = solve_usage_ranges(
            ["a1", "a2", "a3"],
            {"a1": (20, 20), "a2": (35, 60), "a3": (10, 50)},
            100,
        )
        self.assertTrue(result.feasible)
        self.assertEqual(result.unique, ("a1",))
        self.assertEqual(result.ranges["a1"], (20, 20))
        self.assertEqual(result.ranges["a2"], (35, 60))
        self.assertEqual(result.ranges["a3"], (20, 45))

    def test_available_energy_tightens_sum(self) -> None:
        result = solve_usage_ranges(
            ["a1", "a2"], {"a1": (0, 100), "a2": (0, 100)}, (0, 100), available_kwh=80
        )
        self.assertTrue(result.feasible)
        self.assertEqual(result.required_sum, (0, 80))
        self.assertEqual(result.ranges["a1"], (0, 80))
        self.assertEqual(result.ranges["a2"], (0, 80))

    def test_conflict_is_infeasible(self) -> None:
        result = solve_usage_ranges(
            ["a1", "a2"], {"a1": (20, 20), "a2": (20, 20)}, 100
        )
        self.assertFalse(result.feasible)
        self.assertTrue(result.errors)

    def test_residual_allows_unassigned_energy(self) -> None:
        result = solve_usage_ranges(
            ["a1", "a2"],
            {"a1": (0, 10), "a2": (0, 10)},
            100,
            residual=(0, 90),
        )
        self.assertTrue(result.feasible)
        # Session usage sum must lie in [10,100], and boxes cap it at 20.
        self.assertEqual(result.possible_sum, (10, 20))


class ServiceLifecycleTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory(prefix="battery-test-")
        self.store = Store(str(Path(self.tmp.name) / "test.db"))
        self.service = Service(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    def test_negative_margin_blocks_new_commitment_and_lowering_frees_capacity(self) -> None:
        svc = self.service
        svc.create_trailer({"id": "T", "name": "trailer"})
        svc.add_energy_supply({"trailer_id": "T", "delta_kwh": 10, "at": T09})
        svc.create_session({
            "id": "S1", "event_name": "e1", "trailer_id": "T", "unit_price": 1,
            "period_start": T09, "period_end": T12, "permit_kwh": 8,
        })
        with self.assertRaises(ServiceError) as ctx:
            svc.create_session({
                "id": "S2", "event_name": "e2", "trailer_id": "T", "unit_price": 1,
                "period_start": T09, "period_end": T12, "permit_kwh": 5,
            })
        self.assertEqual(ctx.exception.status, 409)
        self.assertEqual(ctx.exception.code, "negative_energy_margin")
        self.assertIsNone(self.store.fetchone("SELECT id FROM sessions WHERE id='S2'"))

        svc.revise_permit("S1", {"permit_kwh": 3, "reason": "lower"})
        svc.create_session({
            "id": "S2", "event_name": "e2", "trailer_id": "T", "unit_price": 1,
            "period_start": T09, "period_end": T12, "permit_kwh": 7,
        })
        recon = svc._reconcile_trailer("T")
        self.assertEqual(recon["energy_balance"]["reserved_permit_kwh"], 10)
        self.assertGreaterEqual(recon["energy_balance"]["free_to_commit_kwh"], 0)

    def test_empty_evidence_does_not_issue_a_zero_credential(self) -> None:
        svc = self.service
        svc.create_trailer({"id": "T", "name": "trailer"})
        svc.add_energy_supply({"trailer_id": "T", "delta_kwh": 100, "at": T09})
        svc.create_session({
            "id": "S1", "event_name": "no-evidence", "trailer_id": "T", "unit_price": 1,
            "period_start": T09, "period_end": T12, "permit_kwh": 10,
        })
        report = svc.evaluate({
            "trailer_id": "T", "period_start": T09, "period_end": T12, "session_ids": ["S1"],
        })
        self.assertFalse(report["closure_ok"])
        self.assertIsNone(report["credentials"][0]["credential"])
        self.assertFalse(report["sessions"][0]["actual_supply_evidence"])

    def test_paid_credential_freezes_then_restores_by_difference(self) -> None:
        svc = self.service
        svc.create_trailer({"id": "T", "name": "trailer"})
        svc.add_energy_supply({"trailer_id": "T", "delta_kwh": 100, "at": T09})
        svc.create_session({
            "id": "S1", "event_name": "market", "township": "town", "trailer_id": "T",
            "unit_price": 10, "period_start": T09, "period_end": T12, "permit_kwh": 30,
        })
        svc.add_submeter_record("S1", {"id": "SUB-START", "effective_at": T09, "reading": 0})
        svc.add_submeter_record("S1", {"id": "SUB-END", "effective_at": T12, "reading": 20})
        svc.add_handover("T", {
            "id": "H1", "interval_start": T09, "interval_end": T12, "meter_id": "M1",
            "start_reading": 0, "end_reading": 20, "witness1": "A", "witness2": "B",
        })
        first = svc.evaluate({
            "trailer_id": "T", "period_start": T09, "period_end": T12, "session_ids": ["S1"],
        })
        cred_id = first["credentials"][0]["id"]
        self.assertEqual(first["credentials"][0]["current_amount"], 200)
        svc.record_payment(cred_id, {"amount": 200, "method": "cash"})

        # Meter replacement common handover and a corrected master total.
        svc.add_handover("T", {
            "id": "MC1", "kind": "meter_replacement", "at": T15,
            "old_meter_id": "M1", "old_end_reading": 30,
            "new_meter_id": "M2", "new_start_reading": 0,
            "witness1": "A", "witness2": "C",
        })
        svc.correct_handover("H1", {
            "id": "H1-C1", "interval_start": T09, "interval_end": T12, "meter_id": "M1",
            "start_reading": 0, "end_reading": 30, "witness1": "A", "witness2": "B",
            "reason": "replacement reconciliation",
        })
        uncertain = svc.evaluate({
            "trailer_id": "T", "period_start": T09, "period_end": T12, "session_ids": ["S1"],
        })
        self.assertFalse(uncertain["closure_ok"])
        frozen_cred = svc.get_credential(cred_id)
        self.assertEqual(frozen_cred["current_status"], "pending_review")
        with self.assertRaises(ServiceError) as ctx:
            svc.record_payment(cred_id, {"amount": 1})
        self.assertEqual(ctx.exception.code, "credential_frozen")

        # Independent new submeter evidence corrects the old endpoint; old row
        # remains in the database as superseded evidence.
        svc.add_submeter_record("S1", {
            "id": "SUB-END-50", "effective_at": T12, "reading": 30,
            "corrects_id": "SUB-END", "kind": "correction",
        })
        restored = svc.evaluate({
            "trailer_id": "T", "period_start": T09, "period_end": T12, "session_ids": ["S1"],
        })
        self.assertTrue(restored["closure_ok"])
        cred = svc.get_credential(cred_id)
        self.assertEqual(cred["current_status"], "adjustment_due")
        self.assertEqual(cred["current_quantity"], 30)
        self.assertEqual(cred["current_amount"], 300)
        adj = next(a for a in cred["adjustments"] if a["status"] == "open")
        self.assertEqual(adj["delta_amount"], 100)
        svc.settle_adjustment(adj["id"], {"amount": 100, "method": "bank"})
        final = svc.get_credential(cred_id)
        self.assertEqual(final["current_status"], "paid")
        self.assertEqual(final["paid_amount"], 300)

        old_record = self.store.fetchone("SELECT status FROM submeter_records WHERE id='SUB-END'")
        self.assertEqual(old_record["status"], "superseded")
        old_handover = self.store.fetchone("SELECT status FROM trailer_handovers WHERE id='H1'")
        self.assertEqual(old_handover["status"], "superseded")
        recon = svc._reconcile_trailer("T")
        self.assertTrue(recon["all_checks_ok"])
        self.assertEqual(recon["physical"]["meter_total_kwh"], 30)
        self.assertEqual(recon["financial_attribution"]["paid_amount"], 300)
        self.assertEqual(recon["energy_balance"]["available_balance_kwh"], 70)


class HttpConcurrencyTests(unittest.TestCase):
    def test_concurrent_evidence_and_permit_arrivals_are_not_lost(self) -> None:
        httpd = build_server(":memory:", "127.0.0.1", 0)
        port = httpd.server_address[1]
        thread = threading.Thread(target=httpd.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{port}"

        def call(method: str, path: str, payload: dict | None = None) -> dict:
            data = json.dumps(payload).encode() if payload is not None else None
            req = Request(base + path, data=data, headers={"Content-Type": "application/json"}, method=method)
            try:
                with urlopen(req, timeout=10) as response:
                    return json.loads(response.read().decode())
            except HTTPError as exc:
                body = exc.read().decode()
                raise AssertionError(f"{method} {path}: {exc.code} {body}") from exc

        try:
            call("POST", "/api/trailers", {"id": "T"})
            call("POST", "/api/energy-supplies", {"trailer_id": "T", "delta_kwh": 1000, "at": T09})
            call("POST", "/api/sessions", {
                "id": "S1", "event_name": "concurrent", "trailer_id": "T", "unit_price": 1,
                "period_start": T09, "period_end": T12, "permit_kwh": 100,
            })

            def post_sub(i: int) -> dict:
                return call("POST", f"/api/sessions/S1/submeter-records", {
                    "id": f"SUB-C{i}", "effective_at": T12, "reading": i,
                })

            def post_permit(i: int) -> dict:
                return call("POST", "/api/sessions/S1/permits", {
                    "id": f"PRM-C{i}", "permit_kwh": 100 + i, "reason": "concurrent revision",
                })

            with ThreadPoolExecutor(max_workers=8) as pool:
                sub_futures = [pool.submit(post_sub, i) for i in range(10)]
                permit_futures = [pool.submit(post_permit, i) for i in range(1, 4)]
                for future in sub_futures + permit_futures:
                    result = future.result()
                    self.assertTrue(result.get("id") or result.get("permit", {}).get("id"))

            session = call("GET", "/api/sessions/S1")
            self.assertEqual(len(session["submeter_records"]), 10)
            self.assertEqual(len(session["permit_revisions"]), 4)
            recon = call("GET", "/api/reconciliation?trailer_id=T")
            self.assertGreaterEqual(recon["energy_balance"]["free_to_commit_kwh"], 0)
        finally:
            httpd.shutdown()
            httpd.service.store.close()
            httpd.server_close()
            thread.join(timeout=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
