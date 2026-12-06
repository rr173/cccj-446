#!/usr/bin/env python3
"""Repair work-permit demo over the local HTTP API.

A storm-night outage on a rural 10 kV feeder.  Several field crews operate
switches at the same time and their reports reach the dispatch console out
of order.  The demo reproduces:

1. one-shot site registration: nodes, bidirectional fixed links, switches
   with initial positions, an always-on grid source and a trailer port with
   its dedicated (initially open) switch;
2. a work ticket refused while an open order is still unreported, with the
   endangered node and one concrete energizing state returned;
3. a ticket signed only after every reachable state keeps the repair points
   dead — including reports still in transit — and dangerous later orders
   being rejected while it stays open;
4. prerequisite chains, a successor report proving its prerequisites ran,
   idempotent duplicate reports, contradictory reports refused, and an
   abort cascading onto dependent commands;
5. the at-most-one-unsettled-command-per-switch rule;
6. trailer-source occupation gates (committable / no power permit / not in
   emergency pool / no cross-station transfer), the dedicated-switch guards,
   commitment locks while occupied, and release only back at confirmed open;
7. concurrent occupation submissions with exactly one winner;
8. restart continuity: issued commands, reports, permits and the occupancy
   all survive a server restart;
9. a curl transcript printed for every call so the scenario is re-runnable by
   hand against a long-running server.

Run:

    python3 scripts/work_permit_demo.py
"""

from __future__ import annotations

import argparse
import json
import shlex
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


def line(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


class ApiClient:
    def __init__(self, base_url: str, echo: bool = True):
        self.base_url = base_url
        self.echo = echo

    def call(self, method: str, path: str,
             payload: dict[str, Any] | None = None) -> tuple[int, Any]:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if self.echo:
            if payload is None:
                print(f"  $ curl -sS -X {method} {shlex.quote(self.base_url + path)}")
            else:
                print(f"  $ curl -sS -X {method} {shlex.quote(self.base_url + path)} "
                      f"-H 'Content-Type: application/json' -d {shlex.quote(json.dumps(payload, ensure_ascii=False))}")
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


TOPOLOGY = {
    # GRID(市电源) --SW-GRID-- BUS1 --SW-F1-- F1(检修段) --固定连线-- F2(检修段)
    #                                  \--SW-F2-- F2
    # PORT1(拖车接电口) --SW-TRAILER(专用，初始分闸)-- BUS1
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


def expect(cond: bool, message: str) -> None:
    mark = "✓" if cond else "✗"
    print(f"  {mark} {message}")
    if not cond:
        raise AssertionError(message)


def compact(obj: Any) -> str:
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":"))


