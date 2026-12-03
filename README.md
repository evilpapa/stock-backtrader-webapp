# 股票回测 Web 应用

基于 Python 的 A 股策略回测应用。应用通过 Streamlit 提供交互界面，使用 Backtrader 执行回测，并通过统一的 `DataHub` 数据访问层获取行情和基础数据。
DataHub 根据数据类型和 YAML 路由策略选择 Tushare Pro 或 QMT XtQuant，业务层不直接依赖任一第三方 SDK。

门槛：你需要了解什么是「迅投 qmt」,并找你的券商帮你开通 QMT 服务。或者你自己找 AI 帮你适配自己的数据源。

![demo](demo.gif)

## 核心特性

- **策略回测**：使用 Backtrader 测试交易策略表现。
- **结果可视化**：使用 Pyecharts 展示行情与回测结果。
- **交互界面**：使用 Streamlit 配置数据源、策略参数和回测参数。
- **统一数据访问层**：`src.datahub` 提供统一请求模型、代码映射、字段和单位标准化、缓存、持久化、质量校验及数据版本追踪。
- **多数据源路由**：默认日线和基本信息优先使用 Tushare，分钟、Tick、实时行情优先使用 XtQuant；主数据源不可用时按配置切换备用源。
- **实时行情**：通过 `RealtimeDataService` 提供订阅、取消订阅、事件分发、共享订阅和重连能力。
- **兼容桥接入口**：`src.utils.datahub_client.DataHubClient` 供现有回测、同步和研究脚本使用；旧行情函数仅作为迁移兼容层保留。

## 技术架构

