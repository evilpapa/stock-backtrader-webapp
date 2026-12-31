# R23｜从 Core V1 到 V3 的工程实现与验收

> **交付目标**　在已有 V1 上增加可独立选择的 V3。每天保留 V1 最终名单和顺序，用预测收盘涨停概率调整分仓，只收紧原主池第 3～5 名的委托限价。通过第 6 节的逐行验收后，再用相同的连续复投回测对账。

工作目录为 `D:\gamedev\sbw\lbh\r23`。下文路径均相对于此目录。以 `baselines/V1` 和 `baselines/V3` 的冻结数据为准。`D:\gamedev\qb\core`、`lbh/attack_husky` 和基线目录只读。保持 V1 的默认行为，实验结果另存。实现和验收只需离线数据，不连接交易账户。

## 1. 要改什么

| 环节 | V1 | V3 |
|---|---|---|
| 日线筛选、竞价轨迹、双时点入围、主池排序 | Core R23 原规则 | 完全复用 |
| 最终名单 | 主池前 5，允许一只深低开股替换第 5 名 | 完全复用，保留 `slot` 和 `position` |
| 单股原始权重 | 20 日波动率截在 1.5%～10% 后取倒数 | 等权起步，按当天主池内涨停概率的相对排名倾斜 50% |
| 主池第 1～2 名限价 | 预测价上浮 1.5% | 不变 |
| 主池第 3～5 名限价 | 预测价上浮 1.5% | **预测价上浮 1.0%** |
| 深低开替补 | 指示价上浮 2% | 限价不变，原始权重为 1 |
| 总预算、单股上限、整手、成交、卖出、费用 | 沿用 V1 | 全部不变 |

**版本识别。** V1 对应 `auction`，V3 对应 `market/limit_trial/tail50`。只改分仓并沿用原限价得到 V2（`equal50`）。V3 不使用逆波动倾斜 `vol50`，也不按涨停概率换股，不增加股性 900 或 MA20 过滤。原有模型按原流程执行。

## 2. 数据流和接入点

`日线截至 T−1 → T 日 09:24:54 / 09:24:57 截面 → V1 排名 short → 主池概率 scores → V1 确定入选名单 → V3 覆盖权重和限价 → 原买单和卖出逻辑`

| 输入或输出 | 必备字段和约束 |
|---|---|
| `short` | 由 `alpha.Models.rank(early, late)` 生成，历史文件为 `cache/short{年}.parquet`。保留完整表，含 `date, ts_code, slot, payoff, loss, volatility, pred_price, limit, indicative, matched, gap` |
| `scores` | `cache/limit_model/score{年}.parquet`。列为 `date, ts_code, slot, prob`。覆盖该日所有正 `slot`，每只股票恰好一行。`prob` 是 0～1 浮点数，越大越可能当日收盘涨停 |
| 证券和时间 | `date` 为交易日日历日期，使用同一无时区时间类型。`ts_code` 保留前导零和交易所后缀，如 `000633.SZ`。价格为元，股数为股 |
| `slot` | 原主池名次为 1～20 的正数。深低开普通池为 −1～−5，确认池为 −11～−13。深低开两池可出现相同股票，不能先对整张 `short` 按股票去重 |
| `position` | 最终持仓席位。若确认池替换成功，替补的 `position=5`，但 `slot<0`。限价分支必须判断 `slot` |
| 输出 | 保留 `alpha.picks(short)` 的所有字段和顺序，仅替换 `budget_fraction` 与 `limit`。输出交给 `strategy.buys`，不要修改原始 `short` 或评分缓存 |

**沿用哪段代码。** `alpha.py` 的 `picks` 先取主池 1～5 名，再取确认池中 `payoff` 最大者。仅在其收益预测严格高于主池第五名 `payoff + 0.005` 时替换。排序同分依原函数处理。不要使用新概率决定替补。`limit_size.py` 的 `allocate(short, scores, True, 0.50)` 和 `tail` 是已跑通的分仓、限价参考。`limit_trial.py` 的 `rank` 用于另一个重排实验，V3 不调用它。

**回测和实盘边界。** 历史回放在 `history.History` 构建 `rows` 前接入新函数，维持 T 日撮合数据和 T+1 卖出预测的原用途。若另行接入实盘，在 `live.Market.choose` 取得 `short` 后调用同一函数，用当天 `late` 的特征实时预测，保留原有卖出状态保存流程。当前实盘仍是 09:26 取数、09:30:03 后委托的开盘模式。下文业绩对应竞价成交假设，不适用于该开盘模式。本文没有切换实盘版本。

