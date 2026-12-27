# D10 · 模拟实例的 systemd 调度

[实施计划](live_sim_plan.md) · [实例运行](simulation_instance.md) · [迁移与恢复](simulation_migration.md) · [调度入口](../../scripts/trading_schedule.py)

本阶段交付用户级 systemd 模板、启动检查和离线演练。**当前两套模拟任务仍由原定时器运行。** 渲染命令只向新目录输出文件，不安装、启停、屏蔽或重载任何服务。正式主机和候选实例不在范围内。

## 离线复验

在仓库根目录执行。渲染时使用当前项目绝对路径和项目内的 Python 虚拟环境。输出目录必须尚不存在，项目路径仅支持英文字母、数字、斜杠、点、下划线、加减号。

```bash
work=$(mktemp -d)
.venv/bin/python -m scripts.trading_schedule render --output "$work/units"
SYSTEMD_UNIT_PATH="$work/units:/usr/lib/systemd/user" \
  systemd-analyze --user verify --man=no "$work/units/"*
.venv/bin/python -m pytest -q tests/trading_schedule_test.py
```

[服务模板](../../deploy/trading/systemd/stage@.service.in)和[定时器模板](../../deploy/trading/systemd/stage@.timer.in)生成 10 对 `@.service` 和 `@.timer`。实例名由 systemd 的 `%i` 原样传入。例如 `small-cap-v5-execute@sim-small.timer` 触发 `small-cap-v5-execute@sim-small.service`。定时器不持久补跑，服务不自动重启，精度为 1 秒，无随机延迟。日志写入实例的 `logs/YYYY-MM-DD.log`，启动失败和标准输出还可从对应用户单元的 journal 查看。

D15 可用 [发布模式](simulation_release.md) 的 `render --release-home` 生成指向本地 current 的单元。发布模式要求实例入口核对程序目录、解释器及快照，prepare 改为验证已发布输入。未指定该参数时仍生成原路径模板。

## 启动时点与截止时间

全部时点为 Asia/Shanghai。表中截止时间不包含该秒。沿用旧定时器的触发时间和服务超时。启动宽限是本轮模拟调度的初始选择，切换前用模拟桥接复测启动耗时。执行开始后仍由原策略约束交易窗口。

| 策略 | 阶段 | 计划启动 | 最迟在此时之前启动 | 服务超时 |
| --- | --- | --- | --- | --- |
| Small Cap V5 | prepare | 08:30 | 08:45 | 20 分钟 |
| Small Cap V5 | execute | 09:31 | 09:32 | 15 分钟 |
| Small Cap V5 | resume | 10:00、13:30 | 10:01、13:31 | 10 分钟 |
| Small Cap V5 | cleanup | 14:50 | 14:51 | 5 分钟 |
| Small Cap V5 | reconcile | 15:10、16:00 | 15:25、16:15 | 5 分钟 |
| Attack Husky | prepare | 08:35 | 08:50 | 20 分钟 |
| Attack Husky | auction | 09:19:30 | 09:20 | 15 分钟 |
| Attack Husky | sell | 09:30:30 | 09:31:30 | 340 分钟 |
| Attack Husky | cleanup | 14:53 | 14:54 | 5 分钟 |
| Attack Husky | reconcile | 15:15、16:05 | 15:30、16:20 | 5 分钟 |

- 定时器工作日触发。保留小市值 16:00 每日触发的兼容设置，周末直接跳过。工作日通过 DataHub 单独查询 Tushare 的上交所当日日历，不允许备用 QMT 接管该请求。休市正常跳过，日历缺失、错误或不可用时失败退出。原策略的信号日期校验仍执行。
- 每次启动绑定当日的单个时段。查完日历、取得实例锁、建连前和同步校时后复查，避免等待后越过截止点。Husky 竞价订阅建立后再查一次，09:20 或之后不补采、不追发。原有 09:24:57 至 09:25 的报单限制以及 2026-12-31 新开仓截止日仍然有效。
- 不在窗口内的调用返回非零。上午续跑不能在等待后变成下午续跑。两次续跑均要求已存在当日批次。对账失败和未决状态保留 D08 的退出码，不自动重放。

## 本机配置与互斥

模板从运行用户的 `~/.config/quant/` 读取三个文件。

| 文件 | 用途 |
| --- | --- |
| [schedule.toml](../../deploy/trading/schedule.example.toml) | 运行用户独占的主机配置。要求 role 为 sim、hostname 与本机一致、时区与进程 TZ 均为 Asia/Shanghai、当日在有效期内（含首尾日）。root 采用 D09 独立数据根目录的绝对路径。示例中调度和委托开关均关闭 |
| [instances.toml](../../deploy/trading/instances.example.toml) | 实例名必须对应任务指定的策略、稳定角色和 auto 模式。发布标识、预算和账号绑定需与已登记内容一致 |
| [sim.toml](simulation_instance.md#配置和目录) | 模拟桥接私有参数。与 schedule.toml 一样使用当前用户所有的普通文件，建议权限 0600。模板不写入账号或密码 |

预检查日历使用项目 .env 或环境中的 TUSHARE_TOKEN。模板不导入整份 .env。定时准备也要求已有实例状态和钱包，避免数据盘丢失时新建空仓。只有需要委托或撤单的阶段才传入 `--enable-orders`，同时要求主机配置的 enable_orders 为 true 以及 [D07/D08 桥接权限](bridge_binding.md)通过。关闭委托开关也会阻断自动撤单。还需在已登记账本安装 [D14 独立授权](simulation_risk.md)，逐笔核验账户与实例停发状态。定时器不会自行授权或解除停发。

新任务在工作日通过 `systemctl --user show` 只读检查同一用户下两套旧任务的 10 个定时器及 10 个服务。全部必须处于持久 masked 且 inactive 状态。仅停用、仅临时屏蔽、状态缺失、查询超时均拒绝启动。此设计避免通过冲突指令强行终止仍在处理订单的旧服务。新任务运行期间还会独占同策略在项目 `data/trading/<strategy_id>/` 下已有的旧 .lock，再由原日脚本获取实例锁。旧锁不存在时不会创建。其他用户、其他工作区或自定义旧状态目录的手工调用不受这两层检查完全覆盖。

## 演练结果与切换边界

2026-12-23 在临时目录验证了全部 20 个生成单元。使用 `systemctl --global --root=<临时根> is-enabled` 离线读取用户单元启用状态，使用替身模拟用户管理器的活动状态和交易日历。实际文件锁验证双向排斥。旧定时器启用、旧服务仍启动中或旧脚本持锁均阻断新任务。模拟校时跨过窗口后，两个日脚本都未向 PaperBroker 发出委托。

实际切换单独安排。先核实桥接部署和登录用户，停止旧触发，等待在途任务退出，按 D09 核对柜台、迁移并验证两个钱包。备份旧用户单元及启用链接后，再为旧名称设置持久屏蔽。用户目录已有普通文件时需先妥善保留原件。核对用户管理器的实际状态后，分阶段启用新实例，先验证准备和对账。若需回退，先停新任务并核实未决委托和最新成交，再评估旧程序与最新账本兼容性。不得用旧备份覆盖切换后的新成交。本次未演练真实用户管理器的启停、跨重启恢复或线上切换。
