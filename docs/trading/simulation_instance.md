# 模拟实例与钱包

[trading_instance](../../scripts/trading_instance.py) 每次运行[清单](../../deploy/trading/instances.example.toml)中一个模拟实例的一个阶段，按本机上海日期选取输入。账户、资金、版本和目录由绑定决定。接入定时任务前先核对[调度互斥](simulation_schedule.md#本机配置与切换)。

## 配置和目录

使用[私有桥接配置](bridge_binding.md#端点与凭据)查询本地状态。新目录返回 `registered=false`。

```bash
.venv/bin/python -m scripts.trading_instance status \
  --manifest deploy/trading/instances.example.toml --instance sim-small \
  --private "$HOME/.config/quant/sim.toml" --root "$HOME/quant-sandbox"
```

运行用户独占 `<root>/sim/<account_alias>/`。`portfolios.sqlite` 保存各策略钱包，`instances/<instance_id>/` 存放状态、锁、快照和净值。影子输入使用 `shadow/<instance_id>/`。

首次手工 `prepare` 在账户目录锁内登记钱包，`bindings.json`（0600）保存账户、端点、实例、版本和预算。盘前处理失败可按原参数重跑。定时入口要求已有钱包。遇到账本来源不明、旧状态或绑定冲突，先[核验迁移](simulation_migration.md)，禁止删除绑定重建钱包。

## 阶段与权限

| 模式 | 阶段 | 输入与结果 |
| --- | --- | --- |
| `observe` | status、holdings | 只读查询物理账户现金与持仓 |
| `shadow` | status、holdings、plan | 查看隔离目录或物理持仓。预览以空仓和独立预算起算，须备好本实例当日目标或评分文件 |
| `auto` | status、holdings、plan | 从已登记钱包读取状态，持仓查询另列策略外持仓。小市值按 `targets_YYYYMMDD.csv` 和新鲜行情测算股数，Husky 按 `picks_YYYYMMDD.csv`、半仓预算和整手规则计算 |
| `stable + auto` | prepare、reconcile | 生成盘前输入或按[发布模式](simulation_release.md)核验快照。对账同步回报并归档净值 |
| Small Cap V5 | execute、resume | 首次执行 600 秒。续跑 300 秒，须有当日调仓批次，沿用原目标股数和委托身份 |
| Husky M1 | auction、sell | [竞价](open_auction_execution.md)只买，卖出阶段只卖 |
| 两个策略 | cleanup | 清理本策略挂单，小市值 180 秒，M1 120 秒 |

最后三行仅限 `stable + auto`，必须显式传入 `--enable-orders`，同时通过[桥接写权限](bridge_binding.md#模拟委托)和[账户与实例授权](simulation_risk.md)。其余阶段拒绝该参数。只卖使用运行控制，清单中的 `disabled` 和静态 `sell_only` 均无法启动。

查询与预览输出到标准输出。活动账本通过 SQLite 只读事务读取已提交的 WAL。关闭的账本在无 WAL 时以不可变方式读取，期间发生变化则拒绝结果。
