"""Pure logic for the linework / repair work-permit subsystem.

The physical model is deliberately small and fully local (no control
hardware):

* a set of *nodes* (接点) — buses, repair points, trailer connection ports;
* bidirectional fixed *links* (固定连线) that always conduct;
* *switches* (开关) between two nodes, each with an initial open/closed
  position; a closed switch conducts like a link, an open switch disconnects;
* *grid sources* (市电源点) that are always energized;
* trailers that, once registered as an on-site source through their port's
  dedicated switch (initially open), energize the port node while occupied.

Energization is graph reachability from any active source over closed
switches and fixed links.

Commands issued by the dispatcher may stay unreported for a while and may be
reported out of order.  Instead of guessing a single "current" state, this
module enumerates every switch-position world that is still reachable
consistently with the reports known so far and with the ordering rules
(prerequisites, at-most-one-unsettled-command per switch).  Work-permit
safety is then a property of *all* reachable worlds.
"""

from __future__ import annotations

from typing import Any, Iterable, Optional

OPEN = "open"
CLOSED = "closed"
VALID_POSITIONS = (OPEN, CLOSED)
OTHER = {OPEN: CLOSED, CLOSED: OPEN}


class LineworkError(ValueError):
    """Raised on malformed topology or switch-position input."""


# ---------------------------------------------------------------------------
# Topology
# ---------------------------------------------------------------------------

def validate_topology(topo: dict[str, Any]) -> None:
    nodes = topo.get("nodes")
    if not isinstance(nodes, list) or not nodes or any(not isinstance(n, str) for n in nodes):
        raise LineworkError("nodes must be a non-empty list of string ids")
    if len(set(nodes)) != len(nodes):
        raise LineworkError("node ids must be unique")
    node_set = set(nodes)

    links = topo.get("links", [])
    if not isinstance(links, list):
        raise LineworkError("links must be a list of [a, b] pairs")
    for link in links:
        if not (isinstance(link, list) and len(link) == 2):
            raise LineworkError("each link must be a [a, b] pair")
        a, b = link
        if a not in node_set or b not in node_set:
            raise LineworkError(f"link {link!r} references an unknown node")
        if a == b:
            raise LineworkError(f"self-loop link on {a!r} is not allowed")

    switches = topo.get("switches", {})
    if not isinstance(switches, dict):
        raise LineworkError("switches must be an object keyed by switch id")
    for sid, sw in switches.items():
        if not isinstance(sw, dict):
            raise LineworkError(f"switch {sid!r} must be an object")
        if sw.get("a") not in node_set or sw.get("b") not in node_set:
            raise LineworkError(f"switch {sid!r} endpoints must be known nodes")
        if sw.get("initial") not in VALID_POSITIONS:
            raise LineworkError(f"switch {sid!r} initial position must be open/closed")

    for node in topo.get("grid_sources", []):
        if node not in node_set:
            raise LineworkError(f"grid source {node!r} is not a registered node")

    ports = topo.get("ports", {})
    if not isinstance(ports, dict):
        raise LineworkError("ports must be an object trailer_id -> node")
    for trailer_id, node in ports.items():
        if node not in node_set:
            raise LineworkError(f"port of trailer {trailer_id!r} is not a registered node")


def adjacency(topo: dict[str, Any]) -> dict[str, list[tuple[str, str]]]:
    """Undirected adjacency: (neighbor, conductor_id) for links and closed-capable switches."""
    adj: dict[str, list[tuple[str, str]]] = {n: [] for n in topo["nodes"]}
    for i, (a, b) in enumerate(topo.get("links", [])):
        adj[a].append((b, f"link:{a}-{b}:{i}"))
        adj[b].append((a, f"link:{a}-{b}:{i}"))
    for sid, sw in topo["switches"].items():
        adj[sw["a"]].append((sw["b"], f"switch:{sid}"))
        adj[sw["b"]].append((sw["a"], f"switch:{sid}"))
    return adj


