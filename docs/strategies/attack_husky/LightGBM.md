「进击的哈士奇（Attack Husky）」并不是单个 LightGBM 模型，其当前冻结的 `milestone-1` 策略由 **5 大家族、共 17 个 LightGBM 模型** 组成（买入侧 16 个 + 次日卖出侧 1 个），外加 R1/R4/R7/R26 等轮次中出现过的探索/过渡模型。

下面按 **数据源 → 模型训练方式 → 时间切分（训练 / 验证 / 测试）** 三个维度总结。

---

### 一、数据源与特征构建链路

所有训练与推理数据均要求 **严格时点可见（PIT / 因果隔离）**，原始来源分为 4 类，统一经由 DataHub 和本地归档读取（参见 [prepare_attack_husky.py](file:///data1/stock-backtrader-webapp/scripts/prepare_attack_husky.py#L24-L140)、[attack_husky_panel.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_panel.py#L60-L220)、[r02_volume_data.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r02_volume_data.py#L28-L135) 与 [attack_husky_year_data.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_year_data.py#L38-L163)）：

1. **Tushare 日频与参考数据**（本地分区 `data/micro_cap_timing_plus/raw/`，经 DataHub 同步）：
   - `daily`：开高低收、前收、成交量、成交额（用于构造 T−1 收盘及历史量价特征，2019-07-01 起，2019 年仅作日线预热）。
   - `daily_basic`：换手率 `turnover_rate` / `turnover_rate_f`、流通市值 `circ_mv`、自由流通股本 `free_share`、`pe_ttm`。
   - `stock_st`：ST 标识（排除前日 ST 股）。
   - `moneyflow`：大单/超大单净流入与资金净流入。
   - `reference/index_000905.SH.duckdb` 与 `trade_cal`：中证 500 收盘价（算相对超额和市场趋势）及交易所日历；另用 `stk_limit` 校验修复 2026-07-31 异常涨跌停字段。
2. **本地集合竞价 L1 Tick 数据**（`data/tick_auction_parquet`（≤2026-10-30）及后续 CSV 归档，2020 年起）：
   - 提取 3 个时点快照：`09:24:00`（`base` 基准）、`09:24:54`（`54` 提前 3 秒对照/轨迹起点）、`09:24:57`（`57` 实盘主决策截断）。
   - 提取 `09:20:00–09:24:51` 全程竞价轨迹（[r12_path.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r12_path.py#L54-L88)）。
   - 仅保留沪深 A 股（`.SH`/`.SZ`，剔除北交所）且满足 `bid1 == ask1 == last`、`bid_size1 == ask_size1 > 0` 的有效匹配盘口。
3. **本地 1 分钟线归档**（`data/tick_1m_parquet`，2020 年起）：
   - **用于标签**：构造 T+1 上午/下午 VWAP 及 1% 成交量容量限制，计算真实扣费扣滑点净收益（[attack_husky_execution.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_execution.py#L51-L70)）。
   - **用于卖出特征**：提取 T+1 `09:31–10:00` 前 30 根分钟线，驱动次日 10 点卖出模型（[r17_exit.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r17_exit.py#L413-L469)）。
4. **不参与训练的辅助数据**：同花顺热榜（`ths_hot`）仅用于 R2 事后验证，不作为训练特征。

> **跨年增量衔接**（[attack_husky_year_data.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_year_data.py#L38-L163)）：历史研究分区冻结到 2026-11-30（含 12 月补包至 12-16）；年末滚动训练 2027 模型时，以上年最后 100 个交易日预热日线、前 20 日计算竞价匹配额中位数，将本地新落盘的日线/竞价/分钟数据拼出末尾 T+1 标签。

---

### 二、LightGBM 训练机制与 17 个冻结模型清单

#### 1. 统一的训练与防过拟合范式

检查全部训练脚本后，一个非常鲜明的特点是：**所有 LightGBM 训练均不切分内部验证集，也不使用 `early_stopping`**，而是采用：

- **固定浅树 + 强叶子样本约束 + 固定轮数**：`num_leaves=15` 或 `23`、`min_data_in_leaf=80~500`、`feature_fraction=0.75~0.85`、`num_boost_round=100~120`。
- **强确定性复现**：锁定 `LightGBM==4.6.0`、`seed=42`、`deterministic=True`、`force_col_wise=True`，确保重训产物与归档文件 SHA-256 逐字节一致（[attack_husky_rollover.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_rollover.py#L166-L170)）。
- **截面去均值目标**：多数收益类标签在训练前会按日减去当日截面均值（`label - groupby(date).mean()`），使树专注学习当日相对排序；价格漂移、流动性与二分类/分位数目标则保留绝对尺度。

#### 2. `milestone-1` 冻结版 5 大家族 / 17 个模型明细

模型清单定义在 [attack_husky_live.py](file:///data1/stock-backtrader-webapp/src/utils/attack_husky_live.py#L132-L150)，年度滚动编排在 [attack_husky_rollover.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_rollover.py#L32-L150)：


| 模型家族 | 数量与模型名 | 源码入口 | 样本池与特征数 | 目标标签（Target）与处理 | Objective 与核心超参 |
| --- | --- | --- | --- | --- | --- |
| **1. `volume`** | **1 个**：`q1.txt` | [r02_volume_model.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r02_volume_model.py#L57-L92) | 有效竞价候选池（`valid & pool`）；**67 维**（25 日线 + 8 竞价 + 7 盘口资金 + 27 扩展量价） | T+1 固定 5 万元票面扣费净收益（仅已成交可算标签样本），**按日截面去均值** (`relative`) | `regression`；lr=0.055，leaves=23，min_leaf=500，ff=0.85，120 轮 |
| **2. `retention`** | **5 个**：`drift`, `liquidity`, `day`, `night`, `downside` | [r08_retention.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r08_retention.py#L58-L85) | 有效竞价候选池（含未成交行）；**81 维**（67 + 6 末三秒轨迹 + 8 分板块分位） | 分别预测：竞价漂移 `auction/indicative-1`、竞价成交额对数增长（clip `[-1,3]`）、日内收益、隔夜跳空、隔夜下行 `(-night)+`（其余 clip `[-0.2,0.2]`；`day`/`night`/`downside` **按日去均值**） | 均为 `regression`；lr=0.06，leaves=23，min_leaf=400，ff=0.85，120 轮 |
| **3. `path`** | **3 个**：`payoff`, `loss`, `jump80` | [r12_path.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r12_path.py#L154-L198) | 有效竞价候选池（`jump80` 仅限深低开 `gap<-3%`）；**97 维**（81 + 16 维 09:20–09:24:51 路径特征） | `payoff`：回款净收益（未成交记 0、成交但次日未出清记 −10%，clip `[-0.15,0.15]` 后**按日去均值**）；`loss`：隔夜跌幅 `<-2%` 二分类；`jump80`：竞价漂移 80% 分位数 | `payoff`: `regression`、`loss`: `binary`、`jump80`: `quantile(alpha=0.8)`；lr=0.055，leaves=23，min_leaf=350（`jump80` 为 100），ff=0.85，120 轮 |
| **4. `deep`** | **7 个**：`deep_ret`, `deep_ret_abs`, `deep_sweet_ret`, `deep_jump2`, `deep_jump3`, `deep_drift`, `deep_q80` | [r19_deep.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r19_deep.py#L96-L194) | **仅深低开子池（`gap < -3%`）**，保留宽限价防标签截断；**122 维**（97 + 16 深低开池内分位 + 9 交互特征） | 无截断 T+1 净收益（`deep_ret` 去均值、`deep_ret_abs` 绝对值）、甜区净收益（`drift>2.5%` 拒单记 0 后去均值）、跳涨超 2%/3% 二分类、漂移回归与 80% 分位数 | `regression` / `binary` / `quantile(alpha=0.8)`；lr=0.045，leaves=15，min_leaf=80，ff=0.75，bagging=0.85(freq=1)，`lambda_l2=5.0`，100–110 轮 |
| **5. `sell10`** | **1 个**：`sell10_{year}.txt` | [r17_exit.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r17_exit.py#L377-L494) | T0 去重候选在 T+1 的样本；**44 维**（T+1 09:31–10:00 分钟特征 + 10:00 市场广度 + T0 入场特征） | `target_pm_vs_am = clip(pm_vwap / am_vwap - 1, -0.10, 0.10)`（预测下午相对上午卖出均价的溢价） | `regression`；lr=0.035，leaves=15，min_leaf=250，ff=0.80，bagging=0.85(freq=1)，100 轮 |

> 注：历史上还有 R1 早期三组特征模型（[r01_research.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r01_research.py#L33-L63)）、R4 单轨迹模型（[r04_repair.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r04_repair.py#L56-L78)）、R7 初版 10 点卖出模型（[r07_ten.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r07_ten.py#L61-L97)），以及 R26–28 探索的 `tail`/`gap`/`wait` 三个盘中扩张模型（[r26_intraday.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r26_intraday.py#L140-L176)），这些未合入 `milestone-1` 冻结包。

---

### 三、按时间分配训练集、验证集与测试集的方式

Attack Husky 把时间切分严格分为 **两个层面**：**模型拟合层（Walk-Forward）** 和 **策略研发/选型层（Train / Dev(Val) / Test）**。

#### 层面 A：模型拟合层（按标签结算日隔离的 Walk-Forward）

模型本身不随机划分样本，而是**按预测年份 `Y` 逐年重训**，核心硬红线是：**所有训练样本的标签结算日 `end_date` 必须严格早于预测期首日**（买入 T 日的标签在 T+1 卖出日才产生，因此上一年最后一个交易日的买入信号无法进入当年训练，防止跨年标签前视）。

1. **买入侧 4 大家族（16 个模型）—— 最多 5 年滚动窗口（Trailing 5-Year Rolling）**：

   - `volume`：以预测年首个交易日 `first` 为锚点，取 `[first - 5年, first)` 内所有已结算样本（`date >= first - 5y` 且 `end_date < first`；在 [r02_volume_model.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r02_volume_model.py#L110-L120) 中曾对比年度滚动与季度滚动，最终冻结为年度 `q1.txt`）。
   - `retention` / `path` / `deep`：取 `[max(2020, Y - 5), Y - 1]` 最多 5 个自然年，代码强校验 `end_date < Timestamp(Y, 1, 1)`（[r08_retention.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r08_retention.py#L51-L60)、[r12_path.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r12_path.py#L168-L176)、[r19_deep.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r19_deep.py#L148-L157)）。
   - 逐年对应关系：
     - 预测 **2021**：训练用 **2020**（仅 1 年，因为 2019 缺竞价数据）
     - 预测 **2022**：训练用 **2020–2021**
     - 预测 **2023**：训练用 **2020–2022**
     - 预测 **2024**：训练用 **2020–2023**
     - 预测 **2025**：训练用 **2020–2024**（满 5 年）
     - 预测 **2026**：训练用 **2021–2025**（开始滚动丢弃 2020）
     - 预测 **2027**（[ROLLOVER.md](file:///data1/stock-backtrader-webapp/docs/strategies/attack_husky/ROLLOVER.md#L5-L34)）：训练用 **2022–2026**（信号截至 `2026-12-30`，标签截至 `2026-12-31`）
2. **卖出侧 `sell10`（1 个模型）—— 自 2021 年起的扩张窗口（Expanding Window）**：

   - 因 `sell10` 依赖买入侧冻结候选池及 T+1 分钟数据，**2021 年不走 ML 模型**（采用规则分流暖机，仅收集训练样本）。
   - 2022 年起按卖出交易日切分，严格校验 `max(train.date) < min(pred.date)`（[r17_exit.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r17_exit.py#L497-L515)、[attack_husky_rollover.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_rollover.py#L113-L120)）：
     - 预测 **2022**：训练用 **2021**
     - 预测 **2023**：训练用 **2021–2022**
     - ……
     - 预测 **2026**：训练用 **2021–2025**
     - 预测 **2027**：训练用 **2021–2026**（截至 `2026-12-31`，共约 3.76 万+ 行）

---

#### 层面 B：策略研究层的开发 / 验证 / 测试划分演进

由于策略经历了从 R1 到 R28 的多轮迭代，研究文档中清晰记录了不同阶段对“验证集 / 测试集”的界定与信息暴露边界：

1. **首轮 R1（严格三段划分）**（[RESEARCH_PLAN.md](file:///data1/stock-backtrader-webapp/docs/strategies/attack_husky/RESEARCH_PLAN.md#L3-L16)）：

   - **2019**：仅日线预热（无竞价 Tick）。
   - **开发/训练集（Development）**：`2020–2024`（逐年外推拟合，探索特征与候选池）。
   - **验证/定版集（Validation）**：`2025`（在 2025 年按 `净收益 - |最大回撤|` 选定并冻结 `union_daily`）。
   - **留出测试集（Holdout Test）**：`2026-01 至 2026-11`（仅打开一次检验，12 月仅清余仓）。
2. **R2–R28 迭代期（统一用 `DEV = 2022–2025` 做选型验证）**（[ROUND2_PLAN.md](file:///data1/stock-backtrader-webapp/docs/strategies/attack_husky/ROUND2_PLAN.md#L3-L11)、[ROUND17_PLAN.md](file:///data1/stock-backtrader-webapp/docs/strategies/attack_husky/ROUND17_PLAN.md#L9-L17)、[ROUND23_PLAN.md](file:///data1/stock-backtrader-webapp/docs/strategies/attack_husky/ROUND23_PLAN.md#L7-L13)）：

   - **模型起始与暖机**：`2020` 作为初始买入训练底库；`2021` 作为策略暖机年（`sell10` 尚未生效）。
   - **验证 / 选型期（DEV）**：固定 **`2022–2025`**（代码常量 `DEV = range(2022, 2026)`）。所有买入规则、限价、深低开替补、卖出分片与风控消融都只在 `2022–2025` 上按综合分 `annual + drawdown + 0.5 * min_year` 选优锁定，不拿 2026 年做选型。
   - **复核与近期留出期**：
     - 全段连续复投复核：`2021-01 至 2026-11`（1,431 个交易日）；
     - 近期独立重置复核：`2026-01 至 2026-11`（独立 100 万起步）；
     - 新增短留出段：`2026-12-01 至 2026-12-16`（12 个交易日，仅用于核验流程与信号一致性，文档明确标注样本量不足以单独证明盈利）。
   - **诚实边界与真正样本外（G3）**（[milestone-1.md](file:///data1/stock-backtrader-webapp/docs/strategies/attack_husky/milestone-1.md#L62-L64)）：因为 `2021-01 至 2026-12-16` 在多轮探索中已被反复查看，团队将其视为**多轮历史探索/复核期**；真正的严格样本外测试从 **`2026-12-21`** 起由冻结版 `milestone-1` 模拟盘实时滚动积累，并在 2027 年初自动切换至基于 `2022–2026` 完结标签重训的 2027 模型包。

---

### 四、特征全量明细表

`milestone-1` 冻结版的 17 个模型共使用 **166 项特征**，分为两大独立体系（特征名与顺序严格对齐 [attack_husky_live.py](file:///data1/stock-backtrader-webapp/src/utils/attack_husky_live.py#L81-L130)）：
- **买入侧（122 维，逐层嵌套）**：`volume`（1–67，67 维）⊂ `retention`（1–81，81 维）⊂ `path`（1–97，97 维）⊂ `deep`（1–122，122 维）。
- **卖出侧（44 维）**：`sell10`（T+1 10:00 截面特征，44 维）。
- 另附 **R26–28 未合入探索模型**（`tail`/`gap`/`wait`）使用的特征。

#### 1. 买入侧特征总表（共 122 维）

##### 1.1 `DAILY` 日线基础特征（#1–#25，共 25 维）

> 适用家族：`volume` / `retention` / `path` / `deep`；时点边界：严格 T−1 收盘及以前；源码：[attack_husky_panel.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_panel.py#L60-L150)。

| # | 特征名 | 中文含义 | 计算公式 / 口径 | 数据源 |
| ---: | --- | --- | --- | --- |
| 1 | `r1` | T−1 日涨跌幅 | `close / pre_close - 1` | Tushare `daily` |
| 2 | `r3` | 近 3 日复权累计收益 | `adj / adj.shift(3) - 1`，其中 `adj = cumprod(1 + r1)` | Tushare `daily` |
| 3 | `r5` | 近 5 日复权累计收益 | `adj / adj.shift(5) - 1` | Tushare `daily` |
| 4 | `r10` | 近 10 日复权累计收益 | `adj / adj.shift(10) - 1` | Tushare `daily` |
| 5 | `r20` | 近 20 日复权累计收益 | `adj / adj.shift(20) - 1` | Tushare `daily` |
| 6 | `r60` | 近 60 日复权累计收益 | `adj / adj.shift(60) - 1` | Tushare `daily` |
| 7 | `excess` | 近 5 日相对中证 500 超额 | `r5 - index_000905.pct_change(5)` | `daily` + 中证 500 |
| 8 | `dd` | 近 10 日高点回撤 | `adj / adj.rolling(10).max() - 1` | Tushare `daily` |
| 9 | `volatility` | 近 20 日收益波动率 | `r1.rolling(20).std()` | Tushare `daily` |
| 10 | `peak` | 近 20 日最大单日涨幅 | `r1.rolling(20).max()` | Tushare `daily` |
| 11 | `body` | T−1 K 线实体涨跌幅 | `close / open - 1` | Tushare `daily` |
| 12 | `upper` | T−1 上影线占比 | `(high - max(open, close)) / (high - low)` | Tushare `daily` |
| 13 | `lower` | T−1 下影线占比 | `(min(close, open) - low) / (high - low)` | Tushare `daily` |
| 14 | `range` | T−1 相对收盘振幅 | `(high - low) / close` | Tushare `daily` |
| 15 | `turn` | T−1 换手率 | `turnover_rate`（%） | Tushare `daily_basic` |
| 16 | `turn20` | 近 20 日平均换手率 | `turnover_rate.rolling(20).mean()` | Tushare `daily_basic` |
| 17 | `activity` | 近 20 日成交额分位峰值 | `rank_pct(amount).rolling(20).max()` | Tushare `daily` |
| 18 | `relative_volume` | T−1 相对 20 日均额量比 | `amount / amount.rolling(20).mean()` | Tushare `daily` |
| 19 | `cap` | T−1 流通市值全市场分位 | `rank_pct(circ_mv)` | Tushare `daily_basic` |
| 20 | `price` | T−1 收盘价 | `close`（元） | Tushare `daily` |
| 21 | `amplitude` | 近 20 日平均日内振幅 | `((high - low) / close).rolling(20).mean()` | Tushare `daily` |
| 22 | `gap_yesterday` | T−1 开盘跳空幅度 | `open / pre_close - 1` | Tushare `daily` |
| 23 | `market` | 市场 5 日走势 | 中证 500 近 5 日涨跌幅 `index.pct_change(5)` | 中证 500 指数 |
| 24 | `breadth` | T−1 全市场上涨占比 | `count(r1 > 0) / count(r1)` | Tushare `daily` |
| 25 | `board20` | 是否 20% 涨跌幅板块 | 科创板 `688*`，或 `2020-08-24` 起创业板 `30*`（布尔） | 证券代码 + 日期 |

##### 1.2 `QUOTE` 集合竞价快照特征（#26–#33，共 8 维）

> 适用家族：`volume` / `retention` / `path` / `deep`；时点边界：T 日 `09:24:57`（及 `09:24:54` 对照）与 `09:24:00`（`base`）；源码：[attack_husky_panel.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_panel.py#L169-L194)。

| # | 特征名 | 中文含义 | 计算公式 / 口径 | 数据源 |
| ---: | --- | --- | --- | --- |
| 26 | `gap` | 竞价虚拟涨幅 | `indicative / pre_close_cutoff - 1` | 本地竞价 L1 |
| 27 | `slope` | 竞价尾段价格斜率 | `indicative / last_base - 1`（`09:24:00` 至截断） | 本地竞价 L1 |
| 28 | `ratio` | 竞价匹配额量比 | `matched / median_prior_20d(matched)`（排除当日） | 本地竞价 L1（20 日历史） |
| 29 | `intensity` | 竞价匹配额占昨日成交额比 | `indicative * bid_size1 / (10 * amount_yday)` | 竞价 L1 + `daily` |
| 30 | `growth` | 竞价匹配量相对基准增速 | `bid_size1 / bid_size1_base - 1` | 本地竞价 L1 |
| 31 | `gap_relative` | 相对候选池中位数的竞价涨幅 | `gap - median_by_date(gap)` | 本地竞价 L1 |
| 32 | `age` | 最新有效快照陈旧秒数 | `(cutoff_ms - md_time) / 1000` | 本地竞价 L1 |
| 33 | `gap_vol` | 波动率标准化竞价跳空 | `gap / volatility` | 竞价 L1 + `daily` |

##### 1.3 `DEPTH` 竞价盘口失衡与资金流特征（#34–#40，共 7 维）

> 适用家族：`volume` / `retention` / `path` / `deep`；时点边界：盘口为 T 日截断时刻、资金流为 T−1 收盘；源码：[attack_husky_panel.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_panel.py#L148-L194)。

| # | 特征名 | 中文含义 | 计算公式 / 口径 | 数据源 |
| ---: | --- | --- | --- | --- |
| 34 | `imbalance` | 竞价未匹配盘口失衡 | `(bid_size2 - ask_size2) / (bid_size1 + bid_size2 + ask_size2)` | 本地竞价 L1 |
| 35 | `pressure` | 净买压相对匹配量 | `(bid_size2 - ask_size2) / bid_size1` | 本地竞价 L1 |
| 36 | `buy_depth` | 未匹配委买深度比 | `bid_size2 / bid_size1` | 本地竞价 L1 |
| 37 | `sell_depth` | 未匹配委卖深度比 | `ask_size2 / bid_size1` | 本地竞价 L1 |
| 38 | `net_flow` | T−1 净资金流入占比 | `(net_mf_amount * 10) / amount` | Tushare `moneyflow` + `daily` |
| 39 | `large_flow` | T−1 大单+超大单净流入占比 | `((buy_lg + buy_elg - sell_lg - sell_elg) * 10) / amount` | Tushare `moneyflow` + `daily` |
| 40 | `flow5` | 近 5 日大单净流入占比均值 | `large_flow.rolling(5).mean()` | Tushare `moneyflow` + `daily` |

##### 1.4 `VOLUME` 扩展量价、候选池标识与截面分位特征（#41–#67，共 27 维）

> 适用家族：`volume` / `retention` / `path` / `deep`（至此合计 **67 维** 构成 `VOLUME_FEATURES`）；源码：[attack_husky_panel.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_panel.py#L151-L166)、[r02_volume_data.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r02_volume_data.py#L112-L130)、[r02_volume_model.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r02_volume_model.py#L48-L54)。

| # | 特征名 | 中文含义 | 计算公式 / 口径 | 数据源与时点 |
| ---: | --- | --- | --- | --- |
| 41 | `shrink` | 近 3 日缩量比 | `vol.rolling(3).mean() / vol.rolling(20).median()` | `daily`（T−1） |
| 42 | `surge` | 近 20 日爆量峰值比 | `vol.rolling(20).max() / vol.rolling(20).median()` | `daily`（T−1） |
| 43 | `vol_yday` | T−1 成交量相对中位数 | `vol / vol.rolling(20).median()` | `daily`（T−1） |
| 44 | `amount20` | 近 20 日均成交额 | `amount.rolling(20).mean()`（千元） | `daily`（T−1） |
| 45 | `free_cap` | T−1 自由流通市值代理 | `free_share * close`（万元） | `daily_basic` + `daily`（T−1） |
| 46 | `pe` | T−1 动态市盈率 | `pe_ttm` | `daily_basic`（T−1） |
| 47 | `turn_f` | T−1 自由流通换手率 | `turnover_rate_f` | `daily_basic`（T−1） |
| 48 | `turn_rank` | T−1 换手率全市场分位 | `rank_pct(turnover_rate)` | `daily_basic`（T−1） |
| 49 | `preceding_peak` | 近 5 日最大单日涨幅 | `r1.rolling(5).max()` | `daily`（T−1） |
| 50 | `prev_gap` | 近 5 日平均开盘跳空 | `gap_yesterday.rolling(5).mean()` | `daily`（T−1） |
| 51 | `limit_count` | 近 30 日涨停次数 | `limit_hit.rolling(30, min_periods=20).sum()` | `daily` + 涨停价（T−1） |
| 52 | `matched` | 竞价虚拟匹配成交额 | `bid_size1 * indicative * 100`（元） | 竞价 L1（T 日截断） |
| 53 | `increase` | 尾段竞价匹配额增量 | `matched - last_base * bid_size1_base * 100`（元） | 竞价 L1（T 日截断） |
| 54 | `base_gap` | 09:24:00 基准竞价涨幅 | `last_base / reference - 1` | 竞价 L1（09:24:00） |
| 55 | `free_intensity` | 竞价匹配额占自由流通市值比 | `matched / (free_cap * 10000)` | 竞价 L1 + `daily_basic` |
| 56 | `typical_intensity` | 竞价匹配额占 20 日均额比 | `matched / (amount20 * 1000)` | 竞价 L1 + `daily` |
| 57 | `gap_floor` | 竞价虚拟价距跌停价空间 | `indicative / floor - 1` | 竞价 L1（T 日截断） |
| 58 | `demand` | 竞价净委买金额代理 | `matched * pressure` | 竞价 L1（T 日截断） |
| 59 | `buy_recovery` | 尾段拉升与竞价强度交互 | `slope * intensity` | 竞价 L1 + `daily` |
| 60 | `hits` | 命中三大主池个数 | `u1 + u2 + u3`（0–3） | 规则池（T−1） |
| 61 | `rotation` | 是否命中高换手轮动扩展池 | `rank(turn20)>0.7 & rank(amount20)>0.5 & dd<-0.02` | 规则池（T−1） |
| 62 | `u1` | 是否命中 U1 强势活跃回调池 | `active & (-0.12<=dd<=-0.04) & r3<0` | 规则池（T−1） |
| 63 | `u2` | 是否命中 U2 冲高分歧池 | `max10(r1)>=0.08 & dd>-0.15 & 近3日含放量阴线/长上影` | 规则池（T−1） |
| 64 | `u3` | 是否命中 U3 活跃相对超跌池 | `excess<-0.04 & rank(avg)>0.7 & rank(turn20)>0.6 & rank(vol)>0.6 & r60>-0.20` | 规则池（T−1） |
| 65 | `gap_rank` | 候选池内 `gap` 截面分位 | `groupby(date)[gap].rank(pct=True)` | 竞价候选截面（T 日） |
| 66 | `strength_rank` | 候选池内 `typical_intensity` 截面分位 | `groupby(date)[typical_intensity].rank(pct=True)` | 竞价候选截面（T 日） |
| 67 | `imbalance_rank` | 候选池内 `imbalance` 截面分位 | `groupby(date)[imbalance].rank(pct=True)` | 竞价候选截面（T 日） |

##### 1.5 `RETENTION` 末 3 秒轨迹与分板块分位特征（#68–#81，共 14 维）

> 适用家族：`retention` / `path` / `deep`（至此合计 **81 维** 构成 `RETENTION_FEATURES`）；时点边界：对比 T 日 `09:24:54` 与 `09:24:57`（提前 3 秒压力情景下 #68–#73 为缺失）；源码：[r04_repair.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r04_repair.py#L20-L40)。

| # | 特征名 | 中文含义 | 计算公式 / 口径 | 类别 |
| ---: | --- | --- | --- | --- |
| 68 | `change` | 末 3 秒虚拟价变化率 | `indicative_57 / indicative_54 - 1` | 末 3 秒轨迹 |
| 69 | `inflow` | 末 3 秒匹配成交额增速 | `matched_57 / matched_54 - 1` | 末 3 秒轨迹 |
| 70 | `delta_bid` | 末 3 秒净委买金额变化 | `demand_57 - demand_54` | 末 3 秒轨迹 |
| 71 | `delta_imbalance` | 末 3 秒盘口失衡变化 | `imbalance_57 - imbalance_54` | 末 3 秒轨迹 |
| 72 | `recovered` | 尾段涨幅对基准低开的修复比 | `slope / max(\|base_gap\|, 0.005)` | 末 3 秒轨迹 |
| 73 | `impulse` | 末 3 秒量价共振冲量 | `inflow * change` | 末 3 秒轨迹 |
| 74 | `gap_board` | 同板块 `gap` 截面分位 | `groupby(["date", "board20"])[gap].rank(pct=True)` | 分板块分位 |
| 75 | `slope_board` | 同板块 `slope` 截面分位 | `groupby(["date", "board20"])[slope].rank(pct=True)` | 分板块分位 |
| 76 | `matched_board` | 同板块 `matched` 截面分位 | `groupby(["date", "board20"])[matched].rank(pct=True)` | 分板块分位 |
| 77 | `pressure_board` | 同板块 `pressure` 截面分位 | `groupby(["date", "board20"])[pressure].rank(pct=True)` | 分板块分位 |
| 78 | `imbalance_board` | 同板块 `imbalance` 截面分位 | `groupby(["date", "board20"])[imbalance].rank(pct=True)` | 分板块分位 |
| 79 | `intensity_board` | 同板块 `intensity` 截面分位 | `groupby(["date", "board20"])[intensity].rank(pct=True)` | 分板块分位 |
| 80 | `growth_board` | 同板块 `growth` 截面分位 | `groupby(["date", "board20"])[growth].rank(pct=True)` | 分板块分位 |
| 81 | `ratio_board` | 同板块 `ratio` 截面分位 | `groupby(["date", "board20"])[ratio].rank(pct=True)` | 分板块分位 |

##### 1.6 `PATH` 竞价全程路径与市场情绪特征（#82–#97，共 16 维）

> 适用家族：`path` / `deep`（至此合计 **97 维** 构成 `PATH_FEATURES`）；时点边界：T 日 `09:20:00–09:24:51` 全程有效 L1 序列及 `51s→57s` 尾段增量；源码：[r12_path.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r12_path.py#L29-L133)。

| # | 特征名 | 中文含义 | 计算公式 / 口径 | 窗口 |
| ---: | --- | --- | --- | --- |
| 82 | `ticks` | 竞价有效快照条数 | 满足有效匹配条件的快照计数 | `09:20:00–09:24:51` |
| 83 | `first_gap` | 首条有效竞价涨幅 | 首条快照 `last / pre_close - 1` | `09:20:00–09:24:51` |
| 84 | `worst_gap` | 期间最低竞价涨幅 | 期间 `min(last / pre_close - 1)` | `09:20:00–09:24:51` |
| 85 | `underwater` | 深低开水下时间占比 | 期间 `jump < -3%` 的快照占比 | `09:20:00–09:24:51` |
| 86 | `bid_share` | 净买压为正时间占比 | 期间 `pressure > 0` 的快照占比 | `09:20:00–09:24:51` |
| 87 | `pressure_mean` | 期间盘口失衡均值 | 期间 `mean((bid2-ask2)/(bid1+bid2+ask2))` | `09:20:00–09:24:51` |
| 88 | `pressure_end` | 09:24:51 盘口失衡终值 | 末条有效快照盘口失衡 | `09:24:51` |
| 89 | `recovery51` | 09:24:51 相对最低点拉起幅度 | `jump_51 - worst_gap` | `09:20:00–09:24:51` |
| 90 | `late_flow` | 30s→51s 匹配量增幅 | `bid_size1_51 / bid_size1_30 - 1` | `09:24:30→09:24:51` |
| 91 | `late_move` | 30s→51s 虚拟价涨幅 | `last_51 / last_30 - 1` | `09:24:30→09:24:51` |
| 92 | `tail_move` | 51s→截断尾段价格变化 | `indicative / price51 - 1` | `09:24:51→截断` |
| 93 | `tail_volume` | 51s→截断尾段匹配额变化 | `matched / amount51 - 1` | `09:24:51→截断` |
| 94 | `tail_pressure` | 51s→截断尾段失衡变化 | `imbalance - pressure_end` | `09:24:51→截断` |
| 95 | `from_low` | 截断相对全程最低点累计修复 | `gap - worst_gap` | `09:20:00→截断` |
| 96 | `market_deep` | 当日深低开股票占比 | 当日候选池中 `gap < -3%` 的占比 | 候选截面（T 日） |
| 97 | `market_gap` | 当日竞价开盘中位数 | 当日候选池 `median(gap)` | 候选截面（T 日） |

##### 1.7 `DEEP` 深低开独立子池特征（#98–#122，共 25 维）

> 适用家族：仅 `deep`（至此合计 **122 维** 构成 `DEEP_FEATURES`）；计算范围：严格限定在当日 `gap < -3%` 深低开子池内；源码：[r19_deep.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r19_deep.py#L29-L80)。

| # | 特征名 | 中文含义 | 计算公式 / 口径 | 类别 |
| ---: | --- | --- | --- | --- |
| 98 | `dp_free_intensity_r` | 深低开池内 `free_intensity` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 99 | `dp_typical_intensity_r` | 深低开池内 `typical_intensity` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 100 | `dp_ratio_r` | 深低开池内 `ratio` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 101 | `dp_slope_r` | 深低开池内 `slope` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 102 | `dp_imbalance_r` | 深低开池内 `imbalance` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 103 | `dp_limit_count_r` | 深低开池内 `limit_count` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 104 | `dp_r10_r` | 深低开池内 `r10` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 105 | `dp_r1_r` | 深低开池内 `r1` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 106 | `dp_gap_r` | 深低开池内 `gap` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 107 | `dp_worst_gap_r` | 深低开池内 `worst_gap` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 108 | `dp_recovery51_r` | 深低开池内 `recovery51` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 109 | `dp_late_flow_r` | 深低开池内 `late_flow` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 110 | `dp_tail_volume_r` | 深低开池内 `tail_volume` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 111 | `dp_pressure_end_r` | 深低开池内 `pressure_end` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 112 | `dp_ticks_r` | 深低开池内 `ticks` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 113 | `dp_turn_f_r` | 深低开池内 `turn_f` 分位 | 深低开子池当日 `rank(pct=True)` | 池内截面分位 |
| 114 | `dp_was_floor` | 竞价是否曾触及跌停 | `worst_gap <= -0.195`（20%板）或 `<= -0.095`（10%板） | 微观结构交互 |
| 115 | `dp_lift_floor` | 相对跌停板抬升幅度 | `gap - (-0.20 或 -0.10)` | 微观结构交互 |
| 116 | `dp_slope_imb` | 斜率与失衡交互 | `slope * imbalance` | 微观结构交互 |
| 117 | `dp_ratio_imb` | 对数量比与失衡交互 | `log1p(max(ratio, 0)) * imbalance` | 微观结构交互 |
| 118 | `dp_flow_pres` | 末段量增与 51s 失衡交互 | `late_flow * pressure_end` | 微观结构交互 |
| 119 | `dp_hype_drop` | 涨停热度与昨日跌幅交互 | `limit_count * (-min(r1, 0))` | 微观结构交互 |
| 120 | `dp_free_imb` | 自由流通竞价强度与失衡交互 | `log1p(max(free_intensity, 0)) * imbalance` | 微观结构交互 |
| 121 | `dp_rec_uw` | 51s 修复与水下占比交互 | `recovery51 * underwater` | 微观结构交互 |
| 122 | `dp_count` | 当日深低开池股票数量 | 深低开子池当日样本数 | 深低开截面规模 |

---

#### 2. 卖出侧 `SELL10` 特征总表（共 44 维）

> 适用家族：`sell10`（`sell10_{year}.txt`）；时点边界：严格 T+1 `10:00` 及以前（前 30 根分钟线 `09:31–10:00`，索引 `0..29`）与已知的 T0 信息；源码：[r07_ten.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r07_ten.py#L22-L46) 与 [r17_exit.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r17_exit.py#L413-L469)。

| # | 特征名 | 中文含义 | 计算公式 / 口径 | 分组与数据源 |
| ---: | --- | --- | --- | --- |
| 1 | `gap` | T+1 开盘跳空 | `open_t1 / pre_close_t1 - 1` | T+1 30m 基础（日线） |
| 2 | `return30` | 前 30 分钟相对开盘涨幅 | `close[29] / open_t1 - 1` | T+1 30m 基础（1m） |
| 3 | `board20` | 是否 20% 板块 | 代码以 `688` 或 `30` 开头 | T+1 30m 基础 |
| 4 | `price` | 10:00 分钟收盘价 | `close[29]` | T+1 30m 基础（1m） |
| 5 | `amount` | 前 30 分钟累计成交额 | `sum(amount[:30])` | T+1 30m 基础（1m） |
| 6 | `momentum` | 10:00 相对前收涨幅 | `close[29] / pre_close_t1 - 1` | T+1 30m 基础（1m） |
| 7 | `relative` | 10:00 相对 30m VWAP 偏离 | `close[29] / vwap30 - 1` | T+1 30m 基础（1m） |
| 8 | `spread` | 前 30 分钟振幅 | `(high30 - low30) / pre_close_t1` | T+1 30m 基础（1m） |
| 9 | `pullback` | 10:00 相对 30m 高点回撤 | `close[29] / high30 - 1` | T+1 30m 基础（1m） |
| 10 | `rebound` | 10:00 相对 30m 低点反弹 | `close[29] / low30 - 1` | T+1 30m 基础（1m） |
| 11 | `path_vol` | 前 30 分钟路径波动率 | `std(close[:30]) / pre_close_t1` | T+1 30m 基础（1m） |
| 12 | `rises` | 前 30 分钟逐分钟上涨比例 | `mean(diff(close[:30]) > 0)` | T+1 30m 基础（1m） |
| 13 | `last1` | 近 1 分钟涨幅（09:59→10:00） | `close[29] / close[28] - 1` | T+1 多尺度动量（1m） |
| 14 | `share1` | 近 1 分钟成交额占比 | `amount[29] / max(amount30, 1)` | T+1 多尺度量能（1m） |
| 15 | `last5` | 近 5 分钟涨幅 | `close[29] / close[24] - 1` | T+1 多尺度动量（1m） |
| 16 | `share5` | 近 5 分钟成交额占比 | `sum(amount[25:30]) / max(amount30, 1)` | T+1 多尺度量能（1m） |
| 17 | `last10` | 近 10 分钟涨幅 | `close[29] / close[19] - 1` | T+1 多尺度动量（1m） |
| 18 | `share10` | 近 10 分钟成交额占比 | `sum(amount[20:30]) / max(amount30, 1)` | T+1 多尺度量能（1m） |
| 19 | `last15` | 近 15 分钟涨幅 | `close[29] / close[14] - 1` | T+1 多尺度动量（1m） |
| 20 | `share15` | 近 15 分钟成交额占比 | `sum(amount[15:30]) / max(amount30, 1)` | T+1 多尺度量能（1m） |
| 21 | `last25` | 近 25 分钟涨幅 | `close[29] / close[4] - 1` | T+1 多尺度动量（1m） |
| 22 | `share25` | 近 25 分钟成交额占比 | `sum(amount[5:30]) / max(amount30, 1)` | T+1 多尺度量能（1m） |
| 23 | `ret15` | 09:45 相对开盘涨幅 | `close[14] / open_t1 - 1` | T+1 15m 轨迹（1m） |
| 24 | `rel15` | 09:45 相对 15m VWAP 偏离 | `close[14] / vwap15 - 1` | T+1 15m 轨迹（1m） |
| 25 | `pb15` | 09:45 相对 15m 高点回撤 | `close[14] / high15 - 1` | T+1 15m 轨迹（1m） |
| 26 | `rb15` | 09:45 相对 15m 低点反弹 | `close[14] / low15 - 1` | T+1 15m 轨迹（1m） |
| 27 | `spread15` | 前 15 分钟振幅 | `(high15 - low15) / pre_close_t1` | T+1 15m 轨迹（1m） |
| 28 | `mom15_30` | 09:45→10:00 后半段动量 | `close[29] / close[14] - 1` | T+1 15m 轨迹（1m） |
| 29 | `amt_ratio_15_30` | 前 15m 成交额占 30m 比例 | `amount15 / max(amount30, 1)` | T+1 15m 轨迹（1m） |
| 30 | `near_lu30` | 10:00 距涨停阈值距离 | `close[29] / lim_up - 1`（`1.195` / `1.095`） | T+1 涨停状态（1m） |
| 31 | `hit_lu30` | 前 30 分钟是否触板 | `max(close[:30]) >= lim_up`（0/1） | T+1 涨停状态（1m） |
| 32 | `sealed30` | 10:00 是否正在封板 | `close[29] >= lim_up`（0/1） | T+1 涨停状态（1m） |
| 33 | `mkt_gap_mean` | 当日候选池平均 T+1 跳空 | `groupby(date)[gap].mean()` | T+1 10:00 市场广度 |
| 34 | `mkt_r30_mean` | 当日候选池前 30m 平均涨幅 | `groupby(date)[return30].mean()` | T+1 10:00 市场广度 |
| 35 | `mkt_pos30_share` | 当日候选池前 30m 上涨占比 | `groupby(date)[return30 > 0].mean()` | T+1 10:00 市场广度 |
| 36 | `gap_vs_mkt` | 个股跳空相对候选池超额 | `gap - mkt_gap_mean` | T+1 10:00 市场广度 |
| 37 | `r30_vs_mkt` | 个股 30m 涨幅相对候选池超额 | `return30 - mkt_r30_mean` | T+1 10:00 市场广度 |
| 38 | `t0_day_ret` | T0 竞价买入至收盘日内收益 | `close_t0 / auction_t0 - 1` | T0 入场特征 |
| 39 | `t0_drift` | T0 竞价最终漂移 | `auction_t0 / indicative_t0 - 1` | T0 入场特征 |
| 40 | `t0_gap` | T0 竞价虚拟涨幅 | `gap_t0` | T0 入场特征 |
| 41 | `t0_vol` | T0 近 20 日波动率 | `volatility_t0` | T0 入场特征 |
| 42 | `t0_payoff` | T0 `path/payoff` 预测值 | T0 冻结模型输出 | T0 入场特征 |
| 43 | `t0_loss` | T0 `path/loss` 预测隔夜风险 | T0 冻结模型输出 | T0 入场特征 |
| 44 | `t0_log_matched` | T0 竞价匹配额对数 | `log1p(max(matched_t0, 0))` | T0 入场特征 |

---

#### 3. 附录：R26–28 探索模型特征（未合入 `milestone-1` 冻结包）

> 源码：[r26_intraday.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r26_intraday.py#L19-L137)，采用 2021 年起逐年扩张训练。

| 模型 | 特征数 | 特征清单与口径 |
| --- | ---: | --- |
| `tail` / `gap`（T0 盘前预测次日低开尾部概率与缺口） | **29 维** | **20 项上游冻结池字段**：`priority`, `payoff`, `loss`, `jump80`, `deep_jump2`, `deep_drift`, `market_deep`, `market_gap`, `gap`, `volatility`, `pred_night`, `pred_downside`, `imbalance`, `slope`, `ratio`, `free_intensity`, `reference`, `matched`, `pred_amount`, `star`；**4 项衍生**：`relative_gap`（`gap - market_gap`）、`expected_move`（`pred_price / indicative - 1`）、`expected_growth`（`pred_amount / matched`）、`weekday`（星期几）；**5 项当日去均值**：`gap_relative`, `volatility_relative`, `loss_relative`, `payoff_relative`, `pred_night_relative` |
| `wait`（T+1 多时点 `n ∈ {15,30,60,90,119,149,179}` 预测等待溢价） | **35 维** | **13 项截至第 `n` 根分钟线特征**：`minute`, `price`, `open_gap`, `from_open`, `from_reference`, `vs_vwap`, `amount`, `from_high`, `from_low`, `recent_pullback`, `recent_rebound`, `recent_vol`, `rising`（近 15 根）；**12 项多步动量与量能占比**：`r{1,3,5,10,15,30}` 与 `amount{1,3,5,10,15,30}`；**7 项 T0 上下文**：`star`, `volatility`, `payoff`, `loss`, `pred_night`, `gap`, `entry_day`（`close_t0 / auction_t0 - 1`）；**3 项当日截面均值**：`from_open_avg`, `r5_avg`, `open_gap_avg` |
