# Attack Husky 模型与特征参考手册

本文档列出 Attack Husky 全部 26 个冻结 LightGBM 模型（`milestone-1` 共用 17 个模型与 `milestone-2` 扩展 9 个模型）的训练契约、标签构造、超参数、滚动时间切分与全量特征词典。交易规则与执行状态机见 [SPEC.md](SPEC.md)。

## 1. 训练契约与 Walk-Forward 时间切分

### 1.1 确定性与防过拟合契约

- **依赖与随机种子**：统一锁定 `LightGBM == 4.6.0`、`seed = 42`、`force_col_wise = True`（M1 全量模型与 R33 另设 `deterministic = True`）。
- **无早停机制**：全部 26 个模型均不切分内部验证集、不使用 `early_stopping`，通过固定浅树（`num_leaves = 15` 或 `23`）、叶子最小样本数约束（`min_data_in_leaf`）与固定迭代轮数控制复杂度。
- **截面去均值**：凡表中注明 `demeaned` 的回归目标，训练前在训练集内按交易日做截面去均值 `y - groupby(date)[y].transform("mean")`，使树学习当日相对排序；漂移、流动性、二分类、分位数及预算价值目标保留绝对尺度。

### 1.2 按标签结算日隔离的滚动窗口

每个目标年份 `Y` 独立重训全套模型。核心红线是所有训练样本的标签结算日 `end_date` 必须严格早于目标年首个交易日（即 `end_date < Timestamp(Y, 1, 1)`，因 T 日买入标签在 T+1 卖出日才结清，上一年最后一个交易日的买入信号绝不进入训练）：

1. **5 年滚动窗口（买入侧 M1 16 模型 + M2 9 扩展模型）**：
   - `volume`：以目标年首个交易日 `first` 为锚点，取 `date >= first - 5 years` 且 `end_date < first`。
   - `retention`、`path`、`deep`、`touch`、`delta`、`value`：取最近最多 5 个自然年 `[max(2020, Y - 5), Y - 1]`，强校验 `end_date < Timestamp(Y, 1, 1)`。
   - `jump`（R36）：标签基于当日开盘与当日收盘，使用前 5 个自然年数据（含上年最后一个交易日），强校验 `max(train.date) < min(pred.date)`。
2. **2021 起扩张窗口（卖出侧 `sell10`）**：
   - `2021` 年为卖出模型预热年（采用规则分流并积累训练样本）。
   - `2022` 年起按卖出日扩展训练区间 `[2021, Y - 1]`，强校验 `max(train.date) < min(pred.date)`。

| 预测年份 | 5 年滚动训练区间 | `sell10` 扩张训练区间 |
| --- | --- | --- |
| 2021 | 2020 | 规则分流（无模型） |
| 2022 | 2020 至 2021 | 2021 |
| 2023 | 2020 至 2022 | 2021 至 2022 |
| 2024 | 2020 至 2023 | 2021 至 2023 |
| 2025 | 2020 至 2024 | 2021 至 2024 |
| 2026 | 2021 至 2025 | 2021 至 2025 |
| 2027 | 2022 至 2026（买入信号至 2026-12-30，标签至 2026-12-31；`jump` 含 2026-12-31） | 2021 至 2026（至 2026-12-31） |

## 2. 全部 26 个冻结模型注册表

### 2.1 M1 与 M2 共用模型（5 大家族，17 个模型）

