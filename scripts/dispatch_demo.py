#!/usr/bin/env python3
"""Emergency dispatch demo over the local HTTP API.

The scenario mirrors a township after a blackout:

* A dispatch round runs over integer slots 0..5; road closures are revealed
  at slot 2.  Two mutually exclusive scenarios are possible before the reveal.
* The dispatcher first confirms a power reservation (service order) while the
  roads are still unknown; the backend only accepts it when every scenario can
  still be fulfilled and returns the shared pre-reveal actions plus each
  scenario's follow-up plan.
* Commands are issued one slot at a time.  At the reveal slot the actual
  scenario is registered first, then the slot's commands are sent.
* A tow that started before the reveal reaches its destination even when the
  line is closed by the realized scenario.
* Idempotency keys make retries safe; after the final slot the trailer leaves
  the pool only once actual meter measurement has been handed over.

Run:

    python3 scripts/dispatch_demo.py
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from battery_billing.server import build_server  # noqa: E402

TZ = "+08:00"
START = f"2026-12-05T08:00:00{TZ}"
END = f"2026-12-05T15:00:00{TZ}"


class ApiClient:
    def __init__(self, base_url: str):
        self.base_url = base_url

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=15) as response:
                return response.status, json.loads(response.read().decode("utf-8"))
        except HTTPError as exc:
            return exc.code, json.loads(exc.read().decode("utf-8"))
        except URLError as exc:  # pragma: no cover
            raise RuntimeError(f"HTTP request failed: {method} {path}: {exc}") from exc

    def post(self, path: str, payload: dict[str, Any]) -> tuple[int, Any]:
        return self.call("POST", path, payload)

    def get(self, path: str) -> tuple[int, Any]:
        return self.call("GET", path)


def line(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def show_plan(label: str, plan: list[dict[str, Any]]) -> None:
    if not plan:
        print(f"  {label}: (无动作，原地等候)")
        return
    print(f"  {label}:")
    for action in plan:
        at = action["at"]
        kind = action["type"]
        detail = action.get("line_id") or action.get("charger_id") or action.get("order_id") or ""
        extra = ""
        if "charge_added" in action:
            extra = f" 充入{action['charge_added']}"
        if kind == "serve":
            extra = f" 电量{action.get('energy')} 连续{action.get('duration')}格"
        print(f"    时隙{at}: {action['trailer_id']} {kind} {detail}{extra}")


def run_demo(db_path: str | None, port: int) -> None:
    temp_dir = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="dispatch-demo-")
        db_path = str(Path(temp_dir.name) / "dispatch.db")

    httpd = build_server(db_path, "127.0.0.1", port)
    actual_port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    api = ApiClient(f"http://127.0.0.1:{actual_port}")

    try:
        print(f"本地 API: http://127.0.0.1:{actual_port}")
        print(f"SQLite : {db_path}")

        line("1. 登记拖车与实测期初电量（实际计量走原有接口）")
        api.post("/api/trailers", {"id": "TRL-01", "name": "应急电池拖车1号"})
        # 期初实测只有 4 kWh，必须在途中补能才能兑现 5 kWh 的供电预约。
        status, _ = api.post("/api/energy-supplies", {
            "trailer_id": "TRL-01", "delta_kwh": 4, "at": START,
            "note": "入池前实测余额",
        })
        assert status == 201

        line("2. 开应急调度轮：时隙0..5，时隙2揭晓路况，两个互斥场景")
        round_payload = {
            "id": "RND-01",
            "first_slot": 0,
            "last_slot": 5,
            "start_time": START,
            "end_time": END,
            "reveal_slot": 2,
            "locations": ["DEPOT", "EAST", "WEST"],
            "lines": [
                {"id": "L-DE", "origin": "DEPOT", "destination": "EAST", "distance_slots": 2},
                {"id": "L-DW", "origin": "DEPOT", "destination": "WEST", "distance_slots": 2},
                {"id": "L-WE", "origin": "WEST", "destination": "EAST", "distance_slots": 2},
                {"id": "L-ED", "origin": "EAST", "destination": "DEPOT", "distance_slots": 1},
            ],
            "chargers": [
                {"id": "CHG-DEPOT", "location": "DEPOT", "charge_per_slot": 3},
            ],
            "scenarios": [
                # 西线封闭：只能走 DEPOT->EAST 直连。
                {"id": "SCN-WEST-CLOSED", "disabled_lines": ["L-DW", "L-WE"]},
                # 直连封闭：揭晓前出发可走直连，揭晓后只能绕行西线。
                {"id": "SCN-DIRECT-CLOSED", "disabled_lines": ["L-DE"]},
            ],
            "pool": [
                {"trailer_id": "TRL-01", "start_location": "DEPOT", "battery_cap": 10},
            ],
        }
        status, body = api.post("/api/dispatch/rounds", round_payload)
        assert status == 201, body
        print(f"  轮次 {body['id']} 已建立，入池期初余额 = "
              f"{body['pool'][0]['opening_balance']} kWh，电池上限 = "
              f"{body['pool'][0]['battery_cap']} kWh")

        line("3. 路况未知时先确认东乡供电预约（仅当所有场景都能兑现才接单）")
        status, reservation = api.post("/api/dispatch/rounds/RND-01/requests", {
            "id": "REQ-EAST-01",
            "location": "EAST",
            "earliest_slot": 3,
            "latest_slot": 4,
            "duration_slots": 1,
            "energy_kwh": 5,
            "event_id": "EVT-REQ-EAST",
        })
        assert status == 201 and reservation["accepted"], reservation
        print("  预约已接：REQ-EAST-01，东乡 5 kWh，服务窗 时隙3..4")
        show_plan("公共先行动作（揭晓前各场景一致）",
                  reservation["feasibility"]["common_prefix"])
        for scenario_id, plan in reservation["feasibility"]["scenario_plans"].items():
            show_plan(f"情景 {scenario_id} 的完整方案", plan)

        line("4. 逐格发令 · 揭晓前（时隙0-1，动作对所有场景一致）")
        status, slot0 = api.post("/api/dispatch/rounds/RND-01/commands", {
            "slot": 0,
            "actions": [
                {"trailer_id": "TRL-01", "type": "charge", "charger_id": "CHG-DEPOT"},
            ],
            "event_id": "EVT-CMD-0",
        })
        assert status == 201, slot0
        print(f"  时隙0 发令：{[a['type'] for a in slot0['issued']]}，"
              f"空闲原地等候：{slot0['idle_trailers']}")
        # 同号同内容重放：返回原结果，不重复记账。
        status, replay = api.post("/api/dispatch/rounds/RND-01/commands", {
            "slot": 0,
            "actions": [
                {"trailer_id": "TRL-01", "type": "charge", "charger_id": "CHG-DEPOT"},
            ],
            "event_id": "EVT-CMD-0",
        })
        assert status == 201 and replay["slot"] == 0
        print("  幂等重放 EVT-CMD-0：返回原结果，未重复写入")
        # 同号改内容：拒绝。
        status, conflict = api.post("/api/dispatch/rounds/RND-01/commands", {
            "slot": 0,
            "actions": [{"trailer_id": "TRL-01", "type": "wait"}],
            "event_id": "EVT-CMD-0",
        })
        assert status == 409 and conflict["error"]["code"] == "idempotency_conflict"
        print(f"  同号改内容被拒：{conflict['error']['code']}")

        # 时隙1：直连出发（揭晓前合法，两个场景都允许）。
        status, slot1 = api.post("/api/dispatch/rounds/RND-01/commands", {
            "slot": 1,
            "actions": [
                {"trailer_id": "TRL-01", "type": "tow", "line_id": "L-DE"},
            ],
            "event_id": "EVT-CMD-1",
        })
        assert status == 201, slot1
        print("  时隙1 发令：TRL-01 沿 L-DE 拖行（2格），时隙3到站")

        line("5. 揭晓时隙：先登记实际场景，再发该格指令")
        # 未登记场景前发揭晓格指令会被拒绝。
        status, blocked = api.post("/api/dispatch/rounds/RND-01/commands", {
            "slot": 2, "actions": [],
        })
        assert status == 409 and blocked["error"]["code"] == "scenario_not_registered"
        print(f"  未登记场景先发令被拒：{blocked['error']['code']}")
        # 实际路况：直连 L-DE 封闭。拖车已在途，仍可到站。
        status, revealed = api.post("/api/dispatch/rounds/RND-01/scenario", {
            "scenario_id": "SCN-DIRECT-CLOSED",
            "event_id": "EVT-REVEAL",
        })
        assert status == 201, revealed
        print("  已登记实际场景：SCN-DIRECT-CLOSED（L-DE 封闭）")
        status, slot2 = api.post("/api/dispatch/rounds/RND-01/commands", {
            "slot": 2, "actions": [], "event_id": "EVT-CMD-2",
        })
        assert status == 201
        print("  时隙2：拖车在途，本格无新动作")

        line("6. 揭晓后按实际场景推进（在途车到站并完成供电）")
        status, slot3 = api.post("/api/dispatch/rounds/RND-01/commands", {
            "slot": 3, "actions": [], "event_id": "EVT-CMD-3",
        })
        assert status == 201
        state = api.get("/api/dispatch/rounds/RND-01")[1]
        trailer = state["trailer_status"]["TRL-01"]
        print(f"  时隙3：在途拖车到站，当前位置={trailer['location']}，电量={trailer['battery']} kWh")
        assert trailer["location"] == "EAST"
        status, slot4 = api.post("/api/dispatch/rounds/RND-01/commands", {
            "slot": 4,
            "actions": [
                {"trailer_id": "TRL-01", "type": "serve", "order_id": "REQ-EAST-01"},
            ],
            "event_id": "EVT-CMD-4",
        })
        assert status == 201, slot4
        print("  时隙4：开始供电，开供时备足并一次性扣足 5 kWh")
        status, slot5 = api.post("/api/dispatch/rounds/RND-01/commands", {
            "slot": 5, "actions": [], "event_id": "EVT-CMD-5",
        })
        assert status == 201

        line("7. 交接实际计量后拖车退池，轮次关闭")
        # 实际计量仍走原有双人交接接口。
        status, handover = api.post("/api/trailers/TRL-01/handovers", {
            "id": "HO-EM-01",
            "interval_start": "2026-12-05T13:00:00+08:00",
            "interval_end": END,
            "meter_id": "METER-EM",
            "start_reading": 0,
            "end_reading": 5,
            "witness1": "调度员甲",
            "witness2": "乡镇值守乙",
            "note": "应急供电实际计量交接",
        })
        assert status == 201, handover
        status, release = api.post(
            "/api/dispatch/rounds/RND-01/pool/TRL-01/release",
            {"handover_id": "HO-EM-01", "note": "实际计量已交接，允许退池",
             "event_id": "EVT-RELEASE"},
        )
        assert status == 201, release
        print(f"  退池成功：轮次状态={release['round_state']}，"
              f"轮内记账期末电量={release['final_balance']} kWh")

        line("8. 完整调度状态快照")
        status, final_state = api.get("/api/dispatch/rounds/RND-01")
        assert status == 200
        summary = {
            "round": final_state["id"],
            "state": final_state["state"],
            "cursor_slot": final_state["cursor_slot"],
            "actual_scenario": final_state["actual_scenario_id"],
            "requests": [(r["id"], r["state"]) for r in final_state["requests"]],
            "commands": [(c["at"], c["trailer_id"], c["type"],
                          c.get("line_id") or c.get("charger_id") or c.get("order_id"))
                         for c in final_state["commands"]],
            "trailer_battery": final_state["trailer_status"]["TRL-01"]["battery"],
        }
        print(json.dumps(summary, ensure_ascii=False, indent=2))

        assert final_state["state"] == "closed"
        assert final_state["requests"][0]["state"] == "served"
        print("\nDEMO PASSED: 路况揭晓前后的应急派车、公共先行动作、在途到站、"
              "幂等发令与退池交接全部复现")
    finally:
        httpd.shutdown()
        httpd.service.store.close()
        httpd.server_close()
        thread.join(timeout=2)
        if temp_dir is not None:
            temp_dir.cleanup()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Emergency dispatch HTTP demo")
    parser.add_argument("--db", default=None, help="SQLite path (defaults to a temp database)")
    parser.add_argument("--port", type=int, default=0, help="local port (0 = ephemeral)")
    args = parser.parse_args(argv)
    run_demo(args.db, args.port)


if __name__ == "__main__":
    main()
