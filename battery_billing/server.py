"""Stdlib-only HTTP interface for the battery trailer billing service."""

from __future__ import annotations

import argparse
import json
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

from .cross_station import CrossStationService
from .dispatch_service import DispatchService
from .service import Service, ServiceError
from .storage import Store
from .work_permits import WorkPermitService


class BillingHandler(BaseHTTPRequestHandler):
    server: "BillingHTTPServer"

    def log_message(self, fmt: str, *args: Any) -> None:
        # Keep local timeline output readable; errors are still logged by the
        # exception handler below.
        return

    @property
    def service(self) -> Service:
        return self.server.service

    @property
    def dispatch(self) -> DispatchService:
        return self.server.dispatch

    @property
    def cross(self) -> CrossStationService:
        return self.server.cross

    @property
    def wp(self) -> WorkPermitService:
        return self.server.work_permits

    def _send_json(self, status: int, payload: Any) -> None:
        body = json.dumps(payload, ensure_ascii=False, indent=2, default=str).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            value = json.loads(raw.decode("utf-8"))
        except json.JSONDecodeError as exc:
            raise ServiceError(400, "invalid_json", f"request body is not valid JSON: {exc}")
        if not isinstance(value, dict):
            raise ServiceError(400, "invalid_body", "JSON request body must be an object")
        return value

    def _query(self) -> dict[str, str]:
        parsed = urlparse(self.path)
        return {k: v[0] for k, v in parse_qs(parsed.query).items()}

    def do_GET(self) -> None:  # noqa: N802
        self._dispatch("GET")

    def do_POST(self) -> None:  # noqa: N802
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        path = urlparse(self.path).path.rstrip("/") or "/"
        parts = [p for p in path.split("/") if p]
        query = self._query()
        try:
            if method == "GET":
                result = self._route_get(parts, query)
            else:
                body = self._read_json()
                result = self._route_post(parts, body)
            if result is not None:
                self._send_json(200 if method == "GET" or path.endswith(("/payments", "/settle")) else 201, result)
        except ServiceError as exc:
            error: dict[str, Any] = {"code": exc.code, "message": exc.message}
            if getattr(exc, "payload", None):
                error["details"] = exc.payload
            self._send_json(exc.status, {"error": error})
        except Exception as exc:  # pragma: no cover - defensive boundary
            traceback.print_exc()
            self._send_json(500, {"error": {"code": "internal_error", "message": str(exc)}})

    def _route_get(self, parts: list[str], query: dict[str, str]) -> Any:
        s = self.service
        if parts == ["health"]:
            return {"ok": True, "service": "battery-trailer-billing", "time": _now()}
        if parts == [] or parts == ["api"]:
            return {
                "service": "battery-trailer-billing",
                "version": "1.0.0",
                "endpoints": [
                    "GET /health", "POST /api/trailers", "POST /api/sites",
                    "POST /api/energy-supplies", "POST /api/sessions",
                    "POST /api/sessions/{id}/permits",
                    "POST /api/sessions/{id}/submeter-records",
                    "POST /api/trailers/{id}/handovers",
                    "POST /api/trailers/{id}/meter-changes",
                    "POST /api/handovers/{id}/corrections",
                    "POST /api/evaluations",
                    "GET /api/credentials/{id}",
                    "POST /api/credentials/{id}/payments",
                    "POST /api/adjustments/{id}/settle",
                    "GET /api/reconciliation?trailer_id=...",
                    "GET /api/audit",
                    "POST /api/dispatch/rounds",
                    "GET /api/dispatch/rounds",
                    "GET /api/dispatch/rounds/{id}",
                    "POST /api/dispatch/rounds/{id}/requests",
                    "POST /api/dispatch/rounds/{id}/scenario",
                    "POST /api/dispatch/rounds/{id}/commands",
                    "POST /api/dispatch/rounds/{id}/pool/{trailer_id}/release",
                    "GET /api/dispatch/events/{event_id}",
                    "POST /api/station/config",
                    "POST /api/station/peers",
                    "GET /api/station/status",
                    "POST /api/cross/transfers",
                    "GET /api/cross/handovers",
                    "GET /api/cross/handovers/{id}",
                    "POST /api/cross/handovers/{id}/mark-sent",
                    "POST /api/cross/handovers/{id}/cancel",
                    "POST /api/cross/handovers/{id}/rollback",
                    "POST /api/cross/handovers/{id}/accept",
                    "POST /api/cross/handovers/{id}/reject",
                    "POST /api/cross/handovers/{id}/meter-split",
                    "POST /api/cross/inbox",
                    "GET /api/cross/inbox",
                    "POST /api/cross/outbox",
                    "GET /api/cross/trailers/{id}/segments",
                    "POST /api/linework/topology",
                    "GET /api/linework/topology",
                    "POST /api/linework/commands",
                    "GET /api/linework/commands/{id}",
                    "POST /api/linework/commands/{id}/reports",
                    "POST /api/linework/permits",
                    "GET /api/linework/permits",
                    "GET /api/linework/permits/{id}",
                    "POST /api/linework/permits/{id}/return",
                    "POST /api/linework/trailers",
                    "POST /api/linework/trailers/{id}/occupancy",
                    "POST /api/linework/trailers/{id}/occupancy/release",
                    "POST /api/linework/trailers/{id}/committable",
                    "POST /api/linework/trailers/{id}/permit-occupied",
                    "POST /api/linework/trailers/{id}/emergency-pool",
                    "POST /api/linework/trailers/{id}/transfer-pending",
                    "GET /api/linework/status",
                ],
            }
        if parts == ["api", "trailers"]:
            return [dict(r) for r in s.store.fetchall("SELECT * FROM trailers ORDER BY created_at")]
        if len(parts) == 3 and parts[:2] == ["api", "trailers"]:
            return s.get_trailer(parts[2])
        if parts == ["api", "sessions"]:
            return s.list_sessions(query.get("trailer_id"))
        if len(parts) == 3 and parts[:2] == ["api", "sessions"]:
            return s.get_session(parts[2])
        if len(parts) == 3 and parts[:2] == ["api", "credentials"]:
            return s.get_credential(parts[2])
        if len(parts) == 3 and parts[:2] == ["api", "evaluations"]:
            return s.get_evaluation(parts[2])
        if len(parts) == 3 and parts[:2] == ["api", "handovers"]:
            return s.get_handover(parts[2])
        if parts == ["api", "reconciliation"]:
            trailer_id = query.get("trailer_id")
            if not trailer_id:
                row = s.store.fetchone("SELECT id FROM trailers ORDER BY created_at LIMIT 1")
                if row is None:
                    raise ServiceError(404, "trailer_not_found", "create a trailer first")
                trailer_id = row["id"]
            return s._reconcile_trailer(trailer_id)  # noqa: SLF001 - read-only aggregate
        if parts == ["api", "audit"]:
            limit = int(query.get("limit", "500"))
            return s.audit_timeline(query.get("entity_type"), query.get("entity_id"), limit)
        if parts == ["api", "dispatch", "rounds"]:
            return self.dispatch.list_rounds()
        if len(parts) == 4 and parts[:3] == ["api", "dispatch", "rounds"]:
            return self.dispatch.get_round(parts[3])
        if len(parts) == 4 and parts[:2] == ["api", "dispatch"] and parts[2] == "events":
            return self.dispatch.get_event(parts[3])
        if parts == ["api", "station", "status"]:
            return self.cross.status()
        if parts == ["api", "cross", "handovers"]:
            return self.cross.list_handovers(query.get("trailer_id"))
        if len(parts) == 4 and parts[:3] == ["api", "cross", "handovers"]:
            return self.cross.get_handover(parts[3])
        if parts == ["api", "cross", "inbox"]:
            return self.cross.list_inbox()
        if (len(parts) == 5 and parts[:3] == ["api", "cross", "trailers"]
                and parts[4] == "segments"):
            return self.cross.list_segments(parts[3])
        # ------------------------------------------------------- linework subsystem
        if parts == ["api", "linework", "status"]:
            return self.wp.status()
        if parts == ["api", "linework", "topology"]:
            return self.wp.get_topology()
        if parts == ["api", "linework", "permits"]:
            return self.wp.list_permits()
        if len(parts) == 4 and parts[:3] == ["api", "linework", "commands"]:
            return self.wp.get_command(parts[3])
        if len(parts) == 4 and parts[:3] == ["api", "linework", "permits"]:
            return self.wp.get_permit(parts[3])
        raise ServiceError(404, "route_not_found",
                           f"no GET route for /{'/'.join(parts)}")

    def _route_post(self, parts: list[str], body: dict[str, Any]) -> Any:
        s = self.service
        if parts == ["api", "trailers"]:
            return s.create_trailer(body)
        if parts == ["api", "sites"]:
            return s.create_site(body)
        if parts == ["api", "energy-supplies"]:
            return s.add_energy_supply(body)
        if parts == ["api", "sessions"]:
            return s.create_session(body)
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "permits":
            return s.revise_permit(parts[2], body)
        if len(parts) == 4 and parts[:2] == ["api", "sessions"] and parts[3] == "submeter-records":
            return s.add_submeter_record(parts[2], body)
        if len(parts) == 4 and parts[:2] == ["api", "trailers"] and parts[3] == "handovers":
            return s.add_handover(parts[2], body)
        if len(parts) == 4 and parts[:2] == ["api", "trailers"] and parts[3] == "meter-changes":
            return s.add_handover(parts[2], {**body, "kind": "meter_replacement"})
        if len(parts) == 4 and parts[:2] == ["api", "handovers"] and parts[3] == "corrections":
            return s.correct_handover(parts[2], body)
        if parts == ["api", "evaluations"]:
            return s.evaluate(body)
        if len(parts) == 4 and parts[:2] == ["api", "credentials"] and parts[3] == "payments":
            return s.record_payment(parts[2], body)
        if len(parts) == 4 and parts[:2] == ["api", "adjustments"] and parts[3] == "settle":
            return s.settle_adjustment(parts[2], body)
        if parts == ["api", "dispatch", "rounds"]:
            return self.dispatch.create_round(body)
        if len(parts) == 5 and parts[:3] == ["api", "dispatch", "rounds"] and parts[4] == "requests":
            return self.dispatch.add_request(parts[3], body)
        if len(parts) == 5 and parts[:3] == ["api", "dispatch", "rounds"] and parts[4] == "scenario":
            return self.dispatch.register_scenario(parts[3], body)
        if len(parts) == 5 and parts[:3] == ["api", "dispatch", "rounds"] and parts[4] == "commands":
            return self.dispatch.issue_commands(parts[3], body)
        if (len(parts) == 7 and parts[:3] == ["api", "dispatch", "rounds"]
                and parts[4] == "pool" and parts[6] == "release"):
            return self.dispatch.release_trailer(parts[3], parts[5], body)
        if parts == ["api", "station", "config"]:
            return self.cross.configure_station(body)
        if parts == ["api", "station", "peers"]:
            return self.cross.add_peer(body)
        if parts == ["api", "cross", "transfers"]:
            return self.cross.create_transfer(body)
        if parts == ["api", "cross", "inbox"]:
            envelope = body.get("envelope") if "envelope" in body else body
            return self.cross.import_envelope(envelope)
        if parts == ["api", "cross", "outbox"]:
            return {"envelopes": self.cross.outbox(body.get("doc_id"))}
        if len(parts) == 5 and parts[:3] == ["api", "cross", "handovers"]:
            doc_id = parts[3]
            action = parts[4]
            if action == "mark-sent":
                return self.cross.mark_sent(doc_id, body)
            if action == "cancel":
                return self.cross.cancel_transfer(doc_id, body)
            if action == "rollback":
                return self.cross.rollback_transfer(doc_id, body)
            if action == "accept":
                # Receiver-side decision; the signed receipt is then carried to
                # the origin's /api/cross/inbox (see GET outbox).
                return self.cross.accept_inbound(doc_id, body)
            if action == "reject":
                return self.cross.reject_inbound(doc_id, body)
            if action == "meter-split":
                return self.cross.split_meter_interval(
                    body["trailer_id"], {**body, "doc_id": doc_id})
            raise ServiceError(404, "route_not_found", action)
        # ------------------------------------------------------- linework subsystem
        if parts == ["api", "linework", "topology"]:
            return self.wp.register_topology(body)
        if parts == ["api", "linework", "commands"]:
            return self.wp.issue_command(body)
        if len(parts) == 5 and parts[:3] == ["api", "linework", "commands"] and parts[4] == "reports":
            return self.wp.report_command(parts[3], body)
        if parts == ["api", "linework", "permits"]:
            return self.wp.issue_permit(body)
        if len(parts) == 5 and parts[:3] == ["api", "linework", "permits"] and parts[4] == "return":
            return self.wp.return_permit(parts[3], body)
        if parts == ["api", "linework", "trailers"]:
            return self.wp.register_trailer(body)
        if (len(parts) == 5 and parts[:3] == ["api", "linework", "trailers"]
                and parts[4] in ("committable", "permit-occupied",
                                 "emergency-pool", "transfer-pending")):
            flag = {
                "committable": "committable",
                "permit-occupied": "permit_occupied",
                "emergency-pool": "in_emergency_pool",
                "transfer-pending": "transfer_pending",
            }[parts[4]]
            return self.wp.set_trailer_flag(parts[3], flag, bool(body.get("value", False)))
        if (len(parts) == 6 and parts[:3] == ["api", "linework", "trailers"]
                and parts[4] == "occupancy" and parts[5] == "release"):
            return self.wp.release_trailer(parts[3])
        if (len(parts) == 5 and parts[:3] == ["api", "linework", "trailers"]
                and parts[4] == "occupancy"):
            return self.wp.occupy_trailer(body)
        if parts == ["api", "linework", "reset"]:
            return self.wp.reset()
        raise ServiceError(404, "route_not_found", f"no POST route for /{'/'.join(parts)}")


class BillingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], service: Service,
                 dispatch: DispatchService, cross: CrossStationService,
                 work_permits: WorkPermitService):
        super().__init__(server_address, BillingHandler)
        self.service = service
        self.dispatch = dispatch
        self.cross = cross
        self.work_permits = work_permits


def _now() -> str:
    from .timeutil import now_iso

    return now_iso()


def build_server(db_path: str = ":memory:", host: str = "127.0.0.1", port: int = 0) -> BillingHTTPServer:
    if db_path != ":memory:":
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    store = Store(db_path)
    service = Service(store)
    dispatch = DispatchService(store, service)
    cross = CrossStationService(store, service)
    work_permits = WorkPermitService(store)
    return BillingHTTPServer((host, port), service, dispatch, cross, work_permits)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Battery trailer session billing HTTP backend")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--db", default="data/billing.db")
    args = parser.parse_args(argv)
    httpd = build_server(args.db, args.host, args.port)
    actual_host, actual_port = httpd.server_address[:2]
    print(f"Battery billing API listening on http://{actual_host}:{actual_port} (db={args.db})", flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.service.store.close()
        httpd.server_close()


if __name__ == "__main__":
    main()