| 家族 | 模型键与文件名 | 样本池过滤 | 特征集（维数） | Objective | 核心超参 | 轮数 | 目标标签与处理 |
| --- | --- | --- | --- | --- | --- | ---: | --- |
| `volume` | `volume` (`q1.txt`) | `valid & pool` 且 `label` 非空 | `VOLUME_FEATURES` (67) | `regression` | `lr=0.055, leaves=23, min_leaf=500, ff=0.85` | 120 | 5 万元宽限价 T+1 净收益，`demeaned` |
| `retention` | `drift` (`drift.txt`) | `valid & pool` 且 `drift` 非空 | `RETENTION_FEATURES` (81) | `regression` | `lr=0.06, leaves=23, min_leaf=400, ff=0.85` | 120 | `clip(auction / indicative - 1, -0.2, 0.2)` |
| `retention` | `liquidity` (`liquidity.txt`) | `valid & pool` 且 `liquidity` 非空 | `RETENTION_FEATURES` (81) | `regression` | 同上 | 120 | `clip(log(auction * lots * 100 / matched), -1, 3)` |
| `retention` | `day` (`day.txt`) | `valid & pool` 且 `day` 非空 | `RETENTION_FEATURES` (81) | `regression` | 同上 | 120 | `clip(close / indicative - 1, -0.2, 0.2)`，`demeaned` |
| `retention` | `night` (`night.txt`) | `valid & pool` 且 `night` 非空 | `RETENTION_FEATURES` (81) | `regression` | 同上 | 120 | `clip(open_t1 / pre_close_t1 - 1, -0.2, 0.2)`，`demeaned` |
| `retention` | `downside` (`downside.txt`) | `valid & pool` 且 `downside` 非空 | `RETENTION_FEATURES` (81) | `regression` | 同上 | 120 | `clip(max(-night, 0), -0.2, 0.2)`，`demeaned` |
| `path` | `payoff` (`payoff.txt`) | `valid & pool` | `PATH_FEATURES` (97) | `regression` | `lr=0.055, leaves=23, min_leaf=350, ff=0.85` | 120 | 限价 `min(wide, ind*1.03)` T+1 回款净收益（未成交=0，未出清=-10%），`clip[-0.15,0.15]` 后 `demeaned` |
| `path` | `loss` (`loss.txt`) | `valid & pool` 且隔夜收益非空 | `PATH_FEATURES` (97) | `binary` | 同上 | 120 | `1{open_t1 / pre_close_t1 - 1 < -0.02}` |
| `path` | `jump80` (`jump80.txt`) | `valid & pool & gap < DEEP` 且 `auction > 0` | `PATH_FEATURES` (97) | `quantile(0.8)` | `lr=0.055, leaves=23, min_leaf=100, ff=0.85` | 120 | `auction / indicative - 1` |
| `deep` | `deep_ret` (`deep_ret.txt`) | `valid & pool & gap < DEEP` 且 `filled` | `DEEP_FEATURES` (122) | `regression` | `lr=0.045, leaves=15, min_leaf=80, ff=0.75, bf=0.85(freq=1), l2=5.0` | 110 | 宽限价无截断 T+1 净收益（未出清=-10%），`clip[-0.15,0.15]` 后 `demeaned` |
| `deep` | `deep_ret_abs` (`deep_ret_abs.txt`) | 同上 | `DEEP_FEATURES` (122) | `regression` | 同上 | 110 | 同上，不去均值 |
| `deep` | `deep_sweet_ret` (`deep_sweet_ret.txt`) | `valid & pool & gap < DEEP` | `DEEP_FEATURES` (122) | `regression` | 同上 | 110 | `filled & drift <= 0.025` 取 `raw_net` 否则取 `0`，`clip[-0.15,0.15]` 后 `demeaned` |
| `deep` | `deep_jump2` (`deep_jump2.txt`) | `valid & pool & gap < DEEP` 且 `drift` 非空 | `DEEP_FEATURES` (122) | `binary` | 同上 | 100 | `1{auction / indicative - 1 > 0.02}` |
| `deep` | `deep_jump3` (`deep_jump3.txt`) | 同上 | `DEEP_FEATURES` (122) | `binary` | 同上 | 100 | `1{auction / indicative - 1 > 0.03}` |
| `deep` | `deep_drift` (`deep_drift.txt`) | 同上 | `DEEP_FEATURES` (122) | `regression` | 同上 | 100 | `auction / indicative - 1` |
| `deep` | `deep_q80` (`deep_q80.txt`) | 同上 | `DEEP_FEATURES` (122) | `quantile(0.8)` | 同上 | 100 | `auction / indicative - 1` |
| `sell10` | `sell10` (`sell10_{year}.txt`) | T0 去重候选在 T+1 的完整分钟样本且目标非空 | `SELL10_FEATURES` (44) | `regression` | `lr=0.035, leaves=15, min_leaf=250, ff=0.80, bf=0.85(freq=1)` | 100 | `clip(pm_vwap / am_vwap - 1, -0.10, 0.10)` |

