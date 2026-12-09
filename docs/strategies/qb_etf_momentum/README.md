# QB ETF 短周期动量的迁移边界

原版 NHNL 门控依赖全市场运行时数据。现有 Backtrader 行情只覆盖传入标的，因此该门控没有移植。涉及 NHNL 的原版业绩与当前结果口径不同。

配置和行为分别见 [页面参数](../../../src/config/strategy.yaml) 与 [策略实现](../../../src/strategy/qb_etf_momentum.py)。
