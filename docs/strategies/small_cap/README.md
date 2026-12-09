# Small3 (V03) 全市场小市值策略

本项目已将 `small_cap` 策略从旧版 `small2` 全面升级至 [V03_README.md](V03_README.md) 规定的 **Small3 (V03)** 规格，并保持 Backtrader 策略与全市场面板回测共用同一套权威领域规则（Single Source of Truth）。

完整研发方案、出入核查、数据契约、消融对照与 G0–G4 回测审计见 [RESEARCH_PLAN.md](RESEARCH_PLAN.md)。

引入 `micro_cap_timing_plus` 微盘择时增强的 **Small4 (V04)** 预登记研究、11 组全市场实验、样本外与 2016–2019 熊市压力审计见 [V04_MICRO_TIMING_RESEARCH.md](V04_MICRO_TIMING_RESEARCH.md)。

引入申万宏源（2026-12-02）质量/价值/行业上限/红利防御框架的 **Small5 (V05)** 严格 PIT 实证研究、20 组消融（含证伪项）、干净定型方案（`value_w=+0.25` + 中信一级行业 `15%` 上限）及 G4 `replay.py` 整手审计见 [V05_SHENWAN_ENHANCEMENT_RESEARCH.md](V05_SHENWAN_ENHANCEMENT_RESEARCH.md)。

引入“放量低位”二阶段筛选（30 只留 24 只）的 **Small3.1 (V3.1)** 冻结名单验证、三套执行口径（`T-1->T` 收盘、G4 `replay.py` 09:30 开盘、14:55 同日代理）与 V3 / V4 / V5 联动对比审计见 [V31_VOL_LOW_FILTER_RESEARCH.md](V031_VOL_LOW_FILTER_RESEARCH.md)。

## 核心架构

- **单一权威领域规则 + Backtrader 策略**：[src/strategy/small_cap.py](../../../src/strategy/small_cap.py)
  - `Small3Params` / `small3_v31_params` / `small5_v03_params` / `small5_c2_params` / `Small3RiskInputs` / `Small3ExposureDecision` / `Small3State`
  - 纯领域函数：`score_small3_pool`、`compute_vol_low_score`、`compute_vol_low_score_panel`、`compute_shenwan_value_score`、`apply_shenwan_quality_filter`、`compute_rsrs_slope`、`evaluate_regular_risk`、`is_panic_triggered`、`check_stock_take_profit`、`is_limit_move_price`
  - `SmallCapStrategy`（Backtrader，默认执行 V03 全部规则；支持 `run_backtrader_signals` 与页面回测）
- **V05 严格 PIT 基本面与历史行业矩阵**：[src/utils/small_cap_fundamentals.py](../../../src/utils/small_cap_fundamentals.py)
  - 严格按 `vis_date = max(ann_date, f_ann_date)` 事件回放财报（禁止修订值回填）并复用 `src.utils.industry_history.build_industry_matrix()` 构造左闭右开历史中信一级行业矩阵，加载中证红利全收益 `H00922.CSI`
- **全市场面板数据装配与回测引擎**：[src/utils/small_cap_panel.py](../../../src/utils/small_cap_panel.py)
  - 复用 `data/micro_cap_timing_plus/raw/`（日线、`daily_basic.total_mv`、`stock_st`）与 `reference/`（`stock_basic`、`000852.SH`、`000300.SH`）
  - 通过 DataHub 拉取并原子缓存日经 225 ETF（`513520.SH`，前复权）至 `data/small_cap/reference/etf_513520.SH.duckdb`
- **统一入口与页面适配**：[src/utils/small_cap_backtest.py](../../../src/utils/small_cap_backtest.py)、[examples/small_cap.py](../../../examples/small_cap.py)、[src/frames/strategy_pages.py](../../../src/frames/strategy_pages.py)
- **股票池快照总市值支持**：[src/utils/datahub_universe.py](../../../src/utils/datahub_universe.py)（优先使用 `total_market_cap`，兼容仅含 `float_market_cap` 的历史快照）

## 运行方式

### 1. 全市场 V03 面板回测与消融对照（推荐研究入口）

```bash
uv run python examples/small_cap.py --mode panel --start-date 2019-06-25 --end-date 2026-10-23 --ablation
```

输出目录默认 `examples/small_cap/v03_panel/`，包含 `performance_metrics.csv`、`ablation_metrics.csv`、`daily_returns.csv`、`cumulative_returns.csv`、`drawdowns.csv`、`risk_log.csv`、`rebalance_history.json` 和 `manifest.json`。

