# Attack Husky 策略实现规范（SPEC）

本文档是 Attack Husky 策略的独立工程实现规范，覆盖 `milestone-1`（17 模型基线）与 `milestone-2`（26 模型联合扩展版）。实现方无需查阅本仓库代码，即可依据本文档与 [MODELS_AND_FEATURES.md](MODELS_AND_FEATURES.md) 独立完成数据装配、模型训练、集合竞价选股、下单定仓与次日动态卖出。

本规范仅描述确定规则、数据结构、数学公式与状态机。本机部署、定时器与年度滚动运维见 [OPERATIONS.md](OPERATIONS.md)。

## 1. 范围、标的与时间约定

### 1.1 适用市场与交易日历

- **交易标的**：仅限沪深 A 股，证券代码前缀属于 `00`、`30`、`60`、`688`，后缀为 `.SH` 或 `.SZ`。北交所股票（`.BJ`）禁止进入盘前候选池、竞价打分、市场广度统计与新开仓。
- **20% 涨跌幅板块判定（`board20`）**：
  - 买入侧与日线特征：代码以 `688` 开头，或代码以 `30` 开头且交易日 `date >= 2020-08-24`。
  - 卖出侧与跳价子模型（2020-08-24 之后全样本）：代码以 `688` 或 `30` 开头。
- **科创板标识（`star`）**：代码以 `688` 开头。申报最小数量为 200 股，步进 100 股（策略在回测与卖出分片中统一按 100 股整手递增，同时保证单笔委托及剩余持仓均不少于 200 股或清零）。主板与创业板最小数量和步进均为 100 股。
- **时区与时间轴**：所有时刻统一使用 `Asia/Shanghai`（北京时间）。
- **年末开仓禁令**：每个自然年的最后一个交易所交易日禁止开立新仓，仅处理存量持仓卖出与收盘估值。
- **严格因果原则**：T 日开盘前特征仅读取 T−1 日及更早的已收盘数据；T 日竞价特征仅读取事件时间不晚于决策截断时刻的快照；T+1 盘中卖出决策仅读取已完成分钟线。

### 1.2 价格取整与通用符号

- **向下取分函数**：

```text
cents(x) = floor(x * 100 + 1e-7) / 100
```

- **默认涨跌停价回退公式**（仅在竞价快照缺失交易所上下限时使用）：
  - 涨停回退：`floor(pre_close * m_up + 0.500001) / 100`，其中 `board20` 取 `m_up = 120`，ST 取 `105`，其余取 `110`（注：日线 `limit_hit` 预热回退仅区分 `board20=120` 与非 `board20=110`）。
  - 跌停回退：`floor(pre_close * m_dn * 100 + 0.500001) / 100`，其中 `board20` 取 `m_dn = 0.80`，ST 取 `0.95`，其余取 `0.90`。
- **关键浮点阈值**：深低开阈值固定为 `DEEP = -0.03000001`，高开过滤上限为 `+0.03000001`，用于规避浮点边界抖动。

## 2. 数据契约

实现方需提供以下 4 类原始数据，全部按 `(date, ts_code)` 唯一索引。