def energized_nodes(topo: dict[str, Any], positions: dict[str, str],
                    active_sources: Iterable[str]) -> set[str]:
    """BFS from active sources over fixed links and closed switches."""
    node_set = set(topo["nodes"])
    sources = {s for s in active_sources if s in node_set}
    adj = adjacency(topo)
    seen: set[str] = set()
    stack = list(sources)
    while stack:
        node = stack.pop()
        if node in seen:
            continue
        seen.add(node)
        for neighbor, conductor in adj[node]:
            if conductor.startswith("switch:"):
                sid = conductor.split(":", 1)[1]
                if positions.get(sid, topo["switches"][sid]["initial"]) != CLOSED:
                    continue
            if neighbor not in seen:
                stack.append(neighbor)
    return seen


def energization_path(topo: dict[str, Any], positions: dict[str, str],
                      active_sources: Iterable[str], target: str) -> Optional[list[dict[str, str]]]:
    """One concrete conducting path from an active source to ``target``.

    Returned as an ordered list of hops so rejection messages can explain how
    the node could become energized.  ``None`` when it is not energized.
    """
    sources = set(active_sources)
    adj = adjacency(topo)
    parents: dict[str, tuple[str, str]] = {}
    seen = set(sources)
    queue = list(sources)
    while queue:
        node = queue.pop(0)
        if node == target:
            break
        for neighbor, conductor in adj[node]:
            if conductor.startswith("switch:"):
                sid = conductor.split(":", 1)[1]
                if positions.get(sid, topo["switches"][sid]["initial"]) != CLOSED:
                    continue
            if neighbor not in seen:
                seen.add(neighbor)
                parents[neighbor] = (node, conductor)
                queue.append(neighbor)
    if target not in seen:
        return None
    path: list[dict[str, str]] = []
    node = target
    while node not in sources:
        parent, conductor = parents[node]
        kind, cid = conductor.split(":", 1)
        path.append({"from": parent, "to": node,
                     "via": kind, "conductor": cid,
                     "position": positions.get(cid, topo["switches"][cid]["initial"])
                     if kind == "switch" else "fixed"})
        node = parent
    path.reverse()
    return path


# ---------------------------------------------------------------------------
# Reachable worlds
# ---------------------------------------------------------------------------