## 3. 新增的涨停概率模型

**已有评分时**，直接读取对应年份的 `score{年}.parquet`。**需要重新推理时**，读取 `cache/limit_model/hit{年}.txt`，对正 `slot` 的股票按 `date, ts_code` 一对一关联当日 `late` 特征。`short` 单独不足以还原特征。检查模型字段名和顺序与 `train.FEATURES` 一致，使用 `model.predict(rows[FEATURES], num_threads=3)`，不先四舍五入。

**需要重训时**，以 `limit_model.py` 的 `train()` 为准。基线环境为 Python 3.11.9、pandas 2.3.3、NumPy 1.26.4、LightGBM 4.6.0。先导入 `env23` 以加载项目指定的 pandas。

1. 对年份 Y，训练年份从 `max(2020, Y−5)` 到 `Y−1`，包含两端。例，2026 年模型只用 2021～2025 年。训练集最大日期严格早于 Y 年 1 月 1 日，同一年不滚动重训。
2. 每年从 `../husky/r23/pool{年}.parquet` 读取 09:24:57 候选，保留 `old_pool=True`、`price>=2`、`gap>=−0.03000001` 的记录。`price` 为昨收。与 `../husky/r23/early{年}.parquet` 的 `date, ts_code` 做一对一内连接。训练用全部合格主池样本，推理只给当日原主池前 20 名打分。
3. 二分类标签 `hit = int(close >= ceiling)`，其中 `close` 为当日收盘价，`ceiling` 为当日涨停价，二者必须为正。盘中触板后打开计 0。标签只用于历史训练及事后评估。严禁将当日 09:25 成交价、成交量、收盘价、未来卖价、预测目标或事后交易状态作为打分输入。
4. 输入为 `train.py` 的 `FEATURES` 共 97 列，严格按下列顺序。特征计算复用 `features.daily_signals`、`features.inputs` 和 V1 的历史快照逻辑。保留原生允许的缺失特征值，不把整列缺失或缺行当作零。

```text
r1 r3 r5 r10 r20 r60 excess dd volatility peak body upper lower range turn turn20
activity relative_volume cap price amplitude gap_yesterday market breadth board20 gap
slope ratio intensity growth gap_relative age gap_vol imbalance pressure buy_depth
sell_depth net_flow large_flow flow5 shrink surge vol_yday amount20 free_cap pe
turn_f turn_rank preceding_peak prev_gap limit_count matched increase base_gap
free_intensity typical_intensity gap_floor demand buy_recovery hits rotation u1 u2 u3
gap_rank strength_rank imbalance_rank change inflow delta_bid delta_imbalance recovered
impulse gap_board slope_board matched_board pressure_board imbalance_board
intensity_board growth_board ratio_board ticks first_gap worst_gap underwater
bid_share pressure_mean pressure_end recovery51 late_flow late_move tail_move
tail_volume tail_pressure from_low market_deep market_gap
```

```json
{
  "objective": "binary", "learning_rate": 0.05, "num_leaves": 15,
  "min_data_in_leaf": 300, "feature_fraction": 0.85, "lambda_l2": 5.0,
  "seed": 42, "deterministic": true, "force_col_wise": true,
  "num_threads": 3, "verbosity": -1
}
```

用 `lightgbm.train` 训练，`num_boost_round=120` 单独传入。模型、评分和事后成交数据分开保存。年度模型缺失、主池评分缺失或重复、日期不符、概率越界时明确报错。不要自动切回 V1、沿用上一年模型或用等权补齐。

## 4. 分仓和价格的精确算法

### 4.1 按日计算权重

- 每天只对 `slot > 0` 的完整主池排名。令 `N` 为实际股票数，最多 20。按 `prob` **从小到大**排名，最小为 1，最大为 N，同分取平均名次。不要对入选的 5 只重新排名。
- 对入选主池股票计算 `signal = (2 × r − 1) / N − 1`，`raw = 1 + 0.50 × signal`。N 为 20 且没有并列时，最低为 0.525，最高为 1.475。50% 是原始权重的调整系数。
- 深低开替补不参加概率排名，使用 `raw = 1`。最终分母是当天实际入选股票的 `raw` 之和，包括替补。`budget_fraction = min(raw / sum(raw), 0.34)`。封顶之后不再归一化，余款留现金。不要乘 V1 的逆波动系数。
- V1 合法空仓日不新增订单。主池有股票而缺评分属于数据错误。最终入选股票不足 5 只时沿用实际名单，不从外部补股。

### 4.2 先定限价，再算股数