| 类别 | 必需字段 | 单位与口径 | 可见时点 |
| --- | --- | --- | --- |
| 日频行情（`daily`） | `open`, `high`, `low`, `close`, `pre_close`, `vol`, `amount` | 价格为未复权元；`vol` 为手（100 股）；`amount` 为千元 | T−1 收盘后 |
| 日频估值与状态（`daily_basic`, `stock_st`, `moneyflow`） | `turnover_rate`, `turnover_rate_f`, `circ_mv`, `free_share`, `pe_ttm`, `st`, `net_mf_amount`, `buy_lg_amount`, `buy_elg_amount`, `sell_lg_amount`, `sell_elg_amount` | `turnover_rate*` 为百分比；`circ_mv` 为万元；`free_share` 为万股；`moneyflow` 金额为万元（入特征前乘 `10` 对齐至千元） | T−1 收盘后 |
| 基准指数与交易日历 | 中证 500（`000905.SH`）`close`；交易所开市日序列 `trade_cal` | 指数点位；严格递增交易日 | T−1 收盘后 / 静态 |
| 集合竞价 L1 快照（`auction`） | `md_time`, `last`, `pre_close`, `min`, `max`, `bid1`, `ask1`, `bid_size1`, `ask_size1`, `bid_size2`, `ask_size2`；事后开盘终值 `auction`, `lots` | `md_time` 为 `HHMMSSmmm` 整数（如 `92457000`）；`bid_size*`/`ask_size*` 与 `lots` 为手（100 股）；`min`/`max` 为当日跌停价/涨停价 | 快照按 `md_time` 实时可见；`auction`/`lots` 仅 09:25 后用于成交核算与训练标签 |
| 1 分钟 K 线（`minute`） | `clock`（`09:31` 至 `11:29` 与 `13:01` 至 `14:50` 共 229 根）, `close`, `vol`, `amount` | `vol` 为股；`amount` 为元；`vwap = amount / vol`（`vol > 0`） | 每分钟收盘后逐根可见 |

### 2.1 竞价快照有效性与截断抽取

单条竞价快照有效当且仅当同时满足：

```text
last > 0
AND pre_close > 0
AND bid1 == ask1 == last
AND bid_size1 == ask_size1 > 0
```

按以下 4 个时点抽取 T 日集合竞价字段（每只股票在截止时刻前取 `md_time` 最大的一条有效快照）：

1. **`base` 基准截面**：`09:20:00.000 <= md_time <= 09:24:00.000`，提取 `lastbase`、`bid_size1base`。
2. **`54` 提前截面**：`09:20:00.000 <= md_time <= 09:24:54.000`，提取 `last54`、`pre_close54`、`min54`、`max54`、`bid_size154`、`bid_size254`、`ask_size254`、`md_time54`。
3. **`57` 决策截面**：`09:20:00.000 <= md_time <= 09:24:57.000`，提取 `last57`、`pre_close57`、`min57`、`max57`、`bid_size157`、`bid_size257`、`ask_size257`、`md_time57`。
4. **全程路径（`path`）**：取 `09:20:00.000 <= md_time <= 09:24:51.000` 内全部有效快照，另取 `md_time <= 09:24:30.000` 的末条有效快照用于计算 `late_flow` 与 `late_move`。

### 2.2 复权与历史预热

- 日线多日收益与回撤统一基于累计复权因子 `adj = cumprod(1 + close / pre_close - 1)` 计算，不直接用未复权收盘价相除。
- 盘前日线特征至少需 T 日之前 90 个连续交易日（实盘与年度滚动建议预热至少 100 至 120 个交易日）。
- 竞价匹配金额 `matched = last * bid_size1 * 100`（单位为元）。历史中位数 `prior_matched` 取前 20 个交易日同一截断时刻的 `matched` 中位数，严格排除 T 日。

## 3. 阶段一：T−1 盘前过滤与候选池

所有日线条件在 T−1 收盘后计算，结果后移 1 个交易日映射为 T 日盘前候选。

### 3.1 M1 与 M2 共用的主选股池与扩展池

定义中间量（均在 T−1 截面计算，`rank_pct` 为当日全市场百分位排名）：

- `r1 = close / pre_close - 1`，`adj = cumprod(1 + r1)`
- `r3 = adj / adj.shift(3) - 1`，`r5 = adj / adj.shift(5) - 1`，`r60 = adj / adj.shift(60) - 1`
- `excess = r5 - index_000905.pct_change(5)`
- `dd = adj / adj.rolling(10).max() - 1`
- `avg = amount.rolling(20).mean()`，`turn20 = turnover_rate.rolling(20).mean()`
- `vol = r1.rolling(20).std()`，`peak = r1.rolling(20).max()`
- `upper = (high - max(open, close)) / (high - low)`（若 `high == low` 则为 `NaN`）
- `activity = rank_pct(amount).rolling(20).max()`，`cap = rank_pct(circ_mv)`
- `observations = close.rolling(90).count()`

