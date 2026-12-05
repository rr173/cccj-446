"""Emergency dispatch engine: integer time-slot planning under road scenarios.

The module is intentionally pure (no SQLite, no HTTP) so the same logic drives
both the feasibility checks while accepting reservations and the per-slot
command validation.

Rules implemented here
----------------------
* A round covers integer slots ``0..last_slot``; every action starts and ends
  inside the round.
* A trailer is either towing, charging, serving or waiting at any moment.
* Towing only occupies time.  A line is one-way with a positive integer number
  of slots; a departure at slot ``t`` is allowed when ``t < reveal_slot`` or
  the line is not disabled in the realized scenario.  A tow already under way
  always reaches its destination even if the closure is revealed mid-transit.
* Each charger serves one trailer per slot and adds ``charge_per_slot`` energy,
  capped by the trailer's battery ceiling.
* A service order is delivered on site by one trailer for ``duration``
  consecutive slots.  When the service starts the trailer must hold at least
  ``energy`` units and the full order quantity is reserved/deducted up front.
* Before the reveal every still-possible scenario must follow identical
  actions; afterwards each scenario may diverge.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Optional, Sequence

ACTION_TOW = "tow"
ACTION_CHARGE = "charge"
ACTION_SERVE = "serve"
ACTION_WAIT = "wait"
ACTION_TYPES = (ACTION_TOW, ACTION_CHARGE, ACTION_SERVE, ACTION_WAIT)


class DispatchValidationError(ValueError):
    """Raised for malformed dispatch setup or request payloads."""


@dataclass(frozen=True)
class Line:
    id: str
    origin: str
    destination: str
    distance: int


@dataclass(frozen=True)
class Charger:
    id: str
    location: str
    charge_per_slot: int


@dataclass(frozen=True)
class Scenario:
    id: str
    disabled_lines: frozenset[str]


@dataclass(frozen=True)
class Order:
    id: str
    location: str
    earliest: int
    latest: int
    duration: int
    energy: int


@dataclass
class Busy:
    kind: str  # tow | charge | serve
    end: int
    destination: Optional[str] = None
    charger_id: Optional[str] = None
    order_id: Optional[str] = None


@dataclass
class Runtime:
    trailer_id: str
    start_location: str
    location: str
    battery: int
    cap: int
    free_at: int = 0
    busy: Optional[Busy] = None

    def key(self) -> tuple[Any, ...]:
        busy_key = None
        if self.busy is not None:
            busy_key = (self.busy.kind, self.busy.end, self.busy.destination,
                        self.busy.charger_id, self.busy.order_id)
        return (self.trailer_id, self.free_at, self.location, self.battery, busy_key)


def line_usable(line: Line, scenario: Scenario, reveal_slot: int, slot: int) -> bool:
    """Closures affect departures at the reveal slot and later slots only."""
    if slot < reveal_slot:
        return True
    return line.id not in scenario.disabled_lines


def shortest_travel(lines: Sequence[Line], scenario: Scenario, reveal_slot: int,
                    origin: str, destination: str, from_slot: int) -> Optional[int]:
    """BFS shortest travel time using lines usable when departing ``from_slot``.

    Departures strictly before the reveal still have every line available;
    only departures at or after the reveal respect disabled lines.  A tow
    already under way always finishes and is handled separately by the caller.
    """
    if origin == destination:
        return 0
    graph: dict[str, dict[str, int]] = {}
    for line in lines:
        if line_usable(line, scenario, reveal_slot, from_slot):
            graph.setdefault(line.origin, {})
            graph[line.origin][line.destination] = min(
                line.distance, graph[line.origin].get(line.destination, line.distance)
            )
    queue = [(origin, 0)]
    seen = {origin: 0}
    head = 0
    while head < len(queue):
        node, dist = queue[head]
        head += 1
        for nxt, step in graph.get(node, {}).items():
            candidate = dist + step
            if nxt not in seen or candidate < seen[nxt]:
                seen[nxt] = candidate
                queue.append((nxt, candidate))
    return seen.get(destination)


# --------------------------------------------------------------------------- #
# Scenario feasibility search
# --------------------------------------------------------------------------- #

@dataclass
class _SearchOutcome:
    plan: Optional[list[dict[str, Any]]] = None
    limited: bool = False
    visits: int = 0


def solve_scenario(
    lines: Sequence[Line],
    chargers: Sequence[Charger],
    scenario: Scenario,
    reveal_slot: int,
    orders: Sequence[Order],
    trailers: Mapping[str, tuple[str, int, int]],
    last_slot: int,
    forced: Optional[Sequence[Mapping[str, Any]]] = None,
    *,
    node_limit: int = 30_000,
) -> _SearchOutcome:
    """Find an executable action plan fulfilling every order in one scenario.

    ``trailers`` maps ``trailer_id -> (start_location, opening_balance, cap)``.
    ``forced`` holds, per slot, the fixed action dicts already issued by the
    dispatcher (trailers without a command at a slot wait there).
    """
    line_by_id = {line.id: line for line in lines}
    charger_by_id = {c.id: c for c in chargers}
    order_by_id = {o.id: o for o in orders}
    forced_by_slot: dict[int, dict[str, dict[str, Any]]] = {}
    for action in forced or []:
        forced_by_slot.setdefault(int(action["at"]), {})[action["trailer_id"]] = dict(action)

    runtimes = {
        vid: Runtime(trailer_id=vid, start_location=loc, location=loc, battery=bal, cap=cap)
        for vid, (loc, bal, cap) in trailers.items()
    }
    vid_order = sorted(runtimes)
    order_ids = tuple(sorted(order_by_id))
    memo: set[tuple[Any, ...]] = set()
    plan: list[dict[str, Any]] = []
    visits = 0
    limited = False

    def snapshot() -> dict[str, Any]:
        return {vid: (rt.location, rt.battery, rt.free_at,
                      None if rt.busy is None else Busy(**rt.busy.__dict__))
                for vid, rt in runtimes.items()}

    def restore(shot: dict[str, Any]) -> None:
        for vid, (location, battery, free_at, busy) in shot.items():
            rt = runtimes[vid]
            rt.location, rt.battery, rt.free_at, rt.busy = location, battery, free_at, busy

    def finalize_arrivals(slot: int) -> None:
        for rt in runtimes.values():
            if rt.busy is not None and rt.busy.end == slot:
                if rt.busy.kind == ACTION_TOW:
                    rt.location = rt.busy.destination or rt.location
                rt.busy = None
                rt.free_at = slot

    def deadline_possible(slot: int, served: frozenset[str]) -> bool:
        for oid in order_ids:
            if oid in served:
                continue
            order = order_by_id[oid]
            best: Optional[int] = None
            for rt in runtimes.values():
                # A trailer already towing is committed: it always arrives.
                if rt.busy is not None and rt.busy.kind == ACTION_TOW:
                    if rt.busy.destination == order.location:
                        earliest_start = rt.busy.end
                        if (earliest_start <= order.latest
                                and earliest_start + order.duration <= last_slot + 1):
                            best = earliest_start if best is None else min(best, earliest_start)
                    continue
                base = max(slot, rt.free_at)
                # Before the reveal every line is still usable for departure,
                # so evaluate reachability with the knowledge valid at ``base``.
                travel = shortest_travel(
                    lines, scenario, reveal_slot, rt.location, order.location, base
                )
                if travel is None:
                    continue
                earliest_start = base + travel
                if earliest_start <= order.latest and earliest_start + order.duration <= last_slot + 1:
                    best = earliest_start if best is None else min(best, earliest_start)
            if best is None:
                return False
        return True

    def dfs(slot: int, served: frozenset[str]) -> bool:
        nonlocal visits, limited
        if len(served) == len(order_ids):
            return True
        if slot > last_slot:
            return False
        shot = snapshot()
        finalize_arrivals(slot)
        key = (slot, served, tuple(runtimes[v].key() for v in vid_order))
        if key in memo:
            restore(shot)
            return False
        try:
            visits += 1
            if visits > node_limit:
                limited = True
                return False
            if not deadline_possible(slot, served):
                return False

            free_ids = [v for v in vid_order
                        if runtimes[v].free_at <= slot and runtimes[v].busy is None]
            slot_forced = forced_by_slot.get(slot, {})
            # A fixed command must reference a trailer that is actually free.
            if any(vid not in free_ids for vid in slot_forced):
                return False
            chargers_busy: set[str] = set()

            def choose(index: int, served_now: frozenset[str]) -> bool:
                nonlocal visits, limited
                if index == len(free_ids):
                    return dfs(slot + 1, served_now)
                visits += 1
                if visits > node_limit:
                    limited = True
                    return False
                vid = free_ids[index]
                rt = runtimes[vid]
                fixed = slot_forced.get(vid)

                def try_wait() -> bool:
                    rt.free_at = slot + 1
                    ok = choose(index + 1, served_now)
                    rt.free_at = slot
                    return ok

                if fixed is not None:
                    return apply(rt, fixed, served_now, forced=True)
                if try_wait():
                    return True

                for line in lines:
                    if line.origin != rt.location:
                        continue
                    if not line_usable(line, scenario, reveal_slot, slot):
                        continue
                    if slot + line.distance > last_slot + 1:
                        continue
                    action = {"at": slot, "trailer_id": vid, "type": ACTION_TOW,
                              "line_id": line.id}
                    if apply(rt, action, served_now):
                        return True

                for charger in chargers:
                    if charger.location != rt.location or charger.id in chargers_busy:
                        continue
                    if rt.battery >= rt.cap:
                        continue
                    action = {"at": slot, "trailer_id": vid, "type": ACTION_CHARGE,
                              "charger_id": charger.id}
                    if apply(rt, action, served_now):
                        return True

                for oid in order_ids:
                    if oid in served_now:
                        continue
                    order = order_by_id[oid]
                    if order.location != rt.location:
                        continue
                    if not (order.earliest <= slot <= order.latest):
                        continue
                    if slot + order.duration > last_slot + 1:
                        continue
                    if rt.battery < order.energy:
                        continue
                    action = {"at": slot, "trailer_id": vid, "type": ACTION_SERVE,
                              "order_id": oid}
                    if apply(rt, action, served_now):
                        return True
                return False

            def apply(rt: Runtime, action: Mapping[str, Any], served_now: frozenset[str],
                      *, forced: bool = False) -> bool:
                kind = action["type"]
                if kind == ACTION_WAIT:
                    rt.free_at = slot + 1
                    ok = choose(free_ids.index(rt.trailer_id) + 1, served_now)
                    rt.free_at = slot
                    return ok
                if kind == ACTION_TOW:
                    line = line_by_id.get(action["line_id"])
                    if line is None or line.origin != rt.location:
                        return False
                    if not line_usable(line, scenario, reveal_slot, slot):
                        return False
                    if slot + line.distance > last_slot + 1:
                        return False
                    rt.busy = Busy(kind=ACTION_TOW, end=slot + line.distance,
                                   destination=line.destination)
                    rt.free_at = slot + line.distance
                    plan.append(dict(action))
                    ok = choose(free_ids.index(rt.trailer_id) + 1, served_now)
                    if not ok:
                        plan.pop()
                        rt.busy = None
                        rt.free_at = slot
                    return ok
                if kind == ACTION_CHARGE:
                    charger = charger_by_id.get(action["charger_id"])
                    if charger is None or charger.location != rt.location:
                        return False
                    if charger.id in chargers_busy or rt.battery >= rt.cap:
                        return False
                    before = rt.battery
                    chargers_busy.add(charger.id)
                    rt.battery = min(rt.cap, rt.battery + charger.charge_per_slot)
                    rt.busy = Busy(kind=ACTION_CHARGE, end=slot + 1, charger_id=charger.id)
                    rt.free_at = slot + 1
                    record = dict(action)
                    record["charge_added"] = rt.battery - before
                    plan.append(record)
                    ok = choose(free_ids.index(rt.trailer_id) + 1, served_now)
                    if not ok:
                        plan.pop()
                        chargers_busy.discard(charger.id)
                        rt.battery = before
                        rt.busy = None
                        rt.free_at = slot
                    return ok
                if kind == ACTION_SERVE:
                    order = order_by_id.get(action["order_id"])
                    if order is None or order.id in served_now:
                        return False
                    if order.location != rt.location:
                        return False
                    if not (order.earliest <= slot <= order.latest):
                        return False
                    if slot + order.duration > last_slot + 1:
                        return False
                    if rt.battery < order.energy:
                        return False
                    before = rt.battery
                    rt.battery = before - order.energy
                    rt.busy = Busy(kind=ACTION_SERVE, end=slot + order.duration,
                                   order_id=order.id)
                    rt.free_at = slot + order.duration
                    record = dict(action)
                    record["energy"] = order.energy
                    record["duration"] = order.duration
                    record["location"] = order.location
                    plan.append(record)
                    ok = choose(free_ids.index(rt.trailer_id) + 1,
                                served_now | {order.id})
                    if not ok:
                        plan.pop()
                        rt.battery = before
                        rt.busy = None
                        rt.free_at = slot
                    return ok
                return False

            ok = choose(0, frozenset())
            if ok:
                return True
            memo.add(key)
            return False
        finally:
            restore(shot)

    if dfs(0, frozenset()):
        return _SearchOutcome(plan=list(plan), limited=False, visits=visits)
    return _SearchOutcome(plan=None, limited=limited, visits=visits)


def solve_all_scenarios(
    lines: Sequence[Line],
    chargers: Sequence[Charger],
    scenarios: Sequence[Scenario],
    reveal_slot: int,
    orders: Sequence[Order],
    trailers: Mapping[str, tuple[str, int, int]],
    last_slot: int,
    forced: Optional[Sequence[Mapping[str, Any]]] = None,
) -> dict[str, _SearchOutcome]:
    return {
        sc.id: solve_scenario(lines, chargers, sc, reveal_slot, orders, trailers,
                              last_slot, forced)
        for sc in scenarios
    }


def common_prefix(plans: Mapping[str, Sequence[Mapping[str, Any]]], reveal_slot: int,
                  last_slot: int) -> list[dict[str, Any]]:
    """Actions before the reveal that every scenario plan shares slot by slot."""
    prefix: list[dict[str, Any]] = []
    for slot in range(0, min(reveal_slot, last_slot + 1)):
        buckets: dict[frozenset[tuple[str, tuple[Any, ...]]], dict[str, dict[str, Any]]] = {}
        for plan in plans.values():
            here = {a["trailer_id"]: a for a in plan if int(a["at"]) == slot}
            buckets[frozenset((vid, _action_signature(a)) for vid, a in here.items())] = here
        if len(buckets) != 1:
            break
        shared = next(iter(buckets.values()))
        prefix.extend(shared[vid] for vid in sorted(shared))
    return prefix


def _action_signature(action: Mapping[str, Any]) -> tuple[Any, ...]:
    kind = action["type"]
    if kind == ACTION_TOW:
        return (kind, action["line_id"])
    if kind == ACTION_CHARGE:
        return (kind, action["charger_id"])
    if kind == ACTION_SERVE:
        return (kind, action["order_id"])
    return (kind,)


# --------------------------------------------------------------------------- #
# Replay of fixed commands (used for the live snapshot)
# --------------------------------------------------------------------------- #

def replay(
    trailers: Mapping[str, tuple[str, int, int]],
    actions: Sequence[Mapping[str, Any]],
    lines: Sequence[Line],
    chargers: Sequence[Charger],
    last_slot: int,
) -> dict[str, Any]:
    """Advance the fixed command log and return per-slot and final states."""
    line_by_id = {line.id: line for line in lines}
    charger_by_id = {c.id: c for c in chargers}
    runtimes = {
        vid: Runtime(trailer_id=vid, start_location=loc, location=loc, battery=bal, cap=cap)
        for vid, (loc, bal, cap) in trailers.items()
    }
    starts: dict[int, list[Mapping[str, Any]]] = {}
    for action in actions:
        starts.setdefault(int(action["at"]), []).append(action)

    timeline: list[dict[str, Any]] = []
    for slot in range(last_slot + 1):
        for rt in runtimes.values():
            if rt.busy is not None and rt.busy.end == slot:
                if rt.busy.kind == ACTION_TOW:
                    rt.location = rt.busy.destination or rt.location
                rt.busy = None
                rt.free_at = slot
        slot_actions = starts.get(slot, [])
        for action in sorted(slot_actions, key=lambda a: a["trailer_id"]):
            rt = runtimes[action["trailer_id"]]
            kind = action["type"]
            if kind == ACTION_TOW:
                line = line_by_id[action["line_id"]]
                rt.busy = Busy(ACTION_TOW, slot + line.distance, destination=line.destination)
                rt.free_at = slot + line.distance
            elif kind == ACTION_CHARGE:
                charger = charger_by_id[action["charger_id"]]
                added = max(0, min(charger.charge_per_slot, rt.cap - rt.battery))
                rt.battery = min(rt.cap, rt.battery + charger.charge_per_slot)
                rt.busy = Busy(ACTION_CHARGE, slot + 1, charger_id=charger.id)
                rt.free_at = slot + 1
                action = {**action, "charge_added": added}
            elif kind == ACTION_SERVE:
                rt.battery -= int(action["energy"])
                rt.busy = Busy(ACTION_SERVE, slot + int(action["duration"]),
                               order_id=action["order_id"])
                rt.free_at = slot + int(action["duration"])
            elif kind == ACTION_WAIT:
                rt.free_at = slot + 1
        timeline.append({
            "slot": slot,
            "actions": [dict(a) for a in sorted(slot_actions, key=lambda a: a["trailer_id"])],
            "trailers": [_runtime_view(rt) for rt in (runtimes[v] for v in sorted(runtimes))],
        })
    return {"slots": timeline, "final": {vid: _runtime_view(rt) for vid, rt in runtimes.items()}}


def _runtime_view(rt: Runtime) -> dict[str, Any]:
    return {
        "trailer_id": rt.trailer_id,
        "location": rt.location,
        "battery": rt.battery,
        "cap": rt.cap,
        "free_at": rt.free_at,
        "busy": None if rt.busy is None else {
            "type": rt.busy.kind,
            "end": rt.busy.end,
            "destination": rt.busy.destination,
            "charger_id": rt.busy.charger_id,
            "order_id": rt.busy.order_id,
        },
    }


def describe_action(action: Mapping[str, Any]) -> dict[str, Any]:
    """Stable public view of a stored action/command."""
    view = {
        "at": int(action["at"]),
        "trailer_id": action["trailer_id"],
        "type": action["type"],
    }
    for key in ("line_id", "charger_id", "order_id", "duration", "energy",
                "charge_added", "location"):
        if key in action and action[key] is not None:
            view[key] = action[key]
    return view