### 2.2 M2 扩展模型（4 大家族，9 个模型）

| 家族 | 模型键与文件名 | 样本池过滤 | 特征集（维数） | Objective | 核心超参 | 轮数 | 目标标签与样本权重 |
| --- | --- | --- | --- | --- | --- | ---: | --- |
| `touch` (R33) | `expected` (`expected.txt`) | 触板回落池 57s 有效样本 | `TOUCH_FEATURES` (36) | `regression` | `lr=0.05, leaves=15, min_leaf=160` | 100 | 5 万元 `ceiling_bid` T+1 净收益（未成交=0，未出清=-10%），`clip[-0.15,0.15]` |
| `touch` (R33) | `jump` (`jump.txt`) | 触板回落池 57s 且 `auction > 0` | `TOUCH_FEATURES` (36) | `quantile(0.8)` | 同上 | 100 | `auction / indicative - 1` |
| `touch` (R33) | `risk` (`risk.txt`) | 触板回落池 57s 且隔夜收益非空 | `TOUCH_FEATURES` (36) | `binary` | 同上 | 100 | `1{open_t1 / pre_close_t1 - 1 < -0.02}` |
| `jump` (R36) | `median_jump` (`median_jump.txt`) | 沪深全市场 57s `last > 0 & gap < DEEP` 且 `auction > 0` | `JUMP_FEATURES_57` (14) | `quantile(0.5)` | `lr=0.05, leaves=15` | 60 | `clip(auction / last57 - 1, -0.2, 0.2)` |
| `jump` (R36) | `upper_jump` (`upper_jump.txt`) | 同上 | `JUMP_FEATURES_57` (14) | `quantile(0.8)` | 同上 | 60 | `clip(auction / last57 - 1, -0.2, 0.2)` |
| `jump` (R36) | `prob_jump` (`prob_jump.txt`) | 同上 | `JUMP_FEATURES_57` (14) | `binary` | 同上 | 60 | `1{auction / last57 - 1 >= 0.02}` |
| `jump` (R36) | `after_jump` (`after_jump.txt`) | 同上且 `jump >= 0.02` 且 `close` 非空 | `JUMP_FEATURES_57` (14) | `regression` | 同上 | 60 | `clip(close / auction - 1, -0.2, 0.2)` |
| `delta` (R37) | `delta` (`delta.txt`) | 57s 截面 5 替补与原第 5 席在 3 档预算配对 | `DELTA_FEATURES` (46) | `regression` | `lr=0.04, leaves=15` | 80 | `reward_new - reward_old`；样本权重按日等权 `1 / count_by_date` |
| `value` (R43) | `value` (`value.txt`) | 合并 54s、57s、mix 三时钟的 6 席位 × 3 档预算 | `VALUE_FEATURES` (29) | `regression` | `lr=0.04, leaves=15` | 80 | `reward`（单票净损益 / 预算，`clip[-0.15,0.15]`）；样本权重按日等权 `1 / count_by_date` |

## 3. 标签构造规范

### 3.1 固定 5 万元票面 T+1 净收益（`volume`、`path`、`deep`、`touch`）

对每条 T 日候选以固定预算 `B = 50,000` 元与 `commission_rate = 0.00025`（历史研究标签口径）计算：

1. 买单股数 `order = order_size(limit, 50000, star, 0.00025)`，按 15% 竞价量与 `0 < auction < limit` 确定 `qty`。
2. 买入总支出 `cost = qty * auction + fees(qty * auction, date, sell=False, 0.00025)`。
3. 次日上下午分流：`weight` 为历史 20 日上午成交量占比均值（`min_periods=10`，缺填 `0.5`），若 `open_t1 >= 1.02 * pre_close_t1` 且 `close_1000 < open_t1`（`fast`）则在 `volume`/`path`/`deep` 中强制 `weight = 1.0`（`touch` 不覆盖 `fast` 权重）。按 `split(qty, weight, star)` 拆分 `am` 与 `pm`，受次日 `am_cap`、`pm_cap`（时段成交量 1%）约束。
4. 次日卖出净回款按 `scale = close_t0 / pre_close_t1` 衔接除权，单边滑点 15 bp（乘 `0.9985`），扣除卖出费用 `fees(gross, tomorrow, sell=True, 0.00025)`；若任一时段容量不足以出清则该样本 `label = NaN`。
5. `label = proceeds / cost - 1`（`cost > 0`）。