通用准入条件 `eligible`：

```text
observations >= 80
AND close.rolling(20).count() == 20
AND cap > 0.10
AND st == False
AND turnover_rate is not NaN
AND amount > 0
```

定义 4 个规则子池：

1. **强势活跃回调（`u1`）**：
   - 先定义 `active = (peak > 0.05) AND (activity > 0.80)`。
   - `u1 = active AND (-0.12 <= dd <= -0.04) AND (r3 < 0)`。
2. **冲高分歧（`u2`）**：
   - 先定义 `disagreement = (amount > 1.3 * avg) AND ((close / open < 0.97) OR (upper > 0.50))`。
   - `u2 = (r1.rolling(10).max() >= 0.08) AND (dd > -0.15) AND (disagreement.rolling(3).max() == 1)`。
3. **活跃相对超跌（`u3`）**：
   - `u3 = (excess < -0.04) AND (rank_pct(avg) > 0.70) AND (rank_pct(turn20) > 0.60) AND (rank_pct(vol) > 0.60) AND (r60 > -0.20)`。
4. **高换手轮动扩展池（`rotation`）**：
   - `rotation = (rank_pct(turn20) > 0.70) AND (rank_pct(avg) > 0.50) AND (dd < -0.02)`。

集合关系：

- 盘前入池条件（用于特征装配与全量模型训练）：`eligible AND (active OR u2 OR u3 OR rotation)`。
- 有效竞价池 `pool`：`hits > 0 OR rotation`，其中 `hits = int(u1) + int(u2) + int(u3)`。
- 主池准入标志 `old_pool`：`hits > 0 AND observations == 90`。

### 3.2 M2 专用的独立触板回落池（`touch`）

`milestone-2` 额外维护一组与主池独立的触板回落候选池（源码 `r33_universe.prior`）。定义 T−1 涨停价 `bound` 优先取历史 `max57`，缺失时按第 1.2 节公式回退：

- `touch = (high >= bound - 0.0001) AND (bound > 0)`
- `touches = touch.rolling(20).sum()`
- `fade = (high / close - 1).rolling(10).max()`

T−1 盘前准入条件：

```text
touches > 0
AND fade >= 0.02
AND close.rolling(90).count() >= 80
AND close.rolling(20).count() == 20
AND close >= 2.0
AND st == False
AND cap > 0.10
AND amount > 0
```

## 4. 阶段二：T 日集合竞价打分与选股

### 4.1 竞价基础过滤与宽限价上限

对进入 `pool` 的候选，分别在 `54` 秒与 `57` 秒截面计算竞价特征（精确公式见 [MODELS_AND_FEATURES.md](MODELS_AND_FEATURES.md)）：

- 有效竞价条件 `valid`：`ratio is not NaN AND slope is not NaN AND gap <= +0.03000001`（主池与扩展池要求前 20 日匹配金额完整，即 20/20 日有效）。
- 双快照共识条件 `shared`：在 `57` 秒与 `54` 秒均满足 `valid AND pool`，取两者的交集；双快照模型分 `score = (score_57 + score_54) / 2`，其中 `score_57`、`score_54` 均为 `volume` 模型 (`q1.txt`) 在对应截面的预测值。
- 最低前收过滤：`price >= 2.0`（T−1 收盘价不低于 2 元）。
- 统一宽限价硬顶：

```text
wide_limit = min(max57, cents(pre_close57 * 1.03))
```

### 4.2 M1 主池排序与 Top-5 选股

在满足 `shared AND price >= 2.0 AND old_pool AND gap >= -0.03000001` 的股票中构建当日主池：

1. **规则混合分 `mix`**（在主池内按日分别做 `rank_pct`，缺失填 `0.5`）：
   - `history = (rank_pct(surge) + (1 - rank_pct(shrink)) + rank_pct(turn20)) / 3`
   - `auction_score = (rank_pct(ratio) + rank_pct(intensity) + rank_pct(increase)) / 3`
   - `mix = 0.30 * history + 0.50 * auction_score + 0.10 * rank_pct(slope) + 0.10 * (1 - rank_pct(gap))`
