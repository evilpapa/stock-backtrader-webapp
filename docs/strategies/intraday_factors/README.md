# 广发高频价量因子研究

来源：广发多因子系列第 41 篇《高频价量数据的因子化方法》（2021-07-12）。本地流程覆盖 39 个分钟因子和 7 个集合竞价因子。竞价路径幅度、分钟末语义及公司行为代理仍存在口径差异。

2026-11-30 归档的最近周信号日是 11 月 27 日，执行日是 11 月 30 日，共 43 个目标。最新产物包括 [回测指标](../../../examples/intraday_factors/refresh_20261130/backtest/metrics.json)、[选股名单](../../../examples/intraday_factors/refresh_20261130/backtest/latest_selection.csv) 和 [审计结果](../../../examples/intraday_factors/refresh_20261130/audit.json)（详细刷新记录见 [refresh_20261130.md](refresh_20261130.md)）。

中证 500 月度权重快照滞后 31 天只是可见日期的近似。分钟数据按 09:31–11:30 和 13:01–15:00 的分钟末标签处理，包含 15:00 收盘竞价。排名收益使用下一交易周期的开盘代理，以前收折算公司行为。研究组合允许连续股数，早期整手模拟见 [执行记录](../../archive/strategies/intraday_factors/execution_20261116.md)。

```bash
uv run python scripts/refresh_intraday_factors.py --help
uv run python -m examples.intraday_all_factor_backtest --help
uv run python scripts/audit_intraday_refresh.py --help
```

## 2026-11-10 价格口径抽样核对

用 qmt-parser 直接解析挂载的 QMT `SZ/60`、`SH/60` 原始分钟文件（未执行复权），与本地 Parquet 对照。选取 `000001.SZ`、`000002.SZ`、`600000.SH`、`600036.SH`、`300274.SZ`、`600519.SH`，分别对照 2026-01-05 和 2026-10-30。每个证券日均有 240 个 09:31–15:00 同标签匹配点，本地/QMT 分钟收盘价比值中位数均为 1，所有匹配点差异均不超过 1%；逐分钟完全相等的比例在 22.08%–100% 之间，不能认为两个来源逐笔聚合或标签完全相同。12 个证券日的本地 09:30 开盘和 15:00 收盘均等于已有不复权日线开收盘，全天分钟成交量及成交额合计也与该日线基本一致（股、元口径）。

历史覆盖另取 2020–2025 每年首个交易日、相同六只股票；36 个证券日的本地首条开盘与末条收盘均与已有不复权日线一致。

2026 年 600036.SH 日线 01-16、07-10 前收与上日收盘有约 2.5%、2.7% 的断点，上述 01-05 和 10-30 样本跨越断点，两日与原始价格仍一致。

这些抽样支持本地价格采用不复权口径，但不能证明全部日期、股票及异常公司行为均一致，也不能验证精确分钟边界；不得以此将时间标签视为已确认。

明细在 `examples/intraday_factors/price_adjustment_check_20261110/`：`summary.csv` 汇总两来源对照，`minute_comparison.parquet` 保存逐分钟匹配结果，`historical_daily_comparison.csv` 保存历史日线对照。历史日线取既有缓存，未下载 Tushare 行情；两份行情也可能存在共同上游，不能视为完全独立的数据验证。
