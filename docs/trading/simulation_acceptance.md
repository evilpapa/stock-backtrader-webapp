# D18 上线前模拟演练记录

截至 2026-12-26，P2 仍未放行。七项中，第 1、2、4～7 项完成模拟验收，第 3 项待研发机实际离线。参见 [Mac Kiri 实测与部署手册](kiri_drill.md)。沿用现行模拟调度，演练未连接 QMT 交易接口，未授予正式账户读取、交易或撤单权限。

## 逐项结论

| [设计清单](live_sim_architecture.md#上线前的模拟验收清单) | 本轮证据 | 剩余条件 |
| --- | --- | --- |
| 1　两套终端身份 | [双队列实测](examples/d18/kiri/bridge.json)在私有 Valkey 创建两组随机身份、独立 ACL 与模拟消费者。错口令、错队列、错身份、账户覆盖、无派单授权、过期行情均被拦截，两侧委托数均为 0 | 模拟通过。两个消费者共用一台演练 Valkey，真实 Windows 终端和独立生产通道须另验 |
| 2　计算一致性 | [双架构对照](debian13_docker.md)含 12 选 5 边界。追加两套策略各 5 轮，模型、排序、权重和 19 笔委托与 x86 一致，09:25 时跳过 5 笔 | 模拟通过。上线前用拟上线参数及真实冻结模型复测全链路延迟，当前为合成占位模型 |
| 3　研发机离线 | [Mac 禁网演练](kiri_drill.md#进程中断与自动恢复)和[独立解释器](../../tests/trading_release_test.py)验证本机输入。12 月 25 日[全天模拟日程](#首个全天模拟日程)与 Dell 异机记录一致 | [独立日程和 Windows 观察端](independent_drill.md)已部署。仍需在研发机关机期间执行完整日程及现场告警 |
| 4　故障恢复 | [Mac 整机重启](kiri_drill.md#整机重启验收)后，桌面登录触发服务恢复，原账本及急停不变。[重启后独立复跑](examples/d18/kiri/host-reboot.json)验证模拟桥接重连、时钟偏差拦截、未对账拒单、14 笔未决核清和 5 笔过期竞价跳过 | 模拟通过。整机重启时常驻账本已急停，在途委托中断另用隔离副本演练。断电冷启与实际调度恢复归 D06 |
| 5　混合账户 | [归属](../../tests/trading_ownership_test.py)验证人工单不能代撤、同股保护和转出 3,000 元的幂等性。[分配](../../tests/trading_allocation_test.py)核对分红、送股、配股和结算。反向单在撤单终态和在途成交确认前受阻 | 模拟通过。实际人工持仓和最低现金须单独盘点 |
| 6　并发与未知单 | [账户执行](../../tests/trading_account_execution_test.py)覆盖进程在请求中退出、跨连接并发预留、重复回报、部分成交、乱序和撤单超时。未知单保留冻结，同身份不重发 | 模拟通过。现场遇到身份不确定须停发并核单 |
| 7　急停与恢复 | [恢复用例](../../tests/trading_release_test.py)分别验证部分成交仍冻结，以及已成交账本经程序回滚、隔离恢复后与模拟柜台一致，急停继续阻断新单 | 模拟通过。尚未部署定时备份或从目标磁盘进行灾难恢复 |

## 首个全天模拟日程

2026-12-25，北京时间。只读核验 Mac 的 `daily-v1/state/2026-12-25` 与 Dell 的阶段、告警及恢复记录。使用 12 月 18 日合成样本，运行时间取自当天常驻日程。详见[脱敏时间线与归档核验](examples/d18/kiri/day-20261225.json)。

- 07:30:01 开始，16:30:01 完成。17 个阶段均有启动标记及结果，顺序与时窗符合计划。Dell 逐项收到 1 至 17 的进度。09:24:57.103 开始竞价，09:24:57.148 完成。两轮对账、续跑与清理检查均无未决单。
- Husky 成交 5 笔，现金 517,456.79 元，净值 0.999959。Small Cap 成交 14 笔，现金 504,929.36 元，净值 0.999929。委托标识与基准一致，模拟柜台回报、成交数量、持仓和扣费后余额逐笔核对通过。无撤单请求，归档后保持急停。
- 校验备份 SHA-256 与归档记录一致。当日账本的 WAL 为空，账本与备份均以只读方式通过 SQLite 完整性及外键检查，逻辑导出一致。
- Dell 于 11:34:47 记录 link_stale，11:35:02 记录恢复。两条事件相隔 15 秒，实际中断时长和原因未确定。下午未新增告警，复核时四个容器均健康，重启计数均为零。
- 16:45 的一次性检查于 16:47:45 启动，执行节点缺少工作区及 SSH 环境，未取得证据。22:52 在本地工作区完成补验，没有重跑日程。Linux 本次开机始于 12 月 18 日，未满足第 3 项的关机条件。

## 第 3 项现场验收

选择研发机关机不影响现有模拟调度的窗口，先确认接管与回退安排，避免重复启动或漏跑。仅使用合成输入和隔离模拟柜台。

1. 盘前在 Mac 核对程序版本、模型和快照哈希、交易日与初始账本。核验第三台设备的观察任务运行中、时钟正常且能收到新摘要。
2. 记录研发机关机时间。由 Mac 独立执行两套策略的日程。保存各阶段的开始、结束、跳过原因和委托标识，第三台设备留存故障告警及恢复。
3. 盘后核对订单、成交、现金、持仓、费用和净值归档。记录研发机恢复时间，确认未重复调度。缺失阶段或依赖研发机时保留未通过状态。

## 断线到恢复

交易日固定为 2026-12-23，盘前读取上一交易日信号。两个虚构钱包各 100 万元，仅测试临时授权允许 Small Cap 买入。合成报价为 10 元，买入 100 股，最低佣金 5 元。

1. 模拟柜台受理后丢失应答。断线时无法再发，独立摘要显示未知单。重开连接并延迟回报，同一标识查询仍为未知，另一标识被拒，原钱包可用现金为 998,995 元。
2. 恢复回报，推送和轮询去重后只成交一次。人为将模拟柜台现金调低 100 元，新单因对账异常被拦截。修复快照后急停，下一份摘要显示急停，未知单消失。
3. 模拟 16 时 30 分将程序从 v2 回滚至 v1，保留原日快照、风控修订号与账本。测试中无并行写入，用 SQLite 在线备份接口纳入已提交的 WAL 及风险历史，校验完整性并复制绑定文件，在新目录恢复。
4. 恢复账本现金合计 1,998,995 元，持仓 100 股，当日可卖 0 股，无未决订单、未决撤单或未分配持仓。用原有效授权时段的报价重演新单，明确命中急停。拒绝记录只进入恢复副本。

现场处置先停发，保留冻结、原始回报和最后一份有效摘要。逐笔核实柜台合同、成交与撤单，排查时间、网络及手工资金变化。程序回滚沿用最新账本。恢复先在隔离目录验完整性、环境绑定、版本、风控、未决记录及资产差额。任何差异未解释时保持停发，禁止从备份直接覆盖运行账本。由已授权责任人复核并记录解除依据，过期任务跳过。

## 跨机告警

2026-12-26 完成[双向实机交接](kiri_standby.md#真实双向切换)。Windows 观察源跟随 Mac、本机、Mac，在本机发布端停传时记录一次断链及一次恢复。见[现场记录](examples/d18/kiri/handover.json)。本轮处于周末，不满足第 3 项研发机实际离线并覆盖完整模拟日的条件。

Linux 运行[模拟急停发布器](../../deploy/trading/docker/stop_drill.py)，仅创建临时模拟钱包。通过已校验主机身份的 SSH 把公开摘要送入 Mac 上的 [trading_receive](../../scripts/trading_receive.py)。Mac 原生 Python 3.12.12 和 Pydantic 2.11.3 运行 [trading_watch](../../scripts/trading_watch.py)，通知器只追加本地临时文件。

[五条脱敏记录](examples/d18/mac-alerts.jsonl)依次是两个实例急停、账户急停、摘要过期和时效恢复。重复检查没有重复告警。演练阈值 5 秒，停止传输后读到摘要时龄 8 秒。新摘要仍急停，只产生时效恢复。反向由 Mac 的 Debian 13 ARM64 容器发布，Linux 观察端再次验证相同顺序，时龄 6 秒触发过期，见[反向五条记录](examples/d18/linux-alerts.jsonl)。首轮跨机传输为一次性演练。后续 Mac 同机独立监控容器已常驻，使用本地记录器。整机重启时 Linux 临时观察端已记录一次过期、一次恢复，详见[两端时间线](kiri_drill.md#整机重启验收)。之后已在模拟机部署独立于 Linux 的常驻观察任务，分别核实断链、日程过期和恢复，见[脱敏记录](examples/d18/kiri/daily.json)。

## 复验与版本

应用基线为 `be63940bab03040463f6b1e8dec1e5ce0cbd7742` 加工作区改动。[校验清单](examples/d18/SHA256SUMS)覆盖回放结果、告警、模拟输入生成器、示例配置、测试与相关源码。三仓库版本和依赖见[容器记录](debian13_docker.md)。测试内 v1、v2 及重复数字提交号只用于模拟发布，不得作为发行版本。证据来自本轮工作区，未来源码变化应重新验收。

从仓库根目录使用 Bash 校验证据并重跑。若只想比较历史回放，可直接运行循环。对照器校验关键版本、得分和权重绝对误差不超过 `1e-10`，排序、临界标的与所有委托字段精确相等。

```bash
set -e
evidence=docs/trading/examples/d18
sha256sum --check --quiet "$evidence/SHA256SUMS"
for arm in "$evidence"/{qemu,mac-{1..7}}.json; do
    python3 deploy/trading/docker/compare.py "$evidence/amd64.json" "$arm"
done
.venv/bin/python -m deploy.trading.docker.stop_drill
OMP_NUM_THREADS=1 .venv/bin/python -m pytest -q -m 'not integration' tests/trading_comparison*_test.py tests/{clock_sync,trading_operations,trading_watch,trading_monitor_ui,trading_release,trading_risk,trading_account_execution,trading_ownership,trading_allocation,strategy_management,trading_schedule,trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell,attack_husky_paper}_test.py tests/research_result_page_state_test.py::test_small_cap_daily_profit_view tests/streamlit_strategies_test.py::StreamlitStrategiesIntegrationTest::test_strategy_pages_show_the_preserved_profile_identity_and_labels tests/trading_kiri_test.py tests/trading_daily_drill_test.py tests/trading_standby_test.py
```

2026-12-26 增加[本机备用交接](kiri_standby.md)回归，本机 951 项测试和 14 个子测试通过，无跳过，5 条第三方库警告。Mac 在隔离测试副本执行 clock_sync、trading_deployment、trading_account_execution、trading_watch、trading_operations、trading_kiri 六组测试，169 项通过，3 条第三方警告。单独排除本地 Valkey 套接字和完整 Web 入口各一项，均已在 Linux 通过。首次 Mac 副本遗漏 research_daily_repository.py 导致私有控制命令测试失败，补充测试依赖后通过。此前遇到跨日测试失败，原因是模拟交易日和策略入口读取的系统日期不同。修复仅统一子进程内三个入口的模拟时钟，保留当日交易校验。

## 放行前决策

| 待确认项 | 本轮状态 |
| --- | --- |
| 终端与网络 | Mac 管理地址为 `192.168.2.200`，模拟 QMT 为 `192.168.0.100`，正式 QMT 为 `192.168.0.200`。清单与身份校验已一致。实际路由及两端会话待授权后核验 |
| 资金 | 待定账户总额、各策略独立预算、是否复投、最低现金和人工保护范围。示例金额不继承 |
| 限额 | 待定账户和实例的单笔、单日、单标的、总敞口、频次、亏损和回撤上限及停发时撤单权限 |
| 观察期 | 待定连续影子交易日数、差异容差、异常后是否重新计时。信号、权重、委托和成交差异需逐日解释 |
| 值守 | 待定告警渠道、接收人、恢复批准人及替补，明确谁能停发、谁可解除、如何记录复核 |
| 跨年 | Attack Husky 的 2026-12-31 开仓截止日和 2026 模型维持原状。延长模拟、模型换年及正式启用分别确认 |

完成剩余演练后再复核 D18。D19 需要单独取得真实数据及账户只读授权，禁止自动切换。
