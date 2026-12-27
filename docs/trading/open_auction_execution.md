# 集合竞价冷热解耦与 Attack Husky 毫秒级报单架构

> 2026-12-22 落地。解决 Attack Husky 在 `09:24:57–09:25:00` 三秒集合竞价申报窗口内的临界超时问题，同时保障每日全市场（5,500+ 只 A 股）集合竞价 tick 的完整归档。

## 1. 背景与根因（2026-12-22 复盘）

2026-12-22 实盘模拟运行中，Attack Husky 选出 5 只标的，仅第 1 笔（`002268.SZ`）在 `09:25:00` 前发出，第 2 笔被 `order dispatch deadline expired` 拒发，其余 3 笔 `skipped_deadline`。主要耗时集中在四个环节：

1. **冷热未分离**：策略进程兼做全市场 5,500+ 只标的的 20 万行 dict 收集与排序，在 `09:24:57` 才全量转 `DataFrame`、去重、分组聚合。
2. **重复推理与校验开销**：`09:24:57` 同步重算已在 `09:24:51` / `09:24:54` 封口的路径与 54s 特征，且 LightGBM 走 DataFrame 特征名校验。
3. **同步等结算阻塞**：每笔委托默认 `wait_settlement=True`，`bigqmt-adapter` 压住 RPC 回复等待 QMT 分配合同号（单笔 0.5–1.5 s），叠加每笔重复 `sync()`/`snapshot()` 与未预热的时钟检测，3 秒窗口内仅够发出 1 笔。
4. **部分历史污染风险**：若策略进程仅订阅候选池并写入 `state_dir/auction_history/YYYYMMDD.duckdb`，次日 `_load_prior_auction_medians` 按日期命中后会跳过全市场 CSV，导致非前日候选股缺失 20 日竞价中位数。

## 2. 总体架构：单总线、双专职进程

借助 `bigqmt-adapter` 服务端对相同全推订阅组合 `("SH", "SZ", "BJ")` 的引用计数复用（按进程 PID 隔离句柄），系统拆分为两条职责单一的消费链：

| 链路 | 服务 / 入口 | 关注范围 | 采集数据结构 | 产出职责 |
|---|---|---|---|---|
| **冷路径（全市场归档真源）** | `market-data-open-auction.service` / `scripts/record_open_auction.py` | 09:14–09:26 全市场 5,500+ 只 A 股 | `WholeQuoteAuctionCollector`（19 列列式列表 + 哨兵符号缓存） | 09:25:20 补拉终值，09:26 暂存回读校验后原子落盘 `/data3/stock_data/stk_open_auction/YYYYMM/YYYYMMDD.csv` |
| **热路径（竞价执行引擎）** | `attack-husky-auction.service` / `scripts/attack_husky_daily.py` | 09:20:00–09:24:57 盘前候选池（~1,800 只） | `StreamingAuctionCollector`（固定下标 O(1) Struct-of-Arrays 状态机） | 09:24:57 毫秒级冻结打分并异步批量报单；流式模式设置 `write_history=False`，仅输出 `picks`/`shortlist` |

### 单一真源与缓存一致性

- 流式运行模式（非 `--single-pass`）只采集盘前候选子集，绝不写入 `state_dir/auction_history/YYYYMMDD.duckdb`。
- 次日盘前 `_load_prior_auction_medians` 从 `AuctionTickRepository` 读取完整全市场 CSV 分区（`symbols=()`）并缓存至 `cache_dir/r22/auction_history/YYYYMMDD.duckdb`，旁侧写入 `.meta.json` 记录 `csv_sha256` 与 `complete=true`。若历史 CSV 被修复或旧缓存未带完整校验摘要，则自动重建，避免子集污染或脏缓存固化。

## 3. 分阶段时间线（北京时间）

| 时间 | 执行主体 | 动作 |
|---|---|---|
| `09:14:00` | `record_open_auction` | 检查交易日与幂等归档，订阅 `("SH", "SZ", "BJ")` 全推流 |
| `09:19:30` | `attack_husky_daily` | 加载 16 个买入端 LightGBM 模型；预校验当日交易所日历与候选标的 `DataKind.INSTRUMENT` 合约控制（涨跌停、价差、`IsTrading`）；订阅全推流绑定 `StreamingAuctionCollector` |
| `09:20:00–09:24:57` | `StreamingAuctionCollector` | 回调线程按固定下标原地维护 `base` / `54s` / `57s` 与 `09:20:00–09:24:51` 路径状态机 |
| `09:24:40` | `attack_husky_daily` | 预热 `broker.clock_skew(force=True, correct=True)` 与 `engine.sync()`，让 60s TTL 覆盖至 09:25（失败绝不缓存，发单仍严格拦阻） |
| `09:24:51.5` | `attack_husky_daily` | 调用 `snapshot_path_with_version()` 单锁原子获取 `path_version` 与 `path_df` |
| `09:24:54.5` | `attack_husky_daily` | 调用 `snapshot_early_with_version()` 并执行 `prepare_early_cutoff_panel()` 预完成 54s 特征与 `volume` 首次推理 |
| `09:24:57.0` | `attack_husky_daily` | 调用 `extract_freeze_bundle()` 单锁原子提取冻结快照、版本复用标志与 `securityStatus`；复用未失效的 `path_df`/`early` 完成 16 模型打分；结合预加载合约控制 0-RPC 构造 `Quote`（缺项自动回落 `live_quotes`）；经 `submit_order_batch(..., wait_settlement=False)` 批量发单 |
| `09:25:15` & `09:30:05` | `attack_husky_daily` | 两轮 `cleanup_v5_unfilled_orders(cancel_unfilled=True)` 同步回填合同号并撤清全部未成残单，避免漏入连续竞价；随后落盘 `lots.json`、`picks`/`shortlist` 与对账快照 |
| `09:25:20` & `09:26:00` | `record_open_auction` | 补拉全市场开盘终值（异常记日志并在结束前复试）；校验存在 09:24:42–09:24:57 关键窗口或 09:25 开盘终值后，暂存解析校验再原子发布标准 19 列 CSV |

