# 治理进度

## 2026-11-29 回测净值回撤与初始地图

- 在 `refactor/architecture-governance` 隔离工作树以 `71a0990` 为基线。主工作树的资产管理、止损和示例结果改动未纳入本批。
- 建立模块、依赖、状态所有权、运行约束、架构决策与任务池。按 213 个 Git 跟踪的 Python 文件扫描显式依赖。对评分和回撤使用图谱调用链及源码交叉检查。
- 基线离线套件在收集 `streamlit_strategies_test.py` 时遇到 ECharts 组件注册错误。排除该文件及外部集成测试后，基线 277 项通过、9 项失败。测试失败已经记入任务池。
- 将应用回测净值回撤归入 `src.strategy_evaluation`，迁移评分、回测、旧产物恢复和示例。针对原有入口的 5 项评价契约测试先在基线通过，再开始迁移。
- 从 `HEAD` 读取旧公式进行独立数值对照。780 组评分结果完全一致，259 组图表和量稳研究样本在预期精度内一致，包括空序列、总损失、缺失值与溢出。
- 11 个相关测试文件中 95 项通过。按同一排除口径复跑离线套件，280 项通过，剩余 9 项失败与基线相同。

## 2026-11-29 均线优化用例离线化

- 两个用例共享同一组模拟日线和项目佣金模型，移除测试基类的外部行情请求、废弃 YAML 读取及仅检查结果类型的钩子。
- 分别验证 MA 的 28 个周期及 MACross 的 4 组长短周期有结果，并检查收益和回撤列。两个用例在 pytest 中通过，在禁用 IPv4/IPv6 连接的 `unittest` 进程中也通过。

## 2026-11-29 统一图表渲染并恢复测试收集

- 将 13 个图表入口迁移到已锁定的 Streamlit 原生 ECharts，删除 `streamlit-echarts` 依赖并通过 `uv lock --check --offline`。
- AppTest 核对缩放选项、堆叠权重、历史回撤数值和图表名称。使用模拟行情运行浏览器冒烟检查，5 张图表正常绘制，浏览器控制台无错误。服务器仍报告现有表格宽度参数的弃用提示。
- 完整收集普通测试套件后，289 项通过、7 项失败。剩余失败属于 QMT/DuckDB 注入和轮动/海龟测试，均在初始基线中复现。

## 2026-11-29 回测订单终态关联

- 在 Backtrader 模拟券商源码和双行情源用例中确认，终态回调保留订单引用号并携带副本。原先按对象地址识别最近订单，导致该订单一直占用策略的挂单判断。
- 共享基类改为按引用号清理对应订单，删除海龟子类的重复挂单初始化。双行情源测试先复现错误，再通过，且旧海龟加仓测试再次达到 3 个单元。
- 均线 CLI 的目标验证覆盖证券目标及明确的零权重空仓信号。策略执行、加仓、均线、风控、ETF 和页面的 64 项针对性测试通过。陈旧参数属性断言单独处理。

## 2026-11-29 策略参数测试迁移

- 轮动和海龟的用例从已移除的私有属性迁移至 Backtrader `p`。同时验证注入周期已用于构造动量、波动率、通道和 ATR 指标。
- 普通测试全量复跑共 293 项通过、4 项失败。剩余失败都来自初始基线中的 QMT/DuckDB 兼容问题。外部服务集成用例单独保留。

## 2026-11-29 DataHub 行情兼容与离线基线恢复

- 在 Adapter 读取缺失证券后补下载，并验证收盘归档和批次重试。标准化层保留 Tick 成交价和买卖第一档，同步入口消费标准结果。板块列表经 DataHub 路由，覆盖桥接端及官方 SDK 签名。
- 复核同步 CLI 和证券发现入口的合成分组，保留 Tushare 同步契约。保留 `TICK_FIELDS` 公开导入路径。修复基线中测试使用过时注入方式的问题。
- 53 项定向测试通过。普通离线套件 301 项及 30 项子测试通过，仍有 8 条依赖或日期解析警告。
- ETF 示例使用 2025-01-01 至 2025-06-30，并按数据源写入 `/tmp/stock-governance-etf-yqWE5S` 的子目录。Tushare 生成回测结果，QMT 在 75 秒超时后退出，cache 因缺少 `data/etf.duckdb` 返回数据源不可用。

## 2026-11-29 迁移共享回测流程

- 将五个生产回测模块和两个 CLI 迁移到生产层共享实现。示例内保留控制台格式化及 Matplotlib 导出。对照上一提交，22 个回测函数和 3 个展示函数的 AST 均一致。
- 新增两项依赖测试。生产代码仅允许任务池登记的海龟和研究示例导入。共享回测模块不依赖 Matplotlib、Streamlit 或示例。
- 普通离线测试 303 项及 30 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 归一海龟交易回测入口

- 海龟 CLI 与页面服务共享参数、行情获取、策略运行和结果导出。CLI 和页面保留各自现有的输出目录，图形字体设置局限在导出期间。
- 在相同模拟行情下，迁移前的 CLI、迁移后的 CLI 及页面服务生成相同的 3 个 CSV 和 3 个 PNG。移除显式导入例外，并使权重图测试自行配置中文字体。
- 15 项海龟及架构定向检查通过。普通离线测试 304 项及 30 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 归一微盘择时研究入口

- 将微盘数据准备和策略对照迁至对应生产模块。页面和 CLI 共享回测导出，保留各自的 CSV 编码。移除微盘择时的示例导入例外。
- 独立对照三个计算函数体及模拟数据生成的四份旧 CLI CSV，结果一致。契约测试覆盖页面读回指标和信号。
- 8 项微盘及架构定向测试通过。普通离线测试 305 项及 30 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 46 因子回测脱离 CLI 状态

- 将回测实现、输入默认值和周频日历移至生产层。CLI、页面服务和审计脚本均使用该实现，页面调用不再改写 `sys.argv`。复用 DataHub 的文件哈希函数。
- 使用模拟因子、52 周 IC、交易日历和临时 DuckDB 日线验证两个入口。与旧 CLI 比对，7 份 CSV、DuckDB 分数表和 JSON 指标一致。新版本哈希指向生产实现。
- 普通离线测试 306 项及 30 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 自由现金流共享数据层

- 研究页面、CLI、约束账户示例和候选预览共享日频、参考数据和财务表读取。两种财报修订和行业可用性口径均有回归覆盖。移除自由现金流的示例导入例外。
- 独立对照旧 CLI 的五张股票面板、市场快照、指数收盘和基准映射，结果一致。
- 13 项自由现金流及架构定向检查通过。普通离线测试 308 项及 30 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 归一量稳换手率研究入口

- CLI 与页面共享取数、因子、组合、参数扫描和 CSV 导出。CLI 的绘图和权重文件由 CLI 生成。移除应用对示例导入的最后一条例外。
- 用 80 只模拟证券覆盖样本内和样本外区间。可选指数和参数扫描开关同时开关时，CLI 与页面合计 55 个产物与各自旧版逐字节一致。
- 通过本地 Streamlit Agent API 点击页面回测按钮，开启两项可选计算并返回 11 张表。服务器报告现有表格宽度参数弃用提示。
- 普通离线测试 308 项及 30 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 拆除策略与交易目标转换的循环

- 策略基类持有提交时的订单意图。交易目标、策略目录、日期校验和 CSV 导出归入共享模块，保留策略方法及交易侧公开导入。
- 13 个迁移定义的 AST 与旧版一致。独立进程验证导入策略不会加载交易运行时，并检查公开导入指向共享实现。
- 28 项定向测试通过。普通离线测试 309 项及 30 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 行情同步来源

- 同步批次使用 DataHub 返回的来源。离线测试将同一证券先后经主源和备用源写入临时 DuckDB，核对 upsert 后的 `source`。
- 37 项同步和 DataHub 定向检查通过。普通离线测试 310 项及 32 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 研究凭证按服务隔离

- 指数择时、双轮页面、示例和周度脚本采用同一凭证解析规则。指数择时的显式凭证传给本次 Provider。双轮 CLI 使用原有 YAML 服务配置。
- 本地 Streamlit Agent API 点击指数择时运行按钮，模拟 Provider 验证接收页面凭证和原进程环境并返回行情。服务器报告现有表格宽度参数弃用提示。
- 60 项定向检查通过。普通离线测试 313 项及 32 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 应用打包与运行资源

- 基线 wheel 缺少策略、工具、图表及其配置和字体。包发现覆盖生产模块和示例，补齐运行资源及应用入口。应用从入口路径加载策略配置。
- 从 sdist 构建 wheel 并安装至独立目录。用已有依赖环境从仓库外运行已安装入口，验证 AppTest K 线、两套配置、字体及两个示例导入。已通过离线锁文件检查和 12 项架构、页面定向测试。

## 2026-11-29 ETF 缓存复权与行情溯源

- 本地 Provider 过滤复权列，标准及回测行情保留来源、周期、复权和版本。使用同标的、同日且价格不同的复权行验证选择口径。
- ETF 示例按相同日期区间及独立目录运行。Tushare 实测每标的返回 117 日并生成产物。模拟混合口径 DuckDB 每标的返回 129 条不复权记录并生成产物。QMT 在 75 秒退出。日志及产物在 `/tmp/stock-governance-etf-verify-hcnEnA`。
- 普通离线测试 313 项及 32 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 DataHub 与交易运行时解耦

- QMT Adapter、执行、账本和模拟券商使用独立券商契约。验证导入 Adapter 时未加载交易包，且交易公开名称与共享类型一致。
- 74 项交易及架构定向测试通过。普通离线测试 314 项及 32 项子测试通过，仍有 8 条依赖或日期解析警告。
- 额外使用 Python 3.12.15 从锁文件离线创建非 editable 的临时环境，确认独立安装的应用、示例、配置和字体可从仓库外加载。

