# Small Cap 策略实现规范（SPEC）

本文档是 Small Cap 策略的独立工程实现规范，完整覆盖 `V3_Base`、`V4_C2`、`V5_S1`、`V5_S4` 与现役旗舰双引擎组合 `V5_Blend50_QE`。实现方无需查阅本仓库代码，即可依据本文档独立完成数据装配、选股打分、风控与微盘择时状态机、双引擎季度融合及交易执行。

本仓库的模拟盘部署、定时器与命令行入口见 [OPERATIONS.md](OPERATIONS.md)。

## 1. 标的池、板块规则与因果边界

### 1.1 市场与板块定义

- **选股交易标的（主板限制 `main_board_only = True`）**：仅限沪深主板 A 股，剔除科创板（`688*`）、创业板（`30*`）与北交所（`*.BJ` 或 `4*`、`8*`、`9*` 开头）。
- **全市场风控与微盘指数范围**：
  - V3 市场风控（NHNL、涨停家数、成交额前/后 50）使用全市场当日有成交（`vol > 0`）股票。
  - V4/V5_S4 微盘 400 合成指数使用沪深 A 股（剔除 `*.BJ`、ST、停牌与次新股）。
- **涨跌停价判定（`ROUND_HALF_UP` 至 0.01 元）**：
  - 涨跌幅比率 `rate`：北交所（`*.BJ` 或 `4*`/`8*`/`9*`）为 `0.30`；科创板（`688*`）为 `0.20`；创业板（`30*`）自 `2020-08-24` 起为 `0.20`（此前按主板/ST 规则）；ST 为 `0.05`；其余主板为 `0.10`。
  - 涨停价 `up = round_half_up(pre_close * (1 + rate), 0.01)`；跌停价 `down = round_half_up(pre_close * (1 - rate), 0.01)`。
  - 价格 `price >= up` 为涨停，`price <= down` 为跌停；任一价格无效时保守视为触及涨跌停。

### 1.2 严格 T−1 因果边界

- T 日开盘或盘尾调仓所用的全部硬过滤、市值排序、因子打分、财务报表、中信行业归属、常规风控、恐慌层与微盘择时状态，均严格只读取 `T−1` 及更早的已收盘数据。
- 账户历史净值峰值 `peak_equity` 仅在每日收盘后（15:01）更新一次，回撤完全采用收盘口径，不使用盘中最高净值。
- 历史多日收益、波动率与 RSRS 均基于累计复权因子 `adj_close = cumprod(1 + pct_chg / 100)` 计算，并将当日 `high`、`low` 同比例乘以 `adj_close / close` 得到 `adj_high`、`adj_low` 以消除除权断层。

## 2. 数据契约

实现方需准备以下原始数据，全部按 `(trade_date, ts_code)` 唯一索引：

| 类别 | 必需字段 | 单位与口径 | 可见时点 |
| --- | --- | --- | --- |
| 日频行情（`daily`） | `open`, `high`, `low`, `close`, `pre_close`, `pct_chg`, `vol`, `amount` | 价格为未复权元；`pct_chg` 为百分比（如 `3.5` 表示 +3.5%）；`vol` 为手；`amount` 为千元 | T−1 收盘 |
| 估值与市值（`daily_basic`） | `total_mv`, `pe_ttm`, `dv_ttm`, `dv_ratio` | `total_mv` 为万元（入策略前除以 `1e4` 转为亿元）；`dv_ttm` 缺失时回退 `dv_ratio` | T−1 收盘 |
| 股票状态与基础信息 | `stock_st`（按日 ST 标记）、`stock_basic.list_date`（上市日期） | 布尔值；`YYYYMMDD` | T−1 收盘 |
| 资金流（`moneyflow`，S4 必需） | `net_mf_amount` | 万元（代表净资金流入，直接作为 `main_net`） | T−1 收盘 |
| 指数与 ETF | 中证 1000（`000852.SH`）、沪深 300（`000300.SH`）、中证 2000（`932000.CSI`）、日经 225 ETF（`513520.SH`，前复权收盘） | 指数点位 / 前复权元（日经 ETF 按交易日历前向填充） | T−1 收盘 |
| 三张季报（V5 必需） | 利润表 `n_income_attr_p`, `operate_profit`；现金流量表 `n_cashflow_act`, `c_pay_acq_const_fiolta`；资产负债表 `total_assets`, `total_hldr_eqy_exc_min_int`；公告日 `ann_date`, `f_ann_date`, `end_date`, `update_flag` | 元；可见日期严格取 `vis_date = max(ann_date, f_ann_date)` | `vis_date <= T-1` |
| 历史中信一级行业（V5 必需） | `ts_code`, `industry`, `in_date`, `out_date` | 左闭右开区间 `[in_date, out_date)`；冲突或缺失保留 `NaN`，禁止用最新行业回填历史 | `T-1` 生效 |