### 3.2 三档预算真实分钟回放标签（R37 `delta` 与 R43 `value`）

对每日原第 5 席与 5 只触板替补（共 6 票），在 `BUDGETS = (100000, 500000, 2000000)` 三档预算与 `commission_rate = 0.0000854` 下独立模拟 T 日竞价买入与 T+1 分钟级卖出（`schedule(..., batch="fee", hold_day=1)`）：

1. 已成交分片按分钟 `vwap * scale * 0.9985` 计毛回款并逐片扣税费。
2. T+1 未卖完余股按 `0.99 * scale * daily.close` 折价估值（次日停牌则按 `0.99 * qty * auction` 折价）。
3. 单位预算净收益 `reward = clip((exit_proceeds - buy_debit) / budget, -0.15, 0.15)`；未成交样本 `reward = 0`。

## 4. 全量特征词典

以下特征名称与顺序与生产代码一一对应，实现方训练与推理时必须保持完全一致的列顺序。

### 4.1 M1 买入侧 122 维嵌套特征

嵌套包含关系：`VOLUME` (1–67) ⊂ `RETENTION` (1–81) ⊂ `PATH` (1–97) ⊂ `DEEP` (1–122)。

#### A. `DAILY` 日线基础特征（#1–#25，T−1 收盘可见）

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 1 | `r1` | `close / pre_close - 1` |
| 2 | `r3` | `adj / adj.shift(3) - 1`，`adj = cumprod(1 + r1)` |
| 3 | `r5` | `adj / adj.shift(5) - 1` |
| 4 | `r10` | `adj / adj.shift(10) - 1` |
| 5 | `r20` | `adj / adj.shift(20) - 1` |
| 6 | `r60` | `adj / adj.shift(60) - 1` |
| 7 | `excess` | `r5 - index_000905.pct_change(5)` |
| 8 | `dd` | `adj / adj.rolling(10).max() - 1` |
| 9 | `volatility` | `r1.rolling(20).std()` |
| 10 | `peak` | `r1.rolling(20).max()` |
| 11 | `body` | `close / open - 1` |
| 12 | `upper` | `(high - max(open, close)) / (high - low)` |
| 13 | `lower` | `(min(close, open) - low) / (high - low)` |
| 14 | `range` | `(high - low) / close` |
| 15 | `turn` | `turnover_rate`（%） |
| 16 | `turn20` | `turnover_rate.rolling(20).mean()` |
| 17 | `activity` | `rank_pct(amount).rolling(20).max()` |
| 18 | `relative_volume` | `amount / amount.rolling(20).mean()` |
| 19 | `cap` | `rank_pct(circ_mv)` |
| 20 | `price` | `close`（元） |
| 21 | `amplitude` | `((high - low) / close).rolling(20).mean()` |
| 22 | `gap_yesterday` | `open / pre_close - 1` |
| 23 | `market` | `index_000905.pct_change(5)` |
| 24 | `breadth` | `count(r1 > 0) / count(r1)`（T−1 全市场） |
| 25 | `board20` | `688*` 或 (`30*` 且 `date >= 2020-08-24`) |

#### B. `QUOTE` 集合竞价快照特征（#26–#33，T 日截断时刻可见）

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 26 | `gap` | `indicative / pre_close_cutoff - 1` |
| 27 | `slope` | `indicative / lastbase - 1` |
| 28 | `ratio` | `matched / median_prior_20d(matched)`（排除当日） |
| 29 | `intensity` | `indicative * bid_size1 / (10 * amount_yday)` |
| 30 | `growth` | `bid_size1 / bid_size1base - 1` |
| 31 | `gap_relative` | `gap - median_by_date(gap)`（盘前入池全集） |
| 32 | `age` | `(92400000 + 1000 * cutoff - md_time) / 1000`（秒） |
| 33 | `gap_vol` | `gap / volatility` |