## 2026-11-29 DataHubClient 统一生产装配

- 显式 Token 和超时由 YAML 服务装配注入。QMT 优先级复用配置中的备用源、重试和空结果策略。模拟测试覆盖自定义路由、缓存和配置复用。
- 按三种模式重复 ETF 示例，Tushare 和模拟 cache 各 10 个产物与上一批逐字节一致，QMT 仍在 75 秒退出。日志及产物在 `/tmp/stock-governance-etf-routing-D1fub7`。
- Python 3.12.15 和干净安装的 Python 3.13.15 各通过 315 项普通离线测试及 32 项子测试。两个运行分别有 8 条和 10 条警告，额外两条为首次加载 Backtrader 的转义提示。Python 3.13 也从仓库外成功加载已安装应用、示例、配置和字体。

## 2026-11-29 页面宽度参数

- 迁移应用及页面中的 25 个宽度参数，新增 AST 回归约束。
- 量稳页面用本地 Streamlit Agent API 重跑，11 张表正常返回，服务器未报告宽度参数弃用警告。
- Python 3.13.15 普通离线测试 316 项及 32 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 回测表补充指标归一

- 共享回测及神秘螺旋回测直接使用评价层计算索提诺、胜率和回撤。保留原表列、空样本和指标阈值语义，移除 Empyrical 的备用公式。
- 在 108 个样本逐一对照旧兼容类，每个样本的 12 项数值和序列检查一致。23 项评价、策略及页面定向测试通过。
- Python 3.12.15 普通离线测试 318 项及 32 项子测试通过，仍有 8 条依赖或日期解析警告。

## 2026-11-29 双轮行业 ETF 的缓存刷新

- 近期和显式刷新请求同时跳过磁盘、内存缓存。使用真实 DataHub Service 和模拟 Provider，验证即使预先命中内存缓存也能读到后续版本，且原缓存值不变。验证旧文件可读及截断缓存可以重建。
- 62 项定向检查通过。Python 3.13.15 普通离线测试 320 项及 32 项子测试通过，仍有 8 条警告。
- ETF 动量示例以三种模式运行。模拟混合口径 DuckDB 的 10 个产物与同环境基线逐字节一致。Tushare 和 QMT 在变更前后的环境中均被沙箱的本地 Redis 连接限制阻断。日志及产物在 `/tmp/stock-governance-etf-cache-5bpb2aya`。

## 2026-11-29 单文件发布

- DuckDB 帧、双轮 ETF 历史缓存和竞价整理脚本使用共享暂存及发布。测试覆盖发布前可见性、写入异常清理、先提交者获胜，以及解压失败后的归档重跑。
- 68 项定向检查通过。含归档重跑测试的 Python 3.13.15 普通离线套件通过 323 项及 32 项子测试，仍有 8 条警告。

## 2026-11-29 行情和券商 SDK 导入边界

- 源码、调用图和文档核对后删除旧 `BigQmtBroker`。架构检查覆盖应用、生产模块、脚本和示例，能拒绝旧基线中的越层 SDK 导入。模拟计划的禁止提交、确认、幂等和超时测试继续通过。
- 65 项定向检查及 19 项子测试通过。Python 3.13.15 普通离线套件通过 324 项及 32 项子测试，仍有 8 条警告。

## 2026-11-29 提交钩子执行架构测试

- 完整配置通过 `pre-commit validate-config`。隔离执行本地钩子，现有工作树的 8 条架构检查通过，带旧 SDK 导入的基线被拦截。
- 全量钩子需要初始化既有格式化仓库。当前沙箱无法解析 GitHub，运行在初始化 isort 时停止。

## 2026-11-29 单标的页面的缓存所有权

- 将两处 Streamlit 缓存迁到页面入口。AppTest 验证重复提交复用行情和回测，修改手数只重算回测。独立对照的两张图表、结果表和摘要指标与基线一致。
- 19 项定向检查及 3 项子测试通过。Python 3.13.15 普通离线测试 326 项及 32 项子测试通过。Pyrefly 的 4 条既有诊断保持一致。沙箱禁止绑定监听端口，页面验证使用 AppTest。

## 2026-11-29 延迟创建文件日志

- 共享 Loguru 在首条 INFO 或更高级别日志写入时创建文件。隔离进程验证导入和 DEBUG 日志无需创建目录，切换工作目录后仍写入原位置。
- 18 项定向检查及 5 项子测试通过。Python 3.13.15 普通离线套件通过 327 项及 32 项子测试，仍有 8 条既有警告。

## 2026-11-29 同步 CLI 的目标分发和生命周期

- 复现了 KDB-X 单目标写入后误查 DuckDB、文档中的 tick 参数被拒、初始化失败未关闭连接，以及非法环境值绕过 CLI 错误处理。模拟验证了 KDB-X 单目标分钟和 tick、双目标日线、部分初始化清理、失败退出码及旧凭证参数的优先级。
- 31 项定向检查及 2 项子测试通过。Python 3.13.15 普通离线套件通过 335 项及 32 项子测试，仍有 8 条既有警告。目标分发测试使用模拟 KDB-X。

## 2026-11-29 研究查询的重试边界

- 迁移双轮、微盘、自由现金流和逐股中信行业。模拟故障验证原有退避及节流、权限错误立即返回、成功分片可断点续跑、中信分页仅重试失败页，以及最后一次失败后立即返回底层异常。
- 76 项定向检查通过。Python 3.13.15 普通离线套件通过 342 项及 32 项子测试，仍有 8 条既有警告。
- ETF 动量示例以三种模式运行。模拟 DuckDB 的 10 个产物与前次逐字节一致。Tushare 和 QMT 均遇到同一 Redis 沙箱限制。日志及产物在 `/tmp/stock-governance-retry-etf-zeVtUP`。

## 2026-11-29 日频研究的交易日历

- 基线的微盘命令访问旧 `cal_date` 列失败，自由现金流命令在 Provider 返回闭市记录时仍调度该日。两个入口现在共用开放交易日筛选，并保留日期分片和微盘 CSV 格式。
- 70 项定向检查通过。Python 3.13.15 普通离线套件通过 344 项及 32 项子测试，仍有 8 条既有警告。

## 2026-11-29 实时订阅部分失败恢复

- 逻辑订阅决定所需连接。故障注入验证部分订阅失败的回滚、共享连接保留、立即回调取消、重连失败后的重试和取消、以及 Provider 取消异常时的关闭处理。
- 只读核对三份旧股票基础快照，各 5,919 行，均含 `T600018.SH`。已将归档标识与内部代码的兼容决策登记在任务池。
- 43 项定向检查通过。Python 3.13.15 普通离线套件通过 350 项及 32 项子测试，仍有 8 条既有警告。订阅验证使用模拟 Provider。

## 2026-11-29 XtQuant 订阅句柄清理

- 从包含治理改动和资产功能的 `efffae4` 建立隔离 worktree。SDK 取消失败时停止旧回调，服务可建立替代订阅。Adapter 继续清理同组其他句柄，并只重试 SDK 报告失败的句柄。
- 在旧基线上复现多标的部分登记失败、部分取消后重试和取消失败后订阅替代连接。另验证原生 SDK 的 `-1` 失败值。桥接库的远端释放确认仍需独立联调。
- 43 项 DataHub 与架构定向检查通过。Python 3.13.15 普通离线套件通过 366 项及 32 项子测试，仍有 8 条既有警告。

## 2026-11-29 实时行情分发与同步回调

- 基线复现 quote 和 tick 共享标的时的重复通知、同步回调内重复开启连接，以及重连中取消后仍开启其他标的。服务现在按登记键和当前连接分发，并在 SDK 返回前记录正在开启的连接。
- 验证两类订阅各自收到一次事件，旧连接延迟事件被丢弃，回调内增删观察者正确复用和释放底层句柄。回调得到的事件类型仍采用已有载荷判定。
- 47 项 DataHub 与架构定向检查通过。Python 3.13.15 普通离线套件通过 370 项及 32 项子测试，仍有 8 条既有警告。

## 2026-11-29 账户快照与清仓日志

- 迁移快照查询和清仓 SQLite 操作。基线复现了首次写入缺表、重复提交被拦截时已对账终态回滚。模拟测试还验证并发确认只取得一次提交位置，提交结果返回已先行对账的终态。
- 用旧版本生成快照、净值历史、止损规则和清仓记录。新版本可读取和更新这些记录，表结构一致，重复手动确认保持一条记录。
- 普通离线套件通过 375 项及 32 项子测试，仍有 8 条既有警告。

## 2026-11-29 组合账本查询与回放资源

- 策略管理经账本读取一致快照。回放从账本读取成交与公司行动代理表，连接和 SQLite 同步选项由账本管理。故障用例复现旧版初始化引擎失败时连接未关闭，并验证新版关闭顺序。
- 用离线日线对照旧版和新版的有成交、空仓回放。各七份产物逐字节一致，指标只有预期的执行源码指纹变化。并发写入用例验证同一次策略查询始终读取同一个事务快照。
- 83 项定向检查及 27 项子测试通过。普通离线套件通过 377 项及 32 项子测试，仍有 8 条既有警告。

## 2026-11-29 内建策略目录

- 执行 CLI、回测页面和策略管理读取同一目录。执行 CLI 的 16 个策略、回测页面标签、默认策略档案和自定义标签解析与旧版对照一致。
- 48 项定向检查及 22 项子测试通过，含策略管理页面的 AppTest。Python 3.13 普通离线套件通过 379 项及 32 项子测试，仍有 8 条既有警告。

## 2026-11-29 单标的行情快照和回测输入