### 2.1 严格 PIT 财务事件回放规范（V5）

严禁把修订报数值回填至首次公告日。按每只证券独立回放三表事件流：

1. 对每条财报记录计算 `vis_date = max(ann_date, f_ann_date)`，剔除 `vis_date` 或 `end_date` 缺失的记录。
2. 将三表事件按 `(vis_date, update_flag, end_year, end_month, table_id)` 升序排列。
3. 在同一 `vis_date` 批量更新对应报告期 `(yr, mo)` 的报表映射 `inc_map`、`cf_map`、`bs_map`；仅当三表存在共同报告期时，取最新共同报告期 `latest_pk = max(common)` 计算 TTM：
   - 年报（`mo == 12`）：直接取当年值 `cur`。
   - 季报（`mo in {3, 6, 9}`）：`cur + val(yr - 1, 12) - val(yr - 1, mo)`，任一缺失则 TTM 为 `NaN`。
4. 自由现金流 TTM：`fcf_ttm = ocf_ttm - capex_ttm`，其中 `ocf_ttm` 来自 `n_cashflow_act`，`capex_ttm` 来自 `c_pay_acq_const_fiolta`（资本开支缺失保留 `NaN`，不填零）。
5. 交易日 `d` 取 `vis_date <= d` 的最后一次快照状态。

## 3. 五份错峰账户结构与仓位节奏

账户由长度上限 `tranche_count = 5` 的先进先出队列 `tranches` 管理，每个槽位保存对应交易日选出的 30 只证券代码列表。

### 3.1 仓位爬坡与降仓规则

设昨日结束后的目标仓位为 `current_exposure`，当日风控/择时层给出的期望仓位为 `desired`，是否绕过加仓限速由 `bypass_ramp` 决定：

```text
if bypass_ramp or desired < current_exposure:
    target_exposure = desired
else:
    target_exposure = min(desired, current_exposure + 0.20)
```

- **加仓限速**：正常情况下每日总仓位最多上调 `max_daily_add = 0.20`（空仓到满仓需 5 个交易日）。
- **减仓不限速**：只要 `desired < current_exposure`，当日一步到位减仓。
- **绕过限速情形**：V3/V5_S1 恐慌层触发或维持期间，以及 V4_C2/V5_S4 微盘底部窗口生效期间（`micro_bottom_bypass_ramp = True` 且 `desired > current_exposure`），直接一步建满。

### 3.2 槽位推进与合并目标权重

在每日确定 `selected`（当日 30 只）与 `target_exposure` 后：

1. 若 `target_exposure <= 0.0`：清空 `tranches`（`clear_tranches_on_zero = True`），返回空权重 `{}`（全清仓）。
2. 若 `target_exposure > 0.0`：
   - 若 `selected` 非空，追加至 `tranches` 尾部（超过 5 份时自动淘汰最早 1 份）。
   - 设当前有效槽位数 `m = len(tranches)`（`1 <= m <= 5`），每份槽位权重为 `1 / m`，槽位内等权分配 `per_stock = (1 / m) / len(slot)`。
   - 对同一股票跨槽位求和，最后整体乘以 `target_exposure`：
     ```text
     weight[code] = target_exposure * sum(1 / (m * len(slot)) for slot in tranches if code in slot)
     ```
   - 稳定满 5 份且每份 30 只时，单只单份权重为 `1 / 150 = 0.6667%`，五份全中权重为 `3.3333%`。从空仓首日建仓时 `m = 1`，当日 30 只即承接全部 `target_exposure`（恐慌满仓当日即可 100% 建满）。

## 4. 选股硬过滤与多因子打分（V3 与 V5）

所有选股指标在 `T−1` 收盘截面计算，结果作为 T 日的候选名单。

### 4.1 通用硬性过滤