2. **模型修正收益 `adjusted`**：
   - 使用 `retention` 模型预测 `pred_day`、`pred_drift`。
   - `adjusted = pred_day - pred_drift`。
3. **主池综合优先级 `priority`**（在主池内按日计算百分位）：

```text
priority = 0.75 * ((rank_pct(score) + rank_pct(mix)) / 2) + 0.25 * rank_pct(adjusted)
```

4. 按 `priority` 降序（并列按 `ts_code` 升序）截取 Top-20（`slot = 1..20`），取前 5 名作为初始主选名单（`position = 1..5`）。

### 4.3 M1 深低开独立子池与第五席替换

在满足 `shared AND price >= 2.0 AND gap < -0.03000001` 的股票中构建当日深低开子池：

1. 在深低开子池内计算 25 维 `DEEP` 特征，调用 7 个 `deep` 模型预测 `deep_ret`、`deep_sweet_ret`、`deep_jump3`、`deep_drift` 等。
2. 计算深低开综合分（深低开子池内按日 `rank_pct`）：

```text
deep_score = 0.65 * rank_pct(deep_ret)
           + 0.20 * rank_pct(deep_sweet_ret)
           + 0.15 * (1 - rank_pct(deep_jump3))
```

3. 筛选确认修复子集：`imbalance > 0 AND slope > 0`，按 `deep_score` 降序（并列按 `ts_code` 升序）取最多 3 只（`slot = -11..-13`）。
4. 对全部候选（含主池 Top-20 与深低开确认前 3）使用 `path` 模型的 `payoff` 预测值。
5. **第五席替换规则（`conf_payoff_only`）**：
   - 从确认修复前 3 中选 `payoff` 最高者 `d*`（并列按 `ts_code` 升序）。
   - 设主选名单第 5 名为 `c5`。仅当 `d*.payoff > c5.payoff + 0.005`（高出逾 50 bp）时，用 `d*` 替换 `position = 5`。

经过第 4.2、4.3 节并套用第 5 节限价与逆波动配权后，即得到 **`milestone-1` 最终 5 票清单**（记为 `base`）。

### 4.4 M2 扩展决策链路（在 M1 `base` 之上叠加）

`milestone-2` 每日先完整运行 M1 流程生成 5 票清单 `base`，随后依次执行以下 6 步扩展：

#### 步骤 1：全市场竞价广度与 80% 覆盖门禁（R40）

对当日沪深全市场（前缀 `00`/`30`/`60`/`688`）在 `09:24:57` 的有效报价（`last57 > 0`、`pre_close57 > 0`、`md_time57 <= 92457000`）统计：

- `quotes`：当日有效报价证券数。
- `advance = mean(gap > 0)`，`deep = mean(gap < -0.03000001)`。
- **覆盖保护门禁**：若 `quotes < 0.80 * median(past_60d.quotes)`，当日直接阻断新开仓。
- 计算滞后市场状态（过去 60 日滚动窗口，`min_periods = 20`，严格不含 T 日）：
  - `cold = past_60d.advance.quantile(0.15)`，`panic = past_60d.deep.quantile(0.85)`。
  - `stress = (advance < cold) AND (deep > panic)`。
  - `weak = (idx_close[t-1] < MA20(idx_close)[t-1]) AND (idx_close[t-1] < idx_close[t-6])`（中证 500 收盘价）。

#### 步骤 2：触板回落五席替补池（R33 + R35）

对第 3.2 节触板回落盘前候选加载 `09:24:57` 快照：