#### C. `DEPTH` 竞价盘口与 T−1 资金流特征（#34–#40）

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 34 | `imbalance` | `(bid_size2 - ask_size2) / (bid_size1 + bid_size2 + ask_size2)` |
| 35 | `pressure` | `(bid_size2 - ask_size2) / bid_size1` |
| 36 | `buy_depth` | `bid_size2 / bid_size1` |
| 37 | `sell_depth` | `ask_size2 / bid_size1` |
| 38 | `net_flow` | `(net_mf_amount * 10) / amount_yday`（T−1） |
| 39 | `large_flow` | `((buy_lg + buy_elg - sell_lg - sell_elg) * 10) / amount_yday`（T−1） |
| 40 | `flow5` | `large_flow.rolling(5).mean()`（T−1） |

#### D. `VOLUME` 扩展量价、规则池与截面分位（#41–#67，至此构成 67 维 `VOLUME_FEATURES`）

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 41 | `shrink` | `vol.rolling(3).mean() / vol.rolling(20).median()`（T−1） |
| 42 | `surge` | `vol.rolling(20).max() / vol.rolling(20).median()`（T−1） |
| 43 | `vol_yday` | `vol / vol.rolling(20).median()`（T−1） |
| 44 | `amount20` | `amount.rolling(20).mean()`（千元，T−1） |
| 45 | `free_cap` | `free_share * close`（万元，T−1） |
| 46 | `pe` | `pe_ttm`（T−1） |
| 47 | `turn_f` | `turnover_rate_f`（T−1） |
| 48 | `turn_rank` | `rank_pct(turnover_rate)`（T−1） |
| 49 | `preceding_peak` | `r1.rolling(5).max()`（T−1） |
| 50 | `prev_gap` | `gap_yesterday.rolling(5).mean()`（T−1） |
| 51 | `limit_count` | `limit_hit.rolling(30, min_periods=20).sum()`（T−1，`limit_hit = close >= upper - 0.0001`） |
| 52 | `matched` | `bid_size1 * indicative * 100`（元） |
| 53 | `increase` | `matched - lastbase * bid_size1base * 100`（元） |
| 54 | `base_gap` | `lastbase / pre_close_cutoff - 1` |
| 55 | `free_intensity` | `matched / (free_cap * 10000)` |
| 56 | `typical_intensity` | `matched / (amount20 * 1000)` |
| 57 | `gap_floor` | `indicative / floor - 1` |
| 58 | `demand` | `matched * pressure` |
| 59 | `buy_recovery` | `slope * intensity` |
| 60 | `hits` | `int(u1) + int(u2) + int(u3)` |
| 61 | `rotation` | 高换手轮动池布尔标志 |
| 62 | `u1` | U1 强势活跃回调池布尔标志 |
| 63 | `u2` | U2 冲高分歧池布尔标志 |
| 64 | `u3` | U3 活跃相对超跌池布尔标志 |
| 65 | `gap_rank` | 有效候选池内当日 `rank_pct(gap)` |
| 66 | `strength_rank` | 有效候选池内当日 `rank_pct(typical_intensity)` |
| 67 | `imbalance_rank` | 有效候选池内当日 `rank_pct(imbalance)` |

#### E. `RETENTION` 末 3 秒轨迹与分板块分位（#68–#81，至此构成 81 维 `RETENTION_FEATURES`）

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 68 | `change` | `indicative_57 / indicative_54 - 1`（54s 单截面下为 `NaN`） |
| 69 | `inflow` | `matched_57 / matched_54 - 1` |
| 70 | `delta_bid` | `demand_57 - demand_54` |
| 71 | `delta_imbalance` | `imbalance_57 - imbalance_54` |
| 72 | `recovered` | `slope / max(abs(base_gap), 0.005)` |
| 73 | `impulse` | `inflow * change` |
| 74–81 | `{col}_board` | 按 `(date, board20)` 分组的 `rank_pct`，`col` 依次为 `gap`, `slope`, `matched`, `pressure`, `imbalance`, `intensity`, `growth`, `ratio` |

