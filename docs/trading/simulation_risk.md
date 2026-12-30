# 模拟账户授权与停发

[控制命令](../../scripts/trading_risk.py)管理[已登记实例](simulation_instance.md)的本机账本，直接运行的日脚本和人工柜台操作在其控制范围之外。

## 授权安装

1. 按[私有配置要求](bridge_binding.md#端点与凭据)填写[授权文件](../../deploy/trading/risk.example.toml)。样例默认关闭全部权限。核定账户别名、递增整数 `version` 和带时区的有效期，含起点、排除终点。
2. 列出每个实例的 ID、策略 ID、发布版本和预算。`install` 整份替换授权，遗漏的实例停发。仅编辑文件不会生效。
3. [风控](../../src/trading/risk.py)逐笔核对交易日、绑定、限额与账户和实例两层权限。任一层缺失、过期、数据不足或存储异常即拒绝派发，查询和对账仍可用。

## 运行控制

省略 `--instance` 时操作整个账户，指定时只改对应实例。两层取更严格的限制，跨日、重启和换授权均保留。停发与预留按同一 SQLite 写事务序列提交。**停发前已预留的订单仍可能发出，已有挂单仍可能成交。** 停发本身不执行撤单或清仓。

| 状态 | 新委托及续跑 | 撤单所需两层权限 |
| --- | --- | --- |
| `normal` | 在授权和限额内买卖 | `cancel` |
| `sell_only` | 只卖策略自有份额 | `cancel` |
| `paused` | 停止买卖 | `cancel` 和 `cancel_when_stopped` |
| `emergency_stop` | 立即停发，无须等待在途柜台调用 | 同 `paused` |

切换后用 `status` 检查最近同步的 `pending_buys` 和 `manual_buys`，按[订单恢复规则](order_lifecycle.md)核对柜台。清理阶段单独运行。

```bash
risk=(.venv/bin/python -m scripts.trading_risk --root /tmp/quant-drill --account-alias paper-main)
"${risk[@]}" status
"${risk[@]}" emergency_stop --operator drill --reason '模拟失联'
"${risk[@]}" status
```

除急停外，每次修改前都要从 `status` 读取最新 `revision` 并赋给 `REV`。它与授权文件的 `version` 独立。以下三条命令分别演示不同操作。

```bash
"${risk[@]}" install --policy "$HOME/.config/quant/risk.toml" --revision "${REV:?}" --operator drill --reason '模拟限额复核'
"${risk[@]}" sell_only --instance sim-husky --revision "${REV:?}" --operator drill --reason '停止新增买入'
"${risk[@]}" paused --instance sim-small --revision "${REV:?}" --operator drill --reason '核实持仓'
```

恢复时先核实异常原因已消除、未决单和成交已对齐、当日计划仍有效、时窗和授权尚有效。再用 `normal` 配合同一作用范围、最新修订号、操作人及原因解除对应限制。账户恢复不会清除实例限制。

## 限额与留痕

| 检查 | 口径 |
| --- | --- |
| max_order_yuan、max_daily_yuan | 买卖双向按限价乘股数累计策略申报额。已预留、已撤、被拒或结果未知的记录均不退回额度，跨策略合计另受账户限制 |
| orders_per_minute、cancels_per_minute | 分别统计过去 60 秒已预留的申报与撤单次数，重试同一身份和预检不重复计数 |
| min_cash_yuan | 买入后保留的可用现金，扣除手续费和在途预留，冻结抵扣见[派发检查](order_lifecycle.md#检查与派发) |
| max_symbol_yuan、max_exposure_yuan | 按持仓市值加未决买单和拟买金额，检查拟买证券及总敞口。账户包含人工持仓、已确认人工挂单及未分配持仓。市值缺失时用柜台有效单价估值，无法估值就拒绝买入 |
| max_loss_yuan、max_drawdown | 买入前用现金加持仓市值减本次预计费用计算权益。相对 reference_equity_yuan 的损失或相对 peak_equity_yuan 的回撤比例达到限制即停买。两个基准均由操作人核定，资金变动或峰值更新需重新核对和安装，不自动滚动 |

`risk_events` 记录控制操作人、原因和风控拒绝的实例、意图、层级、规则、版本及结果。`status` 返回最近 20 条。受限操作人入口见[受控管理](trading_monitor.md#受控管理)。