- 历史匹配金额中位数要求过去 20 日内至少有 15 日有效（`available >= 15`），放宽于主池的 20/20 要求。
- 有效筛选：`ratio is not NaN AND slope is not NaN AND gap <= +0.03000001 AND ceiling_bid > 0`，其中 `ceiling_bid = min(max57, cents(pre_close57 * 1.03))`。
- 构造 36 维 `touch` 特征，调用 3 个 R33 模型预测 `expected`、`jump`、`risk`。
- 初始限价设为 `limit = min(ceiling_bid, cents(indicative * (1 + clip(jump + 0.005, 0.02, 0.06))))`，置 `payoff = expected`、`loss = risk`、`slot = -35`。
- 剔除已出现在 M1 `base` 5 票中的证券，按 `expected` 降序（并列按 `ts_code` 升序）排序，保留满足 `available >= 18` 的前 5 只作为替补候选 `new`（当日不足 5 只则报错停开）。

#### 步骤 3：深低开跳价概率报价放宽（R36 `prob`）

对 `base` 与 `new` 中所有满足 `gap < -0.03000001` 的股票，构造 14 维 R36 57 秒特征，运行 4 个跳价模型（`median_jump`, `upper_jump`, `prob_jump`, `after_jump`）。若：

```text
prob_jump >= 0.35
```

则将该股申报限价直接放宽至 `ceiling_bid`（即 `limit = max(limit, ceiling_bid)` 并受 `ceiling_bid` 封顶）。

#### 步骤 4：三档预算同口径第五席换股提议（R37 `edge18_50`）

取 `base` 第 5 名与 `new` 的 5 只替补共 6 只候选，分别复制到三档模拟预算 `BUDGETS = (100000, 500000, 2000000)`，构造新旧配对 46 维特征，调用 R37 `delta` 模型预测净收益差。对每只替补求 3 档预算下的预测均值 `edge`：

- 在 `available >= 18` 且 `edge > 0.0050`（+50 bp）的替补中选 `edge` 最大者（并列按 `ts_code` 升序）。
- 若存在合格替补，用其替换 `base` 第 5 名得到提议清单 `proposed`（沿用原第 5 名的初始 `budget_fraction`）；否则 `proposed = base`。

#### 步骤 5：基于匹配额与买盘承接的组合配权倾斜（R42 `liquid`）

分别对 `proposed`（记为 `main`）和 `base`（记为 `old`）两份 5 票清单独立执行权重调整：

1. 对 `budget_fraction > 0` 的股票计算 `matched` 的截面百分位 `matched_rank = rank_pct(matched)`（缺失填 `0.6`）。
2. 定义买盘承接状态 `positive = (slope > 0) AND (imbalance > 0) AND (budget_fraction > 0)`。
3. 计算乘子并重新归一、封顶：

```text
multiplier = exp(matched_rank - 0.6) * (1.5 if positive else 1.0)
raw_w = prior_budget_fraction * multiplier
budget_fraction = min(raw_w / sum(raw_w), 0.34)
```

若单票截顶后权重之和小于 1，差额留作现金，不再二次分配。

#### 步骤 6：按当日真实预算线性插值否决（R45 `margin25`）

仅当 `main` 第 5 名为触板替补（`slot == -35`）时触发复核：

1. 对 6 只第五席候选（原第 5 名 + 5 替补）在三档预算 `(100000, 500000, 2000000)` 下构造 29 维 R43 特征（含 `sh57=1, sz57=1` 及当日 4 项市场状态 `advance, deep, stress, weak`），调用 `value` 模型预测 3 档预算下的预期单位资金净收益。
2. 计算当日实际开盘预算 `batch = min(available_cash, 0.5 * prev_nav)`：
   - 替补拟投金额 `bid = batch * main_5th.budget_fraction`。
   - 原第 5 名拟投金额 `ref = batch * old_5th.budget_fraction`。
3. 分别对三档预测值做分段线性插值（超出 `[100000, 2000000]` 端点夹取边界值）：

```text
diff = interp(bid, [1e5, 5e5, 2e6], value_new) - interp(ref, [1e5, 5e5, 2e6], value_old)
```

4. 若 `diff < -0.0025`（替补落后原第 5 名超过 25 bp），则否决换股，最终下单清单回退为整份 `old`；否则采用 `main`。

## 5. 阶段三：限价、仓位预算与竞价买入执行

### 5.1 限价汇总表