#### F. `PATH` 全程竞价路径特征（#82–#97，至此构成 97 维 `PATH_FEATURES`）

基于 `09:20:00` 至 `09:24:51` 的有效快照序列计算：

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 82 | `ticks` | 期间有效快照条数 |
| 83 | `first_gap` | 首条有效快照 `last / pre_close - 1` |
| 84 | `worst_gap` | 期间 `min(last / pre_close - 1)` |
| 85 | `underwater` | 期间 `jump < DEEP` 的快照占比 |
| 86 | `bid_share` | 期间 `imbalance > 0` 的快照占比 |
| 87 | `pressure_mean` | 期间 `mean((bid_size2 - ask_size2) / (bid_size1 + bid_size2 + ask_size2))` |
| 88 | `pressure_end` | 末条有效快照（≤ 09:24:51）的盘口失衡 |
| 89 | `recovery51` | `jump_51 - worst_gap` |
| 90 | `late_flow` | `bid_size1_51 / bid_size1_30 - 1`（相对 ≤ 09:24:30 末条） |
| 91 | `late_move` | `last_51 / last_30 - 1` |
| 92 | `tail_move` | `indicative / price51 - 1` |
| 93 | `tail_volume` | `matched / amount51 - 1`（`amount51 = price51 * bid_size1_51 * 100`） |
| 94 | `tail_pressure` | `imbalance - pressure_end` |
| 95 | `from_low` | `gap - worst_gap` |
| 96 | `market_deep` | 当日候选池中 `gap < DEEP` 的占比 |
| 97 | `market_gap` | 当日候选池 `median(gap)` |

#### G. `DEEP` 深低开独立子池特征（#98–#122，至此构成 122 维 `DEEP_FEATURES`）

仅在当日 `gap < DEEP` 子池内计算：

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 98–113 | `dp_{col}_r` | 深低开子池内按日 `rank_pct`，`col` 依次为 `free_intensity`, `typical_intensity`, `ratio`, `slope`, `imbalance`, `limit_count`, `r10`, `r1`, `gap`, `worst_gap`, `recovery51`, `late_flow`, `tail_volume`, `pressure_end`, `ticks`, `turn_f` |
| 114 | `dp_was_floor` | `float(worst_gap <= (-0.195 if board20 else -0.095))` |
| 115 | `dp_lift_floor` | `gap - (-0.20 if board20 else -0.10)` |
| 116 | `dp_slope_imb` | `slope * imbalance` |
| 117 | `dp_ratio_imb` | `log1p(max(ratio, 0)) * imbalance` |
| 118 | `dp_flow_pres` | `late_flow * pressure_end` |
| 119 | `dp_hype_drop` | `limit_count * (-min(r1, 0))` |
| 120 | `dp_free_imb` | `log1p(max(free_intensity, 0)) * imbalance` |
| 121 | `dp_rec_uw` | `recovery51 * underwater` |
| 122 | `dp_count` | 当日深低开子池股票数 |

### 4.2 共用卖出侧 44 维特征（`SELL10_FEATURES`）