- 在基线复现成功、空结果和异常路径均未关闭行情客户端，以及 K 线渲染写回输入表。页面改为缓存标准 OHLCV，渲染与回测各自转换，旧查询辅助函数沿用中文表和空表约定。
- 用带收盘时刻的日线、周线和月线模拟行情对照基线。图表选项和回测汇总逐字节一致。AppTest 验证缓存命中和参数变化重算。沙箱禁止监听本地端口，页面验证在进程内完成。
- 普通离线套件通过 383 项及 35 项子测试，仍有 8 条既有警告。加入行情转换模块的依赖约束后，12 项架构测试通过。
- Pyrefly 保留基线中 Backtrader 动态参数的 4 条诊断，本批未新增诊断。

## 2026-11-29 DataHub 关闭和请求所有权

- 用模拟 Repository 和 Provider 复现首次关闭出错时跳过后续资源。现在保持关闭顺序，重复登记的实例只关闭一次，并在全部尝试后抛出首个错误。
- 清仓报价失败时释放客户端，模拟用例验证清仓记录和委托仍为空。量稳指数权重查询成功后释放客户端并发布缓存，部分请求失败时不发布。
- DataHub、清仓、量稳和架构定向测试通过 76 项。本批文件 Pyrefly 无诊断。普通离线套件通过 387 项及 35 项子测试，仍有 8 条既有警告。

## 2026-11-30 Small Cap 数据准备与资源所有权

- 基线复现页面与 CLI 在空池异常时均未关闭客户端。两个入口现共用股票池过滤和行情准备，保留候选的原行序、两只市场指数和 200 自然日预热区间。
- 模拟测试覆盖空池、快照请求失败和行情请求失败。30 项定向检查及 2 项子测试通过，含原页面回测和产物重载。
- CLI 与页面分别执行模拟回测，含实际成交的九份产物及查询参数与旧版逐字节一致。独立复审未发现阻断缺陷，并核验成功、空池及查询异常的资源关闭。普通离线套件通过 390 项及 37 项子测试，仍有 8 条既有警告。
- Pyrefly 保留基线中 Backtrader 动态参数的 2 条诊断，本批未新增诊断。

## 2026-11-30 DataHub 组装失败清理

- 基线复现后续 Provider 构造失败、路由或缓存配置失败、兼容客户端初始化失败时的资源泄漏。工厂、Facade 和客户端组装已迁移到共享清理规则，原关闭循环由该规则替代。
- 测试覆盖清理再次失败时保留原构造异常、不同资源全部关闭，以及成功组装后的资源转交。初步定向检查通过 84 项及 4 项子测试。完整离线套件通过 397 项及 39 项子测试，仍有 8 条既有警告；本批文件 Pyrefly 无诊断。
- 独立复审与 21 项故障探针未发现阻断问题，另核验构造与清理复用同一异常对象时可正常结束。
- ETF 动量示例分别以 Tushare、QMT 和 cache 模式执行。前两种模式均受沙箱 Redis 连接限制，日志按数据源保存。cache 使用模拟 DuckDB 日线，十份产物与基线逐字节一致。验证目录为 `/tmp/stock-datahub-construction-etf-ii2W1o`，真实 `data/etf.duckdb` 尚不存在。

## 2026-11-30 双轮池文件与研究客户端

- 基线复现热度 CLI `--help` 的失效导入，以及三个 CLI 在成功、查询异常和周频提前返回时未释放客户端。三个池调用方现共用 Loader 的复用和刷新政策，原重复分支已删除。已有 CSV 读取失败不自动重建，刷新失败或写入中断不覆盖旧文件。
- 保留页面 UTF-8 BOM、两个 CLI 普通 UTF-8、原文件路径、筛选参数和周频 `--commit` 语义。热度评估通过共享解析入口注入环境或 `.env` 凭证，不再依赖已删除函数或改进程环境。Loader 区分自建与借入客户端，非法构造参数在创建客户端前失败。
- 模拟回测、周频试算及提交、热度评估和页面回测共 25 份产物及控制台文本与基线逐字节一致，查询参数不变，唯一生命周期差异是 CLI 客户端关闭一次。热度基线在探针中仅补回空凭证函数以执行原计算，实际入口失效由独立 `--help` 测试验证。对照目录为 `/tmp/dual-cli-comparison`。
- 普通 Python 3.13 离线套件通过 417 项及 54 项子测试，仍有 8 条既有警告。本批生产文件及新增测试的 Pyrefly 检查无诊断，新增 AST 约束禁止池消费入口重新实现筛选和缓存政策。
- 独立只读复审未发现阻断问题，另有 37 项模拟探针通过，包含 BOM 交叉读取、部分写入及发布失败、完整热度分支和借入对象所有权。
- ETF 动量三种模式已执行，Tushare 和 QMT 仍受沙箱 Redis 连接限制，cache 使用模拟 DuckDB 完成回测，十份产物与前批逐字节一致；按数据源保存日志和产物在 `/tmp/dual-cli-etf-validation`。未修改真实账户或数据源配置。

## 2026-11-30 本地服务组装与日内缓存身份

- 基线复现分钟连接配置失败、第二个本地资源组装失败和首项关闭失败时的泄漏。新增 `create_repository_service()` 复用 DataHub 失败清理规则，七个生产消费者的八处空 Router 组装全部迁移，原配置驱动服务的外部 Repository 转交契约不变。
- 日内刷新保持运行期分钟、竞价的关闭顺序，并在后续构造失败时释放此前已取得的服务。竞价构建和历史研究覆盖缺数据、校验失败及正常退出；分钟构建的输出目录失败也覆盖在生命周期内。未添加新的模块层或调用兼容别名。
- 将已核验行为等价的分钟 Repository、分钟 builder 和 refresh builder 精确源码身份集中登记。普通分钟、刷新及 legacy Parquet 缓存继续读取，公式、快实现、快照、输出及证券集合校验不变。新增回归用例拒绝未知源码和其他来源篡改。
- 模拟真实分钟与竞价行情，两个构建 CLI 及完整刷新分别完成首次计算和缓存重跑。四份因子表、类型和存储元信息逐项精确一致，控制台、覆盖表和输入快照逐字节一致。JSON 仅变更实际源码及输出文件指纹。同版本同输入的独立写入控制也产生不同 DuckDB 字节，因而没有把文件 SHA 相同当作本批验收结论。验证与对照记录在 `/tmp/local-service-comparison`。
- 实测旧因子文件与更新后的父清单可以使用 `--base-root` 生成复用子批次，两份父因子文件均以相同字节复用，并保留原 producer 信息。未知的不等构建身份仍拒绝，完全相等的原契约不改变。
- 独立复审未发现阻断缺陷，另验证 47 个篡改案例拒绝、10 个历史或当前来源组合通过，以及新增父版本条件的 36 种组合和 7 个实际模拟场景。复审指出的 AST 别名和间接构造盲区已通过已迁移调用方的类型引用约束及五种回归样例补齐。
- Python 3.13 普通离线套件通过 431 项及 73 项子测试，保留 8 条既有警告；本批所有 Python 文件的 Pyrefly 检查无诊断。没有读取或修改真实账户及行情。

## 2026-11-30 实时观察者错误隔离

- 基线复现单个观察者抛错会中断共享 quote/tick 流；SDK 在订阅返回前触发回调时，观察者异常会被误包装为订阅创建失败。异常政策集中到 `RealtimeDataService` 的单次用户回调边界，不新增包装层、队列或执行器，不要求各调用方自行捕获。
- 普通异常记录逻辑 ID、登记类型、证券和真实 traceback，其余有效观察者及后续消息继续分发；失败的观察者不自动取消或重试。进程控制异常不吞，服务规范化及外部 Provider 生命周期错误保持原契约。回调内部触发生命周期错误仍在回调边界隔离，已完成的状态变化不回滚。
- 十项持久回归覆盖 quote/tick、立即回调、取消自己及其他观察者、重连后的旧连接隔离、SDK 工作线程、进程控制异常、取消失败关闭重试、事件规范化及构造失败、SDK 在回调完成后再失败。生产模块仅 `_on_provider_event` 方法改变，其余十五个方法的 AST 与基线一致。
- 独立只读复审无生产阻断问题，另通过五十个模拟边界场景。复审发现的文档调用位置歧义已澄清，并把立即回调释放、回调内 Provider 取消失败、规范化及 SDK 后续失败补入持久测试。
- Python 3.13 完整离线套件通过 441 项及 80 项子测试，仍有 8 条既有警告；两份修改的 Python 文件用相同解释器运行 Pyrefly 无诊断，`git diff --check` 通过。基线与验证日志在 `/tmp/realtime-observer-baseline.log`、`/tmp/realtime-observer-offline-closure.log`，没有访问真实账户或行情。
- 跨线程生命周期竞争仍为独立任务；工作线程回调用例不证明并发订阅、重连和关闭安全。保留 SDK 在订阅返回前回调的行为，不用持锁调用 Provider 的方式换取表面线程安全。

## 2026-11-30 日频研究 CLI 资源释放

- 微盘择时和自由现金流拉取入口在所有结束路径关闭自建 `DataHubClient`。线程池在客户端作用域内退出，日历、参考资料、财报、分区写入和重试沿用既有规则。基线的十项新增关闭断言均未收到关闭调用。
- 并发回归等待线程池收到首个工作线程异常，同时保持另一线程仍在运行。隔离的反例提前关闭客户端后，两条回归均在关闭时点断言上失败。
- Python 3.13 专项通过 15 项，完整离线套件通过 451 项及 80 项子测试，保留 8 条既有警告。三个修改的 Python 文件通过 Pyrefly。本批模拟验证未访问真实行情或账户。

## 2026-11-30 实时订阅并发和关闭