| 候选类别 | 初始限价公式 | 最终硬顶 |
| --- | --- | --- |
| M1 / M2 主池（`slot > 0`） | `cents(pred_price * 1.015)`，其中 `pred_price = round(clip(indicative * (1 + pred_drift), floor, max57), 2)` | `wide_limit = min(max57, cents(pre_close57 * 1.03))` |
| M1 深低开确认替补（`slot in {-11,-12,-13}`） | `cents(indicative * 1.020)` | `wide_limit` |
| M2 触板替补（`slot == -35`） | `cents(indicative * (1 + clip(jump + 0.005, 0.02, 0.06)))` | `wide_limit` |
| M2 深低开且 `prob_jump >= 0.35` | 放宽至 `wide_limit` | `wide_limit` |

最终限价均取 `min(initial_limit, wide_limit)`。

### 5.2 资金预算、M1 逆波动配权与股数取整

- **每日新增预算**：`batch = min(available_cash, 0.5 * prev_nav)`（半仓滚动，单日最多投入前收权益的 50%）。
- **M1 逆波动配权（`inverse_vol`）**：
  - `vol = clip(volatility, 0.015, 0.10)`，缺失取 `0.05`。
  - `w = 1 / vol`，`budget_fraction = min(w / sum(w), 0.34)`。
  - 单票最高占当日批次 34%（折合新开单票上限为前收权益 17%）；同标的跨日允许叠加持仓。
- **M2 配权**：先按 M1 逆波动得到初始 `budget_fraction`，再经第 4.4 节步骤 5 的 R42 `liquid` 倾斜并封顶 34%。
- **申报股数取整（`order_size`）**：预留最低 5 元佣金与保守过户费缓冲（`rate = 1 + commission_rate + 0.00002`）：

```text
shares = max(0, floor((ticket - 5.0) / (rate * limit) / 100)) * 100
if star and shares < 200:
    shares = 0
```

其中 `ticket = batch * budget_fraction`，回测默认 `commission_rate = 0.0000854`。

### 5.3 回测撮合口径与实盘截断

- **回测竞价成交规则**：
  - 仅当 `auction > 0` 且 **严格满足** `auction < limit` 时成交（同价保守计未成交）。
  - 成交量受竞价最终成交量 `lots` 的 15% 约束：`cap_shares = floor(lots * 0.15) * 100`，`filled = min(shares, cap_shares)`；若 `filled < (200 if star else 100)` 则记未成交。
  - 按 `auction` 价入账，基础买入滑点为 0。
- **实盘 / 模拟盘执行边界**：
  - 09:20 开始流式采集，09:24:57.000 冻结快照并完成推理与计划，09:25:00 前完成限价单派发；错过 09:25:00 截止时刻跳过剩余未派单，不追单。

## 6. 阶段四：T+1 及跨日动态卖出状态机

每笔买入成交独立记录为批次 `Lot(code, bought, qty, mark, scale=1.0, missing_days=0)`，按原始买入日 `bought` 计算滞留交易日数 `hold_day = trading_day_index(date) - trading_day_index(bought)`（T+1 为 `hold_day = 1`）。

### 6.1 229 分钟执行网格

每日卖出窗口覆盖 229 根 1 分钟 K 线，索引 `t in 0..228`：

- 上午：`t = 0..118` 对应 `09:31..11:29`（`AM_END = 119`）。
- 下午：`t = 119..228` 对应 `13:01..14:50`。
- `t = 29` 对应 `10:00`；`t = 59` 对应 `10:30`；`t = 109` 对应 `11:20`；`t = 203` 对应 `14:25`。

### 6.2 基础累计卖出目标曲线（`ml_sell_t2late`）

#### 情形 A：T+1（`hold_day == 1`）

在 `10:00`（完成第 30 根分钟线 `t = 0..29`）提取 44 维 `SELL10` 特征并运行 `sell10` 模型，输出预测的午后相对上午卖价溢价 `f = pred(pm_vwap / am_vwap - 1)`：

