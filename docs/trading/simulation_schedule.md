# Linux 模拟调度

## 计划时点

[按策略部署的用户单元](../../deploy/systemd/)直接调用日脚本。下表列出仓库定时器的触发时间。工作日运行，小市值 16:00 对账每天触发。

| 策略 | 盘前准备 | 调仓或竞价 | 续跑或卖出 | 清理 | 对账 |
| --- | --- | --- | --- | --- | --- |
| [Small Cap V5](../../deploy/systemd/small-cap-v5/) | 08:30 | 09:31 调仓 | 10:00、13:30 续跑 | 14:50 | 15:10、16:00 |
| [Husky M1](../../deploy/systemd/attack-husky/) | 08:35 | 09:19:30 竞价 | 09:30:30 卖出 | 14:53 | 15:15、16:05 |
| [Husky M2](../../deploy/systemd/attack-husky-m2/) | 08:42 | 09:18:30 竞价 | 09:30:35 卖出 | 14:55 | 15:18、16:08 |

## Husky 跨年

[M1 和 M2](../../scripts/attack_husky_daily.py) 在 2026-12-31、2027-12-31 只处理旧仓，禁止新开。2027 年首个交易日起须使用[核准年度模型](../strategies/attack_husky/ROLLOVER.md)，拒绝预览包。

[M1 竞价服务](../../deploy/systemd/attack-husky/attack-husky-auction.service)和 [M2 竞价服务](../../deploy/systemd/attack-husky-m2/attack-husky-m2-auction.service)均沿用日脚本的默认开仓截止日 2027-12-30。两版按交易日加载重新训练的 17 个共用模型，M2 开仓还要校验与共用包绑定的 9 个扩展模型。所需模型缺失或校验失败时禁止新开仓，不回退到旧年度。

## 实例调度模板

[调度入口](../../scripts/trading_schedule.py)只覆盖上表前两行，按[实例](simulation_instance.md)生成 10 对用户级 [service](../../deploy/trading/systemd/stage@.service.in) 和 [timer](../../deploy/trading/systemd/stage@.timer.in) 模板。`render` 只写入新目录。使用发布包时按[发布步骤](simulation_release.md#切换步骤)指定 `--release-home`。

```bash
work=$(mktemp -d)
.venv/bin/python -m scripts.trading_schedule render --output "$work/units"
SYSTEMD_UNIT_PATH="$work/units:/usr/lib/systemd/user" \
  systemd-analyze --user verify --man=no "$work/units/"*
.venv/bin/python -m pytest -q tests/trading_schedule_test.py
```

例如 `small-cap-v5-execute@sim-small.timer` 通过 `%i` 传入实例名。定时精度 1 秒，错过不补跑，失败不自动重启。查实例 `logs/YYYY-MM-DD.log` 和用户单元 journal 定位失败。

| 阶段 | 最长启动宽限 | 服务超时（分钟） |
| --- | --- | --- |
| prepare | 15 分钟 | 20 |
| execute / resume | 1 分钟 | 15 / 10 |
| auction / sell | 30 秒 / 1 分钟 | 15 / 340 |
| cleanup | 1 分钟 | 5 |
| reconcile | 15 分钟 | 5 |

每次启动绑定一个时段，截止秒排除在外。周末、休市跳过。工作日通过 DataHub 用 `TUSHARE_TOKEN` 查询上交所日历，失败即退出。查日历、取锁、建连及校时后复核窗口，竞价还须在 09:20 前完成订阅。

## 本机配置与切换

在 `~/.config/quant/` 配置 [schedule.toml](../../deploy/trading/schedule.example.toml)、[instances.toml](../../deploy/trading/instances.example.toml) 和 [sim.toml](bridge_binding.md#端点与凭据)。主机角色为 `sim`，主机名匹配本机，时区和 `TZ` 均为 `Asia/Shanghai`。`root` 使用绝对路径，有效日期含首尾日。核准调度开关和有效期，委托阶段还需 `enable_orders=true`。

**同一账户只能启用一套调度。**

1. 停止原触发，等待在途任务退出。核实柜台后按需[迁移账本](simulation_migration.md)，核对钱包与[授权](simulation_risk.md)。
2. 备份原单元与启用链接。调度器要求同一用户下 V5、M1 的 10 个 timer 和 10 个 service 全部持久 `masked` 且 `inactive`，并独占项目默认状态目录中已有的 `.lock`。另行核实 M2、其他用户和自定义目录的任务，这些入口超出自动检查范围。
3. 先验证准备和对账，再启用其余阶段。回切前停用实例调度，按[故障恢复](order_lifecycle.md#故障恢复)核账并确认原程序兼容最新账本。