候选股票在 `T−1` 必须同时满足：

1. 属于沪深主板（非 `688*`、`30*`、`4*`、`8*`、`9*`、`*.BJ`）。
2. `is_st == False`。
3. 有效成交：`close > 1.0` 且 `vol > 0`。
4. 总市值区间：`5.0 <= total_mv_yi <= 100.0`（亿元）。
5. 上市自然日天数 `(date[T-1] - list_date).days >= 375`。

### 4.2 V5 申万三因子价值分（在全体合格主板池截面计算）

仅 `V5_S1` 与 `V5_S4` 启用（`value_w = 0.25`）。在通过第 4.1 节过滤的全部合格股票集合 `elig` 上计算 3 个原始价值指标：

1. **盈利收益率 `ep`**：`1.0 / pe_ttm`（要求 `pe_ttm > 0`，否则 `NaN`）。
2. **股息率 `dv`**：`dv_ttm`（缺值已回退 `dv_ratio`；若为有效非负数取原值，否则填 `0.0`）。
3. **自由现金流收益率 `fcf_yield`**：`fcf_ttm / (total_mv_yi * 1e8)`（`fcf_ttm` 或市值无效为 `NaN`）。

截面预处理与合成函数 `compute_shenwan_value_score`：

1. 对每个子因子独立执行 MAD 去极值与 Z-score 标准化（有效样本不足 2 个输出全 `NaN`）：
   - 计算中位数 `med = median(x)` 与绝对中位差 `mad = median(|x - med|)`。
   - 若 `mad > 0`，截断至 `[med - 5.0 * mad, med + 5.0 * mad]`。
   - 若截断后样本标准差 `std(ddof=1) > 0`，输出 `(clipped - mean(clipped)) / std`；否则对非空值输出 `0.0`。
2. **金融与地产行业例外**：若股票在 `T−1` 的历史中信一级行业属于 `{"银行", "非银行金融", "综合金融", "房地产"}`，将其标准化后的 `z_fcf` 强制置为 `NaN`。
3. **等权合成**：对 `(z_ep, z_dv, z_fcf)` 按行忽略缺失求均值；要求每只股票至少有 **2 个**有效子因子（`valid_cnt >= 2`），否则 `value = NaN`。

### 4.3 最小市值 100 池、剔除涨跌停与四/五因子打分

1. 在合格集合 `elig` 中按 `total_mv_yi` 升序取前 `pool_num = 100` 只，构成当日股票池（同时计算该 100 只池的 10 日平均复权收益 `pool_ret`，供小盘回撤风控使用）。
2. 从该 100 只中剔除 `T−1` 收盘触及涨停或跌停的股票（`exclude_prev_limit = True`）。
3. 计算每个剩余候选的技术因子（任一缺失则剔除）：
   - `mom`：20 日复权收益率 `adj_close[T-1] / adj_close[T-21] - 1`。
   - `vol`：近 20 日日收益率标准差 `(pct_chg / 100).rolling(20, min_periods=20).std()`（`ddof=1`）。
   - `rsrs`：最近 18 个交易日（`T-18` 至 `T-1`）复权最高价对复权最低价的 OLS 斜率 `cov(adj_low, adj_high) / var(adj_low)`（不乘 $R^2$，要求 18 日全部有限且 `var > 0`）。
   - 若启用 V5 价值分（`value_w = 0.25`），同时要求 `value` 非空（缺失者剔除）。
4. 在上述剩余池内按各因子做截面百分位排名 `rank(pct=True)` 并加权求和：

```text
score = 1.00 * rank_pct(-total_mv_yi)
      - 0.08 * rank_pct(mom)
      - 0.25 * rank_pct(vol)
      + 0.30 * rank_pct(rsrs)
      + value_w * rank_pct(value)    # V3/V4 取 value_w=0.0；V5 取 value_w=0.25
```

5. 排序键：按 `score` 降序，`total_mv_yi` 升序，`ts_code` 升序。

### 4.4 选取前 30 只与 V5 行业集中度上限

- **V3 / V4**：直接取排序前 `stock_num = 30` 只。
- **V5（`industry_max_pct = 0.15`）**：
  - 单行业上限 `max_per_ind = max(1, floor(30 * 0.15 + 1e-9)) = 4` 只。
  - 从高分到低分顺序遍历候选，维护各非空行业已选计数：
    - 若股票的历史中信一级行业非空且该行业已选满 4 只，则跳过该股继续顺延；
    - 否则入选并将该行业计数加 1（行业缺失的股票不计入任何命名行业上限）；
    - 选满 30 只或遍历完毕即停止。