1. **上午权重与加速判定**：
   - 若 `f` 有效（有限值）：
     ```text
     z = clip(-f / 0.005, -4.0, 4.0)
     weight = 0.15 + 0.75 / (1.0 + exp(-z))
     acc = (f < -0.004)
     ```
   - 若 `f` 缺失（如首年预热或异常缺失），回退规则分流：
     ```text
     acc = (gap >= 0.015 AND close[29] >= open) OR (close[29] >= vwap30 AND close[29] >= open)
     weight = 0.65 if close[29] >= vwap30 else 0.25
     ```
2. **上午目标股数 `morning`**：
   - 若 `acc` 为真，则 `morning = qty`。
   - 否则 `am = floor(qty * weight / 100) * 100`；若 `am < min_lot` 或 `qty - am < min_lot`（`min_lot = 200 if star else 100`），则 `morning = qty`，否则 `morning = am`。
3. **分时段线性释放曲线 `base_target[0..228]`**：
   - `t < 59`（10:30 之前）：`0`。
   - `t in 59..118`（10:30–11:29，共 60 根）：`floor((t - 58) * (morning // 100) / 60) * 100`。
   - `t in 119..228`（13:01–14:50，按 `duration = 95` 至 14:35 完成）：
     `morning + floor(min(t - 118, 95) * ((qty - morning) // 100) / 95) * 100`。

#### 情形 B：T+2 及以后滞留批次（`hold_day >= 2`）

- 释放窗口提前至 `t in 31..118`（10:02–11:29，共 88 根）：
  `base_target[t] = floor((t - 30) * (qty // 100) / 88) * 100`，`base_target[119:] = qty`。

### 6.3 涨停封板锁仓与炸板 2 分钟清仓状态机

对 `hold_day <= 2` 的批次施加因果涨停锁仓（`hold_day >= 3` 不再锁仓，直接按 `base_target` 退出）：

- 涨停封板阈值：`lim_up = pre_close * (1.195 if board20 else 1.095)`。
- 炸板退出阈值：`take_thr = pre_close * (1.18 if board20 else 1.09)`。
- 逐分钟 `t = 0..228` 推进状态（初始 `touched_lu = False`, `broken = False`, `break_min = 229`）：
  1. `prev_price = close[t - 1] if t > 0 else open`（严格使用上一已完成价格，绝不读本分钟 `close[t]` 决定本分钟锁仓）。
  2. 若 `close[t] >= lim_up`，置 `touched_lu = True`。
  3. 若 `touched_lu AND (close[t] < take_thr) AND (not broken)`，置 `broken = True`，`break_min = t + 2`（炸板延后 2 分钟释放全部目标）。
  4. 计算本分钟锁仓后目标 `locked[t]`（设 `prev = locked[t - 1]`，`t = 0` 时为 `0`）：
     - 若 `t >= break_min`：`locked[t] = qty`。
     - 否则若 `prev_price >= lim_up`：`locked[t] = prev`（封板期间不新增卖出目标）。
     - 否则：`locked[t] = max(prev, base_target[t])`。

### 6.4 最低佣金步长合批（`batch = "fee"`）

为减少单笔不足 5 元最低佣金造成的高额小额磨损，对累计卖出目标 `target` 施加合批步长：

1. 参考价 `ref_p = open if open > 0 else pre_close`，名义门槛 `M = 5.0 / 0.0000854`（约 58,548.01 元）。
2. 步长股数：`step = ceil(M / (100 * ref_p)) * 100`。
3. 常规分钟：`due[t] = (target[t] // step) * step`。
4. **冲量与清仓释放**：
   - 上午冲量段（`109 <= t < 119`，即 11:20–11:29）与下午冲量段（`t >= 203`，即 14:25–14:50）：`due[t] = target[t]`。
   - 若 `hold_day <= 2` 且 `t >= 1` 且 `close[t - 1] >= lim_up`：置 `due[t] = 0`（封板不释放）。
   - 凡 `target[t] == qty` 的分钟：`due[t] = qty`（清仓指令立即可释放）。
