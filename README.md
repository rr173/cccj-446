# 共享电池拖车 · 场次计费凭据后端

一个仅使用 Python 标准库的本地 HTTP 后端，用于把共享电池拖车在多个乡镇活动之间的实际供电证据，推导为**可追踪、可更正、可差额恢复**的场次计费凭据。

## 交付内容

```text
battery_billing/
  solver.py            # 整数可行域与每场用量区间投影
  analysis.py          # 分表有界增量、丢失/回滚、总表交接与换表分析
  storage.py           # SQLite 表结构、追加式证据与事务
  service.py           # 领域服务、并发串行化、凭据生命周期、三方核对、分段台账门禁
  dispatch.py          # 应急派车：时隙动作、路况情景搜索与状态重放（纯逻辑）
  dispatch_service.py  # 应急派车：轮次、预约、逐格发令、揭晓与退池（事务/幂等）
  cross_station.py     # 跨站交车：站点身份/对等信任、签名信封、交车状态机与分段记账
  linework.py          # 检修工作票：拓扑、带电可达性、可达世界枚举与全状态安全判定（纯逻辑）
  work_permits.py      # 检修工作票：指令/回报状态机、开票门禁、拖车占用与快照持久化
  server.py            # stdlib HTTP/JSON 接口
  timeutil.py          # ISO-8601 时间处理
scripts/
  timeline_demo.py     # 小型时间线：启动本地 HTTP 服务并复现完整业务
  dispatch_demo.py     # 应急派车：路况揭晓前后的完整派车演示
  cross_station_demo.py # 两站独立进程：接车、回执丢失、返站、旧凭据迟到、表计拆分
  work_permit_demo.py  # 检修工作票：乱序回报、全状态隔离、拖车占用与重启恢复（HTTP 演示）
  linework_curl_demo.sh # 检修工作票：纯 curl 的可复跑本地调用示例（自启服务、含重启）
tests/
  test_billing.py      # 求解器、生命周期、负余量、并发 HTTP 写入测试
  test_dispatch.py     # 应急派车引擎、服务、HTTP 与重启/幂等测试
  test_cross_station.py # 跨站信任、状态机、分段隔离、表计拆分、重启与并发测试
  test_work_permits.py # 开票安全、乱序/矛盾回报、级联、占用门禁、并发与重启测试
```

运行环境：Python 3.11+，无第三方依赖。

## 快速运行

### 1. 复现小型时间线

```bash
cd /workspace
python3 scripts/timeline_demo.py
```

脚本会：

- 在本机随机端口启动 HTTP 服务；
- 使用临时 SQLite 数据库；
- 按时间顺序创建拖车、场地、合同、许可、分表证据和双人交接；
- 用线程并发发送“调低许可 / 补分表记录”；
- 触发换表更正、旧账冻结/待复核、独立新证据恢复和差额结算；
- 最后核对物理总量、可用余额、财务归因和审计时间线。

成功时末尾输出：

```text
DEMO PASSED: 时间线、并发写入、换表更正、冻结/待复核与差额恢复全部复现
```

也可以保留数据库并指定端口：

```bash
python3 scripts/timeline_demo.py --db data/timeline.db --port 8090
```

### 2. 启动长期运行的 HTTP 服务

```bash
cd /workspace
python3 -m battery_billing.server --host 127.0.0.1 --port 8080 --db data/billing.db
```

健康检查：

```bash
curl -s http://127.0.0.1:8080/health
```

### 3. 自动化测试

```bash
python3 -m unittest discover -s tests -v
```

当前包含 55 个测试，覆盖：

- 单场唯一、其余未知时先确认；
- 可用电量收紧求和约束；
- 总表/分表冲突时不可行；
- 未分配余量；
- 负余量拒绝新承诺、调低许可后释放容量；
- 已付款凭据更正后 `pending_review`，新证据后按差额恢复；
- 空证据不得生成零用量凭据；
- 10 条分表记录与 3 次许可修订并发到达不丢失；
- 应急派车引擎：分情景方案、揭晓封线只限制新出发（在途可到站）、充电点每格一车、开供全额扣减；
- 应急派车服务：入池校验与旧许可拦截、不可行预约拒绝、逐格发令、揭晓登记、幂等重放/冲突、退池与重启恢复。
- 跨站交车：HMAC 信任与验签、待交接承诺门禁、拒收才可退回/超时保持待定、接车开新段且旧段更正不串段、跨点表计拆分沿接、收件幂等与旧序号 `stale`、重启恢复与并发不双承诺。

### 4. 应急派车演示（路况揭晓前后）