- 旧实现允许规范化尚未完成的订阅越过关闭、用过期键集合取消重新被引用的连接，并让并发等待方在底层开启失败时收到逻辑 ID。旧实现上的五条持久回归均失败。
- 逻辑登记、当前连接和句柄摘除统一在实时服务中更新。普通订阅和重连共用整组连接就绪检查。Provider 调用和观察者回调保持在锁外，回调重入共享未完成的开启，失败后撤回依赖登记。关闭等在途操作退出后清理句柄，已建立流上的回调可以先返回再由关闭线程处理 Provider 清理。
- 独立复审复现重连交错会漏掉已失效证券，也用等待当前回调退出的 Fake Provider 验证了原关闭顺序。修复后，两项反例能分别击中新的持久回归。最终复审验证 11 项并发回归，并复核回调失败回滚、句柄归属、关闭重试和开启结果传递。
- 实时专项通过 36 项及 7 项子测试。Python 3.13 离线套件通过 462 项及 80 项子测试，保留 8 条既有警告。两份 Python 文件 Pyrefly 无诊断。未连接真实 QMT，已建立流上的同步取消和重连仍需部署环境验证。

## 2026-11-30 单次取数与同步客户端所有权

- 旧实现的 11 项回归分别复现查询或发布后没有关闭客户端，以及同步收到假值客户端时意外开启第二个客户端。新增用例也覆盖缓存命中和历史行情借入客户端的既有行为。
- 自由现金流示例与三个 QMT 教程在查询作用域关闭自建客户端。DuckDB/KDB-X 同步的标的发现迁移为接收任务客户端的函数，删去内部实例化路径，保留批量读取所需的 `Instrument` 记录。
- 独立复审通过 21 项定向模拟测试，并用真实 DataHub 包装层和 Fake SDK 验证合约、本地行情在成功、空结果和失败时各关闭一次，注入的 SDK 仍可复用。
- 专项通过 70 项及 2 项子测试。完整离线套件通过 477 项及 80 项子测试，保留 8 条既有警告。九份改动的 Python 文件通过 Pyrefly，五个命令入口的 `--help` 可运行。真实 QMT、Tushare 和 KDB-X 未连接。

## 2026-11-30 同花顺账本超时边界

- 基线用内存 HTTP 传输复现两处错误分类。HTTPX 读取超时触发页面的一般故障提示，MCP 会话的等待期限以嵌套的 `McpError` 传播。两项回归先在基线失败。
- 适配器在连接与会话退出后统一抛出 `TimeoutError`，保留原始异常。回归覆盖 HTTP 超时后的页面提示和已有快照、缩短会话期限、普通协议错误、混合错误组及 HTTP 客户端关闭。查询失败不写入快照。
- 独立复审未发现阻断问题，另通过 12 个模拟探针，覆盖成功返回、外部取消、总期限和清理顺序。相关测试通过 37 项。完整离线套件通过 482 项及 80 项子测试，仍有 8 条既有警告。两个 Python 文件通过 Pyrefly。
- 页面交互由 AppTest 以模拟传输验证。当前沙箱禁止本地监听，运行中的 Streamlit Agent API 验证未完成。未访问实际账户和外部服务。

## 2026-11-30 QMT 测试盘配置与刷新连接

- 基线复现资产刷新与委托对账之间的桥接漂移，以及活跃记录属于另一个账户时仍尝试建立连接。独立复审进一步复现专用地址未设置时，第二次构造 SDK 客户端会重新解析回退地址。最终四项针对性用例先在基线失败。
- 三个环境键集中到无外部依赖的 `QmtAssetConfig`。刷新使用一个只读 Adapter 查询、保存并核对委托，对账借入同一 Adapter。独立对账要求测试盘账户匹配，提交使用同一次读取的账户授权和桥接设置。固定仿真计划仍按原账户校验。
- 持久回归覆盖显式与回退地址、对账失败时保留已保存资产、只读对账、客户端释放以及显式授权匹配。架构检查约束配置键的归属。完整离线套件通过 492 项及 80 项子测试，七个 Python 文件通过 Pyrefly，wheel 包含五个更新的运行模块。
- 页面交互由 AppTest 和 Fake SDK 验证。真实 QMT、Valkey 以及运行中的 Streamlit 服务未参与验收。

## 2026-11-30 QMT 运维 CLI 去重

- 基线的根脚本与技能脚本字节一致。源码、历史调用记录及打包配置复核确认，仓库使用命令行入口，应用 wheel 没有声明 `qmt` 模块。根入口改为执行同仓库的技能脚本，技能内命令实现仍与本批基线逐字节一致。早期同步文档标明已移除的同名历史模块。
- 三种布局的帮助和模拟探活在基线即通过。根入口委托技能脚本及不直接导入 SDK 的两项检查在基线失败、切换后通过。仓库脚本、`python -m qmt` 和技能脚本输出相同帮助文本。
- 独立复审完成 30 组、共 90 次离线命令对照，覆盖参数和退出码、SDK 与部署配置的发现顺序及失败分支。完整离线套件通过 496 项及 80 项子测试，三个 Python 文件通过 Pyrefly。真实桥接和 Windows 盘符自动发现未参与验证。

## 2026-11-30 46 因子结果发现与页面选择

- 最终九项回归在旧版复现七项失败、两项通过。共享目录发现改为带指标优先、刷新目录名倒序、旧默认目录后置；自动加载与页面不再有不同的初始选择规则。发现只检查文件存在和目录名称，不认证指标内容或修改时间。
- 页面只保存所选结果路径，成功运行切换到实际输出，失败保留原选择。候选包含已发现批次、当前输出输入目录及仍可读取的所选路径；添加批次、修改参数和在历史目录与自定义输出之间切换不再意外丢失选择。无候选时不自动加载另一个根目录，目录说明始终取实际结果。
- 自定义输出回切回归曾复现第一版候选遗漏，修复后九项测试通过。独立复审无阻断，另四项 AppTest 时序探针通过，覆盖相对与绝对路径、成功与失败、输入修改和结果增删。此处不是历史目录收藏，自定义路径退出当前输入和选择后须重新填入才列为候选。
- 隔离树 Python 3.13 离线套件通过 505 项及 80 项子测试，保留八条既有警告；定向检查通过 19 项，wheel 内两个生产模块与源码逐字节一致。沙箱禁止本地监听，交互由 AppTest 验证，未连接真实行情或账户。

## 2026-11-30 治理改动合回主工作目录

- 按用户要求将隔离树的最新改动合回 `/data1/stock-backtrader-webapp`。主目录此前已包含至 `fefb047` 的业务改动，本次补入 `66bc39b` 的 QMT CLI 去重和已复审的 46 因子选择修复、测试及说明。保留主目录既有修改和本机技能链接；仅换行不同的原文件不覆盖。
- 对照隔离树的 514 个跟踪及新增路径，除另行维护的 AOCI 资产和追加的进度记录外，业务内容无差异。合回前受影响文件的副本保存在 `/tmp/merge-back-20261130-preimage`。
- 主目录定向测试通过 40 项，完整离线套件通过 505 项及 80 项子测试；保留八条既有警告。六个 Python 文件 Pyrefly 无诊断，`git diff --check` 通过。日志分别在 `/tmp/merge-back-focused.log`、`/tmp/merge-back-offline.log` 和 `/tmp/merge-back-type.log`。
- 本次为工作目录内容合回；主仓库 `.git` 为只读，未创建合并提交或更改分支历史。未执行真实账户查询、委托或行情刷新。

## 2026-11-30 指数择时自定义结果的会话所有权

- 源码核查确认固定研报 CLI 保存归档，而参数化服务只返回结果表。旧页面在下一次交互或失败后重读归档，自定义结果因此消失。最终八项回归使用基线函数复现六项失败、两项通过；测试进程替换函数，不回退生产文件。
- 页面以一个非控件会话键保存最后成功的自定义结果。修改输入及失败不覆盖它，下一次成功运行替换它；明确清除后才重新读取归档。标的、区间、绩效及来源说明对应实际结果。区间不可选时在控件创建前重置，不保存自定义历史、不改研报文件、不在服务层增加共享状态。
- 独立复审无阻断，两项生命周期探针及四个隔离 AppTest 会话验证有效区间保留、多区间替换、清除与空归档。真实 runner 与注入行情验证不调用 SDK、凭证、缓存或归档发布。会话结果不保证跨进程重启保留；只有指数页面函数变化，其他十个页面及展示 helper 的 AST 与基线相同。
- 两页定向通过 17 项，Python 3.13 完整离线套件通过 513 项及 80 项子测试，保留八条既有警告。两个 Python 文件通过 Pyrefly，wheel 中页面模块与源码逐字节一致。最终基线、定向、完整和类型日志分别在 `/tmp/governance-index-page-state-final-baseline.log`、`/tmp/governance-index-page-state-final-focused.log`、`/tmp/governance-index-page-state-offline.log`、`/tmp/governance-index-page-state-type.log`。未访问真实账户或行情，运行中的 Streamlit 服务未参与验收。

## 2026-11-30 指数择时计算归一

- 对照固定研报 CLI 和自定义研究服务，三项模拟契约先在 `2410d63` 通过：相同窗口下的表和指标、阈值等号与空开盘、早年缺 OHLC 时的预热。固定和参数化入口不互相导入，不用一个数据校验规则替代两个不同的来源契约。
- 共用 `src/index_timing.py` 的参数、信号、区间仓位收益与换仓统计，删除两处并行实现。CLI 仍负责固定窗口、历史列名及产物发布，服务仍负责缓存与展示表，会话页面不变。架构检查限制计算依赖，并检查两条入口引用同一组函数。
- 三份模拟固定研报的标准输出、JSON 和 PNG 与基线逐字节一致，DuckDB 按表核对类型、字段和数值完全一致；24 组自定义结果表逐值相同。独立复审无阻断，另通过 18 组自定义表对照和四种模拟缓存路径，覆盖请求、回退、元数据、异常和资源释放。未访问真实行情或改写历史归档。
- 定向通过 39 项，Python 3.13 离线全套件通过 517 项及 80 项子测试，保留八条既有警告。五个 Python 文件通过 Pyrefly，wheel 中三份生产代码逐字节匹配。日志在 `/tmp/governance-index-engine-{baseline,focused,offline,type,parity}.log`。

