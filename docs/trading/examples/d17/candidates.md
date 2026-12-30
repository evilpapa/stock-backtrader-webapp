> [候选合成输入](candidate.json) · [复现日报](../../daily_comparison.md#复现样例)

# 候选独立日报 · small_cap_v5_blend50（2026-12-23）

> 本报告为候选版独立日报，仅记录候选实例自身表现，不混入稳定对照。缺失项以 `—` 表示。

## 候选实例信息

| 字段 | 候选模拟（candidate） |
| --- | --- |
| 实例 ID | `candidate-small` |
| 发布版本 | `small-next-example` |
| 模型 SHA256 | `dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd` |
| 参数 SHA256 | `bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb` |
| 数据时点 | `2026-12-23T08:10:00+08:00` |
| 预算（元） | 1,000,000.00 |

## 候选信号、排序与目标权重

共 1 只标的。权重单位为 `%`。

| 标的 | 排序 | 信号 | 目标权重（%） |
| --- | --- | --- |
| 000001.SZ | 1 | 买入 | 2.00% |

## 执行与净值指标

| 指标 | 候选值 | 单位 | 方向说明 |
| --- | --- | --- | --- |
| 参考委托 (`ordered_bps`) | 200.00 | bps（占预算） | 越大表示委托占比越高 |
| 实际成交 (`filled_bps`) | 200.00 | bps（占预算） | 越大表示成交占比越高 |
| 成交率 (`fill_rate`) | 100.00% | % | 越高越好（0%～100%） |
| 执行延迟 (`latency_ms`) | — | ms | 越低越好 |
| 执行滑点 (`slippage_bps`) | +10.00 | bps（占参考成交额） | 正为不利，负为有利（越低越好） |
| 交易费用 (`fees_bps`) | 0.10 | bps（占预算） | 正为成本（越低越好） |
| 单位净值 (`nav`) | 1.0020 | 单位净值 | 按权益与份额计算 |
| 当日收益 (`return_bps`) | — | bps | 正为盈利，负为亏损（越高越好） |

## 偏差归因分解

| 偏差项 | 候选值 | 单位 | 方向说明 |
| --- | --- | --- | --- |
| 整手取整差额 (`rounding_bps`) | 0.00 | bps（占预算） | 正为下取整，负为上取整 |
| 人工保护拦截 (`protected_bps`) | 0.00 | bps（占预算） | 为保护人工持仓而扣减 |
| 其他未委托缺口 (`other_gap_bps`) | 0.00 | bps（占预算） | 正为未委托，负值需核对重报 |
| 已委托未成交 (`unfilled_bps`) | 0.00 | bps（占预算） | 含已撤未成和拒单 |

## 数据来源与执行明细

### candidate-small · 独立纸盘

决策数据 SHA-256 `cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc`

上个交易日 2026-12-22，单位净值 —。

| 证券 | 方向 | 参考价 | 未取整股数 | 取整后 | 人工保护扣减 | 委托 | 成交 | 均价 | 费用（元） | 延迟（ms） |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 000001.SZ | 买 | 10 | 2,000 | 2,000 | 0 | 2,000 | 2,000 | 10.01 | 10 | — |