```bash
python3 scripts/dispatch_demo.py
```

脚本在临时 SQLite 库上启动本地 HTTP 服务，复现一次停电后的应急派车：

- 路况未知时先确认东乡供电预约，后端只在所有互斥情景都能兑现时接单，并返回**公共先行动作**与各情景的后续方案；
- 调度员逐格发令，揭晓时隙先登记实际场景再发该格指令；
- 揭晓前已出发的拖车在线路封闭后仍到站并完成供电；
- 同号同内容重放返回原结果、同号改内容拒绝；
- 最后一格完成且双人交接实际计量后拖车才退池，轮次关闭。

成功时末尾输出：

```text
DEMO PASSED: 路况揭晓前后的应急派车、公共先行动作、在途到站、幂等发令与退池交接全部复现
```

### 5. 两站跨站交车演示（独立进程、独立数据库、无中心服务）

```bash
python3 scripts/cross_station_demo.py
```

脚本在本机启动**两个互不依赖的 HTTP 服务**（各自一个 SQLite 库、各自的站点身份与对等信任），用一个“工作人员转送”助手在两站收件箱之间传递签名信封，复现：

- 活动许可/未退池应急入池拦截交车；进入待交接后该车的新许可、补能、新场次、再入池全部被拒；
- 接车站只信任预置对等站、校验 HMAC 信封签名与“已停止承诺”声明后才接车并开新记账段；
- 接车回执在返程丢失，原站重启后仍保持 `handing_over`，超时不退回、不双承诺；之后从对站发件箱重补持久回执才办结；
- 接车站沿用原车号按交接余额记账，再次交车返站后原站凭有效交接凭据开新段，旧段账目仍可查；
- 旧序号交接凭据迟到只登记为 `stale`，不会把已返站的车切回旧状态；
- 跨过交接时刻的总表区间在交接读数处拆成两段分别登记，右片段做成签名 `meter_clip` 凭据在接车站沿表号/读数入账，交接读数本身零放电。

成功时末尾输出：

```text
DEMO PASSED: 两站独立运行、回执丢失保持待定、重启恢复、返站新段记账、旧凭据迟到不回滚、跨点表计拆分沿接全部复现
```

可保留两站数据库并指定端口：

```bash
python3 scripts/cross_station_demo.py --db-dir data/cross --port-east 18081 --port-west 18082
```

## 时间线复现的业务数字

演示时间为 `2026-12-05`，记账单位为 kWh 和合同整数单价：

| 阶段 | 事实 |
|---|---|
| 初始电量 | 200 kWh |
| 东乡场地 P1 `09:00–12:00` | 总表 METER-A 双人交接 `0 → 100` |
| A1 丰收市集 | 分表精确 20 kWh，单价 10，首次唯一，金额 200，已付 |
| A2 非遗展演 | 含回滚/丢失，初始可行 `[35,60]`；许可由 70 调低到 40；补表后精确 40，单价 20，金额 800， initially 未付 |
| A3 亲子节 | 末端丢失，保守 `[10,60]`，许可 50；补表初步读数 40，单价 30，金额 1200，已付 |
| 首次 P1 求解 | 只有 A1 唯一，先出 A1 凭据 |
| 并发补证后 | A1=20、A2=40、A3=40，总表 100 闭合，A2/A3 自动确认 |
| 移场至滨河 | `15:00` 换表共同交接：旧 METER-A 止码 110，新 METER-B 起码 0 |
| H1 更正 | 原交接 100 被更正为 110；旧交接保留为 `superseded` |
| 冲突重算 | 旧分表合计 100 ≠ 新总表 110；A1/A3 已付 → `pending_review`，A2 未付 → `frozen_unpaid` |
| 独立新证据 | A3 独立分表日志给出 50，并纠正旧的初步 40；旧记录保留 |
| 恢复结算 | A1 仍 20；A2 仍 40；A3 改为 50，金额 1500，差额 +300 |
| 差额支付 | A3 原付 1200 + 差额 300 = 1500 |
| 滨河 P2 `16:00–18:00` | METER-B `0 → 35`，B1 单价 5，金额 175，已付 |

最终核对：

```text
物理总放电：110（P1 更正后） + 35（P2） = 145 kWh
剩余可用余额：200 - 145 = 55 kWh
场次归因数量：20 + 40 + 50 + 35 = 145 kWh，与总表守恒
财务金额：20*10 + 40*20 + 50*30 + 35*5 = 2675
已收金额：200 + 800 + 1500 + 175 = 2675
开放差额：0
保留的含被替代历史交接增量：100（旧 H1） + 110（更正 H1） + 35（H3） = 245
```

