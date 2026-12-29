# D08 · 模拟实例入口

[实施计划](live_sim_plan.md) · [配置样例](../../deploy/trading/instances.example.toml) · [桥接端契约](bridge_binding.md)

`python -m scripts.trading_instance` 每次运行一个实例的一个阶段。仅接受模拟环境。现有 systemd 服务仍调用原脚本，未切换到新入口。**同一账户不能并行运行新旧调度。** 旧账本和状态须先完成 [D09 迁移](simulation_migration.md)及 [D10 调度互斥演练](simulation_schedule.md)。

已导入 [D15 发布包](simulation_release.md) 的账户必须从本地生效程序及对应 Python 环境运行。此时 prepare 核验每日快照，执行和续跑直接使用已发布的只读输入，不再在本地重新生成。下表的首次准备流程用于尚未发布的模拟目录。

## 支持范围

| 模式 | 阶段 | 数据和权限 |
| --- | --- | --- |
| stable + auto | prepare | 首次登记实例、初始化独立钱包，复用原盘前流程。共享日频基础数据和冻结模型目录，交易计划写在实例目录 |
| stable + auto，Small Cap | execute、resume | 仅使用当日目标。首次执行窗口 600 秒。续跑窗口 300 秒，必须存在当日调仓批次，沿用原目标股数和委托身份 |
| stable + auto，Attack Husky | auction、sell | 固定 milestone-1，竞价仅买，卖出阶段仅卖。保留原 2026 模型年份和 2026-12-31 新开仓截止日期，未开放跨年自动延期 |
| stable + auto | cleanup、reconcile | 清理仅撤本策略未决单，小市值 180 秒、Husky 120 秒。对账同步回报并写本地净值，桥接只读 |
| auto | status、holdings、plan | 从已登记钱包读取状态。持仓查询额外列出账户持仓与策略外持仓。计划只输出预览 |
| observe | status、holdings | 通过只读桥接查看物理账户现金和持仓，不打开策略账本 |
| shadow | status、holdings、plan | 查看隔离状态目录或物理持仓。计划以独立预算和空仓为起点，不借用稳定实例的计划或钱包 |

- 只有 execute、resume、auction、sell、cleanup 接受且要求显式传入 `--enable-orders`。清单必须为 stable + auto，桥接必须为模拟主机并明确允许委托。新方法与服务端拦截规则见[桥接契约](bridge_binding.md)。
- 所有正式实例、未知策略、disabled、静态 sell_only 和未实现的阶段组合均拒绝。只卖通过 [D14 运行控制](simulation_risk.md)对已登记的 auto 实例设置。新单与清理还必须有独立有效的账户及实例授权。命令行不允许覆盖账户、资金、日期、日历、模型版本、账本或状态目录。使用上海时区当日日期。
- 查询与预览只写标准输出，不运行旧脚本的同步、文件锁、日志或报告归档。已关闭的账本仅在没有 WAL 时用只读不可变方式读取，若查询期间账本变化则拒绝结果。活动账本通过 SQLite 只读事务读取已提交的 WAL 数据。
- 影子预览需要预先放好当日输入。小市值从本实例的 `targets_YYYYMMDD.csv` 读取权重，用同一桥接的新鲜行情测算目标股数。Husky 从 `picks_YYYYMMDD.csv` 读取已评分候选，复用半仓预算和整手计算。缺失输入报错。此阶段不生成影子选股输入，不模拟持续成交。
- 旧脚本的行情日历与盘前基础数据依赖仍保留。手工入口不走旧脚本的服务日志和桌面通知封装。D10 定时入口单独记录实例日志，阶段退出码沿用原脚本。当前只验证了替身数据，未连接任何终端。

## 配置和目录

私有 TOML 必须为当前用户所有的普通文件，建议权限 0600，不接受软链接。按[端点与凭据](bridge_binding.md)填写顶层字段，使用实际模拟环境独立提供的值。下例为无效凭据，仅供核对格式。

```toml
environment = "sim"
account_alias = "paper-main"
qmt_host = "192.168.0.100"
channel = "sim-vk"
valkey_port = 6379
valkey_db = 5
account_id = "fake-sim"
username = "mock-user"
password = "dummy-credential"
```

以下示例只查询本地 auto 实例状态。使用未登记的新目录时返回 registered 为 false，不会创建目录。不要把私有文件放进仓库。

```bash
.venv/bin/python -m scripts.trading_instance status \
  --manifest deploy/trading/instances.example.toml --instance sim-small \
  --private "$HOME/.config/quant/sim.toml" --root "$HOME/quant-sandbox"
```

数据根目录由运行用户独占。模拟账户目录为 `<root>/sim/<account_alias>/`。同一账户的两个策略共用 portfolios.sqlite，状态、锁、快照、净值归档按 `instances/<instance_id>/` 分隔，影子输入在 `shadow/<instance_id>/`。

首次 prepare 在盘前数据处理前登记钱包，即使盘前处理失败也保留绑定，原参数可重跑。账户级目录锁保护登记，bindings.json 权限为 0600，含本地账户标识、连接端点、实例、版本和预算，不保存 Valkey 用户名或密码。已有未知账本、非空旧状态、ID 重用、账户或发布参数变化均需先核实迁移。禁止删除绑定后重建钱包。发布标识校验只比对清单，制品内容与跨年模型验收另行完成。

## 离线验证

```bash
.venv/bin/python -m pytest -q tests/trading_bridge_test.py tests/trading_deployment_test.py
```

测试用内存传输、合成报价和临时账本验证权限矩阵、钱包隔离和无写入查询。在临时目录对适配器 RPC 源码副本应用补丁，验证请求抵达委托处理器前的身份检查。小市值回放还覆盖模拟委托收到空回包后续跑、清理、对账，验证不补发并保留未决状态。Husky 的时钟窗口和实机竞价延迟仍需独立验证。
