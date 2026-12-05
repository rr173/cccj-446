#!/usr/bin/env python3
"""Two-station cross-handover demo over the local HTTP API.

Two fully independent station processes are started, each with its own SQLite
database and HTTP port.  They are linked only by preconfigured peer trust (a
shared HMAC key); a small staff-carrier helper moves signed envelopes between
their inboxes exactly like a worker carrying credentials on paper/USB, so there
is no central service.

The run reproduces, in order:

1. 东乡(EAST) registers a trailer, runs normal billing and opens a transfer to
   西乡(WEST).  Outstanding reserved permits and emergency pool entries block
   the transfer; once released the order is signed and the trailer enters the
   pending-handover state, after which no new local commitment is accepted.
2. The order reaches WEST and is accepted; WEST opens a new ledger segment
   seeded with the handover balance/meter position and runs its own business.
   The signed acceptance receipt is *lost on the way back*, so EAST keeps the
   handover pending and refuses new promises; a restart proves this survives.
3. The receipt is re-carried from WEST's outbox; EAST finally marks the trailer
   away and closes its old segment.
4. WEST hands the trailer back to EAST.  EAST accepts on the strength of the
   valid signed order even though it had once lost the separate receipt, opens
   a fresh segment at the new balance, and can still query its own old books.
5. The original (older-sequence) credential arrives late at WEST: it is filed as
   ``stale`` and cannot pull the now-returned trailer back into an old state.
6. A meter interval crossing a handover moment is split at the joint reading;
   the signed right clip continues exactly at the handover meter position and
   is registered at the receiving station without counting the handover reading
   as discharge.

Run:

    python3 scripts/cross_station_demo.py
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Optional
from urllib.error import HTTPError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from battery_billing.server import build_server  # noqa: E402

TZ = "+08:00"
SHARED_KEY = "east-west-preshared-key"


class Api:
    def __init__(self, base_url: str, label: str):
        self.base_url = base_url
        self.label = label

    def call(self, method: str, path: str, payload: Optional[dict] = None) -> tuple[int, Any]:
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

    def post(self, path: str, payload: dict) -> tuple[int, Any]:
        return self.call("POST", path, payload)

    def get(self, path: str) -> tuple[int, Any]:
        return self.call("GET", path)

    def must(self, status: int, body: Any, ok=(200, 201)) -> Any:
        assert status in ok, f"[{self.label}] unexpected {status}: {json.dumps(body, ensure_ascii=False)}"
        return body

    def expect_error(self, status: int, body: Any, code: str) -> None:
        assert status == 409 or status in (403, 422), f"[{self.label}] want error, got {status}: {body}"
        assert body["error"]["code"] == code, (
            f"[{self.label}] want {code}, got {body['error']['code']}: {body['error']['message']}")


def line(title: str) -> None:
    print("\n" + "=" * 80)
    print(title)
    print("=" * 80)


class StaffCarrier:
    """Simulates a worker physically carrying signed envelopes between stations."""

    def __init__(self) -> None:
        self.lost: list[dict] = []

    def deliver(self, sender: Api, receiver: Api, envelope: dict, *, lose: bool = False) -> Any:
        if lose:
            self.lost.append(envelope)
            print(f"  ✉  凭据在 {sender.label} -> {receiver.label} 途中丢失（模拟回执未返回）")
            return None
        status, body = receiver.post("/api/cross/inbox", {"envelope": envelope})
        return receiver.must(status, body)


def run_demo(db_dir: str | None, port_east: int, port_west: int) -> None:
    temp_dir: Optional[tempfile.TemporaryDirectory] = None
    if db_dir is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="cross-demo-")
        db_dir = temp_dir.name
    db_path = Path(db_dir)
    db_path.mkdir(parents=True, exist_ok=True)

    east_server = build_server(str(db_path / "east.db"), "127.0.0.1", port_east)
    west_server = build_server(str(db_path / "west.db"), "127.0.0.1", port_west)
    east_port, west_port = east_server.server_address[1], west_server.server_address[1]
    t_east = threading.Thread(target=east_server.serve_forever, daemon=True)
    t_west = threading.Thread(target=west_server.serve_forever, daemon=True)
    t_east.start()
    t_west.start()
    east = Api(f"http://127.0.0.1:{east_port}", "东乡EAST")
    west = Api(f"http://127.0.0.1:{west_port}", "西乡WEST")
    carrier = StaffCarrier()

    try:
        print(f"东乡 API: {east.base_url}  数据库: {db_path / 'east.db'}")
        print(f"西乡 API: {west.base_url}  数据库: {db_path / 'west.db'}")

        # ------------------------------------------------------------ 1. 站点身份与对等信任
        line("1. 预置站点身份与对等信任（共享 HMAC 密钥，无中心服务）")
        east.must(*east.post("/api/station/config", {
            "station_id": "EAST", "name": "东乡供电站", "signing_key": SHARED_KEY}))
        west.must(*west.post("/api/station/config", {
            "station_id": "WEST", "name": "西乡供电站", "signing_key": SHARED_KEY}))
        east.must(*east.post("/api/station/peers",
                             {"station_id": "WEST", "name": "西乡供电站", "hmac_key": SHARED_KEY}))
        west.must(*west.post("/api/station/peers",
                             {"station_id": "EAST", "name": "东乡供电站", "hmac_key": SHARED_KEY}))
        print("  两站均已配置本地身份并互相信任；签名信封可由工作人员离线转送。")

        # ------------------------------------------------------------ 2. 东乡既有台账
        line("2. 东乡既有车辆与账目（作为本站最初经办，初始 200 kWh，已放电 30）")
        east.must(*east.post("/api/trailers", {"id": "TRL-01", "name": "共享电池拖车1号"}))
        east.must(*east.post("/api/energy-supplies", {
            "trailer_id": "TRL-01", "delta_kwh": 200,
            "at": f"2026-12-05T08:00:00{TZ}", "note": "初始补能"}))
        east.must(*east.post("/api/trailers/TRL-01/handovers", {
            "id": "HO-E1", "meter_id": "METER-A",
            "interval_start": f"2026-12-05T09:00:00{TZ}",
            "interval_end": f"2026-12-05T11:00:00{TZ}",
            "start_reading": 0, "end_reading": 30,
            "witness1": "东乡员甲", "witness2": "东乡员乙",
            "note": "东乡上午实际放电 30 kWh"}))
        east.must(*east.post("/api/sessions", {
            "id": "SES-E1", "trailer_id": "TRL-01", "event_name": "丰收市集",
            "unit_price": 10,
            "period_start": f"2026-12-05T09:00:00{TZ}",
            "period_end": f"2026-12-05T11:00:00{TZ}", "permit_kwh": 30}))
        recon = east.must(*east.get("/api/reconciliation?trailer_id=TRL-01"))
        print(f"  东乡实测余额 = {recon['energy_balance']['segment_balance_kwh']} kWh，"
              f"许可储备 = {recon['energy_balance']['reserved_permit_kwh']} kWh")

        # ------------------------------------------------------------ 3. 活动许可拦截交车
        line("3. 有仍占电量的活动许可时不能开始交车")
        status, body = east.post("/api/cross/transfers", {
            "doc_id": "XHO-EW-1", "trailer_id": "TRL-01", "to_station": "WEST",
            "handover_at": f"2026-12-05T12:00:00{TZ}", "remaining_kwh": 170,
            "meter_id": "METER-A", "meter_reading": 30,
            "witness1": "东乡员甲", "witness2": "西乡接车员"})
        east.expect_error(status, body, "outstanding_permit")
        print("  被 outstanding_permit 拦截；调低许可释放承诺余量后再交车。")
        east.must(*east.post("/api/sessions/SES-E1/permits", {"permit_kwh": 0}))

        # ------------------------------------------------------------ 4. 开交车单并停止承诺
        line("4. 东乡开交车单：双人确认剩余 170 kWh、总表 METER-A 读数 30，进入待交接")
        status, order = east.post("/api/cross/transfers", {
            "doc_id": "XHO-EW-1", "trailer_id": "TRL-01", "to_station": "WEST",
            "handover_at": f"2026-12-05T12:00:00{TZ}", "remaining_kwh": 170,
            "meter_id": "METER-A", "meter_reading": 30,
            "witness1": "东乡员甲", "witness2": "西乡接车员"})
        east.must(status, order)
        print(f"  交车单 {order['doc_id']} 状态={order['state']}，等待方={order['waiting_on']}")
        status_e, body_e = east.post("/api/sessions", {
            "id": "SES-E2", "trailer_id": "TRL-01", "event_name": "临时加场",
            "unit_price": 8,
            "period_start": f"2026-12-05T13:00:00{TZ}",
            "period_end": f"2026-12-05T14:00:00{TZ}", "permit_kwh": 5})
        east.expect_error(status_e, body_e, "trailer_handing_over")
        status_e, body_e = east.post("/api/energy-supplies", {
            "trailer_id": "TRL-01", "delta_kwh": 10,
            "at": f"2026-12-05T12:30:00{TZ}"})
        east.expect_error(status_e, body_e, "trailer_handing_over")
        print("  待交接期间新场次/新补能/新许可全部被拒：车只能交走或留下履约。")

        # ------------------------------------------------------------ 5. 跨点表计区间先拆分
        line("5. 跨交接点的总表区间在交接读数处拆开，交接读数本身不算放电")
        east.must(*east.post("/api/trailers/TRL-01/handovers", {
            "id": "HO-CROSS", "meter_id": "METER-A",
            "interval_start": f"2026-12-05T11:30:00{TZ}",
            "interval_end": f"2026-12-05T12:30:00{TZ}",
            "start_reading": 30, "end_reading": 44,
            "witness1": "东乡员甲", "witness2": "西乡接车员"}))
        status, split = east.post("/api/cross/handovers/XHO-EW-1/meter-split", {
            "trailer_id": "TRL-01", "handover_id": "HO-CROSS"})
        east.must(status, split)
        clip = split["clip_envelope"]
        right = clip["payload"]["right_interval"]
        left_delta = split["left"]["end_reading"] - split["left"]["start_reading"]
        print(f"  左片段 {split['left']['start_reading']}->{split['left']['end_reading']}"
              f"（增量 {left_delta}：11:30-12:00 未放电，交接读数 30 本身不算放电），")
        print(f"  右片段 {right['start_reading']}->{right['end_reading']}（增量 "
              f"{right['end_reading'] - right['start_reading']}，12:00 后归西乡，从交接读数沿接）。")
        assert left_delta == 0
        assert right["start_reading"] == 30 and right["end_reading"] == 44

        # ------------------------------------------------------------ 6. 工作人员送单，西乡接收
        line("6. 工作人员把签名交车单送到西乡；西乡校验可信来源与停止承诺声明")
        east.must(*east.post("/api/cross/handovers/XHO-EW-1/mark-sent", {}))
        inbound = carrier.deliver(east, west, order["order_envelope"])
        print(f"  西乡收件箱状态={inbound['state']}，等待本地确认。")
        # 重送同一信封：幂等，不重复入账。
        dup = carrier.deliver(east, west, order["order_envelope"])
        assert dup["duplicate"] is True and dup["current_state"] == "received"
        print("  同信封重送识别为 duplicate，未重复登记。")
        status, accepted = west.post("/api/cross/handovers/XHO-EW-1/accept", {})
        west.must(status, accepted)
        seg = west.must(*west.get("/api/cross/trailers/TRL-01/segments"))[0]
        print(f"  西乡已接车：新段 {seg['id']} 期初余额={seg['opening_balance']} kWh，"
              f"表位={seg['opening_meter_id']}@{seg['opening_reading']}")
        # 右片段表计凭据入账，表号读数沿接；重送不重复。
        clip_result = carrier.deliver(east, west, clip)
        assert clip_result["status"] == "active"
        clip_dup = carrier.deliver(east, west, clip)
        assert clip_dup["duplicate"] is True
        print("  右片段表计凭据已在西乡入账（11:30-12:30 的 14 kWh 中，12:00 后部分归西乡），重送幂等。")

        # ------------------------------------------------------------ 7. 回执丢失 + 重启
        line("7. 西乡接车后的接收回执在返回途中丢失；东乡重启后仍保持待定")
        receipt = accepted["receipt_envelope"]
        carrier.deliver(west, east, receipt, lose=True)
        pending = east.must(*east.get("/api/station/status"))["pending_handovers"]
        assert len(pending) == 1 and pending[0]["state"] == "received"
        print(f"  东乡待办仍为 {pending[0]['state']}，等待 {pending[0]['waiting_on']}；超时不自动退回。")
        # 重启东乡进程：状态完全从 SQLite 恢复。
        east_server.shutdown()
        east_server.server_close()
        east_server = build_server(str(db_path / "east.db"), "127.0.0.1", east_port)
        threading.Thread(target=east_server.serve_forever, daemon=True).start()
        east = Api(f"http://127.0.0.1:{east_port}", "东乡EAST")
        after_restart = east.must(*east.get("/api/station/status"))
        assert after_restart["pending_handovers"][0]["doc_id"] == "XHO-EW-1"
        custody_east = after_restart["trailer_custody"][0]
        assert custody_east["state"] == "handing_over"
        print("  东乡重启恢复：交车单仍待定，托管状态仍为 handing_over，杜绝双站同时承诺。")

        # ------------------------------------------------------------ 8. 从西乡 outbox 重补回执
        line("8. 工作人员从西乡发件箱重新取回执并送达，东乡才确认车已离站")
        outbox = west.must(*west.post("/api/cross/outbox", {"doc_id": "XHO-EW-1"}))["envelopes"]
        receipt_again = next(e for e in outbox if e["envelope_type"] == "acceptance_receipt")
        finished = carrier.deliver(west, east, receipt_again)
        assert finished["state"] == "accepted"
        custody = east.must(*east.get("/api/station/status"))["trailer_custody"][0]
        assert custody["state"] == "away"
        print("  持久接收回执到达后东乡置为 away 并关闭旧段；在此之前任何超时都保持待定。")

        # ------------------------------------------------------------ 9. 西乡新段独立记账
        line("9. 西乡沿用原车号开展新一段业务，补能/放电只影响本段许可与入池余额")
        west.must(*west.post("/api/energy-supplies", {
            "trailer_id": "TRL-01", "delta_kwh": 20,
            "at": f"2026-12-05T13:00:00{TZ}", "note": "西乡本站补能"}))
        west.must(*west.post("/api/trailers/TRL-01/handovers", {
            "id": "HO-W1", "meter_id": "METER-A",
            "interval_start": f"2026-12-05T14:00:00{TZ}",
            "interval_end": f"2026-12-05T15:00:00{TZ}",
            "start_reading": 44, "end_reading": 54,
            "witness1": "西乡员丙", "witness2": "西乡员丁"}))
        west.must(*west.post("/api/sessions", {
            "id": "SES-W1", "trailer_id": "TRL-01", "event_name": "邻里晚会",
            "unit_price": 12,
            "period_start": f"2026-12-05T14:00:00{TZ}",
            "period_end": f"2026-12-05T15:00:00{TZ}", "permit_kwh": 10}))
        recon_w = west.must(*west.get("/api/reconciliation?trailer_id=TRL-01"))
        seg_balance = recon_w["energy_balance"]["segment_balance_kwh"]
        # 170 交接 + 20 补能 - 右片段(44-30=14) - 西乡整段(54-44=10) = 166
        assert seg_balance == 166, seg_balance
        print(f"  西乡本段余额 = {seg_balance} kWh（170 + 20 - 14 - 10），许可储备="
              f"{recon_w['energy_balance']['reserved_permit_kwh']} kWh。")

        # ------------------------------------------------------------ 10. 再次交车返站
        line("10. 西乡再次交车，把拖车返还东乡（释放许可后开单，余额 166、表位 54）")
        west.must(*west.post("/api/sessions/SES-W1/permits", {"permit_kwh": 0}))
        status, ret_order = west.post("/api/cross/transfers", {
            "doc_id": "XHO-WE-2", "trailer_id": "TRL-01", "to_station": "EAST",
            "handover_at": f"2026-12-05T16:00:00{TZ}", "remaining_kwh": 166,
            "meter_id": "METER-A", "meter_reading": 54,
            "witness1": "西乡员丙", "witness2": "东乡接车员"})
        west.must(status, ret_order)
        west.must(*west.post("/api/cross/handovers/XHO-WE-2/mark-sent", {}))
        ret_inbound = carrier.deliver(west, east, ret_order["order_envelope"])
        assert ret_inbound["state"] == "received"
        # 东乡即使丢过单独的接收回执，也能凭有效交接凭据办返站。
        status, ret_accept = east.post("/api/cross/handovers/XHO-WE-2/accept", {})
        east.must(status, ret_accept)
        carrier.deliver(east, west, ret_accept["receipt_envelope"])
        segments_east = east.must(*east.get("/api/cross/trailers/TRL-01/segments"))
        newest = segments_east[-1]
        assert newest["opening_balance"] == 166 and newest["started_via"] == "inbound_accept"
        print(f"  东乡返站接车：新段 {newest['id']} 期初余额=166 kWh、表位 METER-A@54；"
              f"本站历史段数={len(segments_east)}，旧账仍可查。")
        recon_e = east.must(*east.get("/api/reconciliation?trailer_id=TRL-01"))
        assert recon_e["energy_balance"]["segment_balance_kwh"] == 166
        assert recon_e["custody"]["state"] == "local"
        print("  东乡当前可办本地业务，新段可用余额即交接余额 166 kWh。")

        # ------------------------------------------------------------ 11. 旧凭据迟到
        line("11. 旧交接（seq=1）凭据迟到西乡：判 stale，不能把已返站的车切回旧状态")
        late = carrier.deliver(east, west, order["order_envelope"])
        assert late["duplicate"] is True and late["current_state"] == "accepted"
        # 一份同车号但更旧序号的新单据，验证序号防旧逻辑。
        forged = json.loads(json.dumps(order["order_envelope"]))
        forged["payload"]["doc_id"] = "XHO-LATE-OLD"
        forged["payload"]["seq"] = 1
        from battery_billing.cross_station import sign_payload
        forged["sig"] = sign_payload(forged["payload"], SHARED_KEY)
        stale = carrier.deliver(east, west, forged)
        assert stale["state"] == "stale"
        west_custody = west.must(*west.get("/api/station/status"))["trailer_custody"][0]
        assert west_custody["state"] == "away"
        print("  重投原件识别为 duplicate；旧序号新单据登记为 stale，西乡托管保持 away，状态未被回滚。")

        # ------------------------------------------------------------ 12. 最终全景
        line("12. 两站最终交接与分段查询结果")
        for api, label in ((east, "东乡"), (west, "西乡")):
            docs = api.must(*api.get("/api/cross/handovers?trailer_id=TRL-01"))
            print(f"  {label}交接记录：")
            for d in docs:
                print(f"    - {d['doc_id']} seq={d['seq']} {d['direction']} "
                      f"{d['from_station']}->{d['to_station']} 状态={d['state']} 等待={d['waiting_on']}")
        east_segments = east.must(*east.get("/api/cross/trailers/TRL-01/segments"))
        west_segments = west.must(*west.get("/api/cross/trailers/TRL-01/segments"))
        print(f"  东乡分段：{[(s['seq'], s['started_via'], s['opening_balance']) for s in east_segments]}")
        print(f"  西乡分段：{[(s['seq'], s['started_via'], s['opening_balance']) for s in west_segments]}")
        inbox_w = west.must(*west.get("/api/cross/inbox"))
        print(f"  西乡收件箱处置：{[(i['doc_id'], i['disposition']) for i in inbox_w]}")

        # 关键不变量收尾断言。
        assert east.must(*east.get("/api/station/status"))["trailer_custody"][0]["state"] == "local"
        assert west.must(*west.get("/api/station/status"))["trailer_custody"][0]["state"] == "away"
        print("\nDEMO PASSED: 两站独立运行、回执丢失保持待定、重启恢复、返站新段记账、"
              "旧凭据迟到不回滚、跨点表计拆分沿接全部复现")
    finally:
        east_server.shutdown()
        west_server.shutdown()
        east_server.service.store.close()
        west_server.service.store.close()
        east_server.server_close()
        west_server.server_close()
        t_east.join(timeout=2)
        t_west.join(timeout=2)
        if temp_dir is not None:
            temp_dir.cleanup()


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Two-station cross-handover HTTP demo")
    parser.add_argument("--db-dir", default=None, help="directory for east.db/west.db")
    parser.add_argument("--port-east", type=int, default=0)
    parser.add_argument("--port-west", type=int, default=0)
    args = parser.parse_args(argv)
    run_demo(args.db_dir, args.port_east, args.port_west)


if __name__ == "__main__":
    main()