`GET /api/reconciliation?trailer_id=TRL-01` 会同时返回上述物理、能量余额、承诺、财务和检查项。

## 可行用量区间算法

对一个评估时间段，设场次 `i` 的真实用量为整数变量 `x_i`。

输入约束：

1. 分表证据给出整数区间 `L_i ≤ x_i ≤ U_i`；丢失/回滚记录可以只提供较宽的有界增量，或通过边界读数差形成区间。
2. 合同许可给出 `0 ≤ x_i ≤ P_i`；当前有效许可是最新修订版本，调低许可会立即成为新约束。
3. 总表交接给出 `T ∈ [T_lo,T_hi]`；普通交接增量为 `end_reading-start_reading`，必须有两个不同见证人。换表记录提供旧止/新启，不直接制造增量，但连接两个表计段。
4. 未分配/损耗余量 `r ∈ [r_lo,r_hi]`，守恒式为：

   ```text
   Σ x_i + r = T
   ```

   因而：

   ```text
   T_lo - r_hi ≤ Σ x_i ≤ T_hi - r_lo
   ```

5. 可用电量 `A` 额外施加 `Σ x_i ≤ A`。

所有约束都是整数盒约束加一个求和区间。令其他场次的下界/上界之和为 `O_lo/O_hi`，则每场的完整可行投影为：

```text
min x_i = max(L_i, S_lo - O_hi)
max x_i = min(U_i, S_hi - O_lo)
```

其中 `[S_lo,S_hi]` 是总表、余量和可用电量合并后的求和区间。该投影是精确的整数可行范围，不是抽样或单点估计。

只有满足以下条件才自动确认该场：

- 约束系统可行且总账闭合；
- 该场投影上下界相等；
- 存在该场的有效分表证据，且时间段被双人确认的总表交接覆盖。

若 A1 已唯一而 A2/A3 仍为区间，评估响应会先为 A1 生成凭据；后续证据到达后再重算其余场次。

## 凭据生命周期

```text
无凭据
  └─ 唯一 + 闭合 → confirmed_unpaid（v1，不可变版本快照 + SHA-256 digest）

confirmed_unpaid / paid
  └─ 新证据使范围非唯一或总账不闭合
       ├─ paid_amount > 0 → pending_review
       └─ paid_amount = 0 → frozen_unpaid（支付接口拒绝）

frozen_unpaid / pending_review
  └─ 冻结后到达了新的全局证据序列，且重算唯一 + 闭合
       ├─ 生成 credential_version v2...
       ├─ 生成 settlement_adjustment(delta_quantity, delta_amount)
       ├─ 未付款旧账：当前版本改为新金额，旧 v1 永久保留
       ├─ 已付款且金额增加：adjustment_due，等待差额支付
       ├─ 已付款且金额减少：refund_pending，登记退款
       └─ 金额不变：恢复 paid / confirmed_unpaid，并保留恢复版本

adjustment_due
  └─ POST /api/adjustments/{id}/settle 收齐差额 → paid
```

所有原始证据、被替代记录、凭据版本、付款、差额和审计事件都不物理删除。

## 并发与一致性

- HTTP 使用 `ThreadingHTTPServer`。
- SQLite 启用 WAL 和外键。
- 服务层使用同一把可重入锁；每个写操作在 `BEGIN IMMEDIATE` 事务中完成。
- 许可修订、证据插入、评估和凭据状态迁移在一个事务内提交。
- 并发请求由 SQLite 写事务和服务锁串行化，测试模拟 8 线程同时到达。
- 每个写操作写入 `audit_log` 全局递增序列；冻结后是否有“独立新证据”使用该全局证据序列判断，避免不同分表/总表各自的 `AUTOINCREMENT` 序号互相不可比。

## 主要 HTTP 接口