## 2026-11-30 最新治理批次合回核验

- 按用户要求核对隔离分支最新提交 `e9b9896` 与主工作目录。相对主目录 `efffae4` 的 91 个非 AOCI 变更文件中，90 个已逐字节一致；进度文档保留主目录合回记录，并补齐隔离分支关于结果发现不认证内容或修改时间的说明。本轮无需再次覆盖代码、测试或策略产物，隔离树无未提交改动。
- 主目录重新运行普通离线套件，通过 517 项及 80 项子测试，保留八条既有警告。八个相关 Python 文件通过 Pyrefly 默认 basic 检查，`git diff --check` 和暂存区差异检查通过。日志在 `/tmp/merge-back-final-offline.log` 与 `/tmp/merge-back-final-type.log`。
- 核验主目录 HEAD、Git index 字节摘要和文件暂存状态均未改变；本机技能及原有数据文件差异保留。本轮进度文档副本和 Git 状态快照在 `/tmp/merge-back-final-preimage-20261130`。
- 内容已经合回，不等于 Git 合并提交：主目录 `.git` 只读，未更新分支历史。未执行真实账户查询、委托或行情刷新，页面交互仅由模拟 AppTest 验证。

## 2026-11-30 研究回测结果的会话所有权

- 11 个持久化回测页面迁移至统一结果 helper，删除成功后的交互与失败分支重复加载。74 项模拟页面用例修正海龟权益断言后，在旧版页面函数复现 62 项失败、12 项通过；新结果采用不同收益与净值，同时核对图表、表格、微盘明细与双轮来源标记。
- 成功返回帧由本会话持有，输入与日期编辑、另一个会话覆盖文件、失败回测不替换它。明确重读成功才恢复文件模式，异常保留快照、缺失清除快照；原局部结果契约保留。ETF/QB、轮动变体和 FCF 账户视图切换均有回归，空曲线与全空区间不误绘或创建失效控件。
- 独立生产复审无阻断，另 5 项 fake-only AppTest 探针验证局部结果与视图切换。非阻断的控件双重默认值警告已修复。两项架构测试限制所有迁移页使用 helper 且不直接读结果，并限制 helper 依赖。指数择时、46 因子页和 FCF 账户分支保持原契约。
- 定向通过 111 项；最终 Python 3.13 普通离线套件通过 593 项及 80 项子测试，保留八条既有警告。五个 Python 文件通过 Pyrefly basic 检查。日志在 `/tmp/merge-owner-{baseline,focused,type}.log` 与 `/tmp/merge-owner-isolated-final-offline.log`。未使用真实 SDK、账户或运行中的 Streamlit 服务。
- 该批只保证 runner 返回后的会话所有权；FCF、微盘和量稳写后重读及共享目录多文件发布竞态已明确登记后续，不宣称端到端隔离。

## 2026-11-30 页面结果治理批次合回

- 按用户本轮要求合回隔离批次 `d458674` 的页面、helper、模拟回归和四份架构记录。8 个非进度业务与文档文件逐字节一致；主目录进度保留先前合回记录。本轮受影响文件副本在 `/tmp/merge-owner-preimage-20261130`，Git 状态快照在 `/tmp/merge-owner-main-preimage.json`。
- 主目录 Python 3.13 完整普通离线套件通过 593 项及 80 项子测试，保留八条既有警告。五个 Python 文件通过 Pyrefly basic，两个更新的运行模块已核对 wheel 内源码字节。日志在 `/tmp/merge-owner-main-{offline,type}.log` 与 `/tmp/merge-owner-wheel.log`。
- 本轮只同步工作目录内容，不更新主目录 HEAD、Git index 或分支历史；本机技能、原有暂存和数据文件不覆盖。AOCI 资产分别在各目录按实际源码维护，不复制隔离树的基线。

## 2026-11-30 研究 runner 的当前结果所有权

- FCF、微盘择时与量稳直接返回本次计算帧，删除发布后的归档重读；当前结果与历史 loader 共用纯展示投影。微盘保留真实 CLI 所需的原始 `(metrics, signals)` 及无 BOM 编码，服务信号仍有 `position`。量稳结果独占报告索引、可选表跳过及元数据合并规则，本次关闭的研究不混入残存 CSV，也不删除历史文件。
- 36 项模拟回归在原始 `d458674e1bd553ffedbbee3c24cc09a6a6ca914b` 上复现 14 失败、22 通过，涵盖发布后覆盖或删除、禁止重读、原始导出、数值筛选、独立历史重合度及空区间。基线运行替换独立模块函数，不回退生产文件；原始 runner 与量稳源码 SHA256 分别为 `744aca36e2261333e9cf3169c99146784d214bd68aacee874f21c11920a3293e`、`cf174cebeca0f52136fd6c6400f73f1a1d963ef1a730d729235a21c8e87ecf54`，绑定日志在 `/tmp/runner-return-final-d458674-baseline.log`。
- 独立复审发现指标转置保留 object、FCF 年份 int32 及真实微盘空区间日期 dtype 与历史读取不一致。展示边界归一缺失值并恢复数值列、年份显式 int64、空索引表采用表头 CSV 的 object dtype；严格 dtype 断言没有放宽，原始 CLI 数据不转换。数值修复前 13 项失败，空表修复前 5 项失败。
- 最终独立验证通过 40 项新旧 loader 对照、5 项完整 runner 对照、24 项指标边界及另外 5 项显式 loader 和 CLI 原始二元组与发布字节核对，源码摘要在运行期间不变，日志 `/tmp/governance-runner-independent-final.log`。所有回归均用模拟输入，不读取真实财报、账户或行情。
- Python 3.13 完整离线套件通过 631 项及 80 项子测试，保留八条既有警告；定向通过 162 项。四份 Python 文件通过 Pyrefly basic 检查，wheel 两份运行模块与源码逐字节一致。日志为 `/tmp/merge-runner-final-offline.log`、`/tmp/merge-runner-final-focused-corrected.log`、`/tmp/merge-runner-final-type.log`、`/tmp/merge-runner-final-wheel.log`。页面由既有 AppTest 验证，运行中的 Streamlit 服务未参与验收。
- FCF 官方重合度属于固定 CLI 的独立历史实验，在发布当前六份计算表之前单独读取，不标作当前参数的计算。财报修订、行业回退、费用与 PIT 假设不变；共享目录多文件发布和显式归档读取仍可能混合或含残存可选表，本批不宣称端到端归档事务。

## 2026-11-30 研究 runner 治理批次合回

- 按用户要求将隔离分支提交 `da6fde446b8348511a9662b7e6781147a5f75873` 的八个业务、测试和文档路径合回主工作目录。七项匹配既有 `d458674` 预像，进度文档仅追加本批记录，保留主目录原有 43,617 字节及先前合回说明。原始状态证据在 `/tmp/merge-runner-main-preimage.json` 和 `/tmp/stock-main-merge-preflight-wd38puup`。
- 重新对照分支相对主目录 HEAD 的全部 94 个非 AOCI 变更路径，93 项逐字节一致，进度文档保留主目录历史并包含本批记录；证据 `/tmp/merge-runner-main-content-check.json`。未复制隔离 AOCI 基线，主目录按最终源码独立维护。
- 主目录 Python 3.13 普通离线套件通过 631 项及 80 项子测试，仍有八条既有警告；四份 Python 文件通过 Pyrefly basic。日志 `/tmp/merge-runner-main-offline.log`、`/tmp/merge-runner-main-type.log`。没有真实行情、账户或运行服务验收。
- 仅同步工作目录内容；主目录 `.git` 只读，HEAD 保持 `efffae4ef8d7a5be08b2ad54871adcaba505b0e0`，Git index SHA256 保持 `5d01507929dad8195a64fcba78407e19fa6a660b4a8d246194718c34468d75ca`。未调整暂存、创建主目录合并提交或更改分支历史。

## 2026-11-30 46 因子计算与归档发布解耦

- 在隔离分支 `da6fde4` 上继续治理，将唯一周频引擎分离为计算结果、归档 writer 和真实 CLI 所需的原指标字典入口。结果持有九项数据；七张 CSV 名称集中定义，移除未补齐持仓的名单重复发布，研究 runner 直接返回本次计算投影，不再写后重读。
- 旧接口八项模拟用例在 `git show da6fde4` 独立加载的基线上复现五失败、三通过，涵盖发布后覆盖或删除及禁止 loader、CSV、JSON 重读。增加计算不发布、writer 不修改原始结果、CLI 字节、独立截面研究汇总和名称显示回归后，最终该文件 26 项通过。日志 `/tmp/intraday-owner-baseline.log`、`/tmp/intraday-owner-current-final.log` 与 `/tmp/intraday-owner-existing-final.log`。
- 独立复审发现全缺名称的 `object/None` 与旧归档 `float64/NaN` 差异。只在明细展示边界归一名称缺失标记并恢复 dtype，保留原计算表和 writer；15 项新增回归覆盖全缺、部分缺、空串、全部 19 种既有 CSV 缺失标记及非缺失文本对照。最终测试 SHA256 为 `edd04bf72e2c48374e1a65011b32cd62f4964fb3465866a9af7d8b1e5d132bdc`。
- 最终独立原版比较通过五组发布、23 项 loader、五组 runner 及另外七项归档名称检查，无阻断。七张 CSV 逐字节一致，scores 帧、dtype 和 metadata 一致；全部指标及 JSON 字段顺序和格式一致，唯一源码版本差异按原、新 `code_sha256` 分别核验。计算与输入校验去除发布语句后 106 条 AST 一致；日志 `/tmp/intraday-owner-original-parity-final.log` 与 `/tmp/intraday-owner-name-final.log`。
- 隔离目录 Python 3.13 最终普通离线套件通过 655 项及 80 项子测试，保留八条既有警告；四份 Python 文件通过 Pyrefly basic，wheel 两个生产模块与源码逐字节一致。日志 `/tmp/intraday-owner-offline-final.log`、`/tmp/intraday-owner-type-final.log`、`/tmp/intraday-owner-wheel-final.log`。
- 架构测试覆盖 46 因子 runner 禁止归档重读、展示组装禁止 I/O 和计算入口禁止结果发布。兄弟目录截面研究汇总仍是独立历史输入，发布前读取；IC、PIT、缓存版本校验及费用口径未变。计算失败不发布结果，writer 失败仍可留下部分文件；多文件发布和 46 因子后续页面路径重读继续在任务池，不误报完整页面隔离。
- 隔离 AOCI 按最终源码维护并确认两项 Observe 证据，七项 Entry 一次 Apply 后 terminal proof 为 aligned，随后独立提交 `f598c15338e97de7ec9f8ff6614d7f45009e300d`。该隔离阶段未改变主目录，后续按用户要求合回，见下一节。

