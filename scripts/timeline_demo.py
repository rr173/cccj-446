#!/usr/bin/env python3
"""Reproduce the shared battery-trailer billing timeline over the local HTTP API.

Run:

    python3 scripts/timeline_demo.py

The script starts the stdlib HTTP server on an ephemeral local port with a
temporary SQLite database, sends the complete small timeline, and asserts the
key accounting invariants.  It is both a demo and an executable specification.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from http.client import HTTPException
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from battery_billing.server import build_server  # noqa: E402

TZ = "+08:00"
T09 = f"2026-12-05T09:00:00{TZ}"
T12 = f"2026-12-05T12:00:00{TZ}"
T15 = f"2026-12-05T15:00:00{TZ}"
T16 = f"2026-12-05T16:00:00{TZ}"
T18 = f"2026-12-05T18:00:00{TZ}"

TRAILER = "TRL-01"
SITE_A = "SITE-DONGXIANG"
SITE_B = "SITE-BINHE"
A1, A2, A3, B1 = "SES-A1", "SES-A2", "SES-A3", "SES-B1"
SESSIONS_A = [A1, A2, A3]


class ApiClient:
    def __init__(self, base_url: str):
        self.base_url = base_url

    def call(self, method: str, path: str, payload: dict[str, Any] | None = None) -> Any:
        data = None
        headers = {"Accept": "application/json"}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        request = Request(self.base_url + path, data=data, headers=headers, method=method)
        try:
            with urlopen(request, timeout=15) as response:
                raw = response.read().decode("utf-8")
                status = response.status
        except HTTPError as exc:
            raw = exc.read().decode("utf-8")
            status = exc.code
        except (URLError, HTTPException) as exc:  # pragma: no cover
            raise RuntimeError(f"HTTP request failed: {method} {path}: {exc}") from exc
        value = json.loads(raw) if raw else {}
        if status >= 400:
            raise AssertionError(f"{method} {path} returned {status}: {json.dumps(value, ensure_ascii=False)}")
        return value

    def get(self, path: str) -> Any:
        return self.call("GET", path)

    def post(self, path: str, payload: dict[str, Any]) -> Any:
        return self.call("POST", path, payload)


def line(title: str) -> None:
    print("\n" + "=" * 78)
    print(title)
    print("=" * 78)


def compact(obj: Any, max_len: int = 1200) -> str:
    text = json.dumps(obj, ensure_ascii=False, indent=2, default=str)
    return text if len(text) <= max_len else text[:max_len] + "\n...(truncated)"


def credential_map(report: dict[str, Any]) -> dict[str, dict[str, Any]]:
    result: dict[str, dict[str, Any]] = {}
    for item in report.get("credentials", []):
        cred = item.get("credential") if item.get("credential") is not None else item
        if cred and cred.get("session_id"):
            result[cred["session_id"]] = cred
    return result


def assert_equal(actual: Any, expected: Any, label: str) -> None:
    if actual != expected:
        raise AssertionError(f"{label}: expected {expected!r}, got {actual!r}")
    print(f"  ✓ {label} = {actual!r}")


def run_timeline(db_path: str | None, port: int) -> None:
    temp_dir = None
    if db_path is None:
        temp_dir = tempfile.TemporaryDirectory(prefix="battery-billing-demo-")
        db_path = str(Path(temp_dir.name) / "billing.db")

    httpd = build_server(db_path, "127.0.0.1", port)
    actual_port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    api = ApiClient(f"http://127.0.0.1:{actual_port}")
    creds: dict[str, str] = {}

    try:
        print(f"Local API: http://127.0.0.1:{actual_port}")
        print(f"SQLite DB : {db_path}")
        assert api.get("/health")["ok"] is True

        line("01 建立拖车、场地与初始可用电量 200 kWh")
        api.post("/api/trailers", {"id": TRAILER, "name": "共享电池拖车·01"})
        api.post("/api/sites", {"id": SITE_A, "trailer_id": TRAILER, "name": "东乡活动广场", "location": "东乡镇"})
        api.post("/api/sites", {"id": SITE_B, "trailer_id": TRAILER, "name": "滨河营地", "location": "滨河路"})
        supply = api.post("/api/energy-supplies", {
            "id": "ENG-INIT", "trailer_id": TRAILER, "delta_kwh": 200,
            "at": f"2026-12-05T08:00:00{TZ}", "note": "出车前满电", "event_id": "EVT-ENG-INIT",
        })
        print(compact(supply))

        line("02 三个实际供电场次签约，并分配整数 kWh 许可")
        api.post("/api/sessions", {
            "id": A1, "event_name": "东乡丰收市集", "township": "东乡镇",
            "site_id": SITE_A, "trailer_id": TRAILER, "unit_price": 10,
            "period_start": T09, "period_end": T12, "permit_kwh": 30,
            "permit_id": "PRM-A1-1", "event_id": "EVT-SES-A1",
        })
        api.post("/api/sessions", {
            "id": A2, "event_name": "西乡非遗展演", "township": "西乡镇",
            "site_id": SITE_A, "trailer_id": TRAILER, "unit_price": 20,
            "period_start": T09, "period_end": T12, "permit_kwh": 70,
            "permit_id": "PRM-A2-1", "event_id": "EVT-SES-A2",
        })
        api.post("/api/sessions", {
            "id": A3, "event_name": "南园亲子节", "township": "南园镇",
            "site_id": SITE_A, "trailer_id": TRAILER, "unit_price": 30,
            "period_start": T09, "period_end": T12, "permit_kwh": 50,
            "permit_id": "PRM-A3-1", "event_id": "EVT-SES-A3",
        })
        print("  已创建 A1/A2/A3，合同单价分别为 10/20/30 记账单位/kWh")

        line("03 录入分表证据：A1  exact；A2 含回滚与丢失；A3 末端丢失")
        for record in [
            {"id": "SUB-A1-START", "session_id": A1, "effective_at": T09, "reading": 0},
            {"id": "SUB-A1-END", "session_id": A1, "effective_at": T12, "reading": 20},
            {"id": "SUB-A2-START", "session_id": A2, "effective_at": T09, "reading": 0},
            {"id": "SUB-A2-MID", "session_id": A2, "effective_at": f"2026-12-05T11:00:00{TZ}", "reading": 35},
            {"id": "SUB-A2-ROLL", "session_id": A2, "effective_at": f"2026-12-05T11:30:00{TZ}",
             "kind": "rollback", "reading": 30, "increment_min": 0, "increment_max": 60,
             "note": "分表读数由35回滚到30，保留原始证据"},
            {"id": "SUB-A2-LOST", "session_id": A2, "effective_at": T12, "kind": "lost",
             "reading": None, "increment_min": 35, "increment_max": 60,
             "note": "末端读数丢失，人工重建有界增量"},
            {"id": "SUB-A3-START", "session_id": A3, "effective_at": T09, "reading": 0},
            {"id": "SUB-A3-LOST", "session_id": A3, "effective_at": T12, "kind": "lost",
             "reading": None, "increment_min": 10, "increment_max": 60,
             "note": "末端通讯丢失，保守区间10-60"},
        ]:
            sid = record.pop("session_id")
            api.post(f"/api/sessions/{sid}/submeter-records", record)
        print("  8 条分表证据已追加，回滚/丢失记录均未删除")

        line("04 双人确认拖车总表交接：METER-A 0 -> 100 kWh")
        handover = api.post(f"/api/trailers/{TRAILER}/handovers", {
            "id": "HO-H1", "kind": "interval", "meter_id": "METER-A",
            "interval_start": T09, "interval_end": T12,
            "start_reading": 0, "end_reading": 100,
            "witness1": "王建国", "witness2": "李秀英",
            "note": "东乡场地交接区间", "event_id": "EVT-H1",
        })
        print(compact({k: handover[k] for k in ("id", "status", "start_reading", "end_reading")}))

        line("05 首次求解：只有 A1 范围唯一，先确认 A1 凭据")
        eval1 = api.post("/api/evaluations", {
            "trailer_id": TRAILER, "period_start": T09, "period_end": T12,
            "session_ids": SESSIONS_A,
        })
        solver1 = eval1["solver"]
        print("  feasible =", solver1["feasible"], " closure_ok =", eval1["closure_ok"])
        for row in eval1["sessions"]:
            print(f"  {row['session_id']}: feasible range {row['range']} unique={row['unique']}")
        assert_equal(eval1["closure_ok"], True, "first ledger closes")
        assert_equal(solver1["unique"], [A1], "only A1 is unique")
        assert_equal(dict(solver1["ranges"])[A1], [20, 20], "A1 usage")
        map1 = credential_map(eval1)
        cred_a1 = map1[A1]
        creds[A1] = cred_a1["id"]
        assert_equal(cred_a1["current_quantity"], 20, "A1 confirmed quantity")
        assert_equal(cred_a1["current_amount"], 200, "A1 amount=20*10")
        assert cred_a1["versions"][0]["evidence_digest"]
        print(f"  可追踪凭据 {cred_a1['id']} digest={cred_a1['versions'][0]['evidence_digest'][:16]}...")

        line("06 A1 已付款；随后三个事件并发到达：调低 A2 许可、补 A2/A3 分表")
        paid_a1 = api.post(f"/api/credentials/{creds[A1]}/payments", {
            "id": "PAY-A1-1", "amount": 200, "method": "bank_transfer",
            "at": f"2026-12-05T12:05:00{TZ}", "event_id": "EVT-PAY-A1",
        })
        assert_equal(paid_a1["current_status"], "paid", "A1 payment")

        concurrent_payloads = [
            ("POST", f"/api/sessions/{A2}/permits", {
                "id": "PRM-A2-2", "permit_kwh": 40, "reason": "站点调低 A2 功率许可",
                "event_id": "EVT-PRM-A2-LOWER"}),
            ("POST", f"/api/sessions/{A2}/submeter-records", {
                "id": "SUB-A2-FIX40", "effective_at": T12, "kind": "supplement",
                "reading": 40, "note": "补传 A2 末端止码40", "event_id": "EVT-SUB-A2-40"}),
            ("POST", f"/api/sessions/{A3}/submeter-records", {
                "id": "SUB-A3-FIX40", "effective_at": T12, "kind": "supplement",
                "reading": 40, "note": "补传 A3 末端止码40", "event_id": "EVT-SUB-A3-40"}),
        ]
        with ThreadPoolExecutor(max_workers=3) as pool:
            futures = [pool.submit(api.call, method, path, payload) for method, path, payload in concurrent_payloads]
            for future in futures:
                result = future.result()
                print("  concurrent arrival accepted:", result.get("id") or result.get("permit", {}).get("id"))
        print("  ✓ 并发写入由 SQLite 立即事务和服务锁串行化，无丢失/负余量")

        line("07 再次求解：A2/A3 也唯一，自动确认并保留 A1 已付账")
        eval2 = api.post("/api/evaluations", {
            "trailer_id": TRAILER, "period_start": T09, "period_end": T12,
            "session_ids": SESSIONS_A,
        })
        print("  unique =", eval2["solver"]["unique"], " closure_ok =", eval2["closure_ok"])
        for row in eval2["sessions"]:
            print(f"  {row['session_id']}: range {row['range']}")
        assert_equal(eval2["solver"]["unique"], SESSIONS_A, "all P1 ranges unique")
        map2 = credential_map(eval2)
        creds[A2] = map2[A2]["id"]
        creds[A3] = map2[A3]["id"]
        assert_equal(map2[A2]["current_amount"], 800, "A2 amount=40*20")
        assert_equal(map2[A3]["current_amount"], 1200, "A3 amount=40*30")
        paid_a3 = api.post(f"/api/credentials/{creds[A3]}/payments", {
            "id": "PAY-A3-1", "amount": 1200, "method": "cash",
            "at": f"2026-12-05T12:20:00{TZ}", "event_id": "EVT-PAY-A3",
        })
        assert_equal(paid_a3["current_status"], "paid", "A3 initial payment")
        print("  A2 800 保持未付；A3 1200 已付")

        line("08 拖车移到滨河营地，15:00 换表：旧止 METER-A=110，新启 METER-B=0")
        change = api.post(f"/api/trailers/{TRAILER}/meter-changes", {
            "id": "MC-MOVE-1", "at": T15, "old_meter_id": "METER-A", "old_end_reading": 110,
            "new_meter_id": "METER-B", "new_start_reading": 0,
            "witness1": "王建国", "witness2": "赵春梅",
            "note": "跨场地移动后共同换表交接", "event_id": "EVT-MC-1",
        })
        print(compact({k: change[k] for k in ("id", "kind", "old_end_reading", "new_start_reading")}))

        line("09 换表核对引出 H1 更正：总表 100 -> 110；旧证据保留，新证据版本追加")
        correction = api.post("/api/handovers/HO-H1/corrections", {
            "id": "HO-H1-C1", "kind": "interval", "meter_id": "METER-A",
            "interval_start": T09, "interval_end": T12,
            "start_reading": 0, "end_reading": 110,
            "witness1": "王建国", "witness2": "李秀英",
            "reason": "换表共同交接旧止110，发现原交接少记10",
            "event_id": "EVT-H1-C1",
        })
        old_h1 = api.get("/api/handovers/HO-H1")
        assert_equal(old_h1["status"], "superseded", "old H1 retained but superseded")
        assert_equal(correction["status"], "active", "correction active")

        line("10 重算 P1：旧分表合计100 与新总表110 冲突，三张旧凭据进入保护状态")
        eval3 = api.post("/api/evaluations", {
            "trailer_id": TRAILER, "period_start": T09, "period_end": T12,
            "session_ids": SESSIONS_A,
        })
        print("  feasible =", eval3["solver"]["feasible"], " closure_ok =", eval3["closure_ok"])
        print("  errors =", eval3["solver"]["errors"])
        map3 = credential_map(eval3)
        assert_equal(map3[A1]["current_status"], "pending_review", "paid A1 -> pending review")
        assert_equal(map3[A2]["current_status"], "frozen_unpaid", "unpaid A2 -> frozen")
        assert_equal(map3[A3]["current_status"], "pending_review", "paid A3 -> pending review")
        print("  ✓ 已付款旧账标待复核；未付款旧账冻结，均未删除")

        line("11 独立新证据到达：A3 分表日志补传真实末端 50，并纠正初步40")
        new_sub = api.post(f"/api/sessions/{A3}/submeter-records", {
            "id": "SUB-A3-NEW50", "kind": "correction", "effective_at": T12,
            "reading": 50, "corrects_id": "SUB-A3-FIX40",
            "note": "独立分表日志恢复，证明 A3 用量50", "event_id": "EVT-SUB-A3-NEW",
        })
        old_sub = api.get(f"/api/sessions/{A3}")
        fixed_record = next(r for r in old_sub["submeter_records"] if r["id"] == "SUB-A3-FIX40")
        assert_equal(fixed_record["status"], "superseded", "preliminary A3 record retained/superseded")
        print(f"  new record {new_sub['id']} reading={new_sub['reading']}")

        line("12 新证据足够且总账闭合：按差额恢复结算")
        eval4 = api.post("/api/evaluations", {
            "trailer_id": TRAILER, "period_start": T09, "period_end": T12,
            "session_ids": SESSIONS_A,
        })
        print("  unique =", eval4["solver"]["unique"], " closure_ok =", eval4["closure_ok"])
        for row in eval4["sessions"]:
            print(f"  {row['session_id']}: range {row['range']}")
        assert_equal(eval4["closure_ok"], True, "restored ledger closes")
        assert_equal(eval4["solver"]["unique"], SESSIONS_A, "all restored unique")
        map4 = credential_map(eval4)
        assert_equal(map4[A1]["current_status"], "paid", "A1 restored paid")
        assert_equal(map4[A2]["current_status"], "confirmed_unpaid", "A2 restored payable")
        assert_equal(map4[A3]["current_status"], "adjustment_due", "A3 difference due")
        assert_equal(map4[A3]["current_quantity"], 50, "A3 corrected quantity")
        assert_equal(map4[A3]["current_amount"], 1500, "A3 corrected amount=50*30")
        adj_a3 = next(a for a in map4[A3]["adjustments"] if a["status"] == "open")
        assert_equal(adj_a3["delta_amount"], 300, "A3 difference=1500-1200")
        print(f"  A3 adjustment {adj_a3['id']}: delta_qty={adj_a3['delta_quantity']} "
              f"delta_amount={adj_a3['delta_amount']}")

        line("13 恢复结算：A2 支付更正后800；A3 支付差额300")
        api.post(f"/api/credentials/{creds[A2]}/payments", {
            "id": "PAY-A2-1", "amount": 800, "method": "bank_transfer",
            "at": f"2026-12-05T16:50:00{TZ}", "event_id": "EVT-PAY-A2",
        })
        api.post(f"/api/adjustments/{adj_a3['id']}/settle", {
            "id": "SET-A3-DELTA", "amount": 300, "method": "bank_transfer",
            "at": f"2026-12-05T17:00:00{TZ}", "event_id": "EVT-SET-A3",
        })
        final_a3 = api.get(f"/api/credentials/{creds[A3]}")
        assert_equal(final_a3["current_status"], "paid", "A3 paid old 1200 + difference 300")
        assert_equal(final_a3["paid_amount"], 1500, "A3 total paid")

        line("14 拖车在新表 METER-B 上为滨河音乐节供电，出具第二张凭据")
        api.post("/api/sessions", {
            "id": B1, "event_name": "北岸音乐节", "township": "滨河镇",
            "site_id": SITE_B, "trailer_id": TRAILER, "unit_price": 5,
            "period_start": T16, "period_end": T18, "permit_kwh": 40,
            "permit_id": "PRM-B1-1", "event_id": "EVT-SES-B1",
        })
        api.post(f"/api/sessions/{B1}/submeter-records", {"id": "SUB-B1-START", "effective_at": T16, "reading": 0})
        api.post(f"/api/sessions/{B1}/submeter-records", {"id": "SUB-B1-END", "effective_at": T18, "reading": 35})
        api.post(f"/api/trailers/{TRAILER}/handovers", {
            "id": "HO-H3", "meter_id": "METER-B",
            "interval_start": T16, "interval_end": T18,
            "start_reading": 0, "end_reading": 35,
            "witness1": "赵春梅", "witness2": "陈刚",
            "note": "滨河场地新表交接", "event_id": "EVT-H3",
        })
        eval5 = api.post("/api/evaluations", {
            "trailer_id": TRAILER, "period_start": T16, "period_end": T18,
            "session_ids": [B1],
        })
        b1_report = credential_map(eval5)[B1]
        creds[B1] = b1_report["id"]
        assert_equal(eval5["solver"]["unique"], [B1], "B1 unique")
        assert_equal(b1_report["current_amount"], 175, "B1 amount=35*5")
        api.post(f"/api/credentials/{creds[B1]}/payments", {
            "id": "PAY-B1-1", "amount": 175, "method": "cash",
            "at": f"2026-12-05T18:10:00{TZ}", "event_id": "EVT-PAY-B1",
        })

        line("15 同时核对物理总量、可用余额、财务归因与审计时间线")
        recon = api.get(f"/api/reconciliation?trailer_id={TRAILER}")
        print(compact({
            "physical": recon["physical"],
            "energy_balance": recon["energy_balance"],
            "financial_attribution": recon["financial_attribution"],
            "checks": recon["checks"],
        }, max_len=2500))
        assert_equal(recon["physical"]["meter_total_kwh"], 145, "active master meter total 110+35")
        assert_equal(recon["energy_balance"]["available_balance_kwh"], 55, "remaining battery energy 200-145")
        assert_equal(recon["energy_balance"]["reserved_permit_kwh"], 0, "all permits settled")
        assert_equal(recon["financial_attribution"]["attributed_quantity_kwh"], 145, "session attribution closes to meter")
        assert_equal(recon["financial_attribution"]["current_billed_amount"], 2675, "total contract amount")
        assert_equal(recon["financial_attribution"]["paid_amount"], 2675, "total cash settled")
        assert_equal(recon["all_checks_ok"], True, "all reconciliation checks pass")

        audit = api.get("/api/audit?limit=200")
        actions = {item["action"] for item in audit}
        for required in ["credential.confirmed", "payment.recorded", "credential.uncertain",
                         "credential.restored", "adjustment.settled", "trailer.handover_corrected",
                         "permit.revised", "submeter.recorded"]:
            if required not in actions:
                raise AssertionError(f"audit timeline missing {required}")
        print(f"  ✓ audit events: {len(audit)}; lifecycle actions all present")

        print("\n最终凭据：")
        for sid in SESSIONS_A + [B1]:
            cred = api.get(f"/api/credentials/{creds[sid]}")
            versions = ", ".join(f"v{v['version']}:{v['quantity']}kWh/{v['amount']}" for v in cred["versions"])
            print(f"  {sid:5s} {cred['id']} status={cred['current_status']:18s} "
                  f"current={cred['current_quantity']}kWh amount={cred['current_amount']} "
                  f"paid={cred['paid_amount']} history=[{versions}]")

        line("DEMO PASSED: 时间线、并发写入、换表更正、冻结/待复核与差额恢复全部复现")
    finally:
        httpd.shutdown()
        httpd.service.store.close()
        if temp_dir is not None:
            temp_dir.cleanup()


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the small timeline against the local HTTP API")
    parser.add_argument("--db", default=None, help="SQLite path; default is a temporary database")
    parser.add_argument("--port", type=int, default=0, help="HTTP port; 0 chooses an ephemeral port")
    args = parser.parse_args()
    run_timeline(args.db, args.port)


if __name__ == "__main__":
    main()