所有请求/响应均为 JSON。写接口可带 `event_id` 作为业务事件标识。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/health` | 健康检查 |
| POST | `/api/trailers` | 创建拖车 |
| POST | `/api/sites` | 创建场地并绑定拖车 |
| POST | `/api/energy-supplies` | 登记充电/补能，增加可用电量 |
| POST | `/api/sessions` | 创建活动场次、整数单价、服务时间段和初始许可 |
| POST | `/api/sessions/{id}/permits` | 追加许可修订；调低/调高均保留历史 |
| POST | `/api/sessions/{id}/submeter-records` | 追加读数、丢失、回滚、补传或纠正记录 |
| POST | `/api/trailers/{id}/handovers` | 提交双人确认交接区间 |
| POST | `/api/trailers/{id}/meter-changes` | 提交换表共同交接（旧止、新启、双人） |
| POST | `/api/handovers/{id}/corrections` | 追加总表更正，旧记录标记 `superseded` |
| POST | `/api/evaluations` | 求解区间、闭合检查并自动推进凭据 |
| GET | `/api/credentials/{id}` | 查询可追踪凭据、版本、付款和差额 |
| POST | `/api/credentials/{id}/payments` | 登记当前凭据付款；冻结状态拒绝 |
| POST | `/api/adjustments/{id}/settle` | 支付/退还更正差额 |
| GET | `/api/reconciliation?trailer_id=...` | 物理总量/余额/财务三方核对 |
| GET | `/api/audit?entity_type=...&entity_id=...` | 追加式审计时间线 |

### 评估请求示例

```bash
curl -s http://127.0.0.1:8080/api/evaluations \
  -H 'Content-Type: application/json' \
  -d '{
    "trailer_id": "TRL-01",
    "period_start": "2026-12-05T09:00:00+08:00",
    "period_end": "2026-12-05T12:00:00+08:00",
    "session_ids": ["SES-A1", "SES-A2", "SES-A3"],
    "available_kwh": 200,
    "residual": [0, 0]
  }'
```

不传 `available_kwh` 时，后端按能量台账计算该时间段开始前的余额：

```text
期初补能 + 时间段开始前已确认交接放电
```

评估响应包含：

- `solver.ranges`：每场全部可行整数区间；
- `solver.unique`：可自动确认的场次；
- `trailer_total.items`：每个交接区间的覆盖方式和增量；
- `sessions[*].submeter.basis`：区间如何由读数/边界/显式界交得到；
- `credentials`：本次创建或状态迁移后的凭据；
- `reconciliation`：最新三方核对；
- `evaluation_id`：可通过 `GET /api/evaluations/{id}` 复查完整快照。

## 能量承诺约束

创建或调高许可时，服务计算：

```text
当前物理余额 = 补能总量 - 所有 active 总表交接增量
当前开放许可储备 = 最新且 state=reserved 的许可之和
修订后储备 = 当前储备 - 同场旧 reserved 许可 + 新许可
```

若 `修订后储备 > 当前物理余额`，返回：

```http
409 Conflict
{"error":{"code":"negative_energy_margin","message":"... no new commitment accepted"}}
```

事务回滚，场次/许可不会部分写入。调低许可会创建新修订并把旧修订标记为 `superseded`，从而释放承诺余量；已确认场次的当前许可会标记为 `settled`。

## 应急派车（整数时隙 + 路况情景）

应急派车解决“道路是否封闭要等巡查回报，但部分拖车必须在回报前出发”的问题。它在原有计费后端之上新增一条**轮次（round）**工作流，应急电量单独记账，实际计量仍走原有补能/交接接口。

### 轮次模型与规则

- 一轮调度覆盖整数时隙 `first_slot..last_slot`，预设起止时刻，所有动作在轮内开始并结束。
- 开轮时登记：地点、单向线路及正整数拖行格数、充电点及每格充入量、入池拖车的起点与电池上限、路况揭晓时隙 `reveal_slot`，以及若干**互斥**情景，每个情景给出停用的线路。
- 拖车从已有记录中选取；入池期初余额取该车在原能量台账上的**实测余额**，必须落在 `[0, 电池上限]`，且不得持有占用能量的旧许可（`reserved` 许可）。已在其他未退池轮次中的拖车不能再次入池。
- 每车同一时隙只能拖行、充电、供电或等待：
  - 拖行只占时间；线路封闭只限制**揭晓时隙及以后出发**的行程，揭晓前已经在途的车照常到站。
  - 每个充电点每格只能给一车充电，充入后按电池上限截顶。
  - 服务订单由一辆车在场连续服务 `duration_slots` 格；开供时须备足并**一次性扣足**整单 `energy_kwh`。
- 预约（订单）给出服务地点、最早/最晚开始时隙、连续服务格数与整数电量。只有在**新旧所有预约仍能一起兑现**时才接单；路况揭晓前，所有尚可能的情景必须使用相同的揭晓前动作（公共前缀），揭晓后才允许分头安排。
- 调度员**逐格发令**：提交本格要开始的动作，空闲且未安排动作的车原地等候。每次发令都会验证这些动作在所有尚可能情景下仍能保住全部预约；揭晓时隙必须先登记实际情景，再发该格指令。已发动作固定，在途/服务中/已完成状态按时段推进。
- 最后一格完成、且调度员确认已通过原有双人交接接口登记实际计量后，拖车才能退池；全部拖车退池后轮次关闭，退池车辆才能加入下一轮或承担新的旧场次电量承诺。
- 接单、发令、揭晓与退池交错进行时，`GET /api/dispatch/rounds/{id}` 返回完整调度状态（配置、预约、已发指令、逐格时间线、各车电量/位置/忙闲与当前可行方案）。所有状态持久化，重启后按已接预约、已发指令与实际路况续办。

### 幂等与冲突

所有派书写接口都可带 `event_id`：

- 同 `event_id`、同内容重放：返回首次成功结果，不重复写库、不重复记账；
- 同 `event_id`、不同内容：返回 `409 idempotency_conflict`。

无法兑现的新预约返回 `409 reservation_infeasible`，但会保留一条 `rejected` 记录与事件，便于审计；带相同 `event_id` 重放时返回该原始拒绝结果。

### 应急派车 HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/dispatch/rounds` | 开轮：时隙窗口、揭晓时隙、地点/线路/充电点/情景/入池拖车 |
| GET | `/api/dispatch/rounds` | 列出所有轮次 |
| GET | `/api/dispatch/rounds/{id}` | 完整调度状态、时间线与当前可行方案 |
| POST | `/api/dispatch/rounds/{id}/requests` | 提交供电预约；可行才接单，返回公共前缀与分情景方案 |
| POST | `/api/dispatch/rounds/{id}/scenario` | 在揭晓时隙登记实际路况情景 |
| POST | `/api/dispatch/rounds/{id}/commands` | 逐格发令（本格开始的动作；空闲车默认等待） |
| POST | `/api/dispatch/rounds/{id}/pool/{trailer_id}/release` | 交接实际计量后单车退池 |
| GET | `/api/dispatch/events/{event_id}` | 按幂等号回查首次结果 |

