# 交易文档

文中时刻均为北京时间。行情与交易验证使用模拟数据，真实数据联调和真实账户操作须事先取得授权。

| 任务 | 入口 |
| --- | --- |
| 确认执行主机与数据流 | [交易架构](arch_01.md) |
| 生成目标并回放 | [策略目标与执行命令](strategies.md) · [46 因子回放](../archive/strategies/intraday_factors/execution_20261116.md) |
| 查看 Linux 任务 | [模拟日程与调度切换](simulation_schedule.md) · [集合竞价](open_auction_execution.md) |
| 维护 Acer 影子节点 | [启停、复核与输入切换](windows_autonomous.md) |
| 配置模拟实例 | [实例与钱包](simulation_instance.md) · [桥接绑定](bridge_binding.md) · [旧账本迁移](simulation_migration.md) |
| 管理模拟运行权限与版本 | [授权与停发](simulation_risk.md) · [程序发布与回退](simulation_release.md) |
| 核对账户 | [订单状态与恢复](order_lifecycle.md) · [混合账户与净值](mixed_account.md) |
| 观察运行结果 | [监控与告警](trading_monitor.md) · [同版本对照与候选日报](daily_comparison.md) |