def _settled_map(commands: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {c["id"]: c for c in commands if c["state"] in ("executed", "aborted")}


def _baseline_positions(topo: dict[str, Any],
                        commands: list[dict[str, Any]]) -> dict[str, str]:
    """Definite positions before any unsettled command runs.

    The last *settled executed* command on each switch wins; aborted commands
    never moved the switch and therefore do not change the baseline; switches
    without any executed command keep their registered initial position.
    """
    positions = {sid: sw["initial"] for sid, sw in topo["switches"].items()}
    for cmd in commands:
        if cmd["state"] == "executed":
            positions[cmd["switch_id"]] = cmd["target"]
    return positions


def enumerate_worlds(topo: dict[str, Any], commands: list[dict[str, Any]],
                     limit: int = 4096) -> list[dict[str, Any]]:
    """All switch-position worlds still reachable given reports and ordering rules.

    Settled commands are fixed.  Unsettled (pending) commands may execute in
    any order that respects their prerequisite sets; at most one unsettled
    command exists per switch (enforced when commands are issued), so every
    downward-closed choice of pending commands is a feasible field execution
    sequence, layered on top of the settled execution history.  Worlds whose
    executed set contains a command with an aborted prerequisite are
    physically impossible and excluded.

    Position maps alone are not a safe de-duplication key: a pending command
    can share a target with an earlier settled command on the same switch, so
    distinct execution histories must not collapse into one another.
    """
    by_id = {c["id"]: c for c in commands}
    settled = _settled_map(commands)
    unsettled = [c for c in commands if c["state"] == "pending"]
    baseline = _baseline_positions(topo, commands)
    baseline_executed = frozenset(cid for cid, c in settled.items()
                                  if c["state"] == "executed")

    results: list[dict[str, Any]] = []
    seen_worlds: set[frozenset[str]] = set()
    truncated = False

    def record(extra_executed: frozenset[str]) -> None:
        nonlocal truncated
        world_key = baseline_executed | extra_executed
        if world_key in seen_worlds:
            return
        if len(results) >= limit:
            truncated = True
            return
        seen_worlds.add(world_key)
        positions = dict(baseline)
        # Commands are stored in issuance order; later executed commands win.
        for cid in extra_executed:
            cmd = by_id[cid]
            positions[cmd["switch_id"]] = cmd["target"]
        results.append({
            "positions": positions,
            "executed_commands": sorted(world_key),
            "still_pending": sorted(c["id"] for c in unsettled
                                    if c["id"] not in extra_executed),
        })

    memo: set[frozenset[str]] = set()

    def walk(extra: frozenset[str]) -> None:
        if truncated:
            return
        if extra in memo:
            return
        memo.add(extra)
        record(extra)
        for cmd in unsettled:
            cid = cmd["id"]
            if cid in extra:
                continue
            prereqs = set(cmd.get("prereqs", []))
            # A command whose prerequisite is known aborted can never run.
            if any(by_id[p]["state"] == "aborted" for p in prereqs if p in settled):
                continue
            if prereqs.issubset(extra | {p for p in prereqs
                                         if settled.get(p, {}).get("state") == "executed"}):
                walk(extra | {cid})

    walk(frozenset())
    return results, truncated


def safety_analysis(topo: dict[str, Any], commands: list[dict[str, Any]],
                    active_sources: Iterable[str], permit_nodes: Iterable[str],
                    limit: int = 4096) -> dict[str, Any]:
    """Check permit nodes against every reachable world.

    Returns a structured result:

    * ``safe`` — True only when no permit node is energized in any world;
    * ``violations`` — for each unsafe node, one reachable world that
      energizes it, the switch positions, executed/pending commands and a
      conducting source→node path;
    * ``energization`` — certain / possible / never classification for every
      registered node across the reachable worlds.
    """
    worlds, truncated = enumerate_worlds(topo, commands, limit=limit)
    permit_set = set(permit_nodes)
    world_energized: list[set[str]] = []
    for world in worlds:
        world_energized.append(energized_nodes(topo, world["positions"], active_sources))

    union: set[str] = set().union(*world_energized) if world_energized else set()
    intersection: set[str] = set.intersection(*world_energized) if world_energized else set()

    classification: dict[str, str] = {}
    for node in topo["nodes"]:
        if node in intersection:
            classification[node] = "certain"
        elif node in union:
            classification[node] = "possible"
        else:
            classification[node] = "never"

    violations: list[dict[str, Any]] = []
    for node in sorted(permit_set):
        for world, hot in zip(worlds, world_energized):
            if node in hot:
                violations.append({
                    "node": node,
                    "positions": world["positions"],
                    "executed_commands": world["executed_commands"],
                    "still_pending": world["still_pending"],
                    "path": energization_path(topo, world["positions"], active_sources, node),
                })
                break

    return {
        "safe": not violations,
        "violations": violations,
        "energization": classification,
        "world_count": len(worlds),
        "truncated": truncated,
        "worlds": worlds,
    }


def definite_positions(topo: dict[str, Any], commands: list[dict[str, Any]]) -> dict[str, str]:
    """Positions that are fixed right now.

    Switches with an unsettled command are reported as ``unknown``: reports
    may still arrive in either order, so no single current position can be
    claimed.  Settled executed commands are applied in issued order (the last
    one wins); everything else keeps its registered initial position.
    """
    fixed = {sid: sw["initial"] for sid, sw in topo["switches"].items()}
    for cmd in commands:
        if cmd["state"] == "executed":
            fixed[cmd["switch_id"]] = cmd["target"]
    for cmd in commands:
        if cmd["state"] == "pending":
            fixed[cmd["switch_id"]] = "unknown"
    return fixed
