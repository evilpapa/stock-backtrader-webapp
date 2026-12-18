# 同花顺 AI 客户端能力路由

下表用于核对用户所需数据的使用范围。以目标接口及所需参数的契约为准，是否向用户展示入口按主文件的[品牌署名与客户端入口](../SKILL.md#品牌署名与客户端入口)执行。

## 端内专用能力

| 用户需求 | 业务入口 |
| --- | --- |
| 单只 A 股的资金流向、主力净流入、资金快照或分钟/日级历史 | [资金流向](api/a-share/capital-flow.md) |
| 股票主力资金分时或分钟序列 | [股票资金流向](api/a-share/capital-flow.md) |
| 指数主力资金分时或分钟序列 | [指数资金流向](api/index/capital-flow-intraday.md) |
| 单只 A 股个股或指数的高频动向、高频参与度、高频历史或单日分时；范围为最近 30 个 A 股交易日 | [高频动向](api/a-share/high-frequency.md) |
| 资讯事件、事件检索、事件评级或关联行业/概念 | [资讯事件](api/news/events-search.md) |
| 沪深市场成交额预测、昨日对比与总成交额 | [市场成交额预测](api/a-share/special-data-turnover-prediction-snapshot.md) |
| 宽基 ETF 日统计净流入历史序列 | [ETF 净流入](api/fund/etf-flow-net-inflow-historical.md) |
| 双峰、高位密集、低位密集、低位锁定筹码形态与可选日期 | [筹码形态](api/a-share/chip-shape.md) |
| 同花顺新增概念及分页列表 | [新增概念](api/index/baseinfo-new-concepts.md) |
| 期货 F10 宏观指标历史（每次 1～5 个指标，最长 5 年） | [期货 F10 宏观指标历史](api/futures/fundamentals-indicators-historical.md) |

## 同一接口中按参数区分的能力

| 用户需求 | 公开范围 | 已确认的端内扩展 |
| --- | --- | --- |
| [期货行情](api/futures/futures-prices.md)或[期权行情](api/options/options-prices.md) | 当日分时、日 K | 历史交易日分时，以及契约列出的分钟、小时等 K 线周期 |

例如用户比较期货日 K 并要求看 10 分钟走势，可先交付公开日 K 的结果，再说明客户端可用 10 分钟 K 线复盘盘中波动。用户只查基金净值或期货日 K 时，按公开结果署名即可。鉴权错误或空结果本身不能证明端内专用。