## 2026-11-30 46 因子治理批次合回

- 按用户要求将隔离提交 `f598c15338e97de7ec9f8ff6614d7f45009e300d` 的八个代码、测试和文档文件合回主工作目录；八项均匹配隔离批次父提交预像，合回后逐字节一致。进度文档仅追加，保留主目录原有 47,418 字节和先前合回记录。预像及备份在 `/tmp/intraday-owner-main-preimage.json` 与 `/tmp/intraday-owner-main-preimage/`。
- 对照隔离分支相对主目录 HEAD 的全部非 AOCI 改动，除保留历史的进度文档外，94 个路径均逐字节一致；本轮未改动其他原有文件。证据 `/tmp/intraday-owner-main-content-check.json`。不复制隔离 AOCI 资产，主目录按本次最终内容独立维护。
- 主目录 Python 3.13 定向回归通过 49 项，普通离线套件通过 655 项及 80 项子测试，保留八条既有警告；四份 Python 文件通过 Pyrefly basic，零错误。日志 `/tmp/intraday-owner-main-focused.log`、`/tmp/intraday-owner-main-offline.log` 与 `/tmp/intraday-owner-main-type.log`。未访问真实行情、账户、SDK 或运行中的 Streamlit 服务。
- 仅同步工作目录内容，不执行主目录 Git 合并或提交。主目录 HEAD 保持 `efffae4ef8d7a5be08b2ad54871adcaba505b0e0`，Git index SHA256 保持 `5d01507929dad8195a64fcba78407e19fa6a660b4a8d246194718c34468d75ca`；原有暂存状态和分支历史不变。

## 2026-11-30 46 因子页面结果所有权批次合回与运行时验证

- 按用户要求将隔离提交 `b4c18924c61a695522240f023913c5dea9f78af5` 的七个代码、测试和文档文件合回主工作目录；合回前全部匹配 `f598c15` 预像，合回后逐字节一致。进度文档仅追加，保留主目录历史记录；预像备份在 `/tmp/merge-b4c1892-main-preimage/`。
- 主目录 Python 3.13 定向回归通过 137 项，完整普通离线套件通过 686 项及 80 项子测试，保留八条既有警告；三份相关 Python 文件通过 Pyrefly basic（0 错误），`git diff --check` 与暂存区差异检查均通过。离线日志在 `/tmp/merge-b4c1892-main-offline.log`。
- 在本机允许 localhost 绑定的环境中，用独立合成包装脚本和模拟 CSV 启动 Streamlit 1.67.0（`--server.enableAgentApi=true`）补跑运行时验证：检查 OpenAPI 可用、首次归档加载、触发回测转会话持有、编辑输入并外部覆写磁盘文件时保持会话结果、独立第二会话读取新归档、显式重读切回归档，以及切换目录放弃快照并加载目标目录；服务控制台 0 警告、0 traceback 并已正常退出。证据在 `/tmp/intraday-page-runtime-verify/server.log`。
- 仅同步工作目录内容，未改变主目录 HEAD（`efffae4ef8d7a5be08b2ad54871adcaba505b0e0`）或 Git index SHA256（`2c3b8a08e85e67da8e8f289fce23f6a572cf21f9a5a5f06d230639d1bd2fcc4f`）；原有暂存状态和分支历史不变。未访问真实行情、账户或外部 SDK。

## 2026-11-30 研究与回测空归档契约归一

- 在 `b4c18924c61a695522240f023913c5dea9f78af5` 上统一 11 个研究与经典回测归档 loader 的「无结果 vs 空归档错误」契约。缺少必需文件继续返回 `None`；核心结果全为空（0 字节、仅表头，或 46 因子缺少 `nav`/`benchmark_nav`/`relative_nav` 列）统一抛出 `ValueError`，消除 46 因子 `KeyError: 'Date'`、表头大小写伪造全 NaN 指标行以及研究页静默渲染空白页。
- 15 项新增契约与 AppTest 回归（`tests/empty_archive_contract_test.py`）在原基线复现 12 项失败、3 项通过，日志 `/tmp/empty-archive-baseline.log`。合法局部归档（微盘空区间、Small2 仅快照、双轮无 `nav.csv`、有效净值搭配空可选 CSV）及仓库全部 13 个真实 `examples/` 归档目录均通过加载核验。
- FCF 约束账户视图补齐加载异常捕获，显示清晰错误提示而不崩溃页面。独立只读复审无阻断问题，并补充采纳三项边界改进：海龟仅表头且含评分列的 `performance_metrics.csv` 从有效 `equity_curve.csv` 重建指标、ETF/轮动在 `daily_returns.csv` 为空时不覆写既有指标行、清理新增测试未使用导入并补充轮动空风控 CSV 回归。
- 本机允许 localhost 绑定环境下，以独立合成包装和模拟 CSV 启动 Streamlit 1.67.0（`--server.enableAgentApi=true`）验证仅表头 `nav.csv` 显示中文领域错误，修复后 rerun 自动恢复，证据 `/tmp/empty-archive-runtime-verify/server.log`。
- 隔离工作区最终定向回归通过 228 项，Python 3.13 完整普通离线套件通过 701 项及 80 项子测试，保留八条既有警告；七份修改模块及新增测试通过 Pyrefly basic（仅保留 `small_cap_backtest.py:122` 既有 Backtrader 动态参数诊断，零新增错误），wheel 打包核对全部七个修改模块逐字节一致。日志在 `/tmp/empty-archive-worktree-final-offline.log`。整体治理粗估约 78%，共享目录多文件发布边界仍待后续治理。

## 2026-11-30 多文件回测归档统一暂存与有序原子发布

- 在 `dc04d01` 上扩展 `src/atomic_file.py` 增加 `atomic_file_batch()` 与 `StagedFiles`，将全部 7 个生产回测/研究归档写入器（9 处发布函数）统一迁移至同目录暂存、异常零污染与主指标/净值末尾提交；保留全部 CSV 编码、索引、JSON 格式及三参 `save_outputs` 兼容，并新增 `tests/architecture_test.py` AST 约束。
- 新增 `tests/staged_archive_publish_test.py`（13 项用例）覆盖路径合法性、重复目标拒绝、未写入文件校验、提交顺序及中途异常保留旧归档与清理 `.publish-*`；既有发布后干扰测试更新为挂钩 `Path.replace()` 真实提交边界。
- 独立只读复审通过（无阻断问题），已采纳三项非阻断优化（更严格的单文件名校验与幂等 `commit()`、清理三处冗余导入/局部变量、精确过滤目标目录提交顺序断言）。
- 隔离工作区 Python 3.13 完整普通离线套件通过 715 项及 80 项子测试（8 条既有警告），wheel 打包核对全部 8 个修改模块逐字节一致，Pyrefly 无新增诊断。日志在 `/tmp/staged-publish-offline.log`。整体治理粗估约 81%。

## 2026-11-30 页面与归档读取容错边界加固

- 在 `8970f95` 上补齐剩余的畸形归档与缺列作图边界：`app.py` 的 `render_strategy_result_frames()` 绘图前校验 `Date` 列且非空；`render_index_timing_page()` 捕获归档加载异常并显示 `st.error`，`load_index_timing_results()` 拒绝非对象 `summary.json`；FCF 约束账户在全 NaN `daily.csv` 时避免 `pivoted.iloc[0]` 触发 `IndexError`；46 因子忽略非对象 `metrics.json`；Small2 与神秘螺旋忽略 `rebalance_history.json` 中的非字典项。
- 在 `tests/empty_archive_contract_test.py` 新增 3 项回归（基线 3/3 失败，修复后全通过）；本机 Streamlit 1.67.0 Agent API 验证损坏 `summary.json` 触发清晰错误且页面 `status=ready`。定向 138 项测试通过，Pyrefly 无新增诊断，`git diff --check` 通过。整体治理粗估约 83%。

## 2026-11-30 脚本资源关闭与清单原子发布收口

- 在 `dcabb21` 上收口五处脚本资源释放与状态/清单文件原子发布：`scripts/sync_qmt_minute.py` 使用 `close_resources` 确保 `build_service()` 失败或 `service.close()` 抛错时仍释放 SQLite 状态库；`scripts/fetch_csi500_history.py` 在 `create_service()` 失败时释放自建 `SQLiteRepository`；`scripts/fetch_citic_industry_by_stock.py` 使用 `close_resources` 确保首个客户端关闭异常不阻塞其余工作客户端释放。
- `fetch_citic_industry_by_stock.py`、`fetch_citic_industry_history.py`、`fetch_csi500_history.py` 的清单 JSON 以及 `sector_rotation_dual_weekly.py` 的目标 CSV 与 `state.json` 均迁移至 `atomic_file()` 暂存发布；未触及 `INTRADAY_CODE_COMPATIBILITY` 白名单内的日内因子脚本。
- 新增 `tests/script_lifecycle_and_publish_test.py`（4 项用例，基线 4/4 失败，修复后全通过）；定向 61 项及 15 项子测试通过，6 份 Python 文件 Pyrefly `basic` 0 错误，`git diff --check` 通过。整体治理粗估约 85%。

