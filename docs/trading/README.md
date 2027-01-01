# 交易文档

本文档目录覆盖本仓库的交易架构、账户与委托生命周期、Linux 模拟盘运维、Acer 影子节点和监控对账规范。

## 通用约定

- 文中时刻统一为北京时间（`Asia/Shanghai`）。
- 行情和交易默认使用模拟数据验证。真实数据联调和真实账户操作须事先取得授权。
- 所有写入遵循本地账本优先原则，委托状态以券商终态与逐笔成交对齐为准。

## 按任务查阅

| 任务 | 文档入口 |
| --- | --- |
| 了解执行主机分工、数据流和自治边界 | [交易架构](architecture.md) |
| 生成策略目标、离线回放或执行通用 QMT 命令 | [策略目标与执行命令](strategies.md) |
| 核对账户锁、委托状态、撤单和故障恢复规则 | [订单状态与恢复](order_lifecycle.md) |
| 管理混合账户基线、资金划拨、归属和同股保护 | [混合账户建账、归属与净值](mixed_account.md) |
| 了解全市场集合竞价归档和 Husky 流式竞价时序 | [Linux 集合竞价归档与执行](open_auction_execution.md) |
| 配置模拟桥接、注册实例钱包或迁移旧账本 | [Linux 模拟环境部署与迁移](simulation_setup.md) |
| 管理模拟调度、授权停发、限额风控和版本发布 | [Linux 模拟日常运维与发布](simulation_operations.md) |
| 运维 Acer Windows 影子节点和输入切换 | [Acer 影子节点运行手册](acer_node.md) |
| 查看交易监控、独立告警和受控管理入口 | [交易监控与告警](trading_monitor.md) |
| 运行同版本日对照、候选日报和稳定账本导出 | [同版本日对照与候选日报](daily_comparison.md) |

## 目录结构

| 路径 | 类型 | 职责 |
| --- | --- | --- |
| `architecture.md` | 架构说明 | Linux、Dell、Acer 三机职责、数据流拓扑、策略对照与 Acer 独立换日契约 |
| `order_lifecycle.md` | 参考规范 | 账户执行锁、预留与派发、批量委托、撤单及未决故障恢复 |
| `mixed_account.md` | 参考与操作 | 混合账户建账顺序、划拨与权益调整、对账净值、订单归属及同股混持保护 |
| `open_auction_execution.md` | 参考规范 | 09:14 至 09:26 全市场竞价录制与 Husky 两版流式竞价报单时序 |
| `strategies.md` | 操作与参考 | `TargetPortfolio` 目标文件契约、Backtrader 示例及 `intraday_execution` 命令 |
| `simulation_setup.md` | 操作与参考 | 模拟 QMT 桥接绑定、实例钱包与阶段权限、旧账本离线迁移与备份恢复 |
| `simulation_operations.md` | 运维手册 | Linux 模拟调度与切换、授权安装与停发控制、限额审计、程序和快照发布回退 |
| `acer_node.md` | 运维手册 | Acer 影子节点启停复核、时钟校验、每日日程、输入切换与部署回退 |
| `trading_monitor.md` | 运维手册 | Acer 心跳回传、账本摘要采集接收、Web 监控来源、独立告警与受控管理 |
| `daily_comparison.md` | 参考与操作 | 稳定模拟与影子实例同版本对照、候选日报、缺口归因及账本导出 |
| `examples/d17/` | 回归样例 | `trading_compare` 的合成输入和对照报告基线，由 `tests/trading_comparison_test.py` 回归校验 |
