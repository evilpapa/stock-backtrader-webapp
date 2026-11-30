# 架构与治理

本页记录从 `71a0990` 建立的初始架构地图。实施与验证见[进度](progress.md)，待迁移事项见[任务池](backlog.md)，已采纳的口径见[架构决策](decisions.md)。

## 入口与所有权

| 入口或模块 | 职责与公开入口 | 状态及外部契约 |
| --- | --- | --- |
| `app.py`、`src/frames`、`src/charts` | Streamlit 页面编排、输入校验、摘要与作图 | 页面缓存单标的 OHLCV 快照和寻优结果。K 线使用只读展示投影。已有回测 CSV 用于结果回显 |
| `src/config/strategy.yaml`、`src/utils/load.py`、`src/utils/schemas.py` | 策略参数表单、YAML 读取、UI/回测参数模型 | 回测运行时参数仍由各策略定义，表单字段和运行时参数的同步由维护者负责 |
| `src/strategy`、`src/risk` | Backtrader 策略及研究信号，组合和持仓风险判定 | Backtrader 策略实例持有指标、订单和调仓历史。`RiskManager` 持有触发器相关历史和风险事件 |
| `src/strategy_evaluation.py` | `evaluate_returns()` 计算回测指标与版本化评分，`drawdown_from_nav()` 计算逐期回撤 | 评分公式和字段名属于评价模块。展示字段、负数回撤或正数幅度由各输出契约决定 |
| `src/backtest_ohlcv.py` | 将标准行情转换为 Backtrader 交易日行情 | 保留溯源属性和可选成交额。交易信号导出校验交易日唯一性，单标的页面沿用同日记录顺序 |
| `src/strategy_catalog.py` | 内建策略身份、简介、执行能力和页面标签 | 持有持久化策略 ID、执行 CLI 标题和回测页面键。独立于 Streamlit 和策略运行时 |
| `src/execution_targets.py` | 交易目标契约、交易日历和目标导出 | 持有信号日、执行日、权重校验及明确空仓信号的规则。策略实例持有提交时的订单意图 |
| `src/broker_contracts.py` | 券商请求、事件、协议及终态定义 | 交易引擎、模拟券商和 QMT Adapter 交换同一组模型 |
| `src/asset_qmt_config.py` | 资产管理使用的 QMT 测试盘账户、桥接地址与委托授权配置 | 单次刷新固定配置并复用由此建立的只读客户端。提交时重新读取配置并核对账户。只读对账无需委托授权 |
| `src/trading` | `ExecutionEngine`、`Broker`、`PortfolioLedger` 和回放 | 券商持有实际订单和成交。Ledger 持有虚拟组合归属、现金、持仓及执行对账，并为策略管理和回放提供一致的读取接口。QMT 测试盘另有 SQLite 批次日志和重复提交约束 |
| `src/trading/liquidation_journal.py` | 逐仓清仓计划、委托登记和对账 | Journal 独占 `asset_liquidations` 表。它与账户快照共用 SQLite 文件，并在同一写事务中读取手动确认所需持仓 |
| `src/datahub` | `MarketDataService`、`DataRequest`、`DataResult`、`RealtimeDataService` | Router 持有路由与请求追踪。`MemoryCache` 持有进程内缓存，Repository 管理持久化和版本。行情服务负责释放 Repository 和各 Provider。实时服务负责逻辑登记、共享连接完成状态、观察者错误隔离及 Provider 关闭时机。XtQuant Adapter 持有并清理 SDK 句柄 |
| `src/datahub/models.py`、`src/datahub/storage.py` | 标准行情类型与通用仓库的周期、复权隔离 | `BAR_DATA_KINDS` 是标准行情类型的权威集合。两个后端共用口径校验与筛选；DuckDB 去重包含周期和复权，SQLite 来源与版本取筛选后记录。旧行缺口径时不命中，不猜默认值，也不改变原始扩展表契约 |
| `src/datahub/resource_lifecycle.py` | DataHub 组装失败与关闭时的资源释放 | 不同的资源实例只尝试关闭一次。组装失败保留原始异常，成功组装后将资源交给服务 |
| `src/datahub/bootstrap.py` | 配置驱动服务及只读仓库服务的组装 | `create_repository_service()` 不建立远程 Provider，在组装开始时接管本地 Repository。`create_service()` 继续在成功返回后取得外部 Repository 的所有权 |
| `src/strategy/intraday_artifacts.py` | 日内因子文件的版本、行级及来源校验 | 同一处声明已核验行为等价的源码版本。旧分钟、刷新及 Parquet 读取保持来源校验，未知版本不因生命周期重构获准 |
| `src/strategy/sector_rotation_dual/tushare_loader.py` | 双轮 ETF 池、历史行情和热度输入 | `load_pool()` 统一既有池文件的复用、刷新和原子发布。默认客户端由 Loader 释放，注入的查询客户端由调用方管理。页面与研究 CLI 保留各自路径和 CSV 编码 |
| `src/utils/research_strategy_backtest.py`、46 因子研究页面 | 发现归档、保存目录选择并持有会话结果 | `intraday_result_dir` 保存所选路径，`intraday_result` 持有本会话最后成功返回帧。当前结果不随磁盘覆盖或删除变化；切到另一目录放弃快照，切回从归档读取。文件模式每次 rerun 读取，目录发现决定初始优先级 |
| FCF、微盘择时与量稳研究 runner | 返回本次计算表，归档读取另行调用 | 展示组装由 runner 与 loader 共用，不从新写的 CSV 重读。微盘 CLI 仍返回原始指标和信号；量稳结果持有报告表的索引与可选发布规则和元数据。FCF 官方重合度是独立历史实验，在发布当前六表前读取，不冒充当前计算 |
| `src/utils/intraday_all_factor_backtest.py` | `calculate_intraday_backtest()` 返回当前计算表，`write_intraday_backtest_results()` 发布归档 | 结果对象持有指标、净值、交易、目标、方向、评分、训练窗、最新名单和持仓；CSV 名称由 `csv_tables()` 定义。既有 `execute_intraday_backtest()` 为 CLI 发布并返回原指标字典，研究 runner 不回读新归档 |
| 指数择时研究页面 | 当前会话自定义结果与已保存复现结果 | `index_timing_result` 持有最后成功的自定义结果，不改写固定研报归档。输入编辑和失败保留它；用户明确清除后再读取归档，其他会话不共享结果 |
| `src/index_timing.py` | 指数择时指标、目标仓位、区间收益及换仓统计 | 固定研报 CLI 与参数化服务共用计算，无页面、取数或存储依赖。CLI 持有固定窗口和归档列名，服务装配自定义展示表 |
| `src/atomic_file.py` | 同文件系统单文件及多文件批次暂存与有序原子发布 | `atomic_file()` 负责单文件暂存发布；`atomic_file_batch()` 在同目录暂存整批文件，全写完后再按注册顺序逐个 `replace`，任一写入失败不改动既有目标文件。多文件替换仍非内核跨文件事务 |
| `src/datahub/providers` | Tushare、XtQuant、本地缓存、同花顺账本和 QMT 交易适配 | Provider 处理外部字段、认证及连接。同花顺适配器持有 HTTP 客户端、传输和会话，并向页面统一报告查询超时。实际资产由外部账户系统持有 |
| `src/datahub/account_assets.py` | 规范化账户快照、每日历史与持仓保护 | 保存快照时在同一事务更新持仓高点和止损线。账户存储负责初始化与只读连接，为清仓记录提供同一份最新快照 |
| `src/utils` | 数据兼容、回测编排、绩效表导出、策略配置读取和佣金 | `DataHubClient` 供旧调用方使用。`backtest_common.py` 提供共享回测与结果表，示例层负责控制台和绘图。既有产物使用原有列名和文件位置 |
| `qmt.py`、`.agents/skills/xtquant-big-convert/scripts/qmt.py` | QMT 桥接运维 CLI | 仓库根入口在同一进程启动技能脚本。技能脚本拥有命令、SDK 发现和输出格式，也可在独立安装的技能目录里运行 |
| `scripts`、`examples` | 数据同步和研究/回测 CLI | 独立查询入口关闭自建 DataHub 客户端。同步 CLI 管理共享客户端，标的发现和行情读取借用同一实例。研究产物依赖 CSV、DuckDB、kdb+、JSON 和图片，部署另有参数、环境变量和 systemd 单元约束 |
| `tests`、`pyproject.toml`、`.pre-commit-config.yaml` | 模拟用例、单独的集成测试、依赖和开发工具 | `uv.lock` 锁定依赖，桥接库使用相邻目录的 editable 安装。安装 pre-commit 后，每次提交执行项目的架构测试 |

