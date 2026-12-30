# 策略目标与执行命令

## 目标文件

```bash
uv run python -m examples.strategy_execution list
uv run python -m examples.strategy_execution generate --help
```

[TargetPortfolio](../../src/execution_targets.py) 分别记录信号日与可执行交易日。空标的、零权重行表示整仓退出，某日无行表示跳过调仓。现金多头按交易所日历执行。海龟策略关闭做空，微盘择时的正仓位需配套当时可交易的成分。

## Backtrader 示例

`manifest.json` 中的 `prices` 用原策略数据源名称作键，路径相对于清单目录。CSV 或 Parquet 须含足够的预热历史，列为 `date,open,high,low,close,volume`。DataHub 的带时区 `datetime` 经 `to_backtrader_ohlcv()` 转为上海交易日，保留 `amount` 和来源、复权、版本属性，沿用原单位。

```json
{
  "prices": {"000001.SZ": "000001.csv"},
  "params": {"maperiod": 15}
}
```

```bash
uv run python -m examples.strategy_execution generate \
  --strategy ma --input manifest.json --calendar calendar.csv \
  --capital 1000000 --stake 100 --output data/trading/ma/targets.csv
```

MA 的 `--stake` 指定固定交易手数，其他策略沿用各自的仓位算法与 `params`。模拟手续费使用 `ChinaStockCommission`。

## 回放与 QMT

```bash
uv run python -m examples.intraday_execution backtest --help
```

[执行入口](../../examples/intraday_execution.py) 按整数股交易，研究端使用连续份额。`backtest` 和 `paper` 均由 `PaperBroker` 记账，需用 `--reference-dir` 指定原始日线执行价格。

| 子命令 | 行为 |
| --- | --- |
| `backtest` / `paper` | 前者逐日回放，后者用独立本地钱包模拟指定交易日的调仓，默认取目标文件最后一天 |
| `plan` | 读取 QMT 当日行情、合约和账户，测算目标股数，可初始化本地钱包 |
| `status` / `watch` | 前者按 `--account` 查询已有本地账本，后者在 `--seconds` 指定的时间内持续同步柜台回报 |
| `execute` / `cancel` | 执行调仓或按 `--client-id` 撤单。须明确账户、取得授权、传入 `--enable-orders` 并通过服务端权限检查。参见[订单状态与恢复](order_lifecycle.md) |