| 组件                    | 功能                                  | 链接                                                  |
|-------------------------|---------------------------------------|-------------------------------------------------------|
| **DataHub** | 统一数据访问 Facade、路由、标准化、缓存和版本管理 | [`src/datahub`](src/datahub) |
| **Tushare Adapter** | 通过 DataHub 接入 Tushare Pro | [官方网站](https://tushare.pro/) |
| **XtQuant Adapter** | 通过 DataHub 接入 QMT XtQuant/桥接服务 | [XtQuant 文档](https://dict.thinktrader.net/) |
| **Streamlit**           | 构建交互式数据应用界面                | [官方仓库](https://github.com/streamlit/streamlit)    |
| **Backtrader**          | 执行量化交易策略回测                  | [官方仓库](https://github.com/mementum/backtrader)    |
| **Pyecharts**           | 生成金融数据图表                      | [官方仓库](https://github.com/pyecharts/pyecharts)    |

## 快速开始

### 1. 安装项目依赖

在项目根目录执行：

```powershell
uv sync
```

### 2. 配置 DataHub 数据源

DataHub 配置文件位于 [`src/datahub/config/datahub.yaml`](src/datahub/config/datahub.yaml)。
敏感凭证通过环境变量提供，不要写入 YAML 或代码。

配置 Tushare Pro：

```powershell
$env:TUSHARE_TOKEN = "你的 Tushare Pro Token"
```

配置 QMT/XtQuant（需要本机安装 QMT 或可用的桥接服务）：

```powershell
$env:QMT_PATH = "你的 QMT userdata_mini 路径"
```

DataHub 会从上述环境变量读取连接信息。路由、重试、缓存、数据单位和 XtQuant
代码格式均在 YAML 中配置。

### 3. 启动应用

```powershell
uv run streamlit run app.py
```

在侧边栏填写股票代码、周期和日期范围后，应用通过 DataHub 请求统一行情数据。
DataHub 完成代码映射、复权口径、时间格式、成交量/成交额单位和质量校验，再转换为
Backtrader 使用的 `date/open/high/low/close/volume` 列。

### 资产管理

侧边栏的「资产管理」支持切换实盘和测试盘，查看资产净值、总资产、可用资金、持仓市值、净值走势及持仓盈亏。

- **实盘**通过 ChatGPT 的「同花顺投资账本」查询股票账户、持仓汇总和账户净值。将三个 MCP 响应保存为 JSON 对象，字段为 `group`（账户分组）、`account`（对应账户对象）、`positions`、`pnl`、`start` 和 `end`（`YYYY-MM-DD`），运行 `uv run python -m src.datahub.providers.tonghuashun_ledger < snapshot.json` 导入。配置 `ASSET_THS_MCP_TOKEN` 后，可在页面直接刷新同一 MCP 服务，默认请求最近 30 天净值。Streamlit 进程使用独立授权。
- **测试盘**点击「刷新资产与持仓」通过 QMT 桥接查询。默认使用仓库已有的仿真账户，可用 `ASSET_QMT_TEST_ACCOUNT_ID` 指定其他仿真账户。`ASSET_QMT_TEST_VK_URL` 可单独指定测试盘 Valkey 连接，未配置时使用项目已有桥接配置。净值历史从首次成功刷新开始记录。

资产快照保存在本地 `data/asset_management/accounts.sqlite3`。页面显示来源数据时间及获取时间，建议仅在受信任的本地环境访问。

持仓表按 [止损规则](STOP_LOSS_RULES.md) 分级，支持逐只设置成本比例、高点回撤或指定止损价。高点随资产快照积累，生效止损线只能上移。账户回撤另行显示 `-3%`、`-5%`、`-8%`、`-10%` 各档动作。

「清仓」需逐只确认。同花顺实盘记录待手动执行的计划，随后在券商端操作。QMT 测试盘可在仿真账户 ID 与 `ASSET_QMT_TEST_ORDER_ACCOUNT_ID` 一致且桥接服务已允许委托时提交限价卖单。刷新测试盘时，查询资产和核对该账户的委托状态共用同一个桥接客户端。只读核对无需委托授权。状态未知时先在 QMT 核对，避免重复提交。

### 策略管理

侧边栏的「策略管理」可以逐个编辑策略名称、简介和每周计划执行日，并按北京时间显示下一次计划运行日。资料保存在 `data/trading/strategy_profiles.sqlite`，执行日供计划管理使用。

持仓、调仓批次和成交明细按策略及账户从执行账本读取。默认账本为 `data/trading/portfolios.sqlite`，可通过 `STRATEGY_LEDGER_PATH` 指向执行脚本使用的其他账本。未建账的策略可先维护资料。

策略收益按现金与持仓估值之和相对初始资金计算。页面显示行情日期和来源，支持用 DataHub 的不复权日线更新估值。

### 4. 运行测试

```powershell
uv run python -m pytest -q --ignore=tests/integration
```

DataHub 的离线测试不需要真实账号：

```powershell
uv run python -m pytest -q tests/datahub_test.py
```

DataHub 的完整使用方式、路由规则、Provider 接入和集成测试说明见
[`docs/datahub/README.md`](docs/datahub/README.md)。

完成 `uv sync` 后运行 `uv run pre-commit install`。提交钩子通过现有项目环境运行架构检查。
可用 `uv run --no-sync python -m pytest -q tests/architecture_test.py` 单独执行检查。

### ETF 动量策略的三种 DataHub 数据源

`examples/etf_momentum.py` 的业务代码只调用 `DataHubClient`，可以用同一条回测流程验证
Tushare、QMT/XtQuant 和本地 QMT DuckDB cache。结果默认按数据源写入独立目录，避免相互覆盖：

```bash
uv run python examples/etf_momentum.py \
  --data-source tushare --start 2025-01-01 --end 2026-09-23

uv run python examples/etf_momentum.py \
  --data-source qmt --start 2025-01-01 --end 2026-09-23

uv run python examples/etf_momentum.py \
  --data-source cache --cache-path data/etf.duckdb --dividend-type none \
  --start 2025-01-01 --end 2026-09-23
```

cache 模式通过 `--cache-path` 读取本地 DuckDB 缓存（默认 `data/etf.duckdb`）；不复权缓存需显式
使用 `--dividend-type none`，复权行情应通过 Tushare 或 QMT Provider 获取。每次运行都会打印
实际 DataHub Provider、各标的记录数和回测指标，结果包括 `performance_metrics.csv`、每日收益、
回撤、权重及 PNG 图表。

### DataHub 编程接口

业务代码应依赖统一的 `MarketDataService` 或项目便捷入口 `DataHubClient`：

```python
from src.datahub import DataRequest, create_service

service = create_service()
try:
    bars = service.get_daily(
        DataRequest(
            symbols=("000001.SZ",),
            start="2024-01-01",
            end="2024-12-31",
            frequency="1d",
            adjust="qfq",
        )
    )
finally:
    service.close()
```

统一行情结果包含 `symbol`、`datetime`、`open`、`high`、`low`、`close`、
`volume`、`amount`、`source`、`frequency` 和 `adjust` 等字段。内部证券代码统一使用
`000001.SZ`、`600000.SH`、`430047.BJ` 格式；业务代码不应手工替换市场后缀。

## 数据与回测参数

### DataHub 行情参数

| 参数                      | 说明                                                              |
|---------------------------|-------------------------------------------------------------------|
| **symbol**                | 股票代码，例如 `600070` 或 `600070.SH`；客户端会补全交易所后缀。  |
| **period**                | 数据周期，例如 `1d`、`1w`、`1mon`。                               |
| **start date / end date** | 行情数据的起止日期。                                              |
| **dividend type**         | 复权方式：`front`（前复权）、`back`（后复权）、`none`（不复权）。 |
| **data source**           | 由 DataHub 路由配置决定，业务层无需指定第三方 API。                 |
| **TUSHARE_TOKEN**         | Tushare Adapter 使用的访问令牌；从环境变量读取。                   |
| **QMT_PATH**              | XtQuant/QMT Adapter 使用的本地 QMT 路径；从环境变量读取。           |
| **timeout / retries**     | 在 DataHub YAML 中配置请求超时和重试次数。                          |
| **cache / storage**       | DataHub 支持内存缓存、SQLite 和 DuckDB 持久化及版本记录。    |

### Backtrader 回测参数

| 参数                      | 说明                 |
|---------------------------|----------------------|
| **start date / end date** | 回测起止日期。       |
| **start cash**            | 初始资金。           |
| **commission fee**        | 交易佣金比例。       |
| **stake**                 | 每次交易的固定股数。 |

## 策略回测评分

每次 Python 回测生成 0–100 分的策略评分、评级和三项得分。Streamlit 在绩效摘要中显示总分，参数扫描按总分降序排列，同分时优先展示年化收益较高的组合。输出绩效 CSV 或 JSON 的回测脚本会一并保存评分。读取旧版 ETF、轮动和海龟结果时，页面会根据已有收益序列补算评分。

| 指标 | 权重 | 指标值 → 分项百分制 |
| --- | ---: | --- |
| 年化复合收益率 | 35% | 0% → 0，10% → 60，25% → 100 |
| 最大回撤幅度 | 35% | 5% → 100，20% → 60，40% → 0 |
| 年化夏普比率 | 30% | 0 → 0，1 → 60，2 → 100 |

表中的分数在相邻锚点间线性插值，超过端点时取端点值。各项乘以权重并保留两位小数后相加。评级为 A（85 分起）、B（70 分起）、C（55 分起）、D（40 分起）、E（低于 40 分）。例如，年化收益 10%、最大回撤 20%、夏普 1 的组合得 60 分，评级 C。规则版本记录在 `score_version`，当前为 `v1`。

评分以回测产生的周期收益计算，日、周、月频分别按每年 252、52、12 期年化。最大回撤从初始净值 1 起算。夏普使用周期收益的样本标准差，无风险利率设为 0。零波动时夏普项计 0 分，少于两期或收益数据无效时显示暂无法评分。少于一年时标注短样本。比较不同策略时，可使用相同的回测区间、频率和费用设定。

## 支持的策略

策略清单与元数据以 `src/strategy_catalog.py` 为权威来源。

**趋势类**
- **单均线（MA）**：以价格与单条移动均线的关系生成买卖信号。
- **双均线（MACross）**：快慢均线交叉识别趋势。
- **海龟交易（Turtle）**：价格通道突破判断趋势，ATR 管理仓位与退出。
- **指数择时（Index Timing）**：均线与 RSRS 判断指数仓位信号。

**轮动类**
- **ETF 动量**：按动量强弱在 ETF 池内轮动。
- **QB ETF 动量**：周频评估 ETF 动量并更新组合。
- **龙头轮动**：动量在龙头标的之间轮动。
- **行业轮动**：比较行业 ETF 动量，配置相对强势行业。
- **双轮行业 ETF**：趋势篮子与双冷门篮子之间动态配置。
- **神秘螺旋**：按相对强度筛选资产，月度轮动。

**选股 / 因子类**
- **小市值**：筛选小市值股票定期换仓。
- **微盘择时增强**：微盘股组合结合仓位择时信号。
- **自由现金流**：以自由现金流为核心信号构建组合。
- **自由现金流约束账户**：在自由现金流选股上加入账户预算与交易约束。
- **量稳换手率（STR/SCR）**：换手率稳定性指标选股。
- **46 因子中证 500**：价量、竞价等高频因子为中证 500 打分调仓。

**基准类**
- **等权持有**：对选定证券等权配置并持有。
- **买入持有**：买入后持有，用于比较策略表现。

## 常见问题

| 现象                       | 排查方向                                                                               |
|----------------------------|----------------------------------------------------------------------------------------|
| 请求失败                   | 检查 DataHub 路由、Provider 可用性、`TUSHARE_TOKEN`、QMT 环境和接口权限。             |
| 行情返回为空               | 检查统一证券代码、日期范围、Provider 权限和 DataHub 请求日志。                       |
| XtQuant 不可用             | 检查 QMT/MiniQmt、`QMT_PATH`、桥接服务和本机 Python 环境。                         |
| 单位或复权不一致           | 检查 `src/datahub/config/datahub.yaml` 中的 `units`、`routing` 和 `adjust` 配置。    |
