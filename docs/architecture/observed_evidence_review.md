# Observe 证据复核

本记录是源码审查依据，不是正式 AOCI Whole-Index、Entry、Attestation 或对齐证明。
复核对象来自 2026-11-30 当前工作树的 `scope status --json`：7 个新增测试、25 个修改测试、2 个已不存在的观察路径，共 34 项。
业务基线为 `5e0a2e9`；本次另外补齐两个研究 CLI 的客户端所有权，并更新对应日历测试。

## 证据绑定与边界

- 对 25 个修改文件，用 `.aoci/baseline.json` 的旧 SHA256 找到真实历史源码，逐个比较该版本与当前文件。表中的提交简称均指已通过 SHA256 核验的旧版本，不是按提交日期猜测的基线。
- 对 7 个新增测试读取完整源码；对修改测试读取全部变化、被截断的补充段及决定契约的关联源码。大文件的未变化实现不作为新的语义推断来源。
- 图谱使用 `stock-governance-next-7lTPcV`、Tier 2、generation `2026-11-29T17:40:32Z`。32 个现存测试无已记录解析缺口；这不证明覆盖完整。脚本与文档被排除，采用直接源码证据。两条不存在的 QMT 路径没有当前图谱源码，使用真实历史及相邻仓库的匹配文件核验。
- 核对 `atomic_file`、DataHub 重试、日志、服务工厂、分钟缓存版本、研究数据准备、财报可见时点、双轮池文件、Ledger 读取与清仓预留的实际实现。测试保留的差异口径不被合并为同一业务概念。
- 复核范围由原有 Scope 和批准政策决定。测试继续使用 Observe 角色，正式条目由 AOCI 后续批次创作。

## 新增测试

| 路径 | 本次读取确认的契约及影响 |
| --- | --- |
| `tests/architecture_test.py` | 显式导入与 AST 约束评价层、策略目录、行情转换、资源清理、SDK Adapter、交易目标及账本边界；检查本地服务组装、池文件消费者及原生 Streamlit 宽度。只约束这些可检查形式，不宣称完全覆盖动态导入或全库并发。 |
| `tests/atomic_file_test.py` | 只有写入成功才替换目标；写入失败保留原文件；禁用替换时首个发布者胜出。与单文件原子发布契约一致，不等于多文件事务。 |
| `tests/logs_test.py` | 独立进程导入不创建日志目录，低于文件阈值的消息不落盘，首条 INFO 创建导入时工作目录的日志。改变 cwd 不改变已配置文件位置。 |
| `tests/repository_service_lifecycle_test.py` | 本地工厂不配置远程 Provider，失败时接管并关闭 Repository；部分构造和关闭失败不跳过其他资源；旧分钟、刷新和 legacy 因子来源校验继续有效。 |
| `tests/research_daily_calendar_test.py` | 两个日频研究入口消费 DataHub 的标准交易日历，排序去重后仅调度开市日；本轮补齐正常、八个异常阶段及等待其他 worker 完成后关闭自建客户端的验证。 |
| `tests/research_fetch_retry_test.py` | 日频分区短暂故障可恢复，权限失败不重试、不产生文件；财报重试耗尽保留最后异常且不再等待。调用方的等待间隔仍与 Router 分层。 |
| `tests/sector_rotation_dual_cli_test.py` | 双轮池复用、刷新、BOM、失败时原文件保护；默认客户端与借入客户端所有权；CLI/page 的构造、查询、提前返回关闭；周频只有显式 commit 才写状态。 |

## 修改测试