## 5. 仓位控制状态机（双轨独立引擎）

### 5.1 轨道 A：`V3_Base` 与 `V5_S1`（五道常规风控 + 恐慌满仓层）

五道常规风控全部使用 `T−1` 收盘数据及 T 日所在自然月 `month`，分别输出允许仓位后取最小值 `regular_pos = min(guards)`（未触发或输入缺失时保持 `1.0`）：

| 编号 | 风控名称 | 触发条件（全部基于 `T−1` 收盘，除月份取 T 日） | 触发后仓位 |
| --- | --- | --- | ---: |
| 1 | 市场风控 | `nhnl_ma8 <= -30.0` AND `zz1000_rel_hs300 <= -0.0105` AND `limit_up_count <= 33` | `0.70` |
| 2 | 成交额强弱风控 | `turnover_top_ret <= -0.097` AND `turnover_bottom_ret <= -0.005` | `0.00` |
| 3 | 小盘回撤风控 | `account_drawdown <= -0.10` AND `pool_ret <= -0.06` | `0.00` |
| 4 | 日经闸门 | `nikkei_ret_ma <= -0.06` | `0.00` |
| 5 | 月份回避 | `T.month in {1, 4}` | `0.00` |

各风控指标精确计算口径：

- `nhnl_ma8`：在全市场非 ST 且当日有成交（`vol > 0`）股票上，统计 `adj_close >= rolling_max_20 - 1e-12` 的家数 `nh` 与 `adj_close <= rolling_min_20 + 1e-12` 的家数 `nl`，`nhnl = nh - nl`，再取 8 日简单均值。
- `zz1000_rel_hs300`：中证 1000 20 日涨跌幅减去沪深 300 20 日涨跌幅。
- `limit_up_count`：全市场当日有成交（`vol > 0`）且收盘涨停股票家数。
- `turnover_top_ret` / `turnover_bottom_ret`：在全市场非 ST、有成交、`amount > 0` 且 10 日复权收益有效的股票中（不少于 50 只），按 `amount` 排序取最大 50 只与最小 50 只的 10 日复权收益均值。
- `account_drawdown`：截至 `T−1` 收盘的账户净值相对历史收盘峰值的回撤 `last_close_equity / peak_equity - 1`。
- `pool_ret`：第 4.3 节最小市值 100 池的 10 日复权收益均值。
- `nikkei_ret_ma`：`513520.SH` 前复权收盘价按交易日历前向填充，先算 10 日涨跌幅，再取 10 日简单均值。

**恐慌层接管状态机**（`panic_enabled = True`，`panic_override_avoid_months = False`）：

- 触发信号 `is_panic_triggered`（`T−1` 中证 1000 收盘）：
  ```text
  zz1000 / zz1000.rolling(250, min_periods=250).max() - 1 <= -0.20
  AND zz1000.pct_change(1) >= +0.03
  ```
- 状态转移（`panic_allowed = (T.month not in {1, 4})`）：
  1. 当前处于恐慌态（`panic_active == True`）：
     - 若 `regular_pos > 0`：立即退出恐慌态（`panic_active = False, panic_days_held = 0`），`desired = regular_pos`，恢复常规限速。
     - 否则若 `not panic_allowed`（进入 1/4 月）或 `panic_days_held >= 19`：退出恐慌态，`desired = 0.0`。
     - 否则：`panic_days_held += 1`，`desired = 1.0`，`bypass_ramp = True`。
  2. 当前非恐慌态且 `regular_pos == 0.0` 且 `panic_allowed` 且 `is_panic_triggered`：
     - 进入恐慌态（`panic_active = True, panic_days_held = 1`），`desired = 1.0`，`bypass_ramp = True`。
  3. 其余情况：`desired = regular_pos`，`bypass_ramp = False`。

### 5.2 轨道 B：`V4_C2` 与 `V5_S4`（纯微盘择时 `MA15 + 底部`）

关闭全部五道经验风控、关闭月份回避（`avoid_months = ()`）与恐慌层（`panic_enabled = False`），开启微盘择时（`micro_timing_enabled = True, micro_timing_off_pos = 0.0, micro_bottom_bypass_ramp = True`，顶部退出固定关闭 `use_top = False`）。

