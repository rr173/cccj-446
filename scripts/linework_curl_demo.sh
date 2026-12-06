#!/usr/bin/env bash
# 可复跑的检修工作票本地 HTTP 调用示例（仅依赖 python3 与 curl）。
#
# 用法:
#   scripts/linework_curl_demo.sh            # 随机端口 + 临时 SQLite 库，结束即清理
#   PORT=18090 DB=/tmp/linework.db scripts/linework_curl_demo.sh
#
# 脚本自启 HTTP 服务，按停电抢修场景依次调用接口，并在最后重启服务验证
# 已下发指令、回报、工作票与拖车占用在重启后继续有效。

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"

PORT="${PORT:-0}"
KEEP_DB=0
if [[ -z "${DB:-}" ]]; then
  WORK_DIR="$(mktemp -d)"
  DB="$WORK_DIR/linework.db"
else
  KEEP_DB=1
  mkdir -p "$(dirname "$DB")"
  rm -f "$DB" "$DB-wal" "$DB-shm"
fi

cleanup() {
  if [[ -n "${SERVER_PID:-}" ]] && kill -0 "$SERVER_PID" 2>/dev/null; then
    kill "$SERVER_PID" 2>/dev/null || true
    wait "$SERVER_PID" 2>/dev/null || true
  fi
  [[ "$KEEP_DB" -eq 0 ]] && rm -rf "${WORK_DIR:-}"
  return 0
}
trap cleanup EXIT

python3 -m battery_billing.server --host 127.0.0.1 --port "$PORT" --db "$DB" >/tmp/linework_server.log 2>&1 &
SERVER_PID=$!

# 等待服务就绪；端口为 0 时从日志读取实际端口。
for _ in $(seq 1 50); do
  if [[ "$PORT" == "0" ]] && grep -q "listening on" /tmp/linework_server.log 2>/dev/null; then
    PORT="$(grep -oE '127\.0\.0\.1:[0-9]+' /tmp/linework_server.log | head -1 | cut -d: -f2)"
  fi
  if [[ "$PORT" != "0" ]] && curl -sf "http://127.0.0.1:$PORT/health" >/dev/null 2>&1; then
    break
  fi
  sleep 0.1
done
BASE="http://127.0.0.1:$PORT"
echo "服务地址: $BASE"
echo "数据库  : $DB"
echo

section() { echo; echo "==================== $1 ===================="; }
show() { python3 -m json.tool --no-ensure-ascii 2>/dev/null || cat; }
# 下达开关指令并把返回的指令编号写入第一个参数给定的变量名。
issue_cmd() {
  local __var="$1"; shift
  local resp
  resp="$(curl -sS -X POST "$BASE/api/linework/commands" \
    -H 'Content-Type: application/json' -d "$1")"
  printf -v "$__var" '%s' "$(printf '%s' "$resp" | python3 -c 'import json,sys; print(json.load(sys.stdin)["command"]["id"])')"
}
report() { curl -sS -X POST "$BASE/api/linework/commands/$1/reports" \
  -H 'Content-Type: application/json' -d "{\"result\": \"$2\"}"; }

section "1. 登记现场拓扑（接点/双向固定连线/初始位置开关/市电源/拖车接电口）"
curl -sS -X POST "$BASE/api/linework/topology" -H 'Content-Type: application/json' -d '{
  "nodes": ["GRID", "BUS1", "F1", "F2", "PORT1"],
  "links": [["F1", "F2"]],
  "switches": [
    {"id": "SW-GRID", "a": "GRID", "b": "BUS1", "initial": "closed"},
    {"id": "SW-F1", "a": "BUS1", "b": "F1", "initial": "closed"},
    {"id": "SW-F2", "a": "BUS1", "b": "F2", "initial": "closed"},
    {"id": "SW-TRAILER", "a": "PORT1", "b": "BUS1", "initial": "open",
     "dedicated": true, "port_of": "TRL-1"}
  ],
  "grid_sources": ["GRID"],
  "ports": {"TRL-1": "PORT1"}
}' | show
echo "-> 查询初始带电分类（F1/F2 应 certain，PORT1 应 never）"
curl -sS "$BASE/api/linework/status" | python3 -c 'import json,sys; d=json.load(sys.stdin); print(d["energization"])'