## 源码依赖

对基线中入口、`src`、`examples`、`scripts` 和 `tests` 的 213 个受 Git 跟踪 Python 文件做显式导入扫描，再用 codebase-memory 找调用者。下表以包为粒度。它包含函数内的延迟导入，动态模块名需查源码。

| 调用方 | 跨包显式依赖 |
| --- | --- |
| `app` | `charts`、`frames`、`strategy`、`utils` |
| `frames` | `charts`、`datahub`、`risk`、`strategy_evaluation`、`trading`、`utils` |
| `strategy` | `constants`、`datahub`、`risk`、`strategy_evaluation`、`trading`、`utils` |
| `trading` | `datahub`、`strategy`、`strategy_evaluation`、`utils` |
| `datahub` | `trading`，主要通过 QMT 交易适配引用订单模型 |
| `risk` | 无跨包内部依赖（仅标准库、`backtrader` 与 `pandas`），已移除对 `src.utils.logs` 的导入 |
| `utils` | `examples`、`datahub`、`risk`、`strategy`、`strategy_evaluation` |
| `examples` | `charts`、`constants`、`datahub`、`risk`、`strategy`、`strategy_evaluation`、`trading`、`utils` |
| `scripts` | `examples`、`constants`、`datahub`、`strategy`、`utils` |
| `tests` | 入口、示例、脚本及应用各层 |