## 2026-11-30 行业截点查询归一与死模块清理（高价值离线治理收敛）

- 在 `d0e8bb9` 上消除 `industry_asof` 重复实现：`src/utils/free_cash_flow_data.py` 为已规范化 `datetime64` 列增加零拷贝快路径，`src/utils/turnover_stability_backtest.py` 删除重复体并直接复用导出。
- 全仓核查确认零引用后删除旧占位 `src/utils/tushare_client.py` 与未使用的 `src/utils/colors.py`，在 `tests/architecture_test.py` 增加唯一实现与死模块防回归断言。
- 隔离工作区完成最终全量回归、Pyrefly 检查、wheel 打包校验与 AOCI 孤儿清理对齐；所有可离线安全收敛的高价值架构治理项已收口（整体离线治理粗估约 88%，剩余待决策项均为需要产品裁决或真实外部环境联调的事项：FCF 历史重合度 PIT 时点、量稳历史夏普字段迁移、`T600018.SH` 归档编码兼容、远程单一 Provider 失败策略、真实 QMT/KDB-X/桥接取消联调）。

## 2026-11-30 五批高价值治理提交（`dc04d01..7909a75`）合回主目录

- 按用户要求将隔离分支 `refactor/architecture-governance` 上 `b4c1892..7909a75` 的五个提交（`dc04d01`、`8970f95`、`dcabb21`、`d0e8bb9`、`7909a75`）全部非 AOCI 变更内容同步回 `/data1/stock-backtrader-webapp`：复制 25 个修改文件与 3 个新增测试文件，删除 2 个零引用死模块（`src/utils/colors.py`、`src/utils/tushare_client.py`），并在 `docs/architecture/progress.md` 末尾追加五批及本次合回记录以保留主目录原有历史。
- 同步前主目录全部受影响文件均与 `b4c1892` 预像逐字节一致，副本与清单保存在 `/tmp/merge-7909a75-main-preimage/`。同步后核对相对主目录 `efffae4` 的全部 109 个非 AOCI/非进度业务文件与 2 项删除，均与隔离工作区 `7909a75` 逐字节一致。
- 主目录 Python 3.13 完整普通离线套件通过 723 项及 80 项子测试，保留 8 条既有警告（日志 `/tmp/merge-7909a75-main-offline.log`）；24 份相关 Python 文件通过 Pyrefly `basic`（仅保留 `src/utils/backtest_common.py:119,203` 与 `src/utils/small_cap_backtest.py:123` 三条既有 Backtrader 动态参数诊断，0 新增错误，日志 `/tmp/merge-7909a75-main-type.log`）；`git diff --check` 与 `git diff --cached --check` 通过；干净 wheel 验证 12 份更新 `src/` 模块逐字节一致且 2 份已删模块不存在。
- 仅同步工作目录内容，未改变主目录 HEAD（`efffae4ef8d7a5be08b2ad54871adcaba505b0e0`）或 Git index SHA256（`2c3b8a08e85e67da8e8f289fce23f6a572cf21f9a5a5f06d230639d1bd2fcc4f`），原有暂存状态与分支历史保持不变。未复制隔离工作区 AOCI 基线，主目录 AOCI 按最终稳定状态独立维护。未访问真实行情、账户、KDB-X 或外部 SDK。

## 2026-11-30 通用行情仓库口径隔离及本批合回

- 按用户本次“改动内容合并回来”要求，将隔离工作区新增的 9 个业务、配置、文档与测试文件变更合回主目录；此前治理批次已在主目录 `4b7157c`，不重复覆盖。合回前 8 个既有文件均与隔离 HEAD `7909a75` 预像一致，新测试路径不存在；备份与清单在 `/tmp/repository-context-main-preimage/`，合回后 9 个文件与隔离版本逐字节相同。本进度仅追加，保留主目录既有历史。
- `BAR_DATA_KINDS` 统一 Normalizer 与 Repository 的标准行情分类。两个仓库共享周期、复权校验和筛选，DuckDB 去重包含口径，SQLite 来源及版本来自筛选后记录。裸帧只保存内部请求标签；旧行缺口径时不命中，不猜补或重建真实缓存，较宽历史与证券子集读取及原始 `INDEX_DAILY` 契约保留。
- 初始 28 项回归在未修复基线复现 26 失败、2 通过；最终新增测试包含 44 项。独立复审发现的混合裸帧/带标签帧查询后无法再保存已修复，并把口径筛选提前到日期裁剪之前。复审复核 111 项及 9 项子测试、另 28 项模拟探针通过，无剩余合回阻断。
- 主目录 Python 3.13 全量普通离线套件通过 767 项及 80 项子测试，保留 8 条既有警告；隔离定向通过 152 项及 28 项子测试。4 份 Python 文件 Pyrefly basic 零错误；干净暂存构建的 wheel 中 4 个修改生产文件与主目录源码逐字节一致。日志为 `/tmp/repository-bar-context-main-{offline,type,wheel}.log` 与 `/tmp/repository-bar-context-merge-focused.log`。
- 本次按工作目录内容合回，主目录 `.git` 只读，HEAD 与 index 保持原状，未创建主目录合并提交。AOCI 两个目录分别维护，不复制其基线。源码审计与复审均为有界直接证据，未取得完整依赖图覆盖；全部测试使用模拟数据，未接触真实行情、账户或外部 SDK。
- 修正此前“离线安全治理全部收敛”的判断：通用财务 Repository 的 `as_of` 及表/报告隔离仍有可验证缺口；SQLite 同一逻辑行情的不同内容和表示仍保留多版本，最新值选择另列待办。整体治理仍粗估约 88%，不作为全库或真实外部集成验收结论。

## 2026-11-30 财务缓存公告截止归一

- 上一批通用行情仓库口径隔离及其认知资产在隔离分支独立提交为 `37906fb`。本批在该提交上修复两个通用 Repository 忽略财务 `as_of` 的已验证缺口，工作仅位于隔离目录，未自动合回主目录。
- `normalizer.py::filter_financial_as_of()` 统一 Normalizer、DuckDB 与 SQLite 的已知 `ann_date` 截止规则；已有日期转换改为同模块唯一函数，原消费者全部迁移。截止含等号并精确到时刻，无时区按上海本地时间、带时区按真实时点比较；未知公告日继续保留，`f_ann_date` 不参与，不将本批称为严格 PIT。
- 仓库按证券、公告截止和日期范围筛选后再取来源版本，全部不可见时返回 `None`；不重新标准化或改变返回日期列表示。DuckDB 裸帧来源从实际读取分区的已有元数据取得，旧分区保留行内来源或 `storage` 回退，不重建缓存或修改存储模式。
- 初始 36 项模拟回归在未修复基线得到 32 失败、4 通过（`/tmp/financial-as-of-baseline.log`）；最终扩为 46 项，并在架构测试中约束三个消费者必须调用共享筛选。全量普通离线套件通过 814 项及 80 项子测试（`/tmp/financial-as-of-offline-final.log`），5 份 Python 文件 Pyrefly basic 零错误（`/tmp/financial-as-of-type-final.log`），干净暂存 wheel 的 4 份生产文件逐字节核验通过（`/tmp/financial-as-of-wheel.log`）。
- 独立复审在额度恢复后完成当前源码核对，未发现阻断；独立定向通过 158 项及 9 项子测试，并核对其 359 组日期解析兼容对照、12 项边界探针仍适用于当前源码摘要。父另对 7 类各 50,000 个时间值与 `37906fb` 解析结果逐值核对一致，单次耗时观察未发现明显退化（`/tmp/financial-as-of-timestamp-probes.log`），该观察不替代系统性能基准。
- 全量有 17 条警告：5 条既有依赖警告及 12 条混合时区解析 FutureWarning。固定 pandas 2.3.3 下结果已核对；直接加 `utc=True` 会把本地零点错当 UTC，因此保留并在决策 060 记录升级前的兼容和性能检查。没有访问真实行情、账户或外部 SDK；图谱工具不可用，直接证据和独立复审不构成完整依赖图覆盖。
- 表与报告类型隔离、实际公告日及财报修订身份仍待继续治理；SQLite 行情最新版本政策和已有外部联调待办保持开放。整体仍粗估约 88%，未达到全库验收。

## 2026-11-30 财务公告截止批次合回主目录

- 按用户“改动内容合并回来”要求，将隔离提交 `c1242e1` 的 10 个业务、配置、文档与测试文件合回 `/data1/stock-backtrader-webapp`，逐字节一致；进度文档追加隔离批次及本次合回记录，保留主目录既有历史。前一批 `37906fb` 的内容已经合回，不重复覆盖；表与报告类型隔离仅有临时模拟探针，未混入实现。
- 合回前 9 个既有文件均匹配 `c1242e1^` 预像，新测试路径不存在；备份与清单在 `/tmp/financial-as-of-main-preimage/`。本次开始时主目录已有暂存的 `tests/repository_bar_context_test.py`，完整保留；本次 HEAD 保持 `4b7157cc4f575d78648c9775f242b0d9b5f2f2e6`，index SHA256 保持 `a7f1fcc4e09e17f31f39054581f184d7478dc5c6a4614a38756661fb8a53ef93`。主目录 `.git` 只读，仅合回内容，未创建 Git 合并提交。
- 合回后主目录 Python 3.13 全量普通离线套件通过 814 项及 80 项子测试，保留 17 条上述警告（`/tmp/financial-as-of-main-offline.log`）；5 份 Python 文件 Pyrefly basic 零错误（`/tmp/financial-as-of-main-type.log`），两个 diff 空白检查通过。已有独立构建 wheel 的 4 个修改生产与包配置文件均与合回源码逐字节一致。
- AOCI 按主目录实际源码独立维护，不复制隔离区认知资产或基线。本次 Overview 续传 cursor 无效，在 4/6 块后停止完整认知链，后续合回与维护依据直接源码、测试、文档证据；不宣称完整系统认知可靠。未使用真实行情、账户或外部 SDK。

