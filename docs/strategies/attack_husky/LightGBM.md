「进击的哈士奇（Attack Husky）」并不是单个 LightGBM 模型，其当前冻结的 `milesone-1` 策略由 **5 大家族、共 17 个 LightGBM 模型** 组成（买入侧 16 个 + 次日卖出侧 1 个），外加 R1/R4/R7/R26 等轮次中出现过的探索/过渡模型。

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

#### 2. `milesone-1` 冻结版 5 大家族 / 17 个模型明细

模型清单定义在 [attack_husky_live.py](file:///data1/stock-backtrader-webapp/src/utils/attack_husky_live.py#L132-L150)，年度滚动编排在 [attack_husky_rollover.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky_rollover.py#L32-L150)：


| 模型家族                                                                                           | 数量与模型名                                                                                                  | 源码入口                                                                                                 | 样本池与特征数                                                                                                                                                                             | 目标标签（Target）与处理                                                                                                                         | Objective 与核心超参 |
| -------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------ | -------------------- |
| **1. `volume`**                                                                                    | **1 个**                                                                                                      |                                                                                                          |                                                                                                                                                                                            |                                                                                                                                                  |                      |
| `q1.txt`                                                                                           | [r02_volume_model.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r02_volume_model.py#L57-L92) | 有效竞价候选池（`valid & pool`）；**67 维**（25 日线 + 8 竞价 + 7 盘口资金 + 27 扩展量价）               | T+1 固定 5 万元票面扣费净收益（仅已成交可算标签样本），**按日截面去均值** (`relative`)                                                                                                     | `regression`；lr=0.055，leaves=23，min_leaf=500，ff=0.85，120 轮                                                                                 |                      |
| **2. `retention`**                                                                                 | **5 个**                                                                                                      |                                                                                                          |                                                                                                                                                                                            |                                                                                                                                                  |                      |
| `drift`, `liquidity`, `day`, `night`, `downside`                                                   | [r08_retention.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r08_retention.py#L58-L85)       | 有效竞价候选池（含未成交行）；**81 维**（67 + 6 末三秒轨迹 + 8 分板块分位）                              | 分别预测：竞价漂移`auction/indicative-1`、竞价成交额对数增长（clip `[-1,3]`）、日内收益、隔夜跳空、隔夜下行 `(-night)+`（其余 clip `[-0.2,0.2]`；`day`/`night`/`downside` **按日去均值**） | 均为`regression`；lr=0.06，leaves=23，min_leaf=400，ff=0.85，120 轮                                                                              |                      |
| **3. `path`**                                                                                      | **3 个**                                                                                                      |                                                                                                          |                                                                                                                                                                                            |                                                                                                                                                  |                      |
| `payoff`, `loss`, `jump80`                                                                         | [r12_path.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r12_path.py#L154-L198)               | 有效竞价候选池（`jump80` 仅限深低开 `gap<-3%`）；**97 维**（81 + 16 维 09:20–09:24:51 路径特征）        | `payoff`：回款净收益（未成交记 0、成交但次日未出清记 −10%，clip `[-0.15,0.15]` 后**按日去均值**）；`loss`：隔夜跌幅 `<-2%` 二分类；`jump80`：竞价漂移 80% 分位数                          | `payoff`: `regression`、`loss`: `binary`、`jump80`: `quantile(alpha=0.8)`；lr=0.055，leaves=23，min_leaf=350（`jump80` 为 100），ff=0.85，120 轮 |                      |
| **4. `deep`**                                                                                      | **7 个**                                                                                                      |                                                                                                          |                                                                                                                                                                                            |                                                                                                                                                  |                      |
| `deep_ret`, `deep_ret_abs`, `deep_sweet_ret`, `deep_jump2`, `deep_jump3`, `deep_drift`, `deep_q80` | [r19_deep.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r19_deep.py#L96-L194)                | **仅深低开子池（`gap < -3%`）**，保留宽限价防标签截断；**122 维**（97 + 16 深低开池内分位 + 9 交互特征） | 无截断 T+1 净收益（`deep_ret` 去均值、`deep_ret_abs` 绝对值）、甜区净收益（`drift>2.5%` 拒单记 0 后去均值）、跳涨超 2%/3% 二分类、漂移回归与 80% 分位数                                    | `regression` / `binary` / `quantile(alpha=0.8)`；lr=0.045，leaves=15，min_leaf=80，ff=0.75，bagging=0.85(freq=1)，`lambda_l2=5.0`，100–110 轮   |                      |
| **5. `sell10`**                                                                                    | **1 个**                                                                                                      |                                                                                                          |                                                                                                                                                                                            |                                                                                                                                                  |                      |
| `sell10_{year}.txt`                                                                                | [r17_exit.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r17_exit.py#L377-L494)               | T0 去重候选在 T+1 的样本；**44 维**（T+1 09:31–10:00 分钟特征 + 10:00 市场广度 + T0 入场特征）          | `target_pm_vs_am = clip(pm_vwap / am_vwap - 1, -0.10, 0.10)`（预测下午相对上午卖出均价的溢价）                                                                                             | `regression`；lr=0.035，leaves=15，min_leaf=250，ff=0.80，bagging=0.85(freq=1)，100 轮                                                           |                      |

> 注：历史上还有 R1 早期三组特征模型（[r01_research.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r01_research.py#L33-L63)）、R4 单轨迹模型（[r04_repair.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r04_repair.py#L56-L78)）、R7 初版 10 点卖出模型（[r07_ten.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r07_ten.py#L61-L97)），以及 R26–28 探索的 `tail`/`gap`/`wait` 三个盘中扩张模型（[r26_intraday.py](file:///data1/stock-backtrader-webapp/scripts/attack_husky/r26_intraday.py#L140-L176)），这些未合入 `milesone-1` 冻结包。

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
   - **诚实边界与真正样本外（G3）**（[milesone-1.md](file:///data1/stock-backtrader-webapp/docs/strategies/attack_husky/milesone-1.md#L62-L64)）：因为 `2021-01 至 2026-12-16` 在多轮探索中已被反复查看，团队将其视为**多轮历史探索/复核期**；真正的严格样本外测试从 **`2026-12-21`** 起由冻结版 `milesone-1` 模拟盘实时滚动积累，并在 2027 年初自动切换至基于 `2022–2026` 完结标签重训的 2027 模型包。