需治理的反向边至少包括 `utils → examples` 以及 `strategy._base ↔ trading.strategies` 的延迟调用。`datahub ↔ trading` 是包级双向依赖，当前适配方向和报价方向分别需要核对。图谱的函数调用视图报告 0 个循环。导入扫描同时发现策略包聚合和双轮配置包聚合参与了强连通分量，需要逐条审计初始化时机和实际使用的符号。`qmt.py` 使用动态加载，图谱还排除了 `examples`、`scripts` 和 `tests/integration`，这些路径用源码和测试补查。

共享回测和研究服务的迁移已移除 `app.py` 与 `src` 对 `examples` 的导入。`tests/architecture_test.py` 检查顶层和函数内的显式导入。

策略与交易层共同使用 `execution_targets`。策略包导入不再加载交易运行时。交易侧的 Backtrader 适配器按需加载策略，既有目标 API 继续可用。

DataHub 的 QMT 交易 Adapter 与执行层共享 `broker_contracts`，导入 Adapter 不会加载交易运行时。交易侧行情服务继续使用 DataHub 请求协议。

## 运行约束

财务公告截止由 `src/datahub/normalizer.py::filter_financial_as_of()` 统一实现，
Normalizer 与 SQLite、DuckDB Repository 共用。已知 `ann_date` 晚于 `as_of` 的记录
不进入结果，来源与版本在筛选后选择；Repository 不重新标准化已存帧。日期解析
共用同一函数，保留上海本地时间与带时区时点的区别。两个通用 Repository 按请求的
`table` 和 `report_type` 精确划分财务缓存，缺少可证请求口径的旧记录不命中。
未知公告日仍保留，`f_ann_date` 与修订选择属于待决策的严格 PIT 政策。

12 个持久化回测页面共用 `src/frames/backtest_result.py` 管理 runner 返回后的会话结果。成功帧保存在非控件键，编辑输入、切换图表视图与失败不重读共享文件；明确点击「重新读取已保存结果」并成功加载后恢复文件模式，加载异常保留快照。ETF/QB 和两种轮动分别使用独立结果键，原加载器仍决定局部结果的有效性。46 因子另保留目录选择：切换到另一目录显式放弃当前快照，不建立按目录缓存；当前会话结果即使归档净值已删除仍可展示，纯归档选择缺失时沿用候选回退。

各研究与回测归档 loader 统一区分「缺少必需文件返回 `None`」与「核心归档全为空（0 字节、仅表头或 46 因子缺少净值列）抛出 `ValueError`」，不在页面伪造日期、零净值或全缺失指标行；合法的局部归档（如微盘空区间、Small2 仅快照、有效净值搭配空可选 CSV）保持可读。FCF 约束账户视图捕获加载异常并提示，不产生未捕获页面崩溃。

页面所有权从 runner 返回后开始。FCF、微盘、量稳与 46 因子 runner 已直接返回本次计算帧，不从发布后的文件回读；FCF 官方重合度与 46 因子的兄弟目录截面研究汇总仍是独立历史实验。7 个生产回测/研究写入器统一使用 `atomic_file_batch()` 暂存全部产物并最后提交主指标/净值文件，避免半写文件和序列化失败污染旧归档；但跨文件替换仍非内核事务，也不删除历史未启用的可选 CSV。指数择时自定义帧和 FCF 账户归档保留各自契约，不以会话快照宣称归档事务或跨服务器重启持久性。

| 边界 | 已观察到的约束 |
| --- | --- |
| 行情 | `DataHub` 请求记录来源、周期、复权和版本。财务查询需保留 `as_of`。本地 ETF DuckDB 日线为不复权。微盘与自由现金流共用标准交易日历生成日频分片日期。Provider 回退和交易行情取数有各自的路由配置 |
| 存储 | 行情持久化、日线同步库、历史研究帧、账本及资产快照各有读写约定。同步 CLI 按目标分发行情，命令退出时关闭 DataHub 及已打开的存储连接。旧路径、序列的时间索引和 CSV 列名由既有消费者使用 |
| 交易 | 本地回放、模拟券商、QMT 测试盘和资产查询具有不同的权限与状态。订单生命周期和重复提交规则需通过模拟测试验证 |
| 配置和身份 | `DataRouter.DEFAULT_POLICIES` 是 DataHub 默认 Provider 顺序的唯一来源，`datahub.yaml` 经 `inherit_default_routes: true` 仅声明生产覆盖，`trading.yaml` 保持独立显式路由。同步 CLI 的 `--account-id` 作为显式 Tushare Token 传给 DataHub，其余凭证入口包括环境变量和局部 `.env`。资产页面有独立的 MCP 凭证 |
| 可观测性 | Router 使用标准 `logging` 与路由追踪。研究批次与 Router 共享可重试异常分类，调用方保留任务所需的等待间隔。`src/utils/logs.py` 的 Loguru 文件在首条 INFO 或更高级别消息写入时创建，示例 CLI 通过标准输出给出执行信息 |
| 测试 | 常规测试应使用模拟数据。基线发现有旧测试在设置阶段隐式取行情。外部集成测试依赖已配置的服务，单独执行 |