5. 取单调非递减前缀最大值：`final_target = maximum.accumulate(due)`。

### 6.5 M2 专用的 T+1 开盘修复失败快卖（R44 `failed`）

仅在 `milestone-2` 且 `hold_day == 1` 时生效。在第 5 根分钟线（09:35，`t = 4`）收盘后检查：

```text
open / pre_close - 1 < -0.015
AND 0 < close[4] < min(open, close[0])
```

若触发，额外构造加速目标：

1. 线性爬坡 `ramp[6..29]`（09:37–10:00，共 24 根）：`ramp[t] = floor((t - 5) * (qty // 100) / 24) * 100`，`ramp[30:] = qty`。
2. 对 `ramp` 同样执行第 6.4 节 `fee` 合批与 `close[:-1] >= lim_up` 封板屏蔽，得到 `early`。
3. 与常规目标合并：`final_target = maximum(final_target, maximum.accumulate(early))`。

### 6.6 分钟成交容量、费用与跨日估值

- **分钟有效容量**：每根分钟线要求 `vwap > floor + 0.0001`（非跌停价有效成交）；单分钟最大可卖股数为上一完成分钟与当前分钟成交量的 1% 的较小值（均按 100 股向下取整，`t = 0` 上一分钟容量为 0）：
  ```text
  cap[t] = min(floor(vol[t - 1] / 10000) * 100, floor(vol[t] / 10000) * 100)
  ```
- **多批次共享容量**：同一股票在同一交易日若有多笔历史批次，按先进先出顺序共享每日分钟剩余容量 `remaining[t]`；科创板每笔分片及剩余持仓均须满足 200 股约束（或全清）。
- **卖出成交价与费用**：
  - 成交价按分钟 `vwap * scale * (1 - 0.0015)` 计算（15 bp 卖出滑点）。
  - 每个非零成交分片独立计费：
    - 佣金：`max(5.0, gross * 0.0000854)`。
    - 过户费：`gross * (0.00002 if date < 2022-04-29 else 0.00001)`（买卖双边均收）。
    - 印花税：`gross * (0.001 if date < 2023-08-28 else 0.0005)`（仅卖出收）。
- **除权衔接与停牌估值**：
  - 每个有收盘价的交易日更新复权因子：`lot.scale = lot.mark / quote.pre_close`，`lot.mark = quote.close * lot.scale`。
  - 停牌或无有效行情日：`lot.missing_days += 1`，不卖出；若 `missing_days >= 20`，净值核算中该批次暂按 0 估值但保留持仓股数，复牌后恢复估值并继续卖出。

## 7. 独立实现核验不变量

任何第三方重新实现必须通过以下 8 项核验，方可视为行为一致：

1. **零前视边界**：T 日所有盘前特征仅依赖 `<= T-1` 收盘；竞价特征仅依赖 `md_time <= cutoff`；所有训练样本满足 `end_date < first_trade_day_of_target_year`。
2. **特征严格对齐**：全部 26 个模型的输入特征名称、顺序与维度与 [MODELS_AND_FEATURES.md](MODELS_AND_FEATURES.md) 零差异。
3. **竞价同价保守性**：回测成交严格要求 `0 < auction < limit`，同价成交量为 0。
4. **现金与半仓守恒**：每日新买入总支出（含费用）不超过 `min(opening_cash, 0.5 * prev_nav)`，账面现金始终非负。
5. **单票与科创板约束**：单票新开权重不超过当日批次的 34%；`688*` 买入委托、卖出分片及卖出后余股均不出现 `100` 股零头。
6. **封板锁仓因果性**：分钟 `t` 是否封板只读取 `close[t - 1]`（`t = 0` 读 `open`），绝不读 `close[t]`。
7. **多批容量守恒**：同日同股全部批次在任意分钟 `t` 的合计卖出股数不超过该分钟 `cap[t]`。
8. **年末停开与跨年连续性**：每年最后一个交易日新买委托为 0，现金、持仓批次、原始开仓日与 `missing_days` 无缝跨年结转。
