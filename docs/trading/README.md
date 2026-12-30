# 交易计划与回放

```bash
uv run python -m examples.strategy_execution list
uv run python -m examples.strategy_execution generate --help
uv run python -m examples.intraday_execution backtest --help
uv run python -m examples.intraday_execution paper --help
```

`backtest` 使用本地行情逐日回放。`paper` 用独立本地钱包模拟目标文件中的最后一次调仓。两者通过 `PaperBroker` 记账。研究份额以连续值计算，执行回放按整数股，比较结果时需保留这个差异。

`plan` 读取 QMT 当日行情、账户与合约，生成计划股数并可建立本地钱包。真实写入通过 `execute` 和 `cancel`，需要明确的账户与用户授权、客户端开关和服务端权限。一个物理账户的各策略共用交易账本，各自持仓归属及预算通过账本管理。原有手工持仓须另行核对归属。

同一调仓先等卖出确认再推进买入。观察期后仍未知的订单保留冻结，恢复使用同一委托身份。已受理、全成、部分成交及撤单结果的含义见 [订单状态与恢复](order_lifecycle.md)。

- [交易架构 v1 · Linux 集中模拟，Acer 多日自治](arch_01.md) · Linux 集中模拟、Dell 桥接、Acer 本地决策与离线回传。
- [Acer 自治节点运行手册](windows_autonomous.md) · M1 影子日程、输入切换、断点补传、监控、停发和恢复。
- [模拟实例入口](simulation_instance.md) · [模拟调度](simulation_schedule.md) · [离线迁移与恢复](simulation_migration.md) · [桥接身份与绑定](bridge_binding.md)
- [模拟程序发布、每日快照与回滚](simulation_release.md)
- [只读交易监控、独立告警与停发](trading_monitor.md)
- [同版本日对照与候选独立日报](daily_comparison.md) · [稳定对照样例](examples/d17/comparison.md) · [候选样例](examples/d17/candidates.md)
- [模拟账户授权与停发](simulation_risk.md)
- [混合账户建账、划拨与净值核算](mixed_account.md)
- [策略目标输入](strategies.md)
- [集合竞价冷热解耦与低延迟报单](open_auction_execution.md)
- [46 因子历史回放](../strategies/intraday_factors/execution_20261116.md)
