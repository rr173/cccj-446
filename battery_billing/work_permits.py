"""Repair work-permit service: switch commands, out-of-order reports,
isolation permits and on-site trailer source occupancy.

Persistence model
------------------
The whole subsystem state is one versioned JSON snapshot held in
``app_kv_state``.  Every mutating request runs inside the store's
``BEGIN IMMEDIATE`` transaction under the shared store lock, so conflicting
concurrent submissions (e.g. two teams racing to occupy the same trailer or
port) are serialized and exactly one can succeed.  A restart reloads the
snapshot and continues with every issued command, report, permit and
occupancy.

Command lifecycle
-----------------
``pending`` — issued, no report yet;
``executed`` — an ``executed`` report proved it ran (and transitively proved
every prerequisite ran, even if their reports are still in the field);
``aborted`` — an ``aborted`` report confirmed it never ran and never will;
commands depending on an aborted prerequisite are aborted transitively.

Identical duplicate reports are idempotent no-ops; contradictory reports
against an already settled command are rejected and never change state, so a
late prerequisite report cannot overwrite a newer proven state.
"""

from __future__ import annotations

import threading
from typing import Any, Optional

from . import linework
from .service import ServiceError, new_id
from .storage import Store
from .timeutil import now_iso

STATE_KEY = "work_permit_state"
STATE_VERSION = 1
WORLD_LIMIT = 4096


def _serialized(method):
    """Run a whole validate-then-persist operation under the service mutex.

    Validation reads in-memory state and the transaction that persists it must
    be one atomic critical section, otherwise two racing requests can both
    pass an exclusivity check (e.g. trailer/port occupation) before either
    writes.
    """

    def wrapper(self, *args, **kwargs):
        with self._mutex:
            return method(self, *args, **kwargs)

    wrapper.__name__ = method.__name__
    wrapper.__doc__ = method.__doc__
    return wrapper


def _fresh_state() -> dict[str, Any]:
    return {
        "version": STATE_VERSION,
        "topology": None,
        "commands": [],
        "permits": [],
        "trailers": {},
        "occupancies": {},
        "counters": {"command": 0, "permit": 0},
    }