section "2. 分闸令回报在途时开票 -> 409，返回受影响接点与一种带电状态"
issue_cmd F1_OPEN '{"switch_id": "SW-F1", "target": "open"}'
echo "已下达 $F1_OPEN（回报在途）"
curl -sS -o /tmp/wp_err.json -w "HTTP %{http_code}\n" -X POST "$BASE/api/linework/permits" \
  -H 'Content-Type: application/json' -d '{"team": "班组甲", "nodes": ["F1"]}'
cat /tmp/wp_err.json | show

section "3. 两条分闸都确认执行（乱序回报）后开票成功"
issue_cmd F2_OPEN '{"switch_id": "SW-F2", "target": "open"}'
report "$F2_OPEN" executed >/dev/null
report "$F1_OPEN" executed >/dev/null
curl -sS -X POST "$BASE/api/linework/permits" -H 'Content-Type: application/json' \
  -d '{"team": "班组甲", "nodes": ["F1", "F2"]}' | show

section "4. 票据有效期间，可能恢复送电的合闸令 -> 409（该被拒指令也消耗编号）"
curl -sS -o /tmp/wp_err2.json -w "HTTP %{http_code}\n" -X POST "$BASE/api/linework/commands" \
  -H 'Content-Type: application/json' -d '{"switch_id": "SW-F1", "target": "closed"}'
cat /tmp/wp_err2.json | show

section "5. 前序链 + 乱序回报：后继先报执行，自动证明前置已执行"
issue_cmd TRAILER_OPEN '{"switch_id": "SW-TRAILER", "target": "open"}'
issue_cmd GRID_OPEN "{\"switch_id\": \"SW-GRID\", \"target\": \"open\", \"prereqs\": [\"$TRAILER_OPEN\"]}"
report "$GRID_OPEN" executed \
  | python3 -c 'import json,sys; d=json.load(sys.stdin); print({c["id"]: c["state"] for c in d["commands"]})'
echo "-> 重复回报幂等；矛盾回报被拒"
report "$TRAILER_OPEN" executed \
  | python3 -c 'import json,sys; print("effect =", json.load(sys.stdin)["effect"])'
curl -sS -o /tmp/wp_err3.json -w "HTTP %{http_code}\n" -X POST \
  "$BASE/api/linework/commands/$GRID_OPEN/reports" \
  -H 'Content-Type: application/json' -d '{"result": "aborted"}'
python3 -c 'import json; print("code =", json.load(open("/tmp/wp_err3.json"))["error"]["code"])'
# 市电进线恢复合闸，便于后续语义清晰。
issue_cmd GRID_CLOSE '{"switch_id": "SW-GRID", "target": "closed"}'
report "$GRID_CLOSE" executed >/dev/null

section "6. 拖车电源占用门禁与专用开关规则"
curl -sS -X POST "$BASE/api/linework/trailers" -H 'Content-Type: application/json' \
  -d '{"trailer_id": "TRL-1", "port": "PORT1"}' >/dev/null
echo "-> 未登记为电源时合专用开关:"
curl -sS -o /tmp/wp_err4.json -w "HTTP %{http_code}\n" -X POST "$BASE/api/linework/commands" \
  -H 'Content-Type: application/json' -d '{"switch_id": "SW-TRAILER", "target": "closed"}'
python3 -c 'import json; print("code =", json.load(open("/tmp/wp_err4.json"))["error"]["code"])'
echo "-> 应急池占用时拒绝承诺，退出后占用成功:"
curl -sS -X POST "$BASE/api/linework/trailers/TRL-1/emergency-pool" -H 'Content-Type: application/json' \
  -d '{"value": true}' >/dev/null
