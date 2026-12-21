# 股票回测 Web 应用

Streamlit 应用提供 A 股策略回测、持仓风险查看和策略组合账本。回测使用 Backtrader 或策略自带的研究引擎。行情由 DataHub 提供。

## 启动与验证

运行应用需要 Python 3.12 或更新版本。`uv sync` 按项目锁文件安装依赖，其中 `bigqmt-adapter` 使用相邻的 `../bigqmt-adapter` 源码目录，并以 `bigqmt-adapter` 声明 Valkey 传输依赖，锁文件里保留 `valkey` 客户端。

```bash
uv sync
uv run streamlit run app.py
```

Tushare 使用环境变量 `TUSHARE_TOKEN`。本地 QMT 使用可用的客户端或桥接服务，`QMT_PATH` 可指定本机路径。数据路由和单位配置见 [DataHub 配置](src/datahub/config/datahub.yaml)。

```bash
bash scripts/check_offline.sh
```

离线门禁使用锁定的公开依赖和模拟数据。QMT 或 Tushare 实际连接由各自环境提供。相关用法见 [DataHub](docs/datahub/README.md)。

## 资产与策略管理

「资产管理」显示实盘或测试盘的资产、历史净值、持仓与风控。实盘快照可通过同花顺投资账本接口刷新，使用 `ASSET_THS_MCP_TOKEN`。也可把账户、持仓及收益响应合并为 JSON（`group`、`account`、`positions`、`pnl`、`start`、`end`），运行 `uv run python -m src.datahub.providers.tonghuashun_ledger < snapshot.json` 导入。

测试盘刷新使用 QMT。可用 `ASSET_QMT_TEST_ACCOUNT_ID` 指定仿真账户，`ASSET_QMT_TEST_VK_URL` 指定桥接。页面清仓逐只确认。实盘确认会登记手动计划，测试盘提交需要配置匹配的 `ASSET_QMT_TEST_ORDER_ACCOUNT_ID`，且桥接须允许委托。参见 [订单状态与恢复](docs/trading/order_lifecycle.md)。

「策略管理」保存每个策略的展示资料和计划日，展示执行账本中的持仓、调仓和成交。可用 `STRATEGY_LEDGER_PATH` 指定账本。计划日供展示，自动调度由相应运行入口管理。

## 研究入口

回测脚本位于 [`examples`](examples)。策略参数和样例命令可查相应入口的 `--help`。ETF 动量支持 Tushare、QMT 和本地日线缓存，缓存只读取未复权行情。

```bash
uv run python examples/etf_momentum.py --help
uv run python -m examples.strategy_execution list
uv run python qmt.py --help
python scripts/qmt_parser_cli.py --help
```

- [研究与策略报告](docs/strategies)
- [风控回测的口径限制](docs/risk_control/README.md)
- [交易计划与回放](docs/trading/README.md)