class WorkPermitService:
    def __init__(self, store: Store):
        self.store = store
        # Re-entrant so helpers can call other guarded entry points if needed;
        # every mutating public method holds this for its whole duration.
        self._mutex = threading.RLock()
        self.state: dict[str, Any] = self._load()

    # ------------------------------------------------------------ persistence
    def _load(self) -> dict[str, Any]:
        row = self.store.fetchone(
            "SELECT value FROM app_kv_state WHERE key=?", (STATE_KEY,)
        )
        if row is None:
            return _fresh_state()
        import json
        return json.loads(row["value"])

    def _save(self, conn: Any) -> None:
        import json
        payload = json.dumps(self.state, ensure_ascii=False, sort_keys=True)
        conn.execute(
            """
            INSERT INTO app_kv_state(key, value, updated_at) VALUES(?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value=excluded.value,
                                           updated_at=excluded.updated_at
            """,
            (STATE_KEY, payload, now_iso()),
        )

    def _audit(self, conn: Any, entity_type: str, entity_id: str,
               action: str, payload: dict[str, Any]) -> None:
        conn.execute(
            """
            INSERT INTO audit_log(event_id, entity_type, entity_id, action,
                                  payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (new_id("evt"), entity_type, entity_id, action,
             Store.json_dumps(payload), now_iso()),
        )

    @_serialized
    def reset(self) -> dict[str, Any]:
        """Drop the whole subsystem snapshot (local demo / test helper)."""
        with self.store.tx() as conn:
            self.state = _fresh_state()
            conn.execute("DELETE FROM app_kv_state WHERE key=?", (STATE_KEY,))
            self._audit(conn, "linework", "-", "reset", {})
        return {"ok": True}

    # ---------------------------------------------------------------- helpers
    def _topology(self) -> dict[str, Any]:
        topo = self.state.get("topology")
        if not topo:
            raise ServiceError(409, "topology_not_registered",
                               "register the site topology first")
        return topo

    def _command(self, command_id: str) -> dict[str, Any]:
        for cmd in self.state["commands"]:
            if cmd["id"] == command_id:
                return cmd
        raise ServiceError(404, "command_not_found",
                           f"command {command_id!r} does not exist")

    def _permit(self, permit_id: str) -> dict[str, Any]:
        for permit in self.state["permits"]:
            if permit["id"] == permit_id:
                return permit
        raise ServiceError(404, "permit_not_found",
                           f"work permit {permit_id!r} does not exist")

    def _trailer(self, trailer_id: str) -> dict[str, Any]:
        trailer = self.state["trailers"].get(trailer_id)
        if trailer is None:
            raise ServiceError(404, "trailer_not_registered",
                               f"trailer {trailer_id!r} is not in the local catalog")
        return trailer

    def _active_sources(self, topo: dict[str, Any]) -> list[str]:
        sources = list(topo.get("grid_sources", []))
        for trailer_id, occ in self.state["occupancies"].items():
            if occ["state"] == "occupied":
                sources.append(topo["ports"][trailer_id])
        return sources

    def _port_switch(self, topo: dict[str, Any], trailer_id: str) -> str:
        port = topo["ports"][trailer_id]
        for sid, sw in topo["switches"].items():
            if sw.get("port_of") == trailer_id or (
                sw.get("dedicated") and port in (sw["a"], sw["b"])
            ):
                return sid
        raise ServiceError(422, "dedicated_switch_missing",
                           f"port {port!r} of trailer {trailer_id!r} has no dedicated switch")

    def _confirmed_open_no_pending(self, switch_id: str) -> None:
        """Guard used at occupancy registration and release."""
        topo = self._topology()
        pending = [c for c in self.state["commands"]
                   if c["switch_id"] == switch_id and c["state"] == "pending"]
        if pending:
            raise ServiceError(
                409, "switch_unsettled",
                f"dedicated switch {switch_id!r} still has unsettled command(s): "
                + ", ".join(c["id"] for c in pending),
            )
        current = linework.definite_positions(topo, self.state["commands"])[switch_id]
        if current != linework.OPEN:
            raise ServiceError(
                409, "switch_not_confirmed_open",
                f"dedicated switch {switch_id!r} must be a confirmed open position, "
                f"current definite position is {current!r}",
            )

    def _check_permit_safety(self, topo: dict[str, Any], commands: list[dict[str, Any]],
                             extra_nodes: Optional[set[str]] = None) -> dict[str, Any]:
        permit_nodes: set[str] = set()
        for permit in self.state["permits"]:
            if permit["state"] == "active":
                permit_nodes.update(permit["nodes"])
        if extra_nodes:
            permit_nodes.update(extra_nodes)
        if not permit_nodes:
            return {"safe": True, "violations": [], "energization": {}, "world_count": 0}
        analysis = linework.safety_analysis(
            topo, commands, self._active_sources(topo), sorted(permit_nodes),
            limit=WORLD_LIMIT,
        )
        if analysis.get("truncated"):
            raise ServiceError(
                422, "state_space_too_large",
                "reachable-state enumeration hit its safety limit; settle some reports first",
            )
        return analysis

    @staticmethod
    def _violation_error(analysis: dict[str, Any]) -> ServiceError:
        first = analysis["violations"][0]
        return ServiceError(
            409,
            "permit_energization_possible",
            f"node {first['node']!r} could be energized in a reachable state; "
            "see details.affected for every endangered node and one energizing state each",
        )

    # ------------------------------------------------------------- registration
    @_serialized
    def register_topology(self, body: dict[str, Any]) -> dict[str, Any]:
        if self.state.get("topology") is not None:
            raise ServiceError(409, "topology_already_registered",
                               "the site topology has already been registered; reset to replace it")
        nodes = body.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            raise ServiceError(422, "invalid_topology", "nodes must be a non-empty list")
        node_set = set(nodes)
        if len(node_set) != len(nodes):
            raise ServiceError(422, "invalid_topology", "node ids must be unique")

        links = body.get("links", [])
        if not isinstance(links, list) or any(
            not (isinstance(x, list) and len(x) == 2) for x in links
        ):
            raise ServiceError(422, "invalid_topology", "links must be [a, b] pairs")

        raw_switches = body.get("switches", [])
        if not isinstance(raw_switches, list):
            raise ServiceError(422, "invalid_topology", "switches must be a list of objects")
        switches: dict[str, Any] = {}
        dedicated_ports: set[str] = set()
        for sw in raw_switches:
            sid = sw.get("id")
            if not sid or sid in switches:
                raise ServiceError(422, "invalid_topology", f"bad or duplicate switch id {sid!r}")
            if sw.get("a") not in node_set or sw.get("b") not in node_set:
                raise ServiceError(422, "invalid_topology",
                                   f"switch {sid!r} endpoints must be registered nodes")
            initial = sw.get("initial")
            if initial not in linework.VALID_POSITIONS:
                raise ServiceError(422, "invalid_topology",
                                   f"switch {sid!r} initial must be open or closed")
            entry = {"a": sw["a"], "b": sw["b"], "initial": initial}
            if sw.get("dedicated"):
                entry["dedicated"] = True
            port_of = sw.get("port_of")
            if port_of is not None:
                entry["port_of"] = port_of
                dedicated_ports.add(sw["a"] if sw["b"] == sw.get("port_node") else sw["b"])
            switches[sid] = entry

        grid_sources = body.get("grid_sources", [])
        if not isinstance(grid_sources, list) or any(n not in node_set for n in grid_sources):
            raise ServiceError(422, "invalid_topology", "grid_sources must be registered nodes")
        if not grid_sources:
            raise ServiceError(422, "invalid_topology",
                               "at least one always-available grid source is required")

        ports = body.get("ports", {})
        if not isinstance(ports, dict):
            raise ServiceError(422, "invalid_topology",
                               "ports must be an object trailer_id -> node")
        for trailer_id, node in ports.items():
            if node not in node_set:
                raise ServiceError(422, "invalid_topology",
                                   f"port node {node!r} of {trailer_id!r} is not registered")
        # Each trailer port must have exactly one dedicated switch, initially open.
        for trailer_id, node in ports.items():
            owners = [sid for sid, sw in switches.items()
                      if sw.get("port_of") == trailer_id
                      or (sw.get("dedicated") and node in (sw["a"], sw["b"]))]
            if len(owners) != 1:
                raise ServiceError(
                    422, "dedicated_switch_missing",
                    f"trailer port {node!r} ({trailer_id}) needs exactly one dedicated switch",
                )
            if switches[owners[0]]["initial"] != linework.OPEN:
                raise ServiceError(
                    422, "dedicated_switch_must_start_open",
                    f"dedicated switch {owners[0]!r} must be initially open",
                )

        topo = {
            "nodes": list(nodes),
            "links": [list(pair) for pair in links],
            "switches": switches,
            "grid_sources": list(grid_sources),
            "ports": dict(ports),
        }
        linework.validate_topology(topo)
        with self.store.tx() as conn:
            self.state["topology"] = topo
            self._save(conn)
            self._audit(conn, "linework", "topology", "register_topology",
                        {"nodes": len(nodes), "switches": len(switches),
                         "ports": ports, "grid_sources": grid_sources})
        return {"ok": True, "topology": topo}

    def get_topology(self) -> dict[str, Any]:
        return self._topology()

    # ------------------------------------------------------------- switch cmds
    @_serialized
    def issue_command(self, body: dict[str, Any]) -> dict[str, Any]:
        topo = self._topology()
        switch_id = body.get("switch_id")
        if switch_id not in topo["switches"]:
            raise ServiceError(404, "switch_not_found",
                               f"switch {switch_id!r} is not part of the topology")
        target = body.get("target")
        if target not in linework.VALID_POSITIONS:
            raise ServiceError(422, "invalid_target", "target must be open or closed")
        prereqs = body.get("prereqs", [])
        if not isinstance(prereqs, list) or any(not isinstance(x, str) for x in prereqs):
            raise ServiceError(422, "invalid_prereqs", "prereqs must be a list of command ids")
        known = {c["id"] for c in self.state["commands"]}
        unknown = [p for p in prereqs if p not in known]
        if unknown:
            raise ServiceError(404, "prereq_not_found",
                               f"unknown prerequisite command id(s): {unknown}")
        if len(set(prereqs)) != len(prereqs):
            raise ServiceError(422, "invalid_prereqs", "duplicate prerequisite ids")
        # A command depending on a command known unable to execute can never run.
        by_id = {c["id"]: c for c in self.state["commands"]}
        if any(by_id[p]["state"] == "aborted" for p in prereqs):
            raise ServiceError(409, "prereq_aborted",
                               "at least one prerequisite is confirmed never to execute")
        # Prerequisites always reference earlier command ids (they must exist
        # before issuance), so the prerequisite graph is structurally acyclic.

        # The previous command on the same switch must be settled first.
        if any(c["switch_id"] == switch_id and c["state"] == "pending"
               for c in self.state["commands"]):
            raise ServiceError(
                409, "switch_command_outstanding",
                f"switch {switch_id!r} already has an unsettled command; report it first",
            )

        # An unregistered trailer source can never be closed in.
        if target == linework.CLOSED:
            sw = topo["switches"][switch_id]
            port_of = sw.get("port_of")
            if port_of is None and sw.get("dedicated"):
                port_of = next(
                    (tid for tid, node in topo["ports"].items()
                     if node in (sw["a"], sw["b"])), None,
                )
            if port_of is not None:
                occ = self.state["occupancies"].get(port_of)
                if occ is None or occ["state"] != "occupied":
                    raise ServiceError(
                        409, "trailer_not_registered_as_source",
                        f"dedicated switch {switch_id!r} cannot close: trailer {port_of!r} "
                        "is not registered as an on-site source",
                    )

        self.state["counters"]["command"] += 1
        command = {
            "id": f"CMD-{self.state['counters']['command']:04d}",
            "switch_id": switch_id,
            "target": target,
            "prereqs": list(prereqs),
            "state": "pending",
            "issued_at": now_iso(),
            "reported_at": None,
            "event_id": body.get("event_id"),
        }

        # Every new command must keep every still-valid permit isolated in
        # every reachable world — including worlds where in-flight commands
        # execute in any order consistent with their prerequisites.
        analysis = self._check_permit_safety(topo, self.state["commands"] + [command])
        if not analysis["safe"]:
            # Command numbers are monotonic and never reused: a rejected
            # order still consumes its number so later ids stay comparable.
            err = self._violation_error(analysis)
            err.payload = {"affected": analysis["violations"]}
            raise err

        with self.store.tx() as conn:
            self.state["commands"].append(command)
            self._save(conn)
            self._audit(conn, "switch_command", command["id"], "issue", command)
        return {"ok": True, "command": command}

    @_serialized
    def report_command(self, command_id: str, body: dict[str, Any]) -> dict[str, Any]:
        command = self._command(command_id)
        result = body.get("result")
        if result not in ("executed", "aborted"):
            raise ServiceError(422, "invalid_report",
                               "result must be 'executed' or 'aborted'")

        if command["state"] != "pending":
            # Identical repeat: idempotent no-op. Contradiction: rejected.
            if command["state"] == result:
                return {"ok": True, "effect": "duplicate_noop", "command": command}
            raise ServiceError(
                409, "report_contradiction",
                f"command {command_id!r} is already settled as {command['state']!r}; "
                f"a {result!r} report contradicts it and is ignored",
            )

        if result == "executed":
            self._apply_executed(command)
            effect = "settled_executed"
        else:
            self._apply_aborted(command)
            effect = "settled_aborted"

        with self.store.tx() as conn:
            self._save(conn)
            self._audit(conn, "switch_command", command["id"], f"report_{result}",
                        {"command_id": command_id, "result": result,
                         "event_id": body.get("event_id")})
        return {"ok": True, "effect": effect, "command": command,
                "commands": self.state["commands"]}

    def _apply_executed(self, command: dict[str, Any]) -> None:
        by_id = {c["id"]: c for c in self.state["commands"]}
        # All prerequisites must have actually executed. A settled-aborted
        # prereq makes this report contradictory; pending prereqs are proven
        # executed transitively by the field ordering rule.
        for pid in command["prereqs"]:
            prereq = by_id[pid]
            if prereq["state"] == "aborted":
                raise ServiceError(
                    409, "report_contradiction",
                    f"command {command['id']!r} cannot be executed: prerequisite "
                    f"{pid!r} is confirmed never to execute",
                )
        for pid in command["prereqs"]:
            prereq = by_id[pid]
            if prereq["state"] == "pending":
                self._apply_executed(prereq)
        command["state"] = "executed"
        command["reported_at"] = now_iso()

    def _apply_aborted(self, command: dict[str, Any]) -> None:
        command["state"] = "aborted"
        command["reported_at"] = now_iso()
        # Everything that can no longer execute is settled as aborted too.
        changed = True
        while changed:
            changed = False
            by_id = {c["id"]: c for c in self.state["commands"]}
            for other in self.state["commands"]:
                if other["state"] != "pending":
                    continue
                if any(by_id[pid]["state"] == "aborted" for pid in other["prereqs"]):
                    other["state"] = "aborted"
                    other["reported_at"] = now_iso()
                    other["abort_reason"] = "prerequisite aborted"
                    changed = True

    # ------------------------------------------------------------- work permits
    @_serialized
    def issue_permit(self, body: dict[str, Any]) -> dict[str, Any]:
        topo = self._topology()
        team = body.get("team")
        if not isinstance(team, str) or not team.strip():
            raise ServiceError(422, "invalid_permit", "team must be a non-empty string")
        nodes = body.get("nodes")
        if not isinstance(nodes, list) or not nodes:
            raise ServiceError(422, "invalid_permit",
                               "nodes must be a non-empty list of contact ids")
        unknown = [n for n in nodes if n not in set(topo["nodes"])]
        if unknown:
            raise ServiceError(404, "node_not_found",
                               f"unknown permit node(s): {unknown}")
        if len(set(nodes)) != len(nodes):
            raise ServiceError(422, "invalid_permit", "permit nodes must be unique")

        analysis = self._check_permit_safety(topo, self.state["commands"],
                                             extra_nodes=set(nodes))
        if not analysis["safe"]:
            err = self._violation_error(analysis)
            err.payload = {"affected": analysis["violations"]}
            raise err

        self.state["counters"]["permit"] += 1
        permit = {
            "id": f"WP-{self.state['counters']['permit']:04d}",
            "team": team,
            "nodes": list(nodes),
            "state": "active",
            "issued_at": now_iso(),
            "returned_at": None,
            "issuance_world_count": analysis["world_count"],
            "event_id": body.get("event_id"),
        }
        with self.store.tx() as conn:
            self.state["permits"].append(permit)
            self._save(conn)
            self._audit(conn, "work_permit", permit["id"], "issue", permit)
        return {"ok": True, "permit": permit}

    @_serialized
    def return_permit(self, permit_id: str, body: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        permit = self._permit(permit_id)
        if permit["state"] != "active":
            return {"ok": True, "effect": "already_returned", "permit": permit}
        # Overlapping permits are independent: every team must hand its own
        # ticket back; returning one never closes another.
        with self.store.tx() as conn:
            permit["state"] = "returned"
            permit["returned_at"] = now_iso()
            self._save(conn)
            self._audit(conn, "work_permit", permit["id"], "return",
                        {"permit_id": permit_id})
        return {"ok": True, "effect": "returned", "permit": permit}

    def list_permits(self) -> list[dict[str, Any]]:
        return list(self.state["permits"])

    def get_permit(self, permit_id: str) -> dict[str, Any]:
        return self._permit(permit_id)

    # --------------------------------------------------------------- trailers
    @_serialized
    def register_trailer(self, body: dict[str, Any]) -> dict[str, Any]:
        topo = self._topology()
        trailer_id = body.get("trailer_id")
        if not isinstance(trailer_id, str) or not trailer_id.strip():
            raise ServiceError(422, "invalid_trailer", "trailer_id is required")
        if trailer_id in self.state["trailers"]:
            raise ServiceError(409, "trailer_already_registered",
                               f"trailer {trailer_id!r} is already in the local catalog")
        port = body.get("port")
        if port not in set(topo["nodes"]):
            raise ServiceError(404, "port_not_found",
                               f"port {port!r} is not a registered node")
        if topo["ports"].get(trailer_id) != port:
            raise ServiceError(422, "port_mismatch",
                               f"topology maps trailer {trailer_id!r} to "
                               f"{topo['ports'].get(trailer_id)!r}, not {port!r}")
        if any(t["port"] == port for t in self.state["trailers"].values()):
            raise ServiceError(409, "port_already_taken",
                               f"port {port!r} is already bound to another trailer")
        # The dedicated switch exists and starts open (validated at topology
        # registration); remember it on the record.
        switch_id = self._port_switch(topo, trailer_id)
        trailer = {
            "id": trailer_id,
            "port": port,
            "dedicated_switch": switch_id,
            # Station commitment gates: a trailer the station can currently
            # promise, without a power-use permit, not in the emergency pool
            # and not tied to a cross-station transfer.
            "committable": bool(body.get("committable", True)),
            "permit_occupied": bool(body.get("permit_occupied", False)),
            "in_emergency_pool": bool(body.get("in_emergency_pool", False)),
            "transfer_pending": bool(body.get("transfer_pending", False)),
            "registered_at": now_iso(),
        }
        with self.store.tx() as conn:
            self.state["trailers"][trailer_id] = trailer
            self._save(conn)
            self._audit(conn, "linework_trailer", trailer_id, "register", trailer)
        return {"ok": True, "trailer": trailer}

    @_serialized
    def set_trailer_flag(self, trailer_id: str, flag: str, value: bool) -> dict[str, Any]:
        trailer = self._trailer(trailer_id)
        if self.state["occupancies"].get(trailer_id, {}).get("state") == "occupied":
            raise ServiceError(
                409, "trailer_occupied",
                f"trailer {trailer_id!r} is occupied as an on-site source; release it "
                "before changing commitment / permit / pool / transfer state",
            )
        if flag not in ("committable", "permit_occupied",
                        "in_emergency_pool", "transfer_pending"):
            raise ServiceError(422, "unknown_flag", f"unknown trailer flag {flag!r}")
        with self.store.tx() as conn:
            trailer[flag] = bool(value)
            self._save(conn)
            self._audit(conn, "linework_trailer", trailer_id, f"set_{flag}",
                        {"flag": flag, "value": bool(value)})
        return {"ok": True, "trailer": trailer}

    @_serialized
    def occupy_trailer(self, body: dict[str, Any]) -> dict[str, Any]:
        topo = self._topology()
        trailer_id = body.get("trailer_id")
        trailer = self._trailer(trailer_id)
        existing = self.state["occupancies"].get(trailer_id)
        if existing is not None and existing["state"] == "occupied":
            raise ServiceError(409, "trailer_already_occupied",
                               f"trailer {trailer_id!r} is already occupied")
        # Only a trailer this station can promise, with no power-use permit
        # occupation and not in the emergency pool / a cross-station transfer.
        blockers = []
        if not trailer["committable"]:
            blockers.append("not_committable")
        if trailer["permit_occupied"]:
            blockers.append("power_permit_occupied")
        if trailer["in_emergency_pool"]:
            blockers.append("in_emergency_pool")
        if trailer["transfer_pending"]:
            blockers.append("cross_station_transfer_pending")
        if blockers:
            raise ServiceError(409, "trailer_not_available",
                               f"trailer {trailer_id!r} cannot be promised: {blockers}")
        # A port cannot serve two trailers at once.
        for tid, occ in self.state["occupancies"].items():
            if occ["state"] == "occupied" and self.state["trailers"][tid]["port"] == trailer["port"]:
                raise ServiceError(409, "port_already_occupied",
                                   f"port {trailer['port']!r} is already occupied by {tid!r}")
        switch_id = trailer["dedicated_switch"]
        self._confirmed_open_no_pending(switch_id)
        occupancy = {
            "trailer_id": trailer_id,
            "port": trailer["port"],
            "dedicated_switch": switch_id,
            "state": "occupied",
            "baseline_switch_position": linework.OPEN,
            "occupied_at": now_iso(),
            "released_at": None,
            "event_id": body.get("event_id"),
        }
        with self.store.tx() as conn:
            self.state["occupancies"][trailer_id] = occupancy
            self._save(conn)
            self._audit(conn, "linework_occupancy", trailer_id, "occupy", occupancy)
        return {"ok": True, "occupancy": occupancy,
                "active_sources": self._active_sources(topo)}

    @_serialized
    def release_trailer(self, trailer_id: str) -> dict[str, Any]:
        if trailer_id not in self.state["occupancies"]:
            raise ServiceError(404, "occupancy_not_found",
                               f"trailer {trailer_id!r} has no occupancy record")
        occ = self.state["occupancies"][trailer_id]
        if occ["state"] != "occupied":
            return {"ok": True, "effect": "already_released", "occupancy": occ}
        # Only when the dedicated switch is back at the same confirmed-open
        # position with nothing outstanding may the occupancy be lifted.
        self._confirmed_open_no_pending(occ["dedicated_switch"])
        with self.store.tx() as conn:
            occ["state"] = "released"
            occ["released_at"] = now_iso()
            self._save(conn)
            self._audit(conn, "linework_occupancy", trailer_id, "release",
                        {"trailer_id": trailer_id})
        return {"ok": True, "effect": "released", "occupancy": occ}

    # ------------------------------------------------------------------ query
    def status(self) -> dict[str, Any]:
        topo = self.state.get("topology")
        if not topo:
            return {
                "topology_registered": False,
                "commands": [],
                "permits": [],
                "trailers": list(self.state["trailers"].values()),
                "occupancies": list(self.state["occupancies"].values()),
            }
        active_sources = self._active_sources(topo)
        analysis = linework.safety_analysis(
            topo, self.state["commands"], active_sources,
            permit_nodes=[], limit=WORLD_LIMIT,
        )
        pending = [c for c in self.state["commands"] if c["state"] == "pending"]
        return {
            "topology_registered": True,
            "topology": topo,
            "active_sources": active_sources,
            "grid_sources": list(topo.get("grid_sources", [])),
            "switch_positions": {
                "definite": linework.definite_positions(topo, self.state["commands"]),
            },
            "energization": analysis["energization"],
            "reachable_world_count": analysis["world_count"],
            "commands": self.state["commands"],
            "pending_commands": pending,
            "permits": self.state["permits"],
            "active_permits": [p["id"] for p in self.state["permits"]
                               if p["state"] == "active"],
            "trailers": list(self.state["trailers"].values()),
            "occupancies": list(self.state["occupancies"].values()),
        }

    def get_command(self, command_id: str) -> dict[str, Any]:
        return self._command(command_id)