#### 第一步：重建微盘 400 合成指数与成分因子

1. **每日成分选样（`t` 日收盘选出，`t+1` 日生效）**：在沪深 A 股（剔除 `*.BJ`、ST、停牌、`total_mv` 缺失、累计已上市交易日 `< 60` 的股票）中，按 `total_mv` 升序（并列按代码顺序）取前 `400` 只；记滞后一日的生效成分矩阵为 `active = members.shift(1)`。
2. **合成指数 OHLC（基点 `1000.0`）**：
   - 成分日收益：`ret_close = mean(pct_chg / 100)`，合成收盘价 `close = 1000 * cumprod(1 + ret_close)`。
   - `ret_open / ret_high / ret_low` 分别取 `active` 成分 `col / pre_close - 1` 的等权均值，乘以昨日合成收盘价，并确保 `high = max(high, open, close)`、`low = min(low, open, close)`。
3. **成分资金流与风格差**：
   - `flow_breadth = count(main_net > 0 and active) / count(main_net.notna() and active)`。
   - `main_net_ratio = sum(main_net where active) / (sum(amount where active) / 10)`（`amount` 由千元折为万元与 `main_net` 单位对齐）。
   - `style_gap = hs300.pct_change(20) - zz2000.pct_change(20)`，5 日均值 `style_gap_ma5 = style_gap.rolling(5).mean()`。

#### 第二步：计算信号与状态机（全部在 `T−1` 收盘得出）

- **趋势指标**：`ma = close.rolling(15).mean()`，`ma_distance = close / ma - 1`，`dd60 = close / close.rolling(60, min_periods=20).max() - 1`，`rsi = Wilder_RSI(close, window=7)`（即 `ewm(alpha=1/7, adjust=False)`）。
- **普通底部 `bottom`**（以下三项同时满足）：
  1. 10 日超跌记忆：过去 10 个交易日（含当日）至少一日同时满足 `dd60 <= -0.10`、`ma_distance <= -0.03`、`rsi <= 45.0`。
  2. 资金流改善：`flow_breadth.rolling(2).mean() >= 0.55`、`flow_breadth - flow_breadth.shift(1).rolling(5).mean() >= 0.05`、`main_net_ratio.rolling(2).mean() > 0.0`。
  3. 风格自适应突破：若 `style_gap_ma5 > 0`（大盘占优）要求 `close > high.shift(1).rolling(5).max()`，否则要求 `close > high.shift(1).rolling(3).max()`。
- **危机底部 `crisis`**（以下四项同时满足）：
  1. 10 日急跌放波记忆：过去 10 日至少一日满足 5 日收益 `<= -0.10` 且 20 日简单均幅 ATR 相对 5 日前扩张 `>= +20%`。
  2. 10 日极端超跌记忆：过去 10 日至少一日满足 `dd60 <= -0.35`、`ma_distance <= -0.20`、`rsi <= 30.0`。
  3. 资金回流：`flow_breadth >= 0.40`、`flow_improvement >= 0.05`、`main_net_ratio >= 0.0`。
  4. 首日反攻：当日合成指数涨跌幅 `ret_1d >= +0.05`。
- **仓位状态机（`use_bottom = True, use_top = False`）**：
  - 维护强制持有倒计时 `hold_left`（初值 `0`）：
    - 若 `hold_left > 0`：`hold_left -= 1`，`micro_timing_pos = 1.0`，`micro_bottom_active = True`。
    - 否则若 `bottom OR crisis`：`hold_left = 19`（含触发当日共强制持有 20 个交易日），`micro_timing_pos = 1.0`，`micro_bottom_active = True`。
    - 否则：`micro_timing_pos = 1.0 if close > ma else 0.0`，`micro_bottom_active = False`。
- 映射至轨道 B 期望仓位：`desired = 1.0`（`micro_timing_pos > 0`）或 `0.0`（`micro_timing_pos <= 0`）；若 `micro_bottom_active == True` 且 `desired > current_exposure`，置 `bypass_ramp = True` 跳过 20% 爬坡限制。

## 6. 旗舰双引擎融合（`V5_Blend50_QE`）

