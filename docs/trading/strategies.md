# 策略目标输入

`uv run python -m examples.strategy_execution list` 从策略目录列出可执行策略。`generate --help` 提供输入参数。现有目标使用 [`TargetPortfolio`](../../src/execution_targets.py) 校验。

信号和可执行交易日分别记录。整仓退出需要明确的空标的零权重行，无行表示当天无调仓。现金多头执行使用交易所日历。海龟目标明确关闭做空。微盘择时的正仓位需配套当时可交易的成分，研究的连续份额不用于券商报单。

## Backtrader 示例

创建输入清单 `manifest.json`，文件路径相对于清单所在目录。价格文件为DataHub转换后的
`date,open,high,low,close,volume`，支持CSV和Parquet；也接受DataHub标准的带时区
`datetime`列，经 `to_backtrader_ohlcv()` 转成上海交易日与标准列，保留 `amount` 和DataFrame
来源/复权/版本属性，不再次做单位转换。`prices`的键是原策略数据源名称。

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

MA原策略按固定手数交易，`--stake` 控制该手数。其他策略沿用自己的仓位计算和 `params`。
策略模拟按项目 `ChinaStockCommission` 收取手续费。价格文件需包含充分的指标预热历史。