严格在 T+1 `10:00`（完成 `09:31..10:00` 共 30 根分钟线，索引 `0..29`）计算：

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 1 | `gap` | `open_t1 / pre_close_t1 - 1` |
| 2 | `return30` | `close[29] / open_t1 - 1` |
| 3 | `board20` | 代码以 `688` 或 `30` 开头 |
| 4 | `price` | `close[29]` |
| 5 | `amount` | `sum(amount[:30])`（元） |
| 6 | `momentum` | `close[29] / pre_close_t1 - 1` |
| 7 | `relative` | `close[29] / vwap30 - 1`，`vwap30 = sum(amount[:30]) / sum(vol[:30])` |
| 8 | `spread` | `(max(close[:30]) - min(close[:30])) / pre_close_t1` |
| 9 | `pullback` | `close[29] / max(close[:30]) - 1` |
| 10 | `rebound` | `close[29] / min(close[:30]) - 1` |
| 11 | `path_vol` | `std(close[:30]) / pre_close_t1` |
| 12 | `rises` | `mean(diff(close[:30]) > 0)` |
| 13–22 | `last{n}`, `share{n}` | `n` 依次取 `1, 5, 10, 15, 25`：`last{n} = close[29] / close[29 - n] - 1`，`share{n} = sum(amount[30 - n : 30]) / max(amount30, 1)` |
| 23 | `ret15` | `close[14] / open_t1 - 1` |
| 24 | `rel15` | `close[14] / vwap15 - 1` |
| 25 | `pb15` | `close[14] / max(close[:15]) - 1` |
| 26 | `rb15` | `close[14] / min(close[:15]) - 1` |
| 27 | `spread15` | `(max(close[:15]) - min(close[:15])) / pre_close_t1` |
| 28 | `mom15_30` | `close[29] / close[14] - 1` |
| 29 | `amt_ratio_15_30` | `sum(amount[:15]) / max(amount30, 1)` |
| 30 | `near_lu30` | `close[29] / lim_up - 1`，`lim_up = pre_close_t1 * (1.195 if board20 else 1.095)` |
| 31 | `hit_lu30` | `float(max(close[:30]) >= lim_up)` |
| 32 | `sealed30` | `float(close[29] >= lim_up)` |
| 33 | `mkt_gap_mean` | 当日去重 T0 候选池均值 `mean(gap)` |
| 34 | `mkt_r30_mean` | 当日去重 T0 候选池均值 `mean(return30)` |
| 35 | `mkt_pos30_share` | 当日去重 T0 候选池 `mean(return30 > 0)` |
| 36 | `gap_vs_mkt` | `gap - mkt_gap_mean` |
| 37 | `r30_vs_mkt` | `return30 - mkt_r30_mean` |
| 38 | `t0_day_ret` | `close_t0 / auction_t0 - 1` |
| 39 | `t0_drift` | `auction_t0 / indicative_t0 - 1` |
| 40 | `t0_gap` | T0 竞价 `gap` |
| 41 | `t0_vol` | T0 `volatility` |
| 42 | `t0_payoff` | T0 预测 `payoff`（触板扩池股取 `expected`，重合股沿用主池 `payoff`） |
| 43 | `t0_loss` | T0 预测 `loss`（触板扩池股取 `risk`，重合股沿用主池 `loss`） |
| 44 | `t0_log_matched` | `log1p(max(matched_t0, 0))` |

注：`milestone-2` 中若某股既在主池又在触板扩池，T+1 卖出广度与 `t0_payoff`/`t0_loss` 优先沿用主池记录；仅新增扩池股在并集上计算卖出广度。

### 4.3 M2 扩展模型特征词典

#### H. `TOUCH_FEATURES`（R33 触板回落池，36 维）

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 1–8 | `price`, `amount`, `cap`, `turnover`, `volatility`, `r1`, `r5`, `r20` | T−1 日线字段（同第 4.1 节定义，`turnover` 即 `turnover_rate`） |
| 9 | `surge_turn` | `amount / amount.rolling(20).median()`（T−1） |
| 10 | `touches` | 近 20 日触及涨停次数 `sum(high >= bound - 0.0001)` |
| 11 | `breaks` | 近 20 日触板未封板次数 `sum(touch & ~sealed)`，`sealed = close >= bound - 0.0001` |
| 12 | `sealed` | 近 20 日收盘封板次数 `sum(sealed)` |
| 13 | `fade` | 近 10 日最大冲高回落 `max(high / close - 1)` |
| 14 | `recency` | 距离最近一次触板的天数（0 表示 T−1 当日触板，最大 19） |
| 15 | `after_touch` | 相对最近一次触板最高价的累计涨跌幅 `adj / ffill_limit19(adj * high / close where touch) - 1` |
| 16 | `high_drawdown` | 相对近 20 日最高复权价的回撤 `adj / rolling20_max(adj * high / close) - 1` |
| 17 | `board20` | 是否 20% 板块 |
| 18–32 | `matched`, `increase`, `ratio`, `gap`, `age`, `gap_vol`, `slope`, `intensity`, `imbalance`, `pressure`, `growth`, `gap_relative`, `gap_floor`, `buy_depth`, `sell_depth` | T 日 57s 竞价字段（`ratio` 分母允许前 20 日 `min_periods=15`） |
| 33 | `direction` | `max(-gap, 0) * slope * log1p(ratio)` |
| 34 | `sell_pressure` | `sell_depth * fade` |
| 35 | `hot_gap` | `touches * gap` |
| 36 | `board_sz` | 代码是否以 `.SZ` 结尾 |

