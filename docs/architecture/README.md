# 架构与治理

本页记录从 `71a0990` 建立的初始架构地图。实施与验证见[进度](progress.md)，待迁移事项见[任务池](backlog.md)，已采纳的口径见[架构决策](decisions.md)。

## 入口与所有权

| 入口或模块 | 职责与公开入口 | 状态及外部契约 |
| --- | --- | --- |
| `app.py`、`src/frames`、`src/charts` | Streamlit 页面编排、输入校验、摘要与作图 | 页面入口持有单标的行情和寻优缓存。已有回测 CSV 用于结果回显 |
| `src/config/strategy.yaml`、`src/utils/load.py`、`src/utils/schemas.py` | 策略参数表单、YAML 读取、UI/回测参数模型 | 回测运行时参数仍由各策略定义，表单字段和运行时参数的同步由维护者负责 |
| `src/strategy`、`src/risk` | Backtrader 策略及研究信号，组合和持仓风险判定 | Backtrader 策略实例持有指标、订单和调仓历史。`RiskManager` 持有触发器相关历史和风险事件 |
| `src/strategy_evaluation.py` | `evaluate_returns()` 计算回测指标与版本化评分，`drawdown_from_nav()` 计算逐期回撤 | 评分公式和字段名属于评价模块。展示字段、负数回撤或正数幅度由各输出契约决定 |
| `src/execution_targets.py` | 交易目标契约、策略目录、交易日历和目标导出 | 持有信号日、执行日、权重校验及明确空仓信号的规则。策略实例持有提交时的订单意图 |
| `src/broker_contracts.py` | 券商请求、事件、协议及终态定义 | 交易引擎、模拟券商和 QMT Adapter 交换同一组模型 |
| `src/trading` | `ExecutionEngine`、`Broker`、`PortfolioLedger` 和回放 | 券商持有实际订单和成交。Ledger 持有虚拟组合归属、现金、持仓及执行对账。QMT 测试盘另有 SQLite 批次日志和重复提交约束 |
| `src/datahub` | `MarketDataService`、`DataRequest`、`DataResult`、`RealtimeDataService` | Router 持有路由与请求追踪。`MemoryCache` 持有进程内缓存，Repository 管理持久化和版本。实时服务从逻辑订阅确定应存在的底层连接，单独记录已打开的 Provider 订阅 ID |
| `src/atomic_file.py` | 同文件系统暂存并发布单个文件 | 写入者负责格式、校验和相关文件的提交顺序。DuckDB 旧分区晋升由首个成功发布者占用目标 |
| `src/datahub/providers` | Tushare、XtQuant、本地缓存、同花顺账本和 QMT 交易适配 | Provider 处理外部字段、认证及连接。`account_assets.py` 持有规范化资产快照的 SQLite 读写，实际资产由外部账户系统持有 |
| `src/utils` | 数据兼容、回测编排、绩效表导出、策略配置读取和佣金 | `DataHubClient` 供旧调用方使用。`backtest_common.py` 提供共享回测与结果表，示例层负责控制台和绘图。既有产物使用原有列名和文件位置 |
| `qmt.py`、`scripts`、`examples` | QMT 命令、数据同步和研究/回测 CLI | 研究产物依赖 CSV、DuckDB、kdb+、JSON 和图片。独立同步任务还受参数、环境变量和 systemd 单元约束 |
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
| `risk` | `utils`，需按具体工具区分基础能力与反向业务依赖 |
| `utils` | `examples`、`datahub`、`risk`、`strategy`、`strategy_evaluation` |
| `examples` | `charts`、`constants`、`datahub`、`risk`、`strategy`、`strategy_evaluation`、`trading`、`utils` |
| `scripts` | `examples`、`constants`、`datahub`、`strategy`、`utils` |
| `tests` | 入口、示例、脚本及应用各层 |

需治理的反向边至少包括 `utils → examples` 以及 `strategy._base ↔ trading.strategies` 的延迟调用。`datahub ↔ trading` 是包级双向依赖，当前适配方向和报价方向分别需要核对。图谱的函数调用视图报告 0 个循环。导入扫描同时发现策略包聚合和双轮配置包聚合参与了强连通分量，需要逐条审计初始化时机和实际使用的符号。`qmt.py` 使用动态加载，图谱还排除了 `examples`、`scripts` 和 `tests/integration`，这些路径用源码和测试补查。

共享回测和研究服务的迁移已移除 `app.py` 与 `src` 对 `examples` 的导入。`tests/architecture_test.py` 检查顶层和函数内的显式导入。

策略与交易层共同使用 `execution_targets`。策略包导入不再加载交易运行时。交易侧的 Backtrader 适配器按需加载策略，既有目标 API 继续可用。

DataHub 的 QMT 交易 Adapter 与执行层共享 `broker_contracts`，导入 Adapter 不会加载交易运行时。交易侧行情服务继续使用 DataHub 请求协议。

## 运行约束

| 边界 | 已观察到的约束 |
| --- | --- |
| 行情 | `DataHub` 请求记录来源、周期、复权和版本。财务查询需保留 `as_of`。本地 ETF DuckDB 日线为不复权。微盘与自由现金流共用标准交易日历生成日频分片日期。Provider 回退和交易行情取数有各自的路由配置 |
| 存储 | 行情持久化、日线同步库、历史研究帧、账本及资产快照各有读写约定。同步 CLI 按目标分发行情，命令退出时关闭 DataHub 及已打开的存储连接。旧路径、序列的时间索引和 CSV 列名由既有消费者使用 |
| 交易 | 本地回放、模拟券商、QMT 测试盘和资产查询具有不同的权限与状态。订单生命周期和重复提交规则需通过模拟测试验证 |
| 配置和身份 | DataHub YAML 管理路由、单位、重试和缓存。同步 CLI 的 `--account-id` 作为显式 Tushare Token 传给 DataHub，其余凭证入口包括环境变量和局部 `.env`。资产页面有独立的 MCP 凭证 |
| 可观测性 | Router 使用标准 `logging` 与路由追踪。研究批次与 Router 共享可重试异常分类，调用方保留任务所需的等待间隔。`src/utils/logs.py` 的 Loguru 文件在首条 INFO 或更高级别消息写入时创建，示例 CLI 通过标准输出给出执行信息 |
| 测试 | 常规测试应使用模拟数据。基线发现有旧测试在设置阶段隐式取行情。外部集成测试依赖已配置的服务，单独执行 |