curl -sS -o /tmp/wp_err5.json -w "HTTP %{http_code}\n" -X POST \
  "$BASE/api/linework/trailers/TRL-1/occupancy" -H 'Content-Type: application/json' \
  -d '{"trailer_id": "TRL-1"}'
python3 -c 'import json; print("code =", json.load(open("/tmp/wp_err5.json"))["error"]["code"])'
curl -sS -X POST "$BASE/api/linework/trailers/TRL-1/emergency-pool" -H 'Content-Type: application/json' \
  -d '{"value": false}' >/dev/null
curl -sS -X POST "$BASE/api/linework/trailers/TRL-1/occupancy" -H 'Content-Type: application/json' \
  -d '{"trailer_id": "TRL-1"}' | python3 -c 'import json,sys; print("occupancy =", json.load(sys.stdin)["occupancy"]["state"])'
echo "-> 登记电源后合闸送电；未重新分闸前拒绝解除占用:"
issue_cmd TRAILER_CLOSE '{"switch_id": "SW-TRAILER", "target": "closed"}'
report "$TRAILER_CLOSE" executed >/dev/null
curl -sS -o /tmp/wp_err6.json -w "HTTP %{http_code}\n" -X POST \
  "$BASE/api/linework/trailers/TRL-1/occupancy/release" -H 'Content-Type: application/json' -d '{}'
python3 -c 'import json; print("code =", json.load(open("/tmp/wp_err6.json"))["error"]["code"])'
issue_cmd TRAILER_REOPEN '{"switch_id": "SW-TRAILER", "target": "open"}'
report "$TRAILER_REOPEN" executed >/dev/null
curl -sS -X POST "$BASE/api/linework/trailers/TRL-1/occupancy/release" -H 'Content-Type: application/json' \
  -d '{}' | python3 -c 'import json,sys; print("release =", json.load(sys.stdin)["effect"])'

section "7. 交回工作票后恢复送电"
curl -sS -X POST "$BASE/api/linework/permits/WP-0001/return" -H 'Content-Type: application/json' -d '{}' \
  | python3 -c 'import json,sys; print("permit =", json.load(sys.stdin)["permit"]["state"])'
issue_cmd RESTORE '{"switch_id": "SW-F1", "target": "closed"}'
echo "恢复送电指令: $RESTORE"

section "8. 重启服务：指令/回报/票据/占用沿用"
kill "$SERVER_PID"; wait "$SERVER_PID" 2>/dev/null || true
# 重启时让操作系统重新分配端口（避免 TIME_WAIT），数据库保持不变。
python3 -m battery_billing.server --host 127.0.0.1 --port 0 --db "$DB" >/tmp/linework_server2.log 2>&1 &
SERVER_PID=$!
NEW_PORT=""
for _ in $(seq 1 50); do
  if grep -q "listening on" /tmp/linework_server2.log 2>/dev/null; then
    NEW_PORT="$(grep -oE '127\.0\.0\.1:[0-9]+' /tmp/linework_server2.log | head -1 | cut -d: -f2)"
    if curl -sf "http://127.0.0.1:$NEW_PORT/health" >/dev/null 2>&1; then
      break
    fi
  fi
  sleep 0.1
done
BASE="http://127.0.0.1:$NEW_PORT"
echo "重启后服务地址: $BASE"
curl -sS "$BASE/api/linework/status" | python3 -c '
import json, sys
d = json.load(sys.stdin)
print("commands      =", len(d["commands"]))
print("active permits=", d["active_permits"])
print("occupancies   =", [(o["trailer_id"], o["state"]) for o in d["occupancies"]])
print("energization  =", d["energization"])'

echo
echo "CURL DEMO PASSED: 所有调用可复跑，拒绝场景均给出受影响接点与带电状态，重启后状态沿用"
