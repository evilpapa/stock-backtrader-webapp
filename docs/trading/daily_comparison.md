# 同版本日对照与候选日报

[报表工具](../../scripts/trading_compare.py)离线读取单日文件。`compare` 配对稳定模拟和正式侧影子实例，`candidate` 按候选实例独立归档。

## 复现样例

```bash
OUT=$(mktemp -d)
INPUT=docs/trading/examples/d17
MANIFEST=deploy/trading/instances.example.toml
.venv/bin/python -m scripts.trading_compare compare --manifest "$MANIFEST" --stable "$INPUT/stable.json" --production "$INPUT/production.json" --output "$OUT"
.venv/bin/python -m scripts.trading_compare candidate --manifest "$MANIFEST" --candidate "$INPUT/candidate.json" --output "$OUT"
```

| 命令 | 输出根目录下的相对路径 | 合成样例 |
| --- | --- | --- |
| compare | `comparison/<strategy_id>/<release>/<trade_date>/` | [同版本对照](examples/d17/comparison.md) |
| candidate | `candidates/<instance_id>/<release>/<trade_date>/` | [候选日报](examples/d17/candidates.md) |
| export | `exports/<instance_id>/<trade_date>/day.json` | [导出所需决策输入](examples/d17/decision.json) |

日报含 `report.md` 和 `report.json`。相同内容重复发布复用原件，冲突返回非零，修订需换独立绝对路径。信号、预算与逐证券执行数据仅供内部研究，禁止写入公共监控目录。

## 输入与配对

单文件限 16 MiB。拒绝额外字段、重复键、重复标的或排名、同证券同方向重复记录、负数量和超额成交。

1. 按[部署清单](../../deploy/trading/instances.example.toml)匹配实例与来源。[稳定侧](examples/d17/stable.json)为 `stable / simulation`，[影子侧](examples/d17/production.json)为 `production / shadow`。[候选](examples/d17/candidate.json)来源取 `paper`、`shadow` 或 `shared`，共用模拟账户必须标为 `shared`。
2. 两侧策略、发布版本、交易日、上一交易日、数据截止瞬间及三项摘要须一致。时间须带时区，上一交易日可同时为空。
3. `model_sha256`、`parameters_sha256` 和 `data_sha256` 用 64 位小写十六进制表示，只计决策所用模型、参数和冻结数据。工具比对申报值，来源需追溯[发布记录](simulation_operations.md#程序发布与回退)。
4. `signals` 覆盖候选和计划证券的并集。未入选但需卖出的持仓允许排名为空。`orders` 按证券和方向汇总本次增减股数，保留完全被拦截的计划。多笔成交按股数加权计算均价。文件排除账号、合同号、密钥和原始日志。

## 如何阅读差异

差额按影子减稳定计算。以各自预算为分母，按参考价合计买卖双向金额，乘 10,000 得预算基点。`filled_attribution` 将成交占比差分解为取整前计划差减去以下四项缺口差。

| 缺口 | 股数计算 |
| --- | --- |
| 整手取整 | 取整前减取整后，向上取整可为负 |
| 人工保护 | 明确因保护人工持仓扣减的数量 |
| 其他委托差额 | 取整后减人工保护再减委托，重报可为负 |
| 未成交 | 委托减成交，包括拒单和撤余 |

- 成交率按参考成交额除以参考委托额。滑点按买入均价减参考价、卖出参考价减均价，乘成交股数后求和，除以参考成交额再乘 10000。正数代表成交不利。
- 费用按元求和后折算成预算基点。模拟账本中的费用沿用本地记账口径。延迟按参考委托额加权，建议两侧统一记录从决策完成到收到委托应答的毫秒数，不能混用不同起止点。
- 日收益按当日单位净值与指定上一交易日单位净值之比减一。归档口径见[对账与净值](mixed_account.md#对账与净值)。无上一日记录不推断首日收益。
- 没有委托时成交率与延迟为空，没有成交时滑点为空。任一有委托的行缺失费用或延迟时，对应汇总与差值留空。JSON 用 null，Markdown 报表用横线。只有一侧出现的标的保留单侧记录，逐证券差值留空。

## 从稳定模拟账本导出

执行主机盘后对账完成、数据稳定且钱包尚未跨日时运行。决策输入须另存排名、摘要、参考价、取整前后数量、保护扣减及延迟，单靠成交流水无法还原。

```bash
.venv/bin/python -m scripts.trading_compare export \
  --manifest deploy/trading/instances.example.toml \
  --root /srv/quant-drill --decision /srv/quant-input/decision.json \
  --output /srv/quant-daily
```

[导出器](../../src/trading/comparison_ledger.py)核对实例登记、钱包日期与初始资金，从 SQLite 一致快照和 `daily_nav_log.csv` 补齐委托、成交、均价、费用与净值。未决委托、未知撤单、待归属回报、在途人工单、缺当日净值或对账失败均阻断导出。已证实未派发的记录排除，委托缺对应计划时报错。输出可直接用于 `compare --stable`。