| 路径 | 旧源码提交 | 本次变化确认的契约及影响 |
| --- | --- | --- |
| `tests/auction_tick_organize_test.py` | `71a0990` | 解压失败不发布竞价帧或 sidecar；成功保留成员来源，已有分区不重复启动解压进程。 |
| `tests/base_test.py` | `ae013f2` | 从隐式真实行情迁移到固定模拟涨跌序列；测试使用项目佣金，去掉依赖测试后共享结果状态的验收。 |
| `tests/bigqmt_client_test.py` | `ae013f2` | SDK 与 timeout 注入客户端构造，查询不再携带组装参数；测试登记客户端关闭。 |
| `tests/datahub_test.py` | `71a0990` | 凭证优先级和配置隔离、组装失败所有权、Tick 买卖盘、仅下载缺失证券、缓存 none 口径与底层来源、全部资源关闭；实时流共享、重入、重连、句柄取消重试及观察者错误隔离。 |
| `tests/duckdb_sync_test.py` | `ae013f2` | 同步保存实际备用 Provider 来源；KDB 单目标不打开 DuckDB；各目标按周期接收同一批数据；发现、初始化和配置失败释放已取得资源；保留显式凭证优先级。 |
| `tests/free_cash_flow_test.py` | `ae013f2` | 财报先按披露时点选择可见版本；legacy 加载仍保留原修订口径。市场快照消费调用方行业政策，不把严格空标签与历史回退标签混为同一规则。 |
| `tests/holding_risk_test.py` | `efffae4` | 资产表尚未创建时读写边界；并发清仓只允许一项预留；超时后通过成交事件对账而非重复提交，行情失败关闭服务，不抹掉已完成对账状态。 |
| `tests/industry_history_test.py` | `b0f8d94` | 只重试暂时不可用的那一页并关闭线程客户端；返回其他证券的无效页不重试、不发布脏结果。 |
| `tests/intraday_all_factor_backtest_test.py` | `9cded8e` | CLI 与页面共用产物流水线、本地日历和原始日线，不改 `sys.argv`；CSV、因子表、来源及指标清单一致。已结束持有期才进入历史方向训练。 |
| `tests/ma_test.py` | `4004c15` | 对全部 28 个均线周期验证实际结果、非空收益及回撤，不只验证返回 DataFrame。 |
| `tests/macross_test.py` | `4004c15` | 对四个快慢线组合验证实际结果、非空收益及回撤。 |
| `tests/micro_cap_timing_plus_test.py` | `ae013f2` | 页面与 CLI 的四份结果内容一致，仅保留已有 BOM 差异；信号日期及五项评价字段保持原契约。 |
| `tests/processing_metrics_test.py` | `b4832d5` | 请求周期及凭证传入、全部结果关闭、行情日期与 attrs 保留、Feed 的同日唯一性可选契约、图表不修改输入、处理层导入不加载 Streamlit。 |
| `tests/rotation_backtest_common_test.py` | `ae013f2` | 计算从共享业务模块导入，绘图仍归示例层；字体配置只在显式绘图上下文启用。 |
| `tests/rotation_turtle_backtest_test.py` | `b4832d5` | 海龟 CLI 与共享服务发布同一组六份 CSV/PNG，逐字节核对。 |
| `tests/sector_rotation_dual_test.py` | `ae013f2` | 近期/显式刷新绕过 DataHub 内存缓存，历史 pickle 兼容及截断重新发布；暂时错误的 backoff/throttle 保留，权限失败不重试。 |
| `tests/sector_rotation_test.py` | `4004c15` | 参数以 Backtrader `p` 为权威，传入值同时驱动动量和波动指标，不再检查平行参数对象。 |
| `tests/small_cap_test.py` | `ae013f2` | 页面和 CLI 使用共享起点股票池过滤；只为候选及指数获取预热行情；无合格股票、快照或行情失败都释放客户端。 |
| `tests/strategy_evaluation_test.py` | `b4832d5` | 保留不同曲线峰值起点、缺失值、全损及溢出规则；补充索提诺和胜率沿用历史阈值及计数，不能用评分语义替代。 |
| `tests/strategy_management_test.py` | `efffae4` | 跨连接写入期间 Ledger 单次读取仍是同一快照；下次读取才看到新持仓。 |
| `tests/streamlit_strategies_test.py` | `71a0990` | 原生 ECharts 与输入缓存、策略目录/YAML/页面身份一致；页面标签保留旧持久化 ID；会话凭证不修改进程环境。 |
| `tests/trading_execution_test.py` | `9cded8e` | 交易活动使用 Ledger 公开读取接口，回放保留 CSV 列顺序；引擎构造失败按 Ledger、行情服务的顺序释放。 |
| `tests/trading_strategies_test.py` | `9cded8e` | 订单提交意图包括未成交的强制空仓信号；重复跟踪不会重复计数，多标的通知仅移除对应订单；目标通过标准权重契约验证。 |
| `tests/turnover_stability_test.py` | `b4832d5` | 指数权重查询关闭后才发布缓存，第二段查询失败不产生文件，已有缓存不再组装客户端。 |
| `tests/turtle_trading_test.py` | `4004c15` | Backtrader `p` 参数实际驱动突破、退出与 ATR 指标，删除平行参数权威的测试依赖。 |

## 已不存在的观察路径

| Observe 路径 | 可核验的真实旧来源 | 读取到的语义 |
| --- | --- | --- |
| `qmt-adapter/qmt_data_gateway_test.py` | `e90d498:tests/qmt_data_gateway_test.py`；`/data1/qmt-adapter/qmt_data_gateway_test.py`；6979 字节 | FakeContextInfo 驱动的 Adapter 方法/参数限制、NumPy/Pandas/NaN 序列化、本地 HTTP 服务生命周期、认证和错误参数响应。 |
| `qmt-adapter/qmt_fetch_data_test.py` | `e90d498:tests/qmt_fetch_data_test.py`；`/data1/qmt-adapter/qmt_fetch_data_test.py`；2171 字节 | 证券/日期格式、借入 Fake client 的行情请求参数、列转换及策略加载委托。 |

旧源码 SHA256 分别为 `c0400ac19c789df26dbcad71b0fc1ad16f46ac31b47a9dd9ef0a6a1535a68b3e` 和 `c300e1b8c64cae5363364f23d3d8146e9234508cce5dc5316041592ec715b64b`，与 Baseline 一致；历史 Git blob 与相邻仓库现存文件逐字节相同。

`e90d498` 在 2026-05-15 添加旧 `tests/` 路径，`7c7bce0` 在 2026-05-21 删除它们，提交说明为迁出到独立 QMT Adapter 仓库。当前 `.gitignore` 排除 `qmt-adapter`，隔离树没有该目录，因此这些旧 Observe 指纹被报告为 removed。不能从这些证据推断原工作目录何时消失，也不能把本轮审查解释为删除了功能。没有运行旧 HTTP 用例或修改相邻仓库。

## 正式认知的后续动作

隔离工作区已通过 `scope acknowledge` 确认这 34 项证据。事务同时将 `tests/__init__.py` 的原始字节指纹从 CRLF 刷新为 LF，规范化指纹相同。核验确认待审数归零，其他文件指纹、Scope、批准政策及索引内容一致。当前 Guide 已进入正式条目创作。