### 开轮请求示例

```bash
curl -s http://127.0.0.1:8080/api/dispatch/rounds \
  -H 'Content-Type: application/json' \
  -d '{
    "id": "RND-01",
    "first_slot": 0,
    "last_slot": 5,
    "start_time": "2026-12-05T08:00:00+08:00",
    "end_time": "2026-12-05T15:00:00+08:00",
    "reveal_slot": 2,
    "locations": ["DEPOT", "EAST", "WEST"],
    "lines": [
      {"id": "L-DE", "origin": "DEPOT", "destination": "EAST", "distance_slots": 2},
      {"id": "L-DW", "origin": "DEPOT", "destination": "WEST", "distance_slots": 2}
    ],
    "chargers": [{"id": "CHG-DEPOT", "location": "DEPOT", "charge_per_slot": 3}],
    "scenarios": [
      {"id": "SCN-WEST-CLOSED", "disabled_lines": ["L-DW"]},
      {"id": "SCN-DIRECT-CLOSED", "disabled_lines": ["L-DE"]}
    ],
    "pool": [
      {"trailer_id": "TRL-01", "start_location": "DEPOT", "battery_cap": 10}
    ]
  }'
```

注意 `pool` 不传期初余额：后端按拖车在原能量台账上的实测余额取数并校验，避免应急记账与物理台账脱节。

### 预约与发令示例

```bash
# 路况未知时确认预约（所有情景可兑现才接单）
curl -s http://127.0.0.1:8080/api/dispatch/rounds/RND-01/requests \
  -H 'Content-Type: application/json' \
  -d '{
    "id": "REQ-EAST-01",
    "location": "EAST",
    "earliest_slot": 3,
    "latest_slot": 4,
    "duration_slots": 1,
    "energy_kwh": 5,
    "event_id": "EVT-REQ-EAST"
  }'

# 逐格发令：本格开始的动作；未列出的空闲车原地等候
curl -s http://127.0.0.1:8080/api/dispatch/rounds/RND-01/commands \
  -H 'Content-Type: application/json' \
  -d '{
    "slot": 0,
    "actions": [
      {"trailer_id": "TRL-01", "type": "charge", "charger_id": "CHG-DEPOT"}
    ],
    "event_id": "EVT-CMD-0"
  }'
```

预约/发令响应中的 `feasibility` 包含：

- `common_prefix`：各情景必须共享的揭晓前动作；
- `scenario_plans`：每个尚可能情景（揭晓后仅实际情景）的完整可执行方案；
- `search_limited`：各情景搜索是否触及节点上限（正常规模下为 `false`）。

## 跨站交车（独立站点 · 预置信任 · 凭据人工转送）

