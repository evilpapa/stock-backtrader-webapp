# 股票量化研究与交易工作台

本仓库基于 Python 3.12 与 Streamlit 构建，整合 DataHub 行情与基本面数据访问、Backtrader 与自研面板回测引擎、资产和策略账本管理、每日流程看板，以及基于 QMT 桥接的模拟交易与只读监控。

行情与交易默认使用模拟数据验证。真实账户操作及真实数据联调须先取得授权。

## 启动与验证

运行环境要求 Python 3.12 及以上。`uv sync` 按 [pyproject.toml](pyproject.toml) 与 [uv.lock](uv.lock) 安装依赖，其中 `bigqmt-adapter`（`../bigqmt-adapter`）与 `qmt-parser`（`../qmt-parser/python`）以相邻目录可编辑源码安装，主依赖显式保留 `valkey` 客户端。

```bash
uv sync
uv run streamlit run app.py
```

Tushare 凭证通过环境变量 `TUSHARE_TOKEN` 提供。本地 QMT 使用可用客户端或桥接服务，`QMT_PATH` 可指定本机安装路径。默认数据路由、缓存与单位配置见 [datahub.yaml](src/datahub/config/datahub.yaml)。

```bash
bash scripts/check_offline.sh
```

离线门禁在隔离环境中使用锁定的公开依赖与模拟数据运行测试，不依赖真实 Tushare 或 QMT 连接。数据访问规范与口径说明见 [DataHub 文档](docs/datahub/README.md)。

## 工作台页面

应用顶部导航提供五个功能页面。

- **策略回测** 支持单标的均线扫描与多策略研究面板，覆盖进击的哈士奇、小市值、全天候多资产、ETF 动量、行业与龙头轮动、双轮行业 ETF、自由现金流、微盘择时、量稳换手率、高频 46 因子、指数择时和海龟交易。
- **资产管理** 展示实盘与测试盘的资产快照、净值走势、持仓与止损风控。
  - 实盘可通过同花顺投资账本接口刷新（配置 `ASSET_THS_MCP_TOKEN`），也可合并账户、持仓与收益 JSON（含 `group`、`account`、`positions`、`pnl`、`start`、`end`）后运行 `uv run python -m src.datahub.providers.tonghuashun_ledger < snapshot.json` 导入。
  - 测试盘通过 QMT 刷新，可用 `ASSET_QMT_TEST_ACCOUNT_ID` 指定仿真账户，`ASSET_QMT_TEST_VK_URL` 指定桥接地址。页面清仓逐只确认，实盘仅登记手动计划，测试盘直接提交须配置匹配的 `ASSET_QMT_TEST_ORDER_ACCOUNT_ID` 且桥接允许委托。详见 [订单状态与恢复](docs/trading/order_lifecycle.md)。
- **策略管理** 维护策略资料与展示计划日，只读展示执行账本中的持仓估值、单位净值收益、调仓与成交历史。可用 `STRATEGY_LEDGER_PATH` 指定账本，自动调度由独立运行入口管理。
- **每日流程** 只读汇总 Attack Husky（M2、M1）、Small Cap V5 及盘后行情归档的定时状态、阶段进度、产物与脱敏日志。
- **交易监控** 只读展示模拟盘与正式侧账户脱敏摘要、风控停发状态及 Acer 影子节点心跳和补传进度。配置与告警见 [交易监控与告警](docs/trading/trading_monitor.md)。

## 常用命令入口

研究与回测脚本位于 [examples](examples)，运维与交易脚本位于 [scripts](scripts)。各入口参数可通过 `--help` 查看。ETF 动量支持 Tushare、QMT 与本地日线缓存，其中缓存仅读取未复权行情。

```bash
uv run python examples/etf_momentum.py --help
uv run python -m examples.strategy_execution list
uv run python qmt.py --help
python scripts/qmt_parser_cli.py --help
```

## 文档导航

| 主题 | 入口 | 说明 |
| --- | --- | --- |
| 架构与治理 | [架构治理](docs/architecture/README.md) · [兼容性与数据决策](docs/architecture/decisions.md) | 架构测试边界、数据口径与历史兼容决策 |
| 数据层 | [DataHub](docs/datahub/README.md) | 路由策略、研究缓存与财务/分钟数据可见性 |
| 回测风控 | [风控回测](docs/risk_control/README.md) | `RiskConfig` 预设、历史样本与复权口径提示 |
| 交易与运维 | [交易文档总览](docs/trading/README.md) · [交易架构](docs/trading/architecture.md) | 三机架构、账户与委托生命周期、Linux 模拟盘、Acer 节点与监控对照 |
| 进击的哈士奇 | [策略总览](docs/strategies/attack_husky/README.md) · [策略规范](docs/strategies/attack_husky/SPEC.md) | M1/M2 独立复现规范、26 模型特征词典与年度滚动运维 |
| 小市值策略 | [策略总览](docs/strategies/small_cap/README.md) · [策略规范](docs/strategies/small_cap/SPEC.md) | V3 至 V5 演进、V5 双引擎复现规范与模拟盘运维 |
| 其他策略研究 | [策略文档目录](docs/strategies) | 全天候多资产、自由现金流、量稳换手率、微盘择时、双轮行业 ETF、高频 46 因子与指数择时 |