令 `F(x) = floor(x × 100 + 1e-7) / 100`。这里向下取整到分，复用 V1 已计算的预测价 `pred_price`。令 `L0` 为 `short.limit`，它已应用涨停价与参考价上浮 3% 的上限。

| 实际分支 | V3 限价 |
|---|---|
| 主池 `slot=1,2` | `min(L0, F(pred_price × 1.015))` |
| 主池 `slot=3,4,5` | `min(L0, F(pred_price × 1.01))` |
| 替补 `slot<0` | `min(L0, F(indicative × 1.02))` |

在 V1 最终名单上实现时，只需把 3～5 名的 V1 限价再与 `F(pred_price × 1.01)` 取较小值，其他订单原样保留。

```text
budget = min(开盘可用现金, 上一交易日权益 / 2)
wanted = int((budget × budget_fraction − 5) / ((1 + 0.0000854 + 0.00002) × limit) / 100) × 100
```

沿用 `strategy.buys`。`688` 开头至少 200 股，其他至少 100 股，不够则不发委托，不把余额重新分配。竞价回测中 `0 < auction < limit` 才可能成交，等于限价不成交。容量上限为 `floor(lots × 0.15) × 100` 股，`lots` 单位为手。仍按原规则收取费用并执行 T+1 卖出。改变分仓和价格后，成交股数、现金和后续复投路径会改变。

## 5. 可执行参考实现

在项目根目录运行。下面的 `v3` 复用 V1 的名单及价格函数，可同时处理单日或多日。每次输入的评分表须与该次输入的主池范围一致。

```python
from env23 import KEY, np, pd
from alpha import picks, limit_orders

def v3(short, scores):
    keys = KEY + ["slot"]
    top = short.loc[short.slot.gt(0), keys]
    if top.duplicated(KEY).any() or top.duplicated(["date", "slot"]).any():
        raise ValueError("主池代码或名次重复")
    scored = top.merge(scores[keys + ["prob"]], on=keys, how="outer",
                       validate="one_to_one", indicator=True)
    if not scored["_merge"].eq("both").all() or scored.prob.isna().any():
        raise ValueError("主池与评分不一一对应")
    if not scored.prob.between(0, 1).all():
        raise ValueError("概率越界")
    g = scored.groupby("date").prob
    r = g.rank(ascending=True, method="average")
    n = g.transform("size")
    scored["signal"] = (2 * r - 1) / n - 1

    chosen = picks(short)
    x = chosen.merge(scored[keys + ["signal"]], on=keys,
                     how="left", validate="one_to_one")
    if not x.signal.isna().equals(x.slot.lt(0)):
        raise ValueError("入选股票评分异常")
    raw = (1 + 0.50 * x.signal).where(x.slot.gt(0), 1.0)
    x["budget_fraction"] = (raw / raw.groupby(x.date).transform("sum")).clip(upper=0.34)
    mask = x.slot.between(3, 5)
    x.loc[mask, "limit"] = limit_orders(x.loc[mask], 0.01).limit
    return x.drop(columns="signal")
```

## 6. 验收用例与对账

### 首日样本

2021-01-04，初始资金 100 万元，当日预算 50 万元。表内权重仅作展示，程序使用完整精度。`r` 是概率从低到高的名次，列顺序仍用原主池名次。

| 原名次 | 代码 | r | raw | V3 预算占比 | V1 限价 | V3 限价 | V3 申报股数 | V3 成交股数 |
|---:|---|---:|---:|---:|---:|---:|---:|---:|
| 1 | 000633.SZ | 20 | 1.475 | 25.321888% | 5.17 | 5.17 | 24,400 | 24,400 |
| 2 | 600059.SH | 16 | 1.275 | 21.888412% | 17.17 | 17.17 | 6,300 | 0 |
| 3 | 600213.SH | 18 | 1.375 | 23.605150% | 9.00 | 8.95 | 13,100 | 0 |
| 4 | 600844.SH | 14 | 1.175 | 20.171674% | 4.08 | 4.06 | 24,800 | 24,800 |
| 5 | 300208.SZ | 1 | 0.525 | 9.012876% | 13.78 | 13.71 | 3,200 | 3,200 |

### 必测边界