相邻乡镇接手电池拖车后各自继续发放供电许可、派车与记账。系统不引入任何中心服务：每个站点是独立进程、独立 SQLite 库，站点身份与对等信任通过预置的共享 HMAC 密钥建立。

### 信任与信封

- `POST /api/station/config` 配置本站 `station_id` 与签名密钥；`POST /api/station/peers` 预置对等站及其共享密钥。
- 交车单、接/拒签收回执、跨点表计片段都是**签名信封**：

  ```json
  {"envelope_type": "transfer_order", "from_station": "EAST",
   "to_station": "WEST", "alg": "HMAC-SHA256",
   "payload": { ... }, "sig": "<HMAC-SHA256(payload, shared_key)>"}
  ```

- 信封可由工作人员离线携带（U 盘/纸质凭据），通过 `POST /api/cross/inbox` 投入对站；`POST /api/cross/outbox` 取回本站待送出的信封。收件先验签、再核对收件人与信任名单，不可信或签名错误一律拒绝并留审计。
- 同一 `doc_id + envelope_type` 的收件登记唯一；同内容重投返回 `duplicate`，同号改内容（含重签篡改）返回 `409 inbound_content_conflict`，绝不覆盖首次持久结果。

### 交车单与状态机

交车单记录全局车号、转出/指定接车站、每车单调序号 `seq`、交接时刻、双方确认的现场剩余电量、总表表号与读数、两名现场见证人。

```text
转出站：  local ──开单──▶ handing_over ──收到持久接收回执──▶ away（旧段关闭）
                       │                    ▲
                       ├ 未送出可 cancel ──▶ local
                       └ 收到持久拒收回执 ──▶ rejected ──rollback──▶ returned/local
接车站：  (无车) ──投单──▶ received ──accept──▶ accepted（建车+开新段，发接收回执）
                                      └reject──▶ rejected（发拒收回执，不建车）
```

- 有未释放的应急占池或仍占电量的 `reserved` 许可时，开单被 `trailer_in_emergency_pool` / `outstanding_permit` 拒绝。
- 进入 `handing_over` 后，该车的新场次、许可修订、补能、应急入池全部被 `trailer_handing_over` 拒绝——车只能交走或留下履约，转出站不能再用它承诺新供电。
- 接车站只有在信封来自可信原经办站、签名有效、且单据含 `commitments_stopped=true` 时才能 `accept`；接车才创建（若本站尚无）该车并开启新记账段。
- **退回依据严格**：只有落库的签名拒收回执允许 `rollback`；超时、回执缺失、人工判断都不能退回，单据永久保持待定。未送出的单据可直接 `cancel`。
- 旧序号防护：每车 `seq` 单调，收到序号不高于已知最大序号且并非同单重放的信封，登记为 `stale` 且不改任何状态，因此迟到的旧交接无法把已返站的车切回旧状态。

### 分段记账

- `ledger_segments` 为每车在本站的经办段。接车即开 `inbound_accept` 新段，`opening_balance` = 交接剩余电量、`opening_meter_id/opening_reading` = 交接表位；既有库自动补一条 `legacy` 段覆盖本站最初账目。
- 新补能/放电/场次都带 `segment_id`，只计入当前段。新段可用余额 = 交接余额 + 本段补能 − 本段放电，**旧段后来的合法计量更正、结算无法改变新段可用电量**。
- 接车后沿用原车号；旧段的电量明细、场次、凭据、款项保留在原经办站，其更正与结算仍在原站办理。
- 车可再次交出或回到原站：返站接车再开新段、使用新的交接余额；原站历史段与旧账仍可经审计/核对接口查询。
- 跨过交接时刻的总表计量区间不能整段计给某一站。`POST /api/cross/handovers/{id}/meter-split` 在交接读数处把一条双人交接区间拆成左（原站段）、右两条；右条作为签名 `meter_clip` 凭据送接车站入账，其起读数必须等于交接读数（表位沿接），交接读数本身在两侧都不产生放电。