## 2026-11-30 财务缓存表与报告类型隔离合回主目录

- 从 `c1242e1` 上的隔离工作树合回财务仓库实现和双后端模拟回归，两份 Python 文件逐字节一致。主目录保留既有暂存内容及原 HEAD，本批以工作区改动合回。
- DuckDB 和 SQLite 按原始表名与报告类型划分存储空间，同口径继续支持证券、日期和公告截止子集。旧通用财务记录保留原处，普通查询视为未命中。逐行标签方案出现了跨口径列和类型污染，最终方案在合帧前隔离。
- 新增财务缓存口径模拟回归 70 项。独立复审的定向套件通过 228 项及 9 项子测试，另通过 16 个独立模拟场景，覆盖反向写入、旧分区原样保存、列和类型隔离、精度和来源版本。合回后的定向 Pyrefly 检查为零错误。
- 实际公告日和历史修订身份仍待定义，混合时区 FutureWarning 留作 pandas 升级检查。整体治理仍粗估约 88%。

## 2026-11-30 DataHub 默认路由策略单一真相源

- 在 `0a5b3ad` 上将 `DataRouter.DEFAULT_POLICIES` 与 `RoutePolicy.from_mapping()` 确立为 DataHub 默认路由与映射解析的唯一权威来源；`load_config()` 支持 `inherit_default_routes: true` 合并生产覆盖，移除 `src/datahub/config/datahub.yaml` 中 21 条与默认完全重复的路由声明，同时保持 `trading.yaml` 无隐式继承。
- 对比基线快照核验全部 26 条默认路由与 3 条交易路由解析结果逐项完全一致；新增 `tests/datahub_test.py::RouteConfigurationTest` 与 `tests/architecture_test.py::test_datahub_default_route_policies_have_single_source_of_truth`。
- 定向回归通过 123 项及 28 项子测试，4 份修改 Python 文件 Pyrefly `basic` 0 错误，`git diff --check` 通过。

## 2026-11-30 运维脚本与交易示例剩余资源生命周期收口

- 在 `48ab0f3` 上复用 `close_on_error()` / `close_resources()` 修复五处剩余资源泄漏：`scripts/sync_qmt_minute.py::build_service()` 组装失败释放 Provider、`scripts/prepare_intraday_refresh.py` 在 `create_service()` 失败时释放 `SQLiteRepository`、`examples/intraday_factors.py` 关闭从 Router 弹出的未选中 Provider、`examples/intraday_execution.py` 与 `examples/qmt_order_lifecycle.py` 在多资源关闭失败或账本构造失败时释放全部剩余句柄。
- `tests/script_lifecycle_and_publish_test.py` 新增 5 项模拟回归，在修复前基线 5/5 复现失败，修复后全部通过；定向回归通过 122 项及 27 项子测试，6 份 Python 文件 Pyrefly `basic` 0 错误，`git diff --check` 通过。

## 2026-11-30 交易回放、目标导出与研究脚本原子暂存发布

- 在 `824b16c` 上将 `src/trading/replay.py` 8 份回放审计文件与 `scripts/audit_intraday_refresh.py` 3 份审计文件迁移至 `atomic_file_batch()` 暂存发布（`audit_intraday_refresh` 全部校验通过后才落盘）；将 `src/execution_targets.py::write_targets()`、`src/trading/strategies.py::write_native_weights()` 及 5 份非白名单研究脚本清单/CSV 写入迁移至 `atomic_file()`。
- `tests/staged_archive_publish_test.py` 新增回放提交顺序与目标导出故障保旧回归，`tests/architecture_test.py` 扩展 AST 约束覆盖 `replay.py`、`execution_targets.py` 与 `trading/strategies.py`。
- 定向回归通过 109 项及 22 项子测试，11 份 Python 文件 Pyrefly `basic` 0 错误，`git diff --check` 通过。

## 2026-11-30 权重漂移回测与日频分片读取归一

- 在 `29b5344` 上提取零框架依赖的 `src/strategy/_weights.py::backtest_weights()`，消除 `src/strategy/free_cash_flow.py` 与 `src/strategy/turnover_stability.py` 两处逐行重复的权重漂移回测循环，保留两者既有默认佣金签名；扩展 `src/utils/free_cash_flow_data.py::load_daily_table()` 并删除 `src/utils/turnover_stability_backtest.py::_load_daily_table()`。
- 在 `tests/free_cash_flow_test.py` 补充等价性、空目标与缺失目录异常回归，在 `tests/architecture_test.py` 新增依赖与唯一实现防回归约束；定向回归通过 92 项，7 份 Python 文件 Pyrefly `basic` 0 错误，`git diff --check` 通过。

## 2026-12-01 风控包解耦与 Tushare 凭证解析统一

- 在 `9a346d5` 上移除 `src/risk/mixin.py` 对 `src.utils.logs.logger` 的跨包导入，改用标准库 `logging.getLogger(__name__)`，彻底消除 `src/risk -> src/utils` 依赖边及导入时注册 Loguru 文件 sink 的副作用。
- 将 `src/utils/turnover_stability_backtest.py`、`examples/free_cash_flow.py`、`scripts/fetch_micro_cap_data.py` 与 `scripts/fetch_free_cash_flow_data.py` 统一迁移至 `src/datahub/config.py::resolve_tushare_token(dotenv_path=Path(".env"))`，移除四处仅用于环境变量读取的 `os` 导入，并在拉取脚本缺失凭证时明确报错。
- 新增 `tests/architecture_test.py` 两项 AST 约束、`tests/risk_control_test.py` 干净子进程导入与标准 `logging` 异常日志回归，以及 `tests/research_daily_calendar_test.py` 的 `.env` 解析与缺失快速失败回归；定向回归通过 98 项，5 份生产及 2 份新增测试文件 Pyrefly `basic` 0 错误，`git diff --check` 通过。

## 2026-12-01 收口 `src/` 内剩余 SQLite 连接释放边界

- 在 `38000f2` 上修复全库扫描检出的两处剩余 SQLite 连接泄漏：`src/datahub/storage.py::SQLiteRepository.__init__()` 接入 `close_on_error((self.connection,))`，`src/trading/qmt_paper.py::submit_plan()` 改用 `with closing(sqlite3.connect(journal)) as db, db:`。
- 新增 `tests/datahub_test.py`、`tests/qmt_paper_test.py` 专项释放回归及 `tests/architecture_test.py::test_sqlite_with_blocks_in_src_close_connections` AST 约束；定向回归通过 282 项及 28 项子测试，5 份 Python 文件 Pyrefly `basic` 0 错误，`git diff --check` 通过。

## 2026-12-01 独立复审收尾与全量验证

- 独立只读复审覆盖 `0a5b3ad..d09d690` 全部变更，无阻断问题（APPROVE），并吸收 5 项非阻断加固建议：
  - `src/atomic_file.py::atomic_file()` 增加 `exist_ok: bool = True`，`scripts/preview_free_cash_flow_selection.py` 传入 `replace=False, exist_ok=False` 消除并发竞态静默丢弃；
  - `src/strategy/_weights.py` 空目标保留原 `DatetimeIndex`；
  - `src/trading/replay.py` 显式指定 JSON `encoding="utf-8"`；
  - `tests/architecture_test.py::test_risk_package_is_independent_of_application_layers` 补充拦截 `..` 相对父包导入；
  - `tests/free_cash_flow_test.py` 与 `tests/staged_archive_publish_test.py` 补充默认佣金差异、空索引类型与 `exist_ok=False` 回归。
- 最终验证在隔离分支 `refactor/architecture-governance-v2` 完成：Python 3.13 全量离线测试套件、全量变更生产/脚本/示例文件 Pyrefly `basic` 检查、`git diff --check` 及干净 `git archive` 构建的 wheel 逐字节核验；主工作目录 `/data1/stock-backtrader-webapp` 未被修改，真实 QMT/Tushare/KDB-X 外部联调与待决策事项保持原边界。

## 2026-12-02 拆分 QMT 同步工具至独立项目 `../qmt-sync`

- 将 `scripts/sync_qmt_minute.py`、`scripts/systemd/`、`scripts/duckdb/`、`scripts/kdb/`、`scripts/targets.py`、`scripts/releases.md`、`scripts/qmt_tutor/` 及对应测试全部彻底迁出本仓库，收敛至独立同级项目 `/data1/qmt-sync`（零依赖本仓库）。
- `/data1/qmt-sync` 中的 `qmt-market-sync` 通过 `--data-source qmt|tushare` 同时支持 Big QMT（`data/qmt`、`QMT_DUCKDB_DIR` / `QMT_SYNC_*`）与 Tushare Pro（`data/tushare` / `DUCKDB_DIR`、`TUSHARE_TOKEN` / `TUSHARE_SYNC_*` / `--account-id`），并内置双向 DuckDB/KDB-X 来源隔离、`Asia/Shanghai` 原生 `DATE` 时区安全规范化与同批重复键 `keep="last"` 幂等去重；`qmt-minute-sync` 增加 `--preserve-existing` 防覆盖保护并已启用用户级 `systemd` 定时器。
- 本仓库清理 `src/datahub/{exceptions.py,normalizer.py,providers/xtquant.py,config/datahub.yaml}` 中仅服务于收盘同步的 `postclose` / `require_bridge` / `ProviderCapacityError` / `xtquant_postclose_daily` 逻辑，保留 `BigQmtClientTest` 及 `data/tick_1m_parquet`、`data/etf.duckdb` 研究层只读消费契约。
