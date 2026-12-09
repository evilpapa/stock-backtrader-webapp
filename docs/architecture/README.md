# 架构治理

依赖边界由 [架构测试](../../tests/architecture_test.py) 验证。策略身份、行情请求、回测评价和交易目标分别由源码里的 `StrategyDefinition`、`DataRequest`、`BacktestEvaluation` 和 `TargetPortfolio` 定义。

- [兼容性和数据决策](decisions.md)
- [待裁决事项](backlog.md)
