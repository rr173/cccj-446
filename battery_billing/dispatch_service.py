"""Emergency dispatch service: rounds, reservations, slot commands and reveals.

This layer sits beside the billing :class:`Service`.  Emergency energy is
book-keeping for the round only (opening measured balance, charging, service
deductions); physical measurement still flows through the existing handover /
energy-supply interfaces, which are referenced when a trailer leaves the pool.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Mapping, Optional, Sequence

from . import dispatch as eng
from .service import Service, ServiceError, as_dict, as_integer, new_id
from .storage import Store
from .timeutil import now_iso


def content_hash(payload: Any) -> str:
    raw = Store.json_dumps(payload).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class DispatchService:
    def __init__(self, store: Store, billing: Service):
        self.store = store
        self.billing = billing

    # ------------------------------------------------------------ helpers
    @staticmethod
    def _int(value: Any, field: str) -> int:
        return as_integer(value, field)

    def _event_lookup(self, conn: Any, event_id: Optional[str]) -> Optional[dict[str, Any]]:
        if not event_id:
            return None
        row = conn.execute(
            "SELECT * FROM dispatch_events WHERE event_id=?", (event_id,)
        ).fetchone()
        if row is None:
            return None
        return {"action": row["action"], "content_hash": row["content_hash"],
                "result": json.loads(row["result_json"])}

    def _idempotent(self, conn: Any, event_id: Optional[str], payload: Any) -> Optional[dict[str, Any]]:
        """Return the original result for a replayed identical event, else raise."""
        if not event_id:
            return None
        seen = self._event_lookup(conn, event_id)
        if seen is None:
            return None
        digest = content_hash(payload)
        if seen["content_hash"] != digest:
            raise ServiceError(
                409, "idempotency_conflict",
                f"event_id {event_id} was already used with different content",
            )
        return seen["result"]

    def _record_event(self, conn: Any, round_id: str, event_id: Optional[str],
                      action: str, payload: Any, result: Any) -> None:
        conn.execute(
            """
            INSERT INTO dispatch_events(id,round_id,event_id,action,content_hash,result_json,created_at)
            VALUES(?,?,?,?,?,?,?)
            """,
            (new_id("DEVT"), round_id, event_id, action, content_hash(payload),
             Store.json_dumps(result), now_iso()),
        )

    def _require_round(self, conn: Any, round_id: str) -> Any:
        row = conn.execute("SELECT * FROM dispatch_rounds WHERE id=?", (round_id,)).fetchone()
        if row is None:
            raise ServiceError(404, "round_not_found", f"dispatch round {round_id} does not exist")
        return row

    # ------------------------------------------------------------ setup
    def create_round(self, data: Mapping[str, Any]) -> dict[str, Any]:
        rid = data.get("id") or new_id("RND")
        event_id = data.get("event_id")
        payload = {k: v for k, v in dict(data).items() if k != "event_id"}
        with self.store.tx() as conn:
            replay = self._idempotent(conn, event_id, payload)
            if replay is not None:
                return replay
            active = conn.execute(
                "SELECT id FROM dispatch_rounds WHERE state != 'closed' LIMIT 1"
            ).fetchone()
            if active is not None:
                raise ServiceError(
                    409, "round_already_active",
                    f"close round {active['id']} before opening a new one",
                )
            cfg = self._validate_round_payload(conn, data)
            ts = now_iso()
            conn.execute(
                """
                INSERT INTO dispatch_rounds(id,state,first_slot,last_slot,start_time,end_time,
                    reveal_slot,cursor_slot,locations_json,lines_json,chargers_json,scenarios_json,
                    actual_scenario_id,revealed_at,content_hash,created_at,updated_at)
                VALUES(?, 'open', ?,?,?,?,?,0,?,?,?,?,NULL,NULL,?,?,?)
                """,
                (rid, cfg["first_slot"], cfg["last_slot"], cfg["start_time"], cfg["end_time"],
                 cfg["reveal_slot"], Store.json_dumps(cfg["locations"]),
                 Store.json_dumps([vars(x) for x in cfg["lines"]]),
                 Store.json_dumps([vars(x) for x in cfg["chargers"]]),
                 Store.json_dumps([{"id": s.id, "disabled_lines": sorted(s.disabled_lines)}
                                   for s in cfg["scenarios"]]),
                 content_hash(payload), ts, ts),
            )
            for entry in cfg["pool"]:
                conn.execute(
                    """
                    INSERT INTO dispatch_pool(round_id,trailer_id,start_location,opening_balance,
                        battery_cap,released_at,handover_id,release_note)
                    VALUES(?,?,?,?,?,NULL,NULL,'')
                    """,
                    (rid, entry["trailer_id"], entry["start_location"],
                     entry["opening_balance"], entry["cap"]),
                )
            result = self._round_view(conn, rid)
            self._record_event(conn, rid, event_id, "round.create", payload, result)
        return result

    def _validate_round_payload(self, conn: Any, data: Mapping[str, Any]) -> dict[str, Any]:
        first = self._int(data.get("first_slot", 0), "first_slot")
        last = self._int(data["last_slot"], "last_slot")
        if first < 0 or last < first:
            raise ServiceError(422, "invalid_slot_window", "need 0 <= first_slot <= last_slot")
        reveal = self._int(data["reveal_slot"], "reveal_slot")
        if not (first <= reveal <= last):
            raise ServiceError(422, "invalid_reveal_slot",
                               "reveal_slot must lie inside the round window")
        if not data.get("start_time") or not data.get("end_time"):
            raise ServiceError(422, "time_window_required", "start_time and end_time are required")

        locations = [str(x) for x in data.get("locations", [])]
        if not locations or len(set(locations)) != len(locations):
            raise ServiceError(422, "invalid_locations",
                               "locations must be a non-empty list without duplicates")
        location_set = set(locations)

        lines: list[eng.Line] = []
        line_ids: set[str] = set()
        for item in data.get("lines", []):
            lid = str(item["id"])
            if lid in line_ids:
                raise ServiceError(422, "duplicate_line_id", lid)
            line_ids.add(lid)
            origin, destination = str(item["origin"]), str(item["destination"])
            distance = self._int(item["distance_slots"], "distance_slots")
            if origin not in location_set or destination not in location_set:
                raise ServiceError(422, "unknown_line_endpoint", lid)
            if distance <= 0:
                raise ServiceError(422, "invalid_distance",
                                   f"line {lid} distance_slots must be a positive integer")
            lines.append(eng.Line(lid, origin, destination, distance))

        chargers: list[eng.Charger] = []
        charger_ids: set[str] = set()
        for item in data.get("chargers", []):
            cid = str(item["id"])
            if cid in charger_ids:
                raise ServiceError(422, "duplicate_charger_id", cid)
            charger_ids.add(cid)
            location = str(item["location"])
            rate = self._int(item["charge_per_slot"], "charge_per_slot")
            if location not in location_set:
                raise ServiceError(422, "unknown_charger_location", cid)
            if rate <= 0:
                raise ServiceError(422, "invalid_charge_rate",
                                   f"charger {cid} charge_per_slot must be positive")
            chargers.append(eng.Charger(cid, location, rate))

        scenarios_raw = data.get("scenarios", [])
        if not scenarios_raw:
            raise ServiceError(422, "scenarios_required",
                               "at least one mutually exclusive road scenario is required")
        scenarios: list[eng.Scenario] = []
        scenario_ids: set[str] = set()
        for item in scenarios_raw:
            sid = str(item["id"])
            if sid in scenario_ids:
                raise ServiceError(422, "duplicate_scenario_id", sid)
            scenario_ids.add(sid)
            disabled = frozenset(str(x) for x in item.get("disabled_lines", []))
            unknown = disabled - line_ids
            if unknown:
                raise ServiceError(422, "unknown_disabled_line", sorted(unknown)[0])
            scenarios.append(eng.Scenario(sid, disabled))

        pool_raw = data.get("pool", [])
        if not pool_raw:
            raise ServiceError(422, "pool_required", "at least one trailer must enter the pool")
        pool: list[dict[str, Any]] = []
        pool_ids: set[str] = set()
        for item in pool_raw:
            tid = str(item["trailer_id"])
            if tid in pool_ids:
                raise ServiceError(422, "duplicate_pool_trailer", tid)
            pool_ids.add(tid)
            trailer = conn.execute("SELECT * FROM trailers WHERE id=?", (tid,)).fetchone()
            if trailer is None:
                raise ServiceError(404, "trailer_not_found", tid)
            start_location = str(item["start_location"])
            if start_location not in location_set:
                raise ServiceError(422, "unknown_pool_location", tid)
            cap = self._int(item["battery_cap"], "battery_cap")
            if cap <= 0:
                raise ServiceError(422, "invalid_battery_cap", tid)
            outstanding = conn.execute(
                """
                SELECT COALESCE(SUM(p.permit_kwh), 0) AS total
                FROM permit_revisions p
                JOIN sessions s ON s.id = p.session_id
                WHERE s.trailer_id=? AND p.state='reserved'
                """,
                (tid,),
            ).fetchone()["total"]
            if int(outstanding) > 0:
                raise ServiceError(
                    409, "outstanding_permit",
                    f"trailer {tid} still holds {outstanding} kWh of reserved old permits",
                )
            already = conn.execute(
                "SELECT round_id FROM dispatch_pool WHERE trailer_id=? AND released_at IS NULL",
                (tid,),
            ).fetchone()
            if already is not None:
                raise ServiceError(
                    409, "trailer_already_pooled",
                    f"trailer {tid} is still in round {already['round_id']}",
                )
            # A trailer pending cross-station handover or held elsewhere cannot
            # enter a new emergency pool.
            self.billing._gate_local_commitment(conn, tid, "emergency pool entry")
            # The opening balance is the measured balance of the current ledger
            # segment (or the whole legacy ledger when custody is not configured).
            balance = self.billing.segment_balance(conn, tid)
            if balance < 0 or balance > cap:
                raise ServiceError(
                    422, "invalid_opening_balance",
                    f"trailer {tid} measured balance {balance} outside [0, {cap}]",
                )
            pool.append({"trailer_id": tid, "start_location": start_location,
                         "opening_balance": balance, "cap": cap})

        return {
            "first_slot": first, "last_slot": last, "reveal_slot": reveal,
            "start_time": str(data["start_time"]), "end_time": str(data["end_time"]),
            "locations": locations, "lines": lines, "chargers": chargers,
            "scenarios": scenarios, "pool": pool,
        }

    # ------------------------------------------------------------ model loading
    def _load_model(self, conn: Any, round_row: Any) -> dict[str, Any]:
        lines = [eng.Line(**x) for x in json.loads(round_row["lines_json"])]
        chargers = [eng.Charger(**x) for x in json.loads(round_row["chargers_json"])]
        scenarios = [
            eng.Scenario(x["id"], frozenset(x["disabled_lines"]))
            for x in json.loads(round_row["scenarios_json"])
        ]
        pool_rows = conn.execute(
            "SELECT * FROM dispatch_pool WHERE round_id=? ORDER BY trailer_id",
            (round_row["id"],),
        ).fetchall()
        trailers = {
            r["trailer_id"]: (r["start_location"], int(r["opening_balance"]), int(r["battery_cap"]))
            for r in pool_rows
        }
        order_rows = conn.execute(
            "SELECT * FROM dispatch_requests WHERE round_id=? AND status='accepted' ORDER BY id",
            (round_row["id"],),
        ).fetchall()
        orders = [
            eng.Order(r["id"], r["location"], int(r["earliest_slot"]), int(r["latest_slot"]),
                      int(r["duration_slots"]), int(r["energy_kwh"]))
            for r in order_rows
        ]
        cmd_rows = conn.execute(
            "SELECT * FROM dispatch_commands WHERE round_id=? ORDER BY slot, trailer_id",
            (round_row["id"],),
        ).fetchall()
        commands = [self._command_action(r) for r in cmd_rows]
        return {
            "lines": lines, "chargers": chargers, "scenarios": scenarios,
            "trailers": trailers, "orders": orders, "commands": commands,
            "locations": json.loads(round_row["locations_json"]),
            "pool_rows": pool_rows,
        }

    @staticmethod
    def _command_action(row: Any) -> dict[str, Any]:
        action = {
            "at": int(row["slot"]), "trailer_id": row["trailer_id"], "type": row["type"],
        }
        for key, col in (("line_id", "line_id"), ("charger_id", "charger_id"),
                         ("order_id", "order_id"), ("energy", "energy_kwh"),
                         ("duration", "duration_slots"), ("location", "location")):
            if row[col] is not None:
                action[key] = row[col]
        return action

    # ------------------------------------------------------------ planning
    def _plan(self, model: Mapping[str, Any], round_row: Any,
              scenario: Optional[eng.Scenario] = None,
              extra_orders: Optional[Sequence[eng.Order]] = None) -> eng._SearchOutcome:
        orders = list(model["orders"])
        if extra_orders:
            orders.extend(extra_orders)
        if scenario is not None:
            return eng.solve_scenario(
                model["lines"], model["chargers"], scenario,
                int(round_row["reveal_slot"]), orders, model["trailers"],
                int(round_row["last_slot"]), forced=model["commands"],
            )
        return None  # multi-scenario handled by callers

    def _feasibility(self, model: Mapping[str, Any], round_row: Any,
                     extra_orders: Optional[Sequence[eng.Order]] = None) -> dict[str, Any]:
        """Per-scenario plans plus the required common pre-reveal prefix.

        The common prefix is discovered iteratively: candidate actions before
        the reveal are fixed for every scenario, and solving continues until a
        fixed sequence that all scenarios share is reached.
        """
        orders = list(model["orders"]) + list(extra_orders or [])
        reveal = int(round_row["reveal_slot"])
        last = int(round_row["last_slot"])
        fixed_commands = list(model["commands"])  # flat list of action dicts
        fixed_pre = [a for a in fixed_commands if int(a["at"]) < reveal]
        prefix: list[dict[str, Any]] = list(fixed_pre)
        outcomes = eng.solve_all_scenarios(
            model["lines"], model["chargers"], model["scenarios"], reveal, orders,
            model["trailers"], last, forced=fixed_commands,
        )
        if not all(o.plan is not None for o in outcomes.values()):
            return {
                "feasible": False,
                "plans": {sid: (o.plan or []) for sid, o in outcomes.items()},
                "limited": {sid: o.limited for sid, o in outcomes.items()},
                "common_prefix": prefix,
            }
        plans = {sid: list(o.plan or []) for sid, o in outcomes.items()}
        # Extend the shared prefix slot by slot with candidate actions.
        fixed_slots = sorted({int(a["at"]) for a in fixed_pre})
        start_slot = (max(fixed_slots) + 1) if fixed_slots else 0
        for slot in range(start_slot, reveal):
            per_slot = {
                sid: {a["trailer_id"]: a for a in plan if int(a["at"]) == slot}
                for sid, plan in plans.items()
            }
            signatures = {
                frozenset((vid, eng._action_signature(a)) for vid, a in actions.items())
                for actions in per_slot.values()
            }
            if len(signatures) != 1:
                break
            shared = next(iter(per_slot.values()))
            candidate = [shared[vid] for vid in sorted(shared)]
            trial_forced = list(prefix) + candidate
            trial = eng.solve_all_scenarios(
                model["lines"], model["chargers"], model["scenarios"], reveal, orders,
                model["trailers"], last, forced=trial_forced,
            )
            if not all(o.plan is not None for o in trial.values()):
                break
            prefix.extend(candidate)
            plans = {sid: list(o.plan or []) for sid, o in trial.items()}
            outcomes = trial
        feasible = all(o.plan is not None for o in outcomes.values())
        if feasible and not self._prefix_covers(prefix, fixed_pre):
            feasible = False
        # A search that hit the node limit without proving a plan cannot be
        # trusted as feasible; it is reported via ``search_limited`` and the
        # conservative result is infeasible.
        return {
            "feasible": feasible and not any(o.limited for o in outcomes.values()),
            "plans": plans,
            "limited": {sid: o.limited for sid, o in outcomes.items()},
            "common_prefix": prefix,
        }

    @staticmethod
    def _prefix_covers(prefix: Sequence[Mapping[str, Any]],
                       fixed: Sequence[Mapping[str, Any]]) -> bool:
        prefix_by_slot: dict[int, dict[str, Mapping[str, Any]]] = {}
        for action in prefix:
            prefix_by_slot.setdefault(int(action["at"]), {})[action["trailer_id"]] = action
        for action in fixed:
            slot = int(action["at"])
            match = prefix_by_slot.get(slot, {}).get(action["trailer_id"])
            if match is None:
                return False
            if eng._action_signature(match) != eng._action_signature(action):
                return False
        return True

    # ------------------------------------------------------------ reservations
    def add_request(self, round_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        req_id = data.get("id") or new_id("REQ")
        event_id = data.get("event_id")
        payload = {k: v for k, v in dict(data).items() if k != "event_id"}
        pending_rejection: Optional[ServiceError] = None
        with self.store.tx() as conn:
            replay = self._idempotent(conn, event_id, payload)
            if replay is not None:
                return replay
            round_row = self._require_round(conn, round_id)
            if round_row["state"] == "closed":
                raise ServiceError(409, "round_closed", "the round has been closed")
            if conn.execute("SELECT 1 FROM dispatch_requests WHERE id=?", (req_id,)).fetchone():
                raise ServiceError(409, "request_exists", f"request {req_id} already exists")
            model = self._load_model(conn, round_row)
            location = str(data["location"])
            if location not in model["locations"]:
                raise ServiceError(422, "unknown_request_location", location)
            earliest = self._int(data["earliest_slot"], "earliest_slot")
            latest = self._int(data["latest_slot"], "latest_slot")
            duration = self._int(data["duration_slots"], "duration_slots")
            energy = self._int(data["energy_kwh"], "energy_kwh")
            first, last = int(round_row["first_slot"]), int(round_row["last_slot"])
            if not (first <= earliest <= latest <= last):
                raise ServiceError(422, "invalid_request_window",
                                   "need first_slot <= earliest <= latest <= last_slot")
            if duration <= 0 or earliest + duration > last + 1:
                raise ServiceError(422, "invalid_request_duration",
                                   "duration must be positive and finish inside the round")
            if energy <= 0:
                raise ServiceError(422, "invalid_request_energy", "energy_kwh must be positive")
            if energy > max(cap for _, _, cap in model["trailers"].values()):
                raise ServiceError(
                    409, "reservation_infeasible",
                    "no trailer battery ceiling can hold the full order energy",
                )
            candidate = eng.Order(req_id, location, earliest, latest, duration, energy)
            actual = round_row["actual_scenario_id"]
            if actual:
                scenario = next(s for s in model["scenarios"] if s.id == actual)
                outcome = eng.solve_scenario(
                    model["lines"], model["chargers"], scenario,
                    int(round_row["reveal_slot"]),
                    model["orders"] + [candidate], model["trailers"],
                    int(round_row["last_slot"]), forced=model["commands"],
                )
                feasibility = {
                    "feasible": outcome.plan is not None and not outcome.limited,
                    "plans": {actual: outcome.plan or []},
                    "common_prefix": [],
                    "limited": {actual: outcome.limited},
                }
            else:
                feasibility = self._feasibility(model, round_row, [candidate])

            ts = now_iso()
            if not feasibility["feasible"]:
                conn.execute(
                    """
                    INSERT INTO dispatch_requests(id,round_id,location,earliest_slot,latest_slot,
                        duration_slots,energy_kwh,status,reject_reason,event_id,created_at)
                    VALUES(?,?,?,?,?,?,?, 'rejected', ?, ?, ?)
                    """,
                    (req_id, round_id, location, earliest, latest, duration, energy,
                     "no feasible plan across all possible scenarios", event_id, ts),
                )
                result = {
                    "request_id": req_id, "accepted": False,
                    "reason": "no feasible plan across all possible scenarios",
                    "feasibility": self._public_feasibility(feasibility),
                }
                self._record_event(conn, round_id, event_id, "request.reject", payload, result)
                pending_rejection = ServiceError(
                    409, "reservation_infeasible",
                    "no feasible plan keeps every reservation fulfilled in all "
                    "still-possible scenarios",
                )
                pending_rejection.payload = result  # type: ignore[attr-defined]
            else:
                conn.execute(
                    """
                    INSERT INTO dispatch_requests(id,round_id,location,earliest_slot,latest_slot,
                        duration_slots,energy_kwh,status,reject_reason,event_id,created_at)
                    VALUES(?,?,?,?,?,?,?, 'accepted', '', ?, ?)
                    """,
                    (req_id, round_id, location, earliest, latest, duration, energy, event_id, ts),
                )
                conn.execute("UPDATE dispatch_rounds SET updated_at=? WHERE id=?", (ts, round_id))
                result = {
                    "request_id": req_id, "accepted": True,
                    "request": self._request_view(conn, req_id),
                    "feasibility": self._public_feasibility(feasibility),
                }
                self._record_event(conn, round_id, event_id, "request.accept", payload, result)
        if pending_rejection is not None:
            raise pending_rejection
        return result

    @staticmethod
    def _public_feasibility(feasibility: Mapping[str, Any]) -> dict[str, Any]:
        return {
            "feasible": feasibility["feasible"],
            "common_prefix": [eng.describe_action(a) for a in feasibility["common_prefix"]],
            "scenario_plans": {
                sid: [eng.describe_action(a) for a in plan]
                for sid, plan in feasibility["plans"].items()
            },
            "search_limited": feasibility["limited"],
        }

    def _request_view(self, conn: Any, request_id: str) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM dispatch_requests WHERE id=?", (request_id,)).fetchone()
        return as_dict(row)

    # ------------------------------------------------------------ reveal
    def register_scenario(self, round_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        event_id = data.get("event_id")
        payload = {k: v for k, v in dict(data).items() if k != "event_id"}
        with self.store.tx() as conn:
            replay = self._idempotent(conn, event_id, payload)
            if replay is not None:
                return replay
            round_row = self._require_round(conn, round_id)
            scenario_id = str(data["scenario_id"])
            model = self._load_model(conn, round_row)
            known = {s.id for s in model["scenarios"]}
            if scenario_id not in known:
                raise ServiceError(404, "scenario_not_found", scenario_id)
            if round_row["actual_scenario_id"] is not None:
                raise ServiceError(409, "scenario_already_registered",
                                   round_row["actual_scenario_id"])
            cursor = int(round_row["cursor_slot"])
            reveal = int(round_row["reveal_slot"])
            if cursor != reveal:
                raise ServiceError(
                    409, "reveal_slot_not_reached",
                    f"register the actual scenario when slot {reveal} is being dispatched "
                    f"(current cursor {cursor})",
                )
            conn.execute(
                "UPDATE dispatch_rounds SET actual_scenario_id=?, revealed_at=?, updated_at=? WHERE id=?",
                (scenario_id, now_iso(), now_iso(), round_id),
            )
            result = {
                "round_id": round_id, "scenario_id": scenario_id,
                "state": self._round_summary(conn, round_id),
            }
            self._record_event(conn, round_id, event_id, "scenario.register", payload, result)
        return result

    # ------------------------------------------------------------ commands
    def issue_commands(self, round_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        event_id = data.get("event_id")
        payload = {k: v for k, v in dict(data).items() if k != "event_id"}
        with self.store.tx() as conn:
            replay = self._idempotent(conn, event_id, payload)
            if replay is not None:
                return replay
            round_row = self._require_round(conn, round_id)
            if round_row["state"] == "closed":
                raise ServiceError(409, "round_closed", "the round has been closed")
            model = self._load_model(conn, round_row)
            slot = self._int(data["slot"], "slot")
            cursor = int(round_row["cursor_slot"])
            if slot != cursor:
                raise ServiceError(
                    409, "slot_out_of_order",
                    f"dispatch slot {cursor} first; commands are issued one slot at a time",
                )
            reveal = int(round_row["reveal_slot"])
            if slot == reveal and round_row["actual_scenario_id"] is None:
                raise ServiceError(
                    409, "scenario_not_registered",
                    "register the actual road scenario before issuing reveal-slot commands",
                )
            raw_actions = data.get("actions", [])
            flat_commands = list(model["commands"])
            sim = eng.replay(
                model["trailers"], flat_commands,
                model["lines"], model["chargers"], int(round_row["last_slot"]),
            )
            slot_snapshot = {t["trailer_id"]: t for t in sim["slots"][slot]["trailers"]}
            actions = [
                self._normalize_action(model, round_row, slot, a, slot_snapshot)
                for a in raw_actions
            ]
            # No two commands for the same trailer in one slot.
            if len({a["trailer_id"] for a in actions}) != len(actions):
                raise ServiceError(422, "duplicate_trailer_command",
                                   "each trailer gets at most one starting action per slot")
            # Each charger serves at most one trailer in a single slot.
            charger_uses = [a["charger_id"] for a in actions
                            if a["type"] == eng.ACTION_CHARGE]
            if len(set(charger_uses)) != len(charger_uses):
                raise ServiceError(409, "charger_occupied",
                                   "a charger can only serve one trailer per slot")

            trial_commands = flat_commands + actions
            actual = round_row["actual_scenario_id"]
            if actual:
                scenario = next(s for s in model["scenarios"] if s.id == actual)
                outcome = eng.solve_scenario(
                    model["lines"], model["chargers"], scenario, reveal,
                    model["orders"], model["trailers"],
                    int(round_row["last_slot"]), forced=trial_commands,
                )
                feasibility = {
                    "feasible": outcome.plan is not None and not outcome.limited,
                    "plans": {actual: outcome.plan or []},
                    "common_prefix": [],
                    "limited": {actual: outcome.limited},
                }
            else:
                feasibility = self._feasibility({**model, "commands": trial_commands}, round_row)
            if not feasibility["feasible"]:
                raise ServiceError(
                    409, "commands_break_reservations",
                    "the submitted actions do not keep every reservation feasible in all "
                    "still-possible scenarios",
                )

            ts = now_iso()
            stored: list[dict[str, Any]] = []
            for action in actions:
                cid = new_id("CMD")
                conn.execute(
                    """
                    INSERT INTO dispatch_commands(id,round_id,slot,trailer_id,type,line_id,
                        charger_id,order_id,energy_kwh,duration_slots,location,event_id,
                        content_hash,result_json,created_at)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                    """,
                    (cid, round_id, slot, action["trailer_id"], action["type"],
                     action.get("line_id"), action.get("charger_id"), action.get("order_id"),
                     action.get("energy"), action.get("duration"), action.get("location"),
                     event_id, content_hash(action),
                     Store.json_dumps(eng.describe_action(action)), ts),
                )
                stored.append(eng.describe_action(action))
            conn.execute(
                "UPDATE dispatch_rounds SET cursor_slot=?, updated_at=? WHERE id=?",
                (slot + 1, ts, round_id),
            )
            result = {
                "round_id": round_id, "slot": slot, "issued": stored,
                "idle_trailers": sorted(set(model["trailers"]) - {a["trailer_id"] for a in actions}),
                "feasibility": self._public_feasibility(feasibility),
            }
            self._record_event(conn, round_id, event_id, "commands.issue", payload, result)
        return result

    def _normalize_action(self, model: Mapping[str, Any], round_row: Any,
                          slot: int, raw: Mapping[str, Any],
                          slot_snapshot: Mapping[str, Any]) -> dict[str, Any]:
        kind = str(raw.get("type", "")).strip()
        if kind not in eng.ACTION_TYPES:
            raise ServiceError(422, "invalid_action_type",
                               f"action type must be one of {eng.ACTION_TYPES}")
        trailer_id = str(raw["trailer_id"])
        if trailer_id not in model["trailers"]:
            raise ServiceError(404, "pool_trailer_not_found", trailer_id)
        action: dict[str, Any] = {"at": slot, "trailer_id": trailer_id, "type": kind}
        last = int(round_row["last_slot"])
        reveal = int(round_row["reveal_slot"])
        actual = round_row["actual_scenario_id"]
        line_by_id = {line.id: line for line in model["lines"]}
        charger_by_id = {c.id: c for c in model["chargers"]}

        # Local legality: the trailer must currently be free and on site.
        view = slot_snapshot[trailer_id]
        if view["busy"] is not None or view["free_at"] > slot:
            raise ServiceError(409, "trailer_busy",
                               f"trailer {trailer_id} is busy until slot {view['free_at']}")

        if kind == eng.ACTION_WAIT:
            return action
        if kind == eng.ACTION_TOW:
            line = line_by_id.get(str(raw.get("line_id", "")))
            if line is None:
                raise ServiceError(422, "unknown_line", str(raw.get("line_id")))
            if line.origin != view["location"]:
                raise ServiceError(409, "line_origin_mismatch",
                                   f"trailer {trailer_id} is at {view['location']}")
            if slot + line.distance > last + 1:
                raise ServiceError(422, "action_exceeds_round", "tow would end after the round")
            if slot >= reveal:
                if actual is None:
                    raise ServiceError(409, "scenario_not_registered",
                                       "post-reveal tows require the actual scenario")
                scenario = next(s for s in model["scenarios"] if s.id == actual)
                if line.id in scenario.disabled_lines:
                    raise ServiceError(409, "line_closed",
                                       f"line {line.id} is disabled in scenario {actual}")
            action["line_id"] = line.id
            return action
        if kind == eng.ACTION_CHARGE:
            charger = charger_by_id.get(str(raw.get("charger_id", "")))
            if charger is None:
                raise ServiceError(422, "unknown_charger", str(raw.get("charger_id")))
            if charger.location != view["location"]:
                raise ServiceError(409, "charger_location_mismatch",
                                   f"charger {charger.id} is at {charger.location}")
            if view["battery"] >= view["cap"]:
                raise ServiceError(409, "battery_full", f"trailer {trailer_id} is already full")
            action["charger_id"] = charger.id
            return action
        # serve
        order_id = str(raw.get("order_id", ""))
        order = next((o for o in model["orders"] if o.id == order_id), None)
        if order is None:
            raise ServiceError(404, "order_not_found", order_id)
        if order.location != view["location"]:
            raise ServiceError(409, "order_location_mismatch",
                               f"order {order_id} is at {order.location}")
        if not (order.earliest <= slot <= order.latest):
            raise ServiceError(422, "outside_service_window",
                               f"order {order_id} window is {order.earliest}..{order.latest}")
        if slot + order.duration > last + 1:
            raise ServiceError(422, "action_exceeds_round", "service would end after the round")
        if view["battery"] < order.energy:
            raise ServiceError(409, "insufficient_battery",
                               f"trailer {trailer_id} holds {view['battery']} < {order.energy}")
        already_serving = any(
            a["type"] == eng.ACTION_SERVE and a.get("order_id") == order_id
            for a in model["commands"]
        )
        if already_serving:
            raise ServiceError(409, "order_already_started", order_id)
        action["order_id"] = order.id
        action["energy"] = order.energy
        action["duration"] = order.duration
        action["location"] = order.location
        return action

    # ------------------------------------------------------------ release
    def release_trailer(self, round_id: str, trailer_id: str, data: Mapping[str, Any]) -> dict[str, Any]:
        event_id = data.get("event_id")
        payload = {k: v for k, v in dict(data).items() if k != "event_id"}
        with self.store.tx() as conn:
            replay = self._idempotent(conn, event_id, payload)
            if replay is not None:
                return replay
            round_row = self._require_round(conn, round_id)
            model = self._load_model(conn, round_row)
            pool_row = conn.execute(
                "SELECT * FROM dispatch_pool WHERE round_id=? AND trailer_id=?",
                (round_id, trailer_id),
            ).fetchone()
            if pool_row is None:
                raise ServiceError(404, "pool_trailer_not_found", trailer_id)
            if pool_row["released_at"] is not None:
                raise ServiceError(409, "trailer_already_released", trailer_id)
            if round_row["actual_scenario_id"] is None:
                raise ServiceError(409, "scenario_not_registered",
                                   "the actual scenario must be registered before release")
            last = int(round_row["last_slot"])
            sim = eng.replay(model["trailers"], model["commands"],
                             model["lines"], model["chargers"], last)
            final_view = sim["final"][trailer_id]
            if final_view["busy"] is not None:
                raise ServiceError(409, "trailer_busy",
                                   "the trailer still has an unfinished action")
            handover_id = data.get("handover_id")
            if handover_id is not None:
                handover = conn.execute(
                    "SELECT * FROM trailer_handovers WHERE id=?", (handover_id,)
                ).fetchone()
                if handover is None:
                    raise ServiceError(404, "handover_not_found", handover_id)
                if handover["trailer_id"] != trailer_id:
                    raise ServiceError(422, "handover_trailer_mismatch", handover_id)
            ts = now_iso()
            conn.execute(
                """
                UPDATE dispatch_pool
                SET released_at=?, handover_id=?, release_note=?
                WHERE round_id=? AND trailer_id=?
                """,
                (ts, handover_id, str(data.get("note", "")), round_id, trailer_id),
            )
            all_released = all(
                r["released_at"] is not None
                for r in conn.execute(
                    "SELECT released_at FROM dispatch_pool WHERE round_id=?", (round_id,)
                ).fetchall()
            )
            if all_released:
                conn.execute(
                    "UPDATE dispatch_rounds SET state='closed', updated_at=? WHERE id=?",
                    (ts, round_id),
                )
            result = {
                "round_id": round_id, "trailer_id": trailer_id,
                "released": True, "handover_id": handover_id,
                "final_balance": final_view["battery"],
                "round_state": self._require_round(conn, round_id)["state"],
            }
            self._record_event(conn, round_id, event_id, "trailer.release", payload, result)
        return result

    # ------------------------------------------------------------ reads
    def list_rounds(self) -> list[dict[str, Any]]:
        rows = self.store.fetchall("SELECT id FROM dispatch_rounds ORDER BY created_at")
        return [self.get_round(r["id"]) for r in rows]

    def get_round(self, round_id: str) -> dict[str, Any]:
        with self.store.tx() as conn:
            round_row = self._require_round(conn, round_id)
            return self._round_view(conn, round_row)

    def _round_summary(self, conn: Any, round_id: str) -> dict[str, Any]:
        return self._round_view(conn, self._require_round(conn, round_id))

    def _round_view(self, conn: Any, round_id_or_row: Any) -> dict[str, Any]:
        round_row = (round_id_or_row if hasattr(round_id_or_row, "keys")
                     else self._require_round(conn, round_id_or_row))
        model = self._load_model(conn, round_row)
        commands = list(model["commands"])
        sim = eng.replay(model["trailers"], commands, model["lines"],
                         model["chargers"], int(round_row["last_slot"]))
        actual = round_row["actual_scenario_id"]
        if actual:
            scenario = next(s for s in model["scenarios"] if s.id == actual)
            outcome = eng.solve_scenario(
                model["lines"], model["chargers"], scenario,
                int(round_row["reveal_slot"]), model["orders"], model["trailers"],
                int(round_row["last_slot"]), forced=model["commands"],
            )
            feasibility = {
                "feasible": outcome.plan is not None and not outcome.limited,
                "plans": {actual: outcome.plan or []},
                "common_prefix": [],
                "limited": {actual: outcome.limited},
            }
        else:
            feasibility = self._feasibility(model, round_row)

        requests = [as_dict(r) for r in conn.execute(
            "SELECT * FROM dispatch_requests WHERE round_id=? ORDER BY created_at",
            (round_row["id"],),
        ).fetchall()]
        served_ids = {a.get("order_id") for a in commands if a["type"] == eng.ACTION_SERVE}
        for req in requests:
            req["state"] = "served" if req["id"] in served_ids else (
                req["status"] if req["status"] != "accepted" else "pending"
            )
        pool = [as_dict(r) for r in model["pool_rows"]]
        return {
            "id": round_row["id"],
            "state": round_row["state"],
            "slot_window": [int(round_row["first_slot"]), int(round_row["last_slot"])],
            "time_window": {"start": round_row["start_time"], "end": round_row["end_time"]},
            "reveal_slot": int(round_row["reveal_slot"]),
            "cursor_slot": int(round_row["cursor_slot"]),
            "locations": model["locations"],
            "lines": [vars(line) for line in model["lines"]],
            "chargers": [vars(c) for c in model["chargers"]],
            "scenarios": [{"id": s.id, "disabled_lines": sorted(s.disabled_lines)}
                          for s in model["scenarios"]],
            "actual_scenario_id": actual,
            "pool": pool,
            "requests": requests,
            "commands": [eng.describe_action(a) for a in commands],
            "timeline": sim["slots"][: int(round_row["cursor_slot"])],
            "trailer_status": sim["final"],
            "feasibility": self._public_feasibility(feasibility),
        }

    def get_event(self, event_id: str) -> dict[str, Any]:
        row = self.store.fetchone(
            "SELECT * FROM dispatch_events WHERE event_id=?", (event_id,)
        )
        if row is None:
            raise ServiceError(404, "event_not_found", event_id)
        return {
            "event_id": row["event_id"], "round_id": row["round_id"],
            "action": row["action"], "content_hash": row["content_hash"],
            "result": json.loads(row["result_json"]), "created_at": row["created_at"],
        }