`V5_S1` 与 `V5_S4` 每日选出的 30 只证券完全一致，仅暴露度与五份槽位演化状态不同。融合采用虚拟双子账本季度再平衡并输出单一合并目标权重：

1. **虚拟子账本演进**：从策略启动日 `launch_date`（含至少 380 自然日预热）起截至 `T−1`，分别维护 `V5_S1` 与 `V5_S4` 的独立状态机、虚拟净值与日收益率序列 `ret_s1`、`ret_s4`。
2. **季调虚拟权重 `(w_s1, w_s4)`**：
   - 基线目标权重为 `(0.50, 0.50)`。
   - 若 `signal_date < launch_date` 或 `signal_date` 与 `trade_date` 分属不同自然季度（跨季首个交易日）：重置为 `(0.50, 0.50)`。
   - 否则在当前季度内按两路虚拟净值自然漂移得到截至 `T−1` 收盘的权重占比 `(w_s1, w_s4)`（跨季再平衡回测口径计提双边 `0.15%` 划转成本）。
3. **单钱包目标合并**：
   - 用 `T−1` 同一份 Top-30 名单分别推进 `S1` 与 `S4` 槽位得到 `W_s1` 与 `W_s4`。
   - 对并集内每只股票计算：
     ```text
     W_blend[code] = w_s1 * W_s1.get(code, 0.0) + w_s4 * W_s4.get(code, 0.0)
     ```
   - 丢弃 `<= 1e-10` 的极小权重；若浮点舍入导致 `sum(W_blend) > 1.0`，按 `1.0 / sum(W_blend)` 等比缩放。

## 7. 执行口径、交易成本与核验不变量

### 7.1 研究面板（14:55 收盘）与实盘/仿真（09:31 开盘）差异

| 环节 | 14:55 全市场面板回测 | 09:31 模拟/实盘执行与 `replay.py` 整手回放 |
| --- | --- | --- |
| 信号生成时点 | `T−1` 收盘 | `T−1` 收盘（`signal_date < trade_date`） |
| 14:54 逐只止盈 | 启用：非 1/4 月时，昨收结转持仓若当日涨幅 `>= 7%` 且 `high / close - 1 >= 2%` 且非跌停停牌，整只清仓且当日不买回 | **不纳入盘前目标**（盘前目标为纯 T−1 因果权重） |
| 撮合方式 | 以 T 日收盘价先卖后买；支持最小调仓阈值 `0.1%` 权益与停牌/涨跌停不可成交约束 | 09:31 开盘按 100 股整手先卖后买，遵守 T+1 可卖数量与涨跌停约束，未成交挂单于 10:00/13:30 续跑、14:50 撤单 |
| 费用口径 | 佣金万 0.854（每笔最低 5 元）+ 卖方印花税万 5 + 单边滑点千 1 | 佣金万 0.854（同订单累计成交额计增量最低 5 元），实盘以券商实际成交价与税费结算 |

### 7.2 独立实现核验不变量

第三方复现必须通过以下 7 项核验：

1. **零未来泄漏**：对截断日 `D` 之后任意修改行情、市值、资金流、指数与财报，截断日 `<= D` 的每日选股名单、风控状态与净值必须逐位完全不变。
2. **修订报反回填**：对任一修订记录（`ann_date > f_ann_date`），在 `vis_date = max(ann_date, f_ann_date)` 之前绝不可见修订后数值。
3. **中信行业左闭右开**：证券在 `in_date` 当日生效、在 `out_date` 当日失效；冲突或无记录时保持缺失，不借最新行业回填。
4. **金融地产免 FCF**：`{"银行", "非银行金融", "综合金融", "房地产"}` 仅以 `ep` 与 `dv` 两因子合成价值分，其余行业在至少 2 个有效子因子时等权合成。
5. **行业上限与槽位守恒**：V5 单份 30 股中任一非空行业不超过 4 只；任一日 `sum(W_blend) <= 1.0 + 1e-12` 且无负权重。
6. **风控与恐慌优先级**：常规风控取各启用规则最小值；仅当 `regular_pos == 0` 且不在回避月时恐慌层才可触发；常规风控恢复 `> 0` 时恐慌层必须立即交回。
7. **加仓限速与例外**：无 `bypass_ramp` 时 `target_exposure - prev_exposure <= 0.20 + 1e-12`；减仓不受限速约束；空仓（`exposure == 0`）清空全部历史槽位。