### 跨站 HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/station/config` | 配置本站身份与 HMAC 签名密钥 |
| POST | `/api/station/peers` | 预置/更新可信对等站及共享密钥 |
| GET | `/api/station/status` | 本站身份、信任名单、各车托管状态与待办（含等待方） |
| POST | `/api/cross/transfers` | 转出站开交车单（校验占池/许可/余额后进入待交接） |
| GET | `/api/cross/handovers` | 本站全部交接单（可按 `trailer_id` 过滤） |
| GET | `/api/cross/handovers/{id}` | 单据详情、状态、`waiting_on` 与签名信封 |
| POST | `/api/cross/handovers/{id}/mark-sent` | 标记单据已由工作人员送出 |
| POST | `/api/cross/handovers/{id}/cancel` | 仅未送出的单据可撤销 |
| POST | `/api/cross/handovers/{id}/rollback` | 凭持久拒收回执退回原站继续用车 |
| POST | `/api/cross/handovers/{id}/accept` | 接车站接车并开新段，生成接收回执 |
| POST | `/api/cross/handovers/{id}/reject` | 接车站拒收并生成拒收回执 |
| POST | `/api/cross/handovers/{id}/meter-split` | 拆分跨交接点的总表区间，产出右片段签名凭据 |
| POST | `/api/cross/inbox` | 工作人员/中继投入签名信封（验签、幂等、防旧） |
| GET | `/api/cross/inbox` | 收件箱及每份信封的处置结果 |
| POST | `/api/cross/outbox` | 取本站待转送信封（可按 `doc_id`） |
| GET | `/api/cross/trailers/{id}/segments` | 某车在本站的记账段、期初余额与表位 |

`GET /api/reconciliation?trailer_id=...` 在原核对基础上增加 `custody`（托管状态/当前段）、`ledger_segments` 与 `energy_balance.segment_balance_kwh`（本段可承诺余额），可直接看出本站能否接单、交车在等哪方确认、接车期初余额和表位。

### 可靠性不变量

所有跨站写操作与原计费写操作共用同一把服务锁和 `BEGIN IMMEDIATE` 事务；凭据重送、乱序、接收结果未送达、任一站重启都满足：

- 不会双站同时有权承诺（待交接/离站期间原站门禁持续生效，重启后从 SQLite 恢复）；
- 不会重复入账（收件登记与证据 `event_id` 双重幂等，表计片段按 ID 去重）；
- 旧交接无法回滚已返站车辆（单调 `seq` + `stale` 判定）；
- 转入站接车即可办本地业务与再次交车；原站即使丢失单独的接收回执，也能凭后到的有效交接凭据办理返站。

## 检修工作票（现场隔离 · 乱序回报 · 拖车接电）

停电抢修时多个班组同时在现场操作开关，调度台常常先收到后一步的回报。本子系统不依赖任何控制设备，全部在本地模拟：**可达状态枚举 + 全状态安全判定**，保证工作票有效期间检修点在任何仍可能发生的现场状态下都不带电。

### 现场模型

- 一次性登记：接点（节点）、双向固定连线、带初始分/合位置的开关、始终可用的市电源点、拖车接电口及其**专用开关（初始分闸）**。
- 连线双向、开关闭合时等同导体；带电 = 从活动电源经固定连线与闭合开关的图可达性（BFS）。
- 市电源始终可用；拖车只有在**登记为现场电源（占用）**后才能经专用开关合闸送电，未登记时专用开关禁止合闸。

### 可达世界与开票安全

回报在途时系统并不猜测“当前位置”，而是枚举与已知回报、前序规则一致的**全部可达开关位置世界**：

- 已结清（已执行/已确认不执行）指令固定；未结指令可在满足前序集合的任意顺序下执行或不执行；
- 已确认不执行的前序使其后继在物理上不可能执行，自动级联为不能执行；
- 工作票注明班组与一个或多个接点。只有在**所有当前相符位置、以及从这些位置继续执行已下达指令的任何中间状态**下，指定接点都不带电时才开票——回报仍在途也适用；
- 拒绝时返回 `409 permit_energization_possible`，`error.details.affected` 给出每个受影响接点，并附**一种会使其带电的可达状态**（各开关位置、已执行/待执行指令和一条电源→接点的完整导电路径）；
- 新指令必须保证所有仍有效工作票继续隔离；重叠工作票必须各自交回，交回一张不会关闭另一张。

### 开关指令与回报状态机

```text
pending（已下达，未回报）
  ├─ executed 回报 ──▶ executed（同时传递证明其全部前序已执行）
  └─ aborted  回报 ──▶ aborted（确认从未执行且今后不会执行；依赖它的指令级联 aborted）
```

- 指令给出目标位置和已下达的前序指令；前序未回报也可先下达，现场只有在全部前序实际执行后才能动手。
- 同一开关上一条指令未结清时，不能再下达下一条（`switch_command_outstanding`）。
- 回报按指令编号识别：原样重复不重复生效（`duplicate_noop`）；与已结清状态矛盾的回报返回 `409 report_contradiction` 且不改动状态——迟到的前序回报不能覆盖更新的状态。
- 已确定执行或已确定不能执行的指令均视为结清。

### 拖车占用门禁

