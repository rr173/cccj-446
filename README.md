# 共享电池拖车 · 场次计费凭据后端

一个仅使用 Python 标准库的本地 HTTP 后端，用于把共享电池拖车在多个乡镇活动之间的实际供电证据，推导为**可追踪、可更正、可差额恢复**的场次计费凭据。

## 交付内容

```text
battery_billing/
  solver.py      # 整数可行域与每场用量区间投影
  analysis.py    # 分表有界增量、丢失/回滚、总表交接与换表分析
  storage.py     # SQLite 表结构、追加式证据与事务
  service.py     # 领域服务、并发串行化、凭据生命周期、三方核对
  server.py      # stdlib HTTP/JSON 接口
  timeutil.py    # ISO-8601 时间处理
scripts/
  timeline_demo.py  # 小型时间线：启动本地 HTTP 服务并复现完整业务
tests/
  test_billing.py   # 求解器、生命周期、负余量、并发 HTTP 写入测试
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

当前包含 8 个测试，覆盖：

- 单场唯一、其余未知时先确认；
- 可用电量收紧求和约束；
- 总表/分表冲突时不可行；
- 未分配余量；
- 负余量拒绝新承诺、调低许可后释放容量；
- 已付款凭据更正后 `pending_review`，新证据后按差额恢复；
- 空证据不得生成零用量凭据；
- 10 条分表记录与 3 次许可修订并发到达不丢失。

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

## 单位与边界约定

- 电表读数、用量、许可、可用电量均为整数 kWh。
- `unit_price` 是合同约定的整数单价（记账单位/kWh），金额为 `quantity * unit_price`；如使用分，可把单价解释为“分/kWh”，接口不做币种换算。
- 时间使用 ISO-8601；无时区后缀按 UTC 处理，演示统一使用 `+08:00`。
- 当前求解器针对整数盒约束和单一求和/守恒区间；这与题目给出的总表、分表界、许可和可用电量约束完全匹配。