#### I. `JUMP_FEATURES_57`（R36 深低开跳价模型，14 维）

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 1 | `price` | `last57` |
| 2 | `gap` | `last57 / pre_close57 - 1` |
| 3 | `floor_gap` | `last57 / min57 - 1` |
| 4 | `slope` | `last57 / lastbase - 1` |
| 5 | `matched` | `last57 * bid_size157 * 100` |
| 6 | `growth` | `bid_size157 / bid_size1base - 1` |
| 7 | `imbalance` | `(bid_size257 - ask_size257) / (bid_size257 + ask_size257 + bid_size157)` |
| 8 | `pressure` | `(bid_size257 - ask_size257) / bid_size157` |
| 9 | `age` | `(92457000 - md_time57) / 1000` |
| 10 | `sz` | 代码以 `.SZ` 结尾 |
| 11 | `board20` | 代码以 `30` 或 `688` 开头 |
| 12 | `change` | `last57 / last54 - 1`（仅 57s 模型包含） |
| 13 | `volume_gain` | `bid_size157 / bid_size154 - 1`（仅 57s 模型包含） |
| 14 | `pressure_gain` | `pressure_57 - (bid_size254 - ask_size254) / bid_size154`（仅 57s 模型包含） |

#### J. 单票预算解释特征 `EXPLANATORY`（23 维，R37 与 R43 共用底座）

| # | 特征名 | 公式与口径 |
| ---: | --- | --- |
| 1–9 | `gap`, `slope`, `ratio`, `imbalance`, `volatility`, `matched`, `payoff`, `loss`, `star` | 候选自身字段（触板股 `payoff=expected`, `loss=risk`） |
| 10 | `premium` | `limit / indicative - 1` |
| 11 | `sz` | 代码以 `.SZ` 结尾 |
| 12 | `touch_pool` | `slot == -35` |
| 13 | `slot` | 槽位编号（原第 5 席为正或 `-11..-13`，触板替补为 `-35`） |
| 14 | `budget` | 试算档位预算（`100000` / `500000` / `2000000`） |
| 15 | `cover` | `matched / budget` |
| 16 | `shares` | `budget / limit` |
| 17 | `gap_to_bid` | `limit / reference - 1` |
| 18 | `available` | 近 20 日有效竞价天数（缺失填 `20`） |
| 19 | `bid_pad` | `limit / indicative - 1` |
| 20–23 | `median_jump`, `upper_jump`, `prob_jump`, `after_jump` | R36 跳价预测值（非深低开股保持 `NaN`） |

#### K. `DELTA_FEATURES`（R37，46 维）与 `VALUE_FEATURES`（R43，29 维）

- **`DELTA_FEATURES`（46 维）**：依次拼接替补候选的 23 维 `EXPLANATORY` 与同日同预算原第 5 席的 23 维 `old_*`（列名前加 `old_` 前缀）。
- **`VALUE_FEATURES`（29 维）**：在 23 维 `EXPLANATORY` 后依次追加 6 列：
  - `sh57`：沪市是否采用 57 秒（`clock != "54"` 为 `1`，否则 `0`）。
  - `sz57`：深市是否采用 57 秒（`clock == "57"` 为 `1`，否则 `0`）。
  - `advance`、`deep`、`stress`、`weak`：当日 R40 市场广度与滞后状态（定义见 [SPEC.md](SPEC.md) 第 4.4 节）。