## 4. 关键不变量与安全边界

以下约束均在实现与 Codex 审阅加固后固化为回归测试：

1. **流式与离线信号逐位等价**：`StreamingAuctionCollector` 对正常单调推送走 O(1) SoA 热路径；遇乱序更正或同毫秒不合法盘口覆盖时，按单票时间戳赢家表仅重算该票并推进 `path_version` / `early_version`；与离线 `AuctionCollector` 共享非负二档量检查，避免负买二零分母污染 `pressure_mean`。
2. **原子冻结防跨代混用**：`extract_freeze_bundle()` 在同一把锁内同时取出 `frozen`、`path_df`、版本一致性标志、`security_statuses` 与统计量，杜绝回调线程在多次读取之间插入新 tick 导致路径与快照错代。
3. **时钟超差失败关闭**：`ClockGuard.check()` 仅在校验通过（或 ping 不可达）时更新 `_checked_at`；任何 `ClockSkewError` 路径均清空 `_checked_at = None`，09:24:40 预热失败后绝不会在 TTL 内放行 09:24:57 报单。
4. **交易所控制不降级**：`_quotes_from_frozen()` 仅在当日交易日历已校验、目标标的具备完整 `INSTRUMENT` 元数据（`UpStopPrice` / `DownStopPrice` / `PriceTick` / `IsTrading`）且具备真实 `09:24:42–09:24:57` 交易所时间戳时生效；`tradable` 优先按全推 `securityStatus in {11, 12, 13}` 判定，不完整或停牌标的绝不绕过风控，未构造出的标的自动回落 `live_quotes`。
5. **异步批量发单与账本安全**：
   - `QmtTradingProvider.submit(..., wait_settlement=False)` 先判拒单终态（`REJECTED`/`FAILED`/`ERROR`/`CANCELED` 即使携带 `order_sys_id` 也抛错），仅对明确异步受理态（`SUBMITTED`/`ACCEPTED`/`DISPATCHED`/`PENDING`）返回空串，拒绝将泛化 `OK` 误判为已入柜台。
   - `ExecutionEngine.submit_order_batch()` 先解析已有 `client_id` 支持只读恢复重放；批前拦截重复 `client_id` 与重复 `(symbol, side)`；整批调用一次 `sync()`，未建混合基线的在线账户对账一次，[混合账户](mixed_account.md) 逐笔核对派发前快照。已确认的同证券人工冲突或保护限制只跳过该笔（`skipped_protected`）。异步受理单记 `status="sending"` 持续冻结资金且绝不重发；一旦某兄弟单超时落入 `unknown` 或出现账户级异常，立即熔断停发后续新单（标为 `skipped_unresolved`）。
   - `stream.__exit__` 退订异常被隔离记录，绝不阻断已派发委托的 09:25/09:30 撤单、成交回写与对账。
   - `cleanup_v5_unfilled_orders()` 仅在账本落盘持久化撤单声明或撤单成功后才记入 `attempted`，允许 `claim_cancel` 之前的瞬时读/轮询异常在剩余窗口内重试；`_confirmed_count()` 基于全部已派发唯一 `client_id` 的对账终态统计（含最初 `unknown` 后经 `sync()` 确认成交的订单）。

## 5. 离线基准与验证

基于 2026-12-22 真实全市场归档（196,558 行 / 5,583 只股票，盘前候选 1,804 只，16 个冻结 LightGBM 模型）离线回放实测：

- **等价性**：`frozen`、`path_df`、最终 5 只买入标的及限价与离线 `AuctionCollector` 达到 **bit-for-bit 一致（`rtol=1e-12`）**。
- **09:24:57 关键路径延迟**：
  - 流式快照提取 `extract_ms`：**0.45 ms**（全市场列式后置提取约 310 ms，旧 dict 路径 >1,500 ms）
  - 16 模型打分 `score_ms`（复用 54s 预计算 + NumPy 推理）：**55.07 ms**
  - 发单前总计：**55.51 ms**（距离 `09:25:00` 保留 ~2.94 s 给 5 笔异步非阻塞报单）

离线回归测试命令：

```bash
.venv/bin/pytest \
  tests/clock_sync_test.py \
  tests/auction_whole_quote_test.py \
  tests/attack_husky_dispatch_test.py \
  tests/attack_husky_paper_test.py \
  tests/trading_execution_test.py \
  tests/trading_lifecycle_test.py \
  tests/small_cap_live_test.py \
  tests/architecture_test.py -q
```