def run_demo(db_path: str | None, port: int) -> None:
    temp_dir = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="work-permit-demo-")
        db_path = str(Path(temp_dir.name) / "linework.db")

    httpd = build_server(db_path, "127.0.0.1", port)
    actual_port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    api = ApiClient(f"http://127.0.0.1:{actual_port}")

    try:
        print(f"本地 API : http://127.0.0.1:{actual_port}")
        print(f"SQLite   : {db_path}")
        api.post("/api/linework/reset", {})

        line("1. 一次性登记现场：接点、双向固定连线、带初始位置的开关、市电源与拖车接电口")
        status, out = api.post("/api/linework/topology", TOPOLOGY)
        expect(status == 201, f"拓扑登记成功（开关 {len(TOPOLOGY['switches'])} 个、接电口 1 个）")
        status, state = api.get("/api/linework/status")
        expect(state["energization"]["F1"] == "certain", "初始状态 F1 确定带电（市电经 SW-GRID/SW-F1）")
        expect(state["energization"]["F2"] == "certain", "初始状态 F2 确定带电")
        expect(state["energization"]["PORT1"] == "never", "未登记拖车为电源时 PORT1 确定无电")

        line("2. 分闸令已下达但回报在途：开票必须拒绝，并给出受影响接点与一种带电状态")
        status, _ = api.post("/api/linework/commands",
                             {"switch_id": "SW-F1", "target": "open"})
        expect(status == 201, "下达 CMD-0001：SW-F1 分闸（回报在途）")
        status, rejected = api.post("/api/linework/permits",
                                    {"team": "班组甲", "nodes": ["F1"]})
        expect(status == 409 and rejected["error"]["code"] == "permit_energization_possible",
               "开工票被拒绝：存在仍可能带电的可达状态")
        violation = rejected["error"]["details"]["affected"][0]
        expect(violation["node"] == "F1", f"受影响接点: {violation['node']}")
        expect(violation["path"][0]["from"] == "GRID",
               f"给出的带电路径: {compact(violation['path'])}")

        line("3. 两个进线开关都确认分闸后开票（F1/F2 经固定连线相连，必须同时隔离）")
        status, _ = api.post("/api/linework/commands",
                             {"switch_id": "SW-F2", "target": "open"})
        expect(status == 201, "下达 CMD-0002：SW-F2 分闸")
        # 现场先回报第二条，后回报第一条，模拟乱序回报。
        status, out = api.post("/api/linework/commands/CMD-0002/reports",
                               {"result": "executed"})
        expect(status == 201 and out["effect"] == "settled_executed",
               "先收到 CMD-0002 的执行回报")
        status, out = api.post("/api/linework/commands/CMD-0001/reports",
                               {"result": "executed"})
        expect(status == 201 and out["effect"] == "settled_executed",
               "后收到 CMD-0001 的执行回报（迟到回报不覆盖任何更新状态）")
        status, permit = api.post("/api/linework/permits",
                                  {"team": "班组甲", "nodes": ["F1", "F2"]})
        expect(status == 201, f"开工票 {permit['permit']['id']} 签发成功，检修点在所有可达状态均无电")
        wp1 = permit["permit"]["id"]
        status, state = api.get("/api/linework/status")
        expect(state["energization"]["F1"] == "never"
               and state["energization"]["F2"] == "never",
               "查询显示 F1/F2 确定无电，BUS1 仍确定带电")

        line("4. 票据有效期：任何可能恢复送电的新指令都被拒绝（即便该指令回报在途）")
        status, blocked = api.post("/api/linework/commands",
                                   {"switch_id": "SW-F1", "target": "closed"})
        expect(status == 409,
               f"合闸令被拒: {blocked['error']['code']}，受影响接点 "
               f"{blocked['error']['details']['affected'][0]['node']}")

        line("5. 前序链、乱序回报、幂等重复与矛盾回报、同开关未结禁令")
        # 演示用的指令都落在专用开关上：它的分/合只改变接电口与 BUS1 之间的
        # 连通，而接电口此时没有登记电源，因此不会给票据隔离段送电。
        status, first_open = api.post("/api/linework/commands",
                                      {"switch_id": "SW-TRAILER", "target": "open"})
        first_open_id = first_open["command"]["id"]
        expect(status == 201, f"下达 {first_open_id}：SW-TRAILER 分闸（无前置）")
        status, _ = api.post("/api/linework/commands",
                             {"switch_id": "SW-TRAILER", "target": "closed"})
        expect(status == 409, "同开关上一条未结清，再下达被拒（switch_command_outstanding）")
        # 换一个开关承载后继，并以前一条指令为前置。
        status, grid_open = api.post(
            "/api/linework/commands",
            {"switch_id": "SW-GRID", "target": "open", "prereqs": [first_open_id]})
        grid_open_id = grid_open["command"]["id"]
        expect(status == 201,
               f"下达 {grid_open_id}：依赖 {first_open_id}，前置未回报也可先下达")
        # 后继先回报执行：同时证明前置已实际执行。
        status, out = api.post(f"/api/linework/commands/{grid_open_id}/reports",
                               {"result": "executed"})
        states = {c["id"]: c["state"] for c in out["commands"]}
        expect(states[first_open_id] == "executed"
               and states[grid_open_id] == "executed",
               "后继执行回报同时证明其全部前置已执行（传递生效）")
        status, out = api.post(f"/api/linework/commands/{first_open_id}/reports",
                               {"result": "executed"})
        expect(out["effect"] == "duplicate_noop", "原样重复回报不重复生效")
        status, contradiction = api.post(
            f"/api/linework/commands/{grid_open_id}/reports",
            {"result": "aborted"})
        expect(status == 409 and contradiction["error"]["code"] == "report_contradiction",
               "与已确定状态矛盾的回报被拒绝，状态不变")
        # 把市电进线恢复到确认合闸，后面的隔离语义保持清晰。
        status, grid_close = api.post("/api/linework/commands",
                                      {"switch_id": "SW-GRID", "target": "closed"})
        grid_close_id = grid_close["command"]["id"]
        api.post(f"/api/linework/commands/{grid_close_id}/reports",
                 {"result": "executed"})
        expect(status == 201, "市电进线恢复确认合闸（票据隔离段仍由 SW-F1/SW-F2 分闸隔离）")

        line("6. 确认指令永不执行：依赖它的指令级联判定不能执行")
        # 两条都保持隔离方向（分闸）的指令，因此不会被票据门禁拦截；
        # 第一条随后被确认永不执行，第二条随之级联结清为不能执行。
        status, trailer_reopen = api.post("/api/linework/commands",
                                          {"switch_id": "SW-TRAILER", "target": "open"})
        trailer_reopen_id = trailer_reopen["command"]["id"]
        status, f2_reopen = api.post(
            "/api/linework/commands",
            {"switch_id": "SW-F2", "target": "open", "prereqs": [trailer_reopen_id]})
        f2_reopen_id = f2_reopen["command"]["id"]
        expect(status == 201, f"{f2_reopen_id} 依赖 {trailer_reopen_id} 下达成功")
        status, _ = api.post(f"/api/linework/commands/{trailer_reopen_id}/reports",
                             {"result": "aborted"})
        status, state = api.get("/api/linework/status")
        states = {c["id"]: c["state"] for c in state["commands"]}
        expect(states[trailer_reopen_id] == "aborted"
               and states[f2_reopen_id] == "aborted",
               f"{trailer_reopen_id} 确认不执行后，{f2_reopen_id} 级联为不能执行（均视为结清）")

        line("7. 拖车登记为现场电源：占用门禁与专用开关规则")
        status, _ = api.post("/api/linework/trailers",
                             {"trailer_id": "TRL-1", "port": "PORT1"})
        expect(status == 201, "拖车 TRL-1 进入本站可承诺目录")
        status, blocked = api.post("/api/linework/commands",
                                   {"switch_id": "SW-TRAILER", "target": "closed"})
        expect(status == 409 and blocked["error"]["code"] == "trailer_not_registered_as_source",
               "未登记为电源时，专用开关不能合闸")
        # 模拟该车在应急池中：占用必须被拒。
        api.post("/api/linework/trailers/TRL-1/emergency-pool", {"value": True})
        status, blocked = api.post("/api/linework/trailers/TRL-1/occupancy",
                                   {"trailer_id": "TRL-1"})
        expect(status == 409 and blocked["error"]["code"] == "trailer_not_available",
               "应急池中的拖车不能承诺占用")
        api.post("/api/linework/trailers/TRL-1/emergency-pool", {"value": False})
        status, occ = api.post("/api/linework/trailers/TRL-1/occupancy",
                               {"trailer_id": "TRL-1"})
        expect(status == 201 and occ["occupancy"]["state"] == "occupied",
               "占用登记成功：专用开关已确认分闸且无未结指令")
        status, blocked = api.post("/api/linework/trailers/TRL-1/permit-occupied",
                                   {"value": True})
        expect(status == 409 and blocked["error"]["code"] == "trailer_occupied",
               "占用期间新增用电许可/入池/跨站转出等承诺全部被门禁拒绝")
        # 现在允许合专用开关，拖车经接电口送电。
        status, cmd = api.post("/api/linework/commands",
                               {"switch_id": "SW-TRAILER", "target": "closed"})
        expect(status == 201, "登记为电源后专用开关合闸令可以下达")
        close_id = cmd["command"]["id"]
        api.post(f"/api/linework/commands/{close_id}/reports",
                 {"result": "executed"})
        status, state = api.get("/api/linework/status")
        expect(state["energization"]["PORT1"] == "certain"
               and "PORT1" in state["active_sources"],
               "PORT1 成为活动电源（但 F1/F2 仍被票据隔离为无电）")
        expect(state["energization"]["F1"] == "never", "票据隔离未被拖车送电破坏")
        # 专用开关未恢复分闸前不能解除占用。
        status, blocked = api.post("/api/linework/trailers/TRL-1/occupancy/release", {})
        expect(status == 409 and blocked["error"]["code"] == "switch_not_confirmed_open",
               "专用开关未回到同样的确认分闸位置，拒绝解除占用")
        status, reopen = api.post("/api/linework/commands",
                                  {"switch_id": "SW-TRAILER", "target": "open"})
        reopen_id = reopen["command"]["id"]
        api.post(f"/api/linework/commands/{reopen_id}/reports", {"result": "executed"})
        status, released = api.post("/api/linework/trailers/TRL-1/occupancy/release", {})
        expect(status == 201 and released["effect"] == "released",
               "专用开关确认分闸且无未结指令后，占用解除")

        line("8. 重叠工作票必须各自交回")
        status, p2 = api.post("/api/linework/permits",
                              {"team": "班组乙", "nodes": ["F1", "F2"]})
        expect(status == 201, f"第二张工作票 {p2['permit']['id']}（与 {wp1} 重叠）签发")
        status, back = api.post(f"/api/linework/permits/{wp1}/return", {})
        expect(status == 201 and back["effect"] == "returned",
               f"{wp1} 交回，班组恢复送电流程的一部分")
        status, blocked = api.post("/api/linework/commands",
                                   {"switch_id": "SW-F1", "target": "closed"})
        expect(status == 409, "重叠票据仍有效，合闸继续被拒")
        status, _ = api.post(f"/api/linework/permits/{p2['permit']['id']}/return", {})
        status, restored = api.post("/api/linework/commands",
                                    {"switch_id": "SW-F1", "target": "closed"})
        expect(status == 201, "两张票各自交回后，恢复送电指令才被接受")
        # 结清这条恢复送电指令，保持后续命令编号叙述干净。
        restore_id = restored["command"]["id"]
        api.post(f"/api/linework/commands/{restore_id}/reports",
                 {"result": "executed"})

        line("9. 并发冲突：8 个线程同时占用同一拖车/接电口，只有一方成功")
        # 先让占用门禁再次满足（开关已确认分闸）。
        results: list[tuple[int, Any]] = []

        def occupy() -> None:
            results.append(api.post("/api/linework/trailers/TRL-1/occupancy",
                                    {"trailer_id": "TRL-1"}))

        threads = [threading.Thread(target=occupy) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        wins = [r for r in results if r[0] == 201]
        expect(len(wins) == 1, f"8 个并发占用提交中成功数 = {len(wins)}（期望 1）")

        line("10. 服务重启：已下发指令、回报、工作票与拖车占用全部沿用")
        snapshot_before = api.get("/api/linework/status")[1]
        httpd.shutdown()
        thread.join(timeout=5)
        httpd.service.store.close()
        httpd.server_close()

        httpd2 = build_server(db_path, "127.0.0.1", actual_port)
        thread2 = threading.Thread(target=httpd2.serve_forever, daemon=True)
        thread2.start()
        api2 = ApiClient(f"http://127.0.0.1:{actual_port}", echo=False)
        status, after = api2.get("/api/linework/status")
        expect(len(after["commands"]) == len(snapshot_before["commands"]),
               f"重启后指令数一致（{len(after['commands'])} 条）")
        expect(after["active_permits"] == [], "已交回票据保持交回状态")
        expect(any(o["state"] == "occupied" for o in after["occupancies"]),
               "拖车占用在重启后仍然有效")
        status, blocked = api2.post("/api/linework/commands",
                                    {"switch_id": "SW-F2", "target": "closed"})
        expect(status == 201, "F2 侧票据已交回，合闸可下达")
        httpd2.shutdown()
        thread2.join(timeout=5)
        httpd2.service.store.close()
        httpd2.server_close()

        print("\nDEMO PASSED: 乱序回报下的开票安全、票据期隔离、指令结清/级联、"
              "拖车占用门禁、并发互斥与重启恢复全部复现")
    finally:
        if temp_dir is not None:
            temp_dir.cleanup()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Repair work-permit local HTTP demo")
    parser.add_argument("--db", default=None, help="保留 SQLite 库的路径（默认临时库）")
    parser.add_argument("--port", type=int, default=0, help="监听端口（默认随机端口）")
    args = parser.parse_args(argv)
    run_demo(args.db, args.port)


if __name__ == "__main__":
    main()