将拖车登记为现场电源时，其接电专用开关必须处于**已确认分闸且无未结指令**的状态，并且：

- 只能占用本站**可承诺、无用电许可占用、未入应急池、无跨站转出**的拖车（四项分别可经接口置位模拟）；
- 车辆与接电口都不能重复占用；
- 只有专用开关恢复到同样的确认分闸位置（且无未结指令）才可解除占用；
- 从占用登记到解除期间，发放/增加用电许可、应急入池、跨站转出入口等承诺全部被拒（`trailer_occupied`）。

所有写操作在服务互斥锁 + `BEGIN IMMEDIATE` 事务内完成“校验—写状态—持久化”，互相冲突的并发提交只有一方成功；完整状态以版本化 JSON 快照存入 `app_kv_state`，**服务重启后沿用已下发指令、回报、工作票与拖车占用**。

### 检修工作票 HTTP 接口

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/api/linework/topology` | 一次性登记接点、连线、开关初始位置、市电源与接电口 |
| GET | `/api/linework/topology` | 查询已登记拓扑 |
| POST | `/api/linework/commands` | 下达开关指令（目标位置 + 前序指令编号） |
| GET | `/api/linework/commands/{id}` | 查询单条指令状态 |
| POST | `/api/linework/commands/{id}/reports` | 回报 `executed` / `aborted`（幂等、矛盾拒绝） |
| POST | `/api/linework/permits` | 签发开工票（班组 + 接点列表；不安全则 409 并附带电状态） |
| GET | `/api/linework/permits` | 全部工作票 |
| GET | `/api/linework/permits/{id}` | 单张工作票 |
| POST | `/api/linework/permits/{id}/return` | 班组交回工作票（重叠票各自交回） |
| POST | `/api/linework/trailers` | 拖车进入本站可承诺目录并绑定接电口 |
| POST | `/api/linework/trailers/{id}/occupancy` | 登记为现场电源（占用，含全部门禁） |
| POST | `/api/linework/trailers/{id}/occupancy/release` | 专用开关确认分闸后解除占用 |
| POST | `/api/linework/trailers/{id}/{committable,permit-occupied,emergency-pool,transfer-pending}` | 置位四项承诺门禁 |
| GET | `/api/linework/status` | 工作票、未结指令、各接点 certain/possible/never 带电分类 |

`GET /api/linework/status` 同时返回：`switch_positions.definite`（无未结指令的开关给出确定位置，有未结指令的标记 `unknown`）、`energization`（每个接点在全部可达世界中的 `certain` / `possible` / `never` 分类）、`reachable_world_count`、活动电源（市电 + 已占用接电口）、全部指令与工作票、拖车目录与占用记录。

### 拓扑登记示例

```bash
curl -s http://127.0.0.1:8080/api/linework/topology \
  -H 'Content-Type: application/json' \
  -d '{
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
  }'
```

### 不安全开票的拒绝响应示例

```json
{
  "error": {
    "code": "permit_energization_possible",
    "message": "node 'F1' could be energized in a reachable state; ...",
    "details": {
      "affected": [
        {
          "node": "F1",
          "positions": {"SW-GRID": "closed", "SW-F1": "closed", "SW-F2": "open", "SW-TRAILER": "open"},
          "executed_commands": ["CMD-0001", "CMD-0002"],
          "still_pending": ["CMD-0003"],
          "path": [
            {"from": "GRID", "to": "BUS1", "via": "switch", "conductor": "SW-GRID", "position": "closed"},
            {"from": "BUS1", "to": "F1", "via": "switch", "conductor": "SW-F1", "position": "closed"}
          ]
        }
      ]
    }
  }
}
```

### 可复跑演示

```bash
# 纯 curl 版本：自启服务、临时库、含重启验证（也支持 PORT=... DB=... 固定参数）
./run_demo.sh linework
# 等价于
scripts/linework_curl_demo.sh

# 带逐步中文讲解与断言的 Python 版本（同样走 HTTP）
./run_demo.sh linework-py
python3 scripts/work_permit_demo.py
```

## 单位与边界约定
- 电表读数、用量、许可、可用电量均为整数 kWh。
- `unit_price` 是合同约定的整数单价（记账单位/kWh），金额为 `quantity * unit_price`；如使用分，可把单价解释为“分/kWh”，接口不做币种换算。
- 时间使用 ISO-8601；无时区后缀按 UTC 处理，演示统一使用 `+08:00`。
- 当前求解器针对整数盒约束和单一求和/守恒区间；这与题目给出的总表、分表界、许可和可用电量约束完全匹配。
