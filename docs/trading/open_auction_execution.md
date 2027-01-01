# Linux 集合竞价归档与执行

## 全市场归档

[录制进程](../../scripts/record_open_auction.py)于 09:14 订阅沪深京全推，09:25:20 补拉开盘终值，09:26 校验并原子发布 `/data3/stock_data/stk_open_auction/YYYYMM/YYYYMMDD.csv`。缺少 09:24:42–09:24:57 关键窗口且无开盘终值，或补拉失败且终值缺失时拒绝发布。

[盘前准备](../../src/utils/attack_husky_live.py)从完整 CSV 分区构建 20 日竞价中位数，缓存到 `cache_dir/r22/auction_history/YYYYMMDD.duckdb`。依据旁侧 `.meta.json` 的 `complete` 与 `csv_sha256` 识别残缺或已修复的分区，校验失败重建。策略进程不写全市场竞价归档。

## Husky 竞价时序

[M1、M2 分别按定时器启动](simulation_operations.md#计划时点)。[策略进程](../../scripts/attack_husky_daily.py)和独立纸面模拟只订阅沪深全推。旧盘前文件中的北交所股票不参与新开仓或合约预载。M1 采集主池，M2 还采集触板替补和沪深市场广度。两版均预热 16 个共用买入模型，M2 另加载 9 个扩展模型。以下时序适用于流式竞价。

| 时间 | 动作 |
| --- | --- |
| 09:20 起 | [StreamingAuctionCollector](../../src/utils/auction_whole_quote.py)按证券维护路径与截面。乱序更正仅重算受影响证券并更新版本 |
| 09:24:40 | 预热时钟检查和账本同步。校时超差使缓存失效 |
| 09:24:51.5 | 同锁读取路径版本与截至 51 秒的路径特征 |
| 09:24:54.5 | 预计算 54 秒截面特征与 `volume` 推理 |
| 09:24:57 至 09:25 前 | `extract_freeze_bundle()` 同锁冻结行情、路径、交易状态和版本。复用有效预计算，完成打分并[批量派发](order_lifecycle.md#批量委托)。超时跳过余单 |
| 09:25:15、09:30:05 | 分两轮同步合同及成交，按[撤单规则](order_lifecycle.md#撤单)清理残单，随后保存 `lots.json`、候选与对账结果。退订失败单独记录 |

从冻结行情构造 `Quote` 需有关键窗口内的真实交易所时间戳及完整合约字段 `UpStopPrice`、`DownStopPrice`、`PriceTick`、`IsTrading`。全推 `securityStatus` 为 11、12、13 时视为可交易。缺项回查 `live_quotes`，仍需通过交易状态检查。

## 离线验证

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