| 场景 | 预期结果 |
|---|---|
| 概率并列，例如 `[0.1, 0.2, 0.2, 0.4]` | `r=[1, 2.5, 2.5, 4]`，`raw=[0.625, 1, 1, 1.375]`，归一并封顶后为 `[0.15625, 0.25, 0.25, 0.34]` |
| 2021-01-06，300762.SZ | `position=5, slot=-12`，指示价 54.19，限价 55.27，原始权重 1，最终预算占比约 18.018018% |
| 2024-03-05，002211.SZ | 权重封顶为 0.34，当日权重总和约 0.989682，不能再分摊 |
| 2025-04-07 | 主池只有 6 只，分母 N 取 6。第 5 席是 `slot=-11` 的 600363.SH，限价 57.26 |
| 2024-10-08 | 原竞价回测没有入围股票，无新买单，原持仓继续处理 |
| 主池缺分、同日重复评分、概率非有限值或超出 [0,1] | 在下单前报错并停止生成该批委托 |

### 全量验收脚本

把第 5 节和下方代码放在同一 Python 文件中运行，工作目录设为 `D:\gamedev\sbw\lbh\r23`。只读模型评分、历史候选及冻结账本，不接交易账户。

```python
from env23 import ROOT
from strategy import buys
from disk import Disk

disk = Disk()
frames = []
for year in range(2021, 2027):
    disk.wait()
    short = pd.read_parquet(ROOT / "cache" / f"short{year}.parquet")
    scores = pd.read_parquet(ROOT / "cache/limit_model" / f"score{year}.parquet")
    frames.append(v3(short, scores))
orders = pd.concat(frames, ignore_index=True)
base = ROOT / "baselines"
cols = KEY + ["position", "slot"]
def read(version, name):
    return pd.read_csv(base / version / f"{name}.csv", parse_dates=["date"])

old = read("V1", "picks")
expected = read("V3", "picks")
assert len(orders) == 7120 and orders.date.nunique() == 1424
for truth in (old, expected):
    pd.testing.assert_frame_equal(orders[cols], truth[cols], check_dtype=False)
np.testing.assert_allclose(orders.budget_fraction, expected.budget_fraction,
                           rtol=0, atol=1e-12)
np.testing.assert_array_equal(orders.limit, expected.limit)
assert (orders.limit < old.limit).sum() == 3841
assert (orders.limit <= old.limit).all()
assert orders.slot.lt(0).sum() == 348

# 使用归档的上一日账户值隔离买入逻辑，不代替完整的连续复投回测。
nav = read("V3", "nav").set_index("date")
prev = nav[["cash", "nav"]].shift(1, fill_value=1_000_000)
records = []
for day, rows in orders.groupby("date"):
    for o in buys(rows.itertuples(), prev.at[day, "cash"], prev.at[day, "nav"]):
        records.append((day, o.code, o.shares, o.price))
fields = KEY + ["wanted", "limit"]
actual = pd.DataFrame(records, columns=fields)
assert len(actual) == 7117
pd.testing.assert_frame_equal(actual, read("V3", "buys")[fields],
                              check_dtype=False, check_exact=True)
print("V3 选股、权重、委托限价及申报股数全部一致")
```

### 完整回测验收

使用 `qb/core.Runner`、`strategy.R23("auction")`、`history.History` 和 `history.Replay`，按 `limit_trial.py` 的 `prepare` 与 `run` 接线，使用独立输出目录，保持 `stress=False`。从 100 万元空仓开始，按原日历连续复投，范围为 2021-01-04 至 2026-11-30，共 1,431 个交易日。正常回测每年最后一个样本交易日不新开仓，2026 年截止 11 月 30 日。年化按 242 日计。不得将归档账户值或成交结果喂给完整回测。

| 验收项 | V1 | V3 |
|---|---:|---:|
| 入选记录 / 有入选的交易日 | 7,120 / 1,424 | 7,120 / 1,424 |
| 非零申报 / 买入成交笔数 | 7,118 / 5,755 | 7,117 / 5,288 |
| 扣费年化 | 84.79% | 90.17% |
| 最大回撤 | −20.70% | −19.79% |
| 夏普 | 2.31 | 2.43 |
| 期末资产 | 37,747,606.91 元 | 44,734,711.18 元 |

- `baselines/V1/picks.csv` 与 `baselines/V3/picks.csv` 的日期、代码、席位、原始名次必须逐行相同。两版各有 348 次深低开替补。V3 有 3,841 条限价更低，其余相同。
- `baselines/V3/buys.csv` 对照每笔申报和实际成交。`orders.csv` 按 `date, ts_code, entry, side` 核对股数、金额和费用，卖出按上午、下午汇总。`nav.csv` 按日期核对现金与总资产。股数和分位价格精确相同，权重绝对误差不超过 1e-12，账本金额绝对误差不超过 1e-5 元。
- 检查顺序为名单与评分覆盖 → 权重及限价 → 买单 → 成交和费用 → 每日净值。发现差异先定位第一条不一致记录。禁止用回测年化接近代替逐笔验收。
