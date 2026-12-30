# 模拟与正式交易实施计划

[设计依据](live_sim_architecture.md) · 2026-12-23 起。勾选仅代表本行验收完成，不能据此启用交易。P0～P7 对应设计中的上线阶段。每次推进时更新勾选、验证命令和未决事项。

## 01 文档与离线部署检查（P0～P1）

- [x] D01 补齐 Debian 13 ARM64、独立 Python 3.12、实例权限、目录与调度迁移，核对文档链接。
- [x] D02 建立不含账户号和密钥的部署清单，校验正式与模拟绑定、策略版本对照、候选隔离、模式与预算。错误输入必须失败。
- [x] D03 派生账户账本、实例状态和影子目录，提供离线预检命令。配置校验不连接 SDK、不读取私有账户配置、不创建交易目录。
- [x] D04 用临时目录和 PaperBroker 验证跨环境同名订单、同账户多策略钱包及重复执行。保持原有模拟服务及入口不变。
- [x] D05 增加本机部署平台只读检查，识别 Debian 13、ARM64、Python 3.12 和 systemd。平台错误时返回非零。
- [ ] D06 **[Mac Kiri 部署、双策略回放和整机重启后登录恢复已通过](kiri_drill.md#整机重启验收)**。管理地址 `192.168.2.200`，Debian 13 ARM64。生产放行前补验宿主机休眠、断电冷启动与解锁、调度及完整链路。

## 02 运行时隔离（P2，依赖 D02～D04）

- [x] D07 明确两个 Bridge 的身份字段、消息方向、Valkey 凭据和行情来源。在 DataHub 注入显式配置，用模拟桥接验证错账户、错主机、错通道、默认回退和过期行情均拒绝。
- [x] D08 增加模拟实例入口，将准备、执行、续跑、清理、对账及查询绑定同一实例。只读与影子路径验证零写入、零委托。未实现模式一律拒绝。
- [x] D09 完成账本、旧策略 ID、状态文件、锁和日志迁移工具及 dry-run。用模拟副本验证数量、余额、未决订单、幂等重跑与恢复。
- [x] D10 新增按实例运行的 systemd 模板，校验本机角色、交易日历、时区与错过窗口处理。用临时服务目录演练新旧互斥，切换现行模拟调度另行安排。

## 03 混合账户与统一执行（P2，依赖 D07～D09）

- [x] D11 建立人工、策略及未分配资产基线，支持份额划拨、手续费和权益调整。模拟增减资前后净值无虚假跳变。
- [x] D12 区分人工订单、策略订单和未知订单。测试人工挂撤单、取现、同股混持、可卖不足、长期持仓保护，未知来源继续阻断。
- [x] D13 统一账户级预留、下单、撤单与订单归属。并发测试覆盖预算超分、反向挂单、超时、回报乱序、重复成交、进程重启及跨日未决。
- [x] D14 将风险参数和授权独立于策略，接入只卖、暂停和紧急停止。验证重启保留停发状态、不得自动清仓、不得误撤人工单。

## 04 发布、监控与故障演练（P2，依赖 D06、D10、D14）

- [x] D15 发布固定版本与数据快照，核验截止时点、校验值、模型及账本兼容性。模拟断开研发机及程序回滚，保留最新成交与冻结。
- [x] D16 建立[只读摘要、独立告警与受控管理接口](trading_monitor.md)。Web 展示环境、时效和风险事件，执行端审计控制请求。离线验证研发机失联时仍能告警和停发，跨机演练留待 D18。
- [x] D17 建立[同版本日对照与候选版独立报表](daily_comparison.md)，分别解释信号、取整、成交、滑点、费用、延迟和人工保护差异。离线验证稳定模拟与正式影子配对、候选隔离和只读导出。
- [ ] D18 **[七项模拟验收](simulation_acceptance.md)已通过第 1、2、4～7 项**。第 3 项的[独立模拟日程和第三台观察端](independent_drill.md)已部署，待研发机关机期间验证完整日程与现场告警。保留版本、输入、故障处置记录，待确认正式预算、限额、观察期和恢复责任人。

## 05 分阶段接入（P3～P7，依赖 D18）

- [ ] D19 已获 192.168.0.200 正式账户只读授权。12 月 30 日在登录会话内核验绑定、禁单、资产、持仓、当日委托和成交。8 行持仓均按未分配保护，人工归属和完整对账待验收。
- [ ] D20 正式影子运行，核对计划偏差与零写入证明。评审券商权限、报告要求及应急流程。
  - 2026-12-30 已部署[双机独立缓存与按需只读](live_trial.md)。Mac 主、Linux 备，正式终端使用本机共享内存，未复用原桥接的模拟端点。首批仅 M1。09:25:28 模拟竞价超时，归档事后试算 5 笔影子买单，0 派送。实时影子、跨年版本与日程、独立交易通道及正式资金风控仍待验收。2027-01-04 不自动放行。
- [ ] D21 获得具体账户、策略、预算和权限范围的正式授权后，建议先放行 Small Cap V5。验收全自动运行、对账和停发演练。
- [ ] D22 单独评审 Attack Husky 开仓截止日、模型年份、竞价延迟及跨策略冲突，通过授权和验收后独立放行。
- [ ] D23 长期保留稳定版对照，按版本发布候选策略，定期做恢复演练和限额复核。

**跨年事项可提前评审。** Attack Husky 当前开仓截止日为 2026-12-31，冻结模型默认年份为 2026。模拟续期、模型升级及正式放行分别记录结论，禁止自动延长。

## 本批交付与复验

2026-12-23 完成 D01～D05。D06 目标机验证与 D07 模拟桥接验证可以独立推进。现行两套 systemd 服务尚未读取新清单，原有模拟配置继续生效。

- [实例清单样例](../../deploy/trading/instances.example.toml)定义两条通道、两组正式与模拟实例及一个候选实例。清单中的发布标识将来应指向包含策略代码、模型与决策参数的不可变发布包。首版只核对标识，不核验包内容。
- [清单校验与路径派生](../../src/trading/deployment.py)使用 TOML 显式声明，拒绝重复键、额外字段、主机错配、通道复用和非法路径名。金额单位为整数元。角色决定环境，实例名称只用于标识。仅稳定模拟版可声明委托模式。正式和候选实例仅允许停用、只读或影子模式。
- [预检入口](../../scripts/trading_preflight.py)只输出 JSON。账本字段为 null 表示实例没有可写账本路径。示例中的正式账号别名与虚构版本不能充当授权或终端身份证明。
- [离线测试](../../tests/trading_deployment_test.py)在临时目录中用两个 PaperBroker 验证同一委托身份可以分别记账、重复调用不产生额外成交、同一账本内的钱包互不挪用。该测试没有接入真实桥接或现行模拟服务。

在仓库根目录使用已安装依赖的项目虚拟环境执行以下命令。

```bash
.venv/bin/python -m scripts.trading_preflight deploy/trading/instances.example.toml --root /opt/quant/data/trading
.venv/bin/python -m pytest -q tests/trading_deployment_test.py tests/architecture_test.py tests/trading_execution_test.py tests/trading_lifecycle_test.py -m 'not integration'
```

在 Mac 的 Debian 13 虚拟机内追加平台检查。该命令不打开账本、不启动服务、不发送任何行情或账户请求。

```bash
.venv/bin/python -m scripts.trading_preflight deploy/trading/instances.example.toml --root /opt/quant/data/trading --check-host
```

预检退出码为 0 表示所选静态检查通过，1 表示当前平台不符合目标，2 表示清单或参数错误。未指定平台检查时 host_checks 为 null。systemd 检查只验证运行目录存在，D06 还要检查服务实际启动、重启及恢复行为。

本批在 Linux 开发机完成 113 项测试，其中新增 24 项。开发机平台检查按预期返回 1，Python 3.12 和 systemd 检查通过，系统与架构不匹配。Mac 验证尚未执行。


## D07 桥接隔离进度

2026-12-23 完成 D07 的只读接入与模拟验证。D06 仍是生产放行前的验收项。详见[端点、凭据、回包契约与复验方法](bridge_binding.md)。

- 部署清单新增显式 Valkey 端口与数据库。私有配置和公开绑定逐项核对，账户查询与执行行情共用只读连接。
- [模拟桥接测试](../../tests/trading_bridge_test.py)覆盖双环境并存、错误账户与主机、通道漂移、缺失凭据、SDK 回退、过期行情、推送与订阅释放。
- 原版桥接缺少身份标签。配套补丁已在临时源码副本中验证配置传递、ping 和行情回包。相邻仓库与实际终端均未修改，真实网络、ACL 和部署包联调尚未执行。

本批回归命令如下。

```bash
.venv/bin/python -m pytest -q -m 'not integration' tests/{trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper}_test.py
```

## D06 本机验证进度

2026-12-23 执行 `bash deploy/trading/docker/verify.sh`。Debian 13.8、Python 3.12.16 的 amd64 与 ARM64 容器均完成依赖加载。12 个合成标的排序一致，得分和权重最大绝对差均为 0，5 笔模拟委托字段一致且均成交。详见[镜像、版本、计时及复验步骤](debian13_docker.md)。

ARM64 使用用户态 QEMU，PyKX 有仿真专用加载设置。后续 [Mac 复验](kiri_drill.md)采用 Kiri 0.3.4 运行 Debian 13 普通容器。

- [x] 固定 ARM64 依赖、应用文件及合成模型，校验两个策略各 5 轮的决策和成交，验证过期竞价跳过。
- [x] 部署隔离 Valkey、只读账本核对和告警服务，验证队列权限、重连、重启、摘要时效和告警去重。
- [x] 在 Mac 核对 Kiri 登录启动配置，完成禁网容器中断、自动恢复、对账、净值记录和异机失联告警。
- [x] [整机重启验收](kiri_drill.md#整机重启验收)于 2026-12-24 现场重启后完成。桌面登录后 Kiri 和三个容器恢复，账本哈希及急停不变，Linux 观察端收到过期和恢复。
- [x] 2026-12-24 部署禁网日程容器和 Windows 常驻观察任务。17 阶段加速回放、异机断链和日程过期告警均通过。
- [x] 2026-12-25 按北京时间完成[首个全天独立模拟日程](simulation_acceptance.md#首个全天模拟日程)。Mac 与 Dell 均记录 17 个阶段，19 笔合成成交和两轮对账通过，已验证收盘备份。研发机当天未关机。
- [ ] 以拟上线模型和参数复测全链路时延。验证合盖、断电冷启、解锁流程、调度互斥、现场网络和新服务的整机恢复。D05 主机预检保留原标准。

## D08 模拟实例进度

2026-12-23 完成[模拟实例入口](simulation_instance.md)和[桥接模拟扩展](bridge_binding.md)。验证两套策略共享同账户账本并隔离实例状态，查询和影子预览不写交易目录。模拟空回包经过续跑、清理及对账仍仅发送一笔委托。补丁只应用到测试副本。旧服务、真实账本和 QMT 终端均未切换。

本批通过 342 项测试及 14 个子测试，另有 5 条第三方库弃用警告。回归命令如下。

```bash
.venv/bin/python -m pytest -q -m 'not integration' tests/{trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell}_test.py
```

## D09 模拟迁移进度

2026-12-23 完成[离线迁移、预演及恢复工具](simulation_migration.md)。对合成副本验证八张表、钱包金额、持仓和可卖数量、Husky 批次、旧 ID、锁、状态和日志。未决委托阻断发布。独立进程验证重复迁移返回 unchanged，恢复到新目录后两个实例可由 D08 读取。原有服务和运行数据未切换。

新增 34 项迁移测试，相关回归共通过 376 项测试及 14 个子测试，另有 5 条第三方库弃用警告。D06 的 Mac 实机验收仍保留。

```bash
.venv/bin/python -m pytest -q -m 'not integration' tests/{trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell}_test.py
```

## D10 实例调度进度

2026-12-23 完成[用户级 systemd 模板、启动窗口与互斥演练](simulation_schedule.md)。以原定时器的 13 个触发时点生成 10 对服务和定时器，在临时目录通过 systemd-analyze 校验。已验证主机角色、实例绑定、有效期、时区、交易日历、旧调度冲突、双向文件锁与延迟启动拒绝。用户管理器活动状态和交易数据使用替身。未安装模板、切换旧调度或启用委托。

新增 41 项调度测试，相关回归通过 421 项测试和 14 个子测试，另有 5 条第三方库弃用警告。D06 Mac 实机验证和实际模拟调度切换仍待单独安排。

```bash
.venv/bin/python -m pytest -q -m 'not integration' tests/{trading_schedule,trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell,attack_husky_paper}_test.py
```

## D11 混合账户与净值进度

2026-12-23 完成[混合账户基线、划拨和权益调整](mixed_account.md)。在临时 SQLite 账本验证人工与未分配资产保护、策略间按各自净值划拨、凭证重放、并发超拨拒绝、未决冻结、分红送转、配股及费用。两套策略在净值 1.01 时各模拟增减资 101,000 元，净值保持 1.01，另扣手续费 101 元后仅计当期亏损 101 元。旧归档可连续读取。

新增 40 项测试，相关回归通过 466 项测试和 14 个子测试，另有 5 条第三方库警告。未接入实际账户、建立运行账本基线或切换调度。D06 的 Mac 实机验证仍待安排。

```bash
.venv/bin/python -m pytest -q -m 'not integration' tests/{trading_allocation,strategy_management,trading_schedule,trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell,attack_husky_paper}_test.py tests/research_result_page_state_test.py::test_small_cap_daily_profit_view
```

## D12 人工与策略订单归属进度

2026-12-23 完成[人工合同核验、持仓保护与取现处理](mixed_account.md)。使用模拟回报和临时账本验证同股混持、长期保护、可卖不足、人工挂撤及部分成交、外部取现、冲突合同拒撤、未知回报重启阻断和批内逐笔复核。已确认单证券冲突跳过该笔，未知来源阻断后续派发。

新增 52 项测试，相关回归通过 518 项测试和 14 个子测试，另有 5 条第三方库警告。未接入真实账户或修改现行模拟账本和调度。混合账户逐笔快照的实际竞价耗时仍需后续授权验证。D06 的 Mac 实机验证仍待安排。

```bash
.venv/bin/python -m pytest -q -m 'not integration' tests/{trading_ownership,trading_allocation,strategy_management,trading_schedule,trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell,attack_husky_paper}_test.py tests/research_result_page_state_test.py::test_small_cap_daily_profit_view
```

## D13 账户级执行与恢复进度

2026-12-23 完成[账户级命令互斥、原子预留、回报归属及故障恢复](order_lifecycle.md)。同一账户的单笔、批量、调仓、续跑、撤单及终态凭证使用同一执行锁。模拟两个钱包以独立连接竞争相同预算、卖出份额及反向挂单，验证超时、异步受理、终态早到、重复成交、合同迟到和跨日阻断。独立子进程在模拟下单和撤单调用中强制退出，重启后未重复派发或提前解冻。

新增 42 项测试，补齐两处撤单测试的模拟柜台在挂合同。相关回归通过 560 项测试及 14 个子测试，另有 5 条第三方库警告。测试仅使用临时账本和模拟输入，未切换调度、迁移运行账本或访问真实账户。互斥范围为同一主机同一共享账本，生产桥接延迟和 D06 Mac 实机验收待后续验证。

```bash
.venv/bin/python -m pytest -q -m 'not integration' tests/{trading_account_execution,trading_ownership,trading_allocation,strategy_management,trading_schedule,trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell,attack_husky_paper}_test.py tests/research_result_page_state_test.py::test_small_cap_daily_profit_view
```

## D14 独立授权与停发进度

2026-12-23 完成[模拟账户与实例授权、限额及停发控制](simulation_risk.md)。D08 和 D10 的新委托、续跑与撤单在共享账本逐笔检查。只卖、暂停及紧急停止跨重启保留。另一个进程可写入急停，批中停发拦截后续预留，已预留委托继续对账。更新授权不会清除停发。验证未自动清仓、未误撤人工单，停发时撤单需两层额外授权。

新增 43 项测试，相关回归通过 603 项测试和 14 个子测试，另有 5 条第三方库警告。仅用临时账本和模拟柜台，未向现行模拟账户部署授权或切换调度。参考权益与峰值由人工核定，示例无委托权限。D06 的 Mac 实机验收仍待完成。

```bash
.venv/bin/python -m pytest -q -m 'not integration' tests/{trading_risk,trading_account_execution,trading_ownership,trading_allocation,strategy_management,trading_schedule,trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell,attack_husky_paper}_test.py tests/research_result_page_state_test.py::test_small_cap_daily_profit_view
```

## D15 固定发布、每日快照与程序回退进度

2026-12-23 完成[模拟程序和快照发布](simulation_release.md)。独立校验两个同级依赖、锁文件、17 个冻结模型、清单、数据时点和当前账本。临时发布源移除后在独立进程读取本地输入。用模拟柜台演练部分成交后回退，保留最新成交、在途预留、T+1 冻结、批次、每日快照及紧急停止。

新增 36 项测试，相关回归通过 639 项测试和 14 个子测试，另有 5 条第三方库警告。20 个发布模式 systemd 单元通过离线校验。复用已有第三方依赖，未部署或切换现行服务，D06 的 Mac 实机和完整依赖安装仍待验证。下一项 D16 为只读摘要、独立告警和受控管理接口。

```bash
OMP_NUM_THREADS=1 .venv/bin/python -m pytest -q -m 'not integration' tests/{trading_release,trading_risk,trading_account_execution,trading_ownership,trading_allocation,strategy_management,trading_schedule,trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell,attack_husky_paper}_test.py tests/research_result_page_state_test.py::test_small_cap_daily_profit_view
```

## D16 只读监控、独立告警与受控停发进度

[部署与复验说明](trading_monitor.md)覆盖摘要采集和接收、Web 展示、观察端告警、受控命令与审计。研发机目录不存在时，在合成 sim / live 登记上验证急停持久化与假通知投递，在模拟账本验证后续预留拒绝。摘要中断或停发实例消失时不会误发恢复。管理接口使用固定主机配置和标准输入，未放开正式交易。

新增 68 项测试，并将已有策略页导航测试纳入回归。相关离线回归通过 708 项测试及 14 个子测试，另有 5 条第三方库警告。4 个用户级 systemd 模板在临时路径通过静态校验。未安装模板、配置跨机传输或发送真实通知。浏览器定时刷新与实机断连演练仍待复验。D06 的 Mac 实机验收仍未完成。下一项 D17 为同版本日对照与候选版独立报表。

```bash
OMP_NUM_THREADS=1 .venv/bin/python -m pytest -q -m 'not integration' tests/{trading_operations,trading_watch,trading_monitor_ui,trading_release,trading_risk,trading_account_execution,trading_ownership,trading_allocation,strategy_management,trading_schedule,trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell,attack_husky_paper}_test.py tests/research_result_page_state_test.py::test_small_cap_daily_profit_view tests/streamlit_strategies_test.py::StreamlitStrategiesIntegrationTest::test_strategy_pages_show_the_preserved_profile_identity_and_labels
```

## D17 同版本日对照与候选独立日报进度

[报表口径与复现步骤](daily_comparison.md)提供[同版本日对照样例](examples/d17/comparison.md)及[候选独立日报样例](examples/d17/candidates.md)。按部署清单与决策指纹核对同日配对，分别归档 Markdown 与 JSON。用合成账本和份额净值验证模拟端只读导出、未决订单与未知撤单检查、逐证券归因、两策略隔离及归档冲突保护。

新增 168 项测试。相关离线回归通过 876 项测试及 14 个子测试，另有 5 条第三方库警告。正式侧仅使用合成影子输入。未启用服务或改变模拟交易，决策输入与影子和候选日文件仍需单独准备。D06 Mac 实机验收未完成。下一项 D18 为上线前模拟演练、异常处置记录及放行条件确认。

```bash
OMP_NUM_THREADS=1 .venv/bin/python -m pytest -q -m 'not integration' tests/trading_comparison*_test.py tests/{trading_operations,trading_watch,trading_monitor_ui,trading_release,trading_risk,trading_account_execution,trading_ownership,trading_allocation,strategy_management,trading_schedule,trading_migration,trading_bridge,trading_deployment,architecture,trading_execution,trading_lifecycle,datahub,auction_whole_quote,qmt_paper,small_cap_live,attack_husky_dispatch,attack_husky_live,attack_husky_rollover,attack_husky_sell,attack_husky_paper}_test.py tests/research_result_page_state_test.py::test_small_cap_daily_profit_view tests/streamlit_strategies_test.py::StreamlitStrategiesIntegrationTest::test_strategy_pages_show_the_preserved_profile_identity_and_labels
```

## D18 模拟验收进度

2026-12-24 完成[七项模拟演练的证据核对与异常处置记录](simulation_acceptance.md)。混合账户、并发与未知单、急停回滚和隔离恢复三项满足模拟条件。Linux 与 Mac 双向传输脱敏摘要，分别验证告警去重、过期和恢复。七轮 Mac 原生合成回放与 x86 一致，详见 [D06 补验](debian13_docker.md#故障处置与补验)。

本机离线回归 897 项测试和 14 个子测试通过，5 条第三方警告。Mac ARM64 原生容器复验其中 96 项，3 条第三方警告。复验命令及[源码和结果校验清单](examples/d18/SHA256SUMS)见演练记录。没有切换调度或接入真实账户。

2026-12-24 追加 [Kiri 实测](kiri_drill.md)。两组独立 ACL 及模拟消费者交叉验证通过，D18 的第 1、2 项完成合成验证。本机回归 916 项和 14 个子测试通过，Mac 禁网容器 133 项通过。当前未迁移模拟调度。完成剩余验收后再经人工决策复核 D06、D18，不自动进入 D19。

2026-12-24 晚完成[进程中断与自动恢复](kiri_drill.md#进程中断与自动恢复)。修复摘要临时目录清理异常，更新演练执行端，保留原只读账本。D18 在新目录内模拟中断，自动重启一次，14 笔待核对归零，19 笔成交无重复，5 笔迟到竞价全部跳过。本机 922 项及 14 个子测试、Mac 169 项通过。

2026-12-24 22:13 整机重启后，登录恢复、异机时效告警与原账本核对通过。另用私有模拟桥接和禁网副本复验断线、时钟偏差、未决拦截及过期竞价，完成第 4 项。尚缺第 3 项的完整交易日证据。

2026-12-24 晚在模拟机部署独立于 Mac 和 Linux 的常驻观察任务。首次运行日为 12 月 25 日。已通过[两种故障的告警及恢复验证](examples/d18/kiri/daily.json)，暂未启用外部收件人。

2026-12-25 盘后复核了[常驻日程的当日证据](examples/d18/kiri/day-20261225.json)。第 3 项还需在研发机关机窗口内验证。下一次自动检查应先在实际执行节点验证仓库挂载及两台主机的只读访问能力。

### 维护窗口的验收顺序

1. 在非交易时段核对备份、急停、未决单、现场解锁人和独立告警设备。先验证合盖及唤醒期间的心跳与外部失联记录。
2. 确认允许中断的主机及维护时间后，记录 Mac 冷启动、解锁、登录、引擎与容器恢复的时间和人工步骤。恢复先核对账本、时间与桥接状态，禁止自动解除急停或补跑过期竞价。
3. 准备本机盘前快照，在研发机实际离线时由 Mac 独立执行完整模拟日程，保存盘后资产和归档，第三台设备核实告警。
4. 复核正式预算、限额、观察期和恢复责任人。正式只读联调另行授权。