### 2. V04 微盘择时增强全市场预登记研究（11 组对照 + Dev/OOS 切分）

```bash
uv run python examples/small_cap.py --mode v4-research --start-date 2019-06-25 --end-date 2026-10-23
```

输出目录默认 `examples/small_cap/v04_panel/`，包含 `comparison_metrics.csv`、`split_metrics.csv`、`yearly_returns.csv`、`daily_returns.csv`、`cumulative_returns.csv` 和 `manifest.json`。

### 3. V05 申万宏源质量/价值/行业上限/红利防御全市场研究（含定型方案）

```bash
uv run python examples/small_cap.py --mode v5-research --start-date 2019-06-25 --end-date 2026-10-23
```

输出目录默认 `examples/small_cap/v05_panel/`，包含 `comparison_metrics.csv`、`split_metrics.csv`、`yearly_returns.csv`、`daily_returns.csv`、`cumulative_returns.csv` 和 `manifest.json`。

### 3.1 V3.1 放量低位二阶段筛选横跨 V3 / V4 / V5 对比研究

```bash
uv run python examples/small_cap.py --mode v31-research --start-date 2019-06-25
```

输出目录默认 `examples/small_cap/v31_panel/`，包含 `frozen_list_diagnostics.csv`、`comparison_metrics.csv`、`split_metrics.csv`、`yearly_returns.csv`、`daily_returns.csv`、`cumulative_returns.csv` 和 `manifest.json`。其他模式也可附加 `--v31` 启用 30->24 放量低位二筛。

### 4. V05_Blend50_QE 模拟盘每日自动化执行（100 万起点）

- 策略注册 ID：`small_cap_v05_blend50`（合并 `50% V05_S1 + 50% V05_S4` 季调目标进入单一公共钱包，避免双账本对敲与小单最低 5 元佣金放大）
- 实现模块：[src/utils/small_cap_live.py](../../../src/utils/small_cap_live.py)、[scripts/small_cap_v05_daily.py](../../../scripts/small_cap_v05_daily.py)、[deploy/systemd/](../../../deploy/systemd/)

```bash
# 盘前数据增量同步与当日目标生成（08:30）
uv run python scripts/small_cap_v05_daily.py prepare --account 99021736 --capital 1000000

# 只读计划预览与建账（绝不下单）
uv run python scripts/small_cap_v05_daily.py plan --account 99021736 --capital 1000000

# 开盘自动执行（09:31，需显式 --enable-orders；10:00/13:30 幂等续跑）
uv run python scripts/small_cap_v05_daily.py execute --account 99021736 --capital 1000000 --enable-orders --seconds 600 --interval 5

# 盘尾撤未成交挂单（14:50）与盘后对账归档（15:10）
uv run python scripts/small_cap_v05_daily.py cleanup --account 99021736 --capital 1000000 --cancel-unfilled --enable-orders --seconds 180
uv run python scripts/small_cap_v05_daily.py reconcile --account 99021736 --capital 1000000
```

在默认日历校验下，计划和执行使用上一交易日信号。执行、盘尾撤单和盘后对账均保留
JSON 报告。退出码 `0` 表示该阶段完成或非交易日跳过，`2` 表示调仓拒绝或终态有未完成
订单，`3` 表示仍有未决结果，`4` 表示账户对账失败。

### 5. Backtrader 冒烟/自定义标的回测

```bash
uv run python examples/small_cap.py --mode backtrader
```

### 6. 单元测试与架构检查

```bash
uv run python -m pytest -q tests/small_cap_test.py tests/small_cap_live_test.py tests/architecture_test.py
```

## 重要限制与口径说明

- **无前视保证**：所有选股池过滤、总市值排序、四因子打分、五道常规风控与恐慌层仅读取 `T-1` 及更早收盘数据；账户峰值仅在 `15:01` 收盘后更新。
- **日频近似**：`14:54` 逐只止盈与 `14:55` 调仓在日频面板中以当日 `high`/`close`/`pct_chg` 代理，不代表真实盘口排队或逐笔冲击；当日停牌与涨跌停不可买/不可卖约束默认开启。
- **数据覆盖**：本地全市场日线/指数共同截止日为 `2026-10-23`（较 `V03_README.md` 的 `2026-11-17` 少 17 个交易日）。
- **风险与实盘边界**：策略仅用于回测与目标生成研究，不自动发送实盘委托；恐慌层样本极少（6.5 年仅 1 次事件、3 个生效交易日），且 2026 年截至 10-23 收益为负，须谨慎对待统计外推。
