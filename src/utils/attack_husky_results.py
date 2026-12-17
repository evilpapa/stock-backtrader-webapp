"""读取 data/attack_husky 下的各版本研究归档，不触发回测或数据同步。"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from src.strategy_evaluation import drawdown_from_nav, evaluate_returns

DEFAULT_OUTPUT_DIR = Path("data") / "attack_husky"
PERIODS_PER_YEAR = 242
INITIAL_CAPITAL = 1_000_000.0
BENCHMARK_NAME = "中证500"
R1_BENCHMARK_NAME = "半仓中证500"

ATTACK_HUSKY_VIEWS: dict[str, dict[str, Any]] = {
	"跨版本对比": {
		"key": "overview",
		"version": "R1–R21",
		"preferred": ("R17-21 纯卖出模型基准 (K5_ml_exit)",),
		"benchmarks": ("R8-11 修正前五·逆波动", BENCHMARK_NAME),
		"rerun_hint": "docs/strategies/attack_husky/ROUND17_RESULTS.md",
		"description": (
			"- **策略定位**：沪深 A 股活跃股集合竞价隔日反抽与 T+1 逐分钟卖出研究，统一 2021-01-04 至 2026-11-30（1,431 个交易日）100 万元跨年连续复投，按 242 日复利年化。\n"
			"- **版本演进**：从 R2-3 量价混合（47.70% 年化）→ R4-7 逐分钟规则止盈（67.54%）→ R8-11 竞价漂移预测限价与逆波动配权（81.38%）→ R12-16 路径与深低开严格替补（85.51%）→ R17-21 因果卖出模型与深低开甜区融合（92.31%–94.91%）。\n"
			"- **当前正式研究基准**：`K5_ml_exit`（固定原前五买单，仅替换卖出侧为严格因果 10:00 扩张 LightGBM 卖出模型 + 涨停锁仓/连板续持），在正常、提前 3 秒、四项联合压力与去尾重放四套情景下配对检验均显著（`t > 2.3`）。\n"
			"- **重要风险披露**：2021–2026 历史区间已历经多轮探索；全部 R17-21 新方案在独立 2026 年（1–11 月）跑输上轮基准（+52.80%）；当前处于研究/影子验证阶段，尚未实盘。"
		),
	},
	"R17-21 卖出融合": {
		"key": "r17_combine",
		"version": "R17–R21",
		"preferred": ("K5_ml_exit", "K5_deep_sw20", "K5_deep_pay20"),
		"benchmarks": ("E0_base_take", BENCHMARK_NAME),
		"rerun_hint": "uv run --no-sync --with lightgbm==4.6.0 python -m scripts.attack_husky_r17_audit",
		"description": (
			"- **R17–R18 卖出升级**：修正 10:00 分流符号，引入因果 T+1 涨停锁仓/炸板即卖、T+2 连板续锁至 T+3，并以 10:00 扩张 LightGBM 连续预测午后相对上午卖价差（`ml_sell_t2late`），全段 5 年样本外秩 IC 均为正（均值 +0.0795）。\n"
			"- **R19–R20 深低开独立模型与甜区限价**：取消训练截断，在 `gap < -3%` 独立子池训练 7 头 LightGBM 模型，配 `ind20`（`indicative × 1.020`）限价自动拒接跳涨透支单。\n"
			"- **R21 锁定六方案**：`K5_ml_exit` 为新研究基准（92.31% / -23.83% / 47.79x）；`K5_deep_sw20` 收益最高（94.91% / 51.75x）；`K5_ens20_pos345` 回撤最低（-16.74% / 卡玛 5.36），但对提前 3 秒更敏感。"
		),
	},
	"R12-16 路径替补": {
		"key": "r12_path",
		"version": "R12–R16",
		"preferred": ("strict", "base", "strict_q80"),
		"benchmarks": ("base", BENCHMARK_NAME),
		"rerun_hint": "uv run --no-sync --with lightgbm==4.6.0 python -m scripts.attack_husky_path_review",
		"description": (
			"- **R12 竞价路径特征**：聚合 09:20:00–09:24:51 有效快照构造 16 项路径特征（总计 97 项），滚动训练相对次日回款、隔夜跌幅 >2% 风险分类与深低开漂移 80% 分位模型。\n"
			"- **R13 深低开替补**：严格替补要求买压为正、尾段回升且预测回款领先原第五名超 0.5pp，全段年化 85.51%（开发段 99.19%），但配对日收益差未通过 `t > 2` 门槛。\n"
			"- **R14–R16 隔夜防守与回撤归因**：隔夜风险过滤与弱市减半未能改善收益回撤比，最终保留原前五逆波动（`base`）为基准。"
		),
	},
	"R8-11 漂移限价": {
		"key": "r8_retention",
		"version": "R8–R11",
		"preferred": ("adjusted_fixed_vol", "adjusted_three", "price15"),
		"benchmarks": ("anchor", BENCHMARK_NAME),
		"rerun_hint": "uv run --no-sync --with lightgbm==4.6.0 python -m scripts.attack_husky_retention_review",
		"description": (
			"- **R8 竞价成交价预测**：81 项特征 5 年滚动训练 5 个 LightGBM 模型，预测 09:25 竞价漂移、流动性、当日收盘、次日开盘与隔夜下行。\n"
			"- **R9–R11 限价与逆波动配权**：以预测价 +1.5% 为限价自动过滤跳涨负 EV 单；主排序融合 75% 双快照量价分与 25% 日间扣漂移分，按 20 日波动率倒数分配前五预算（单票上限 34%），全段年化 81.38%、回撤 -26.01%、夏普 2.29。\n"
			"- **高收益对照**：修正前三等权（`adjusted_three`）开发段年化 103.77%，全段 87.70% / 回撤 -31.77%。"
		),
	},
	"R4-7 修复卖出": {
		"key": "r4_repair",
		"version": "R4–R7",
		"preferred": ("blend5_take", "blend5_buffer", "blend5_learned"),
		"benchmarks": ("blend5_old", BENCHMARK_NAME),
		"rerun_hint": "uv run --no-sync --with lightgbm==4.6.0 python -m scripts.attack_husky_repair_review",
		"description": (
			"- **R4 末三秒轨迹**：在原 67 特征基础上新增 14 项 54s→57s 修复特征，证实深低开在 09:24:57 至 09:25 开盘前已消耗约一半反弹空间。\n"
			"- **R5–R6 逐分钟容量模拟**：引入 229 分钟/日真实分钟网格与单分钟 1% 成交量约束，检验 7 种次日卖法；10:00 规则分流 + 9%/18% 止盈在混合前五上取得 67.54% 年化（回撤 -43.16%）。\n"
			"- **R7 10 点卖出模型**：用前半小时 22 项量价特征训练 LightGBM 预测午后相对上午价差，混合前五年化 63.87%，与规则分流相比日收益差不显著。"
		),
	},
	"R2-3 量价混合": {
		"key": "r2_volume",
		"version": "R2–R3",
		"preferred": ("consensus_blend", "volume_annual"),
		"benchmarks": ("volume_annual", BENCHMARK_NAME),
		"rerun_hint": "uv run --no-sync --with lightgbm==4.6.0 python -m scripts.attack_husky_volume_review",
		"description": (
			"- **R2 扩展池与量价排序**：补入高换手活跃回调池，67 项量价/资金流特征按截面超额净收益 5 年滚动训练（年更 `volume_annual` 年化 48.04%，期末 10.18x）。\n"
			"- **R3 双快照混合**：要求 09:24:54 与 09:24:57 双时点均有效且 57 秒涨跌幅在 ±3% 内，融合模型均分与规则量价分（`consensus_blend` 年化 47.70%，夏普 1.47，期末 10.04x）。\n"
			"- **12 月留出**：2026-12-01 至 12-16 独立起资 100 万，两版均跑输中证 500，详见明细中的 12 月留出表。"
		),
	},
	"R1 首轮复现": {
		"key": "r1_baseline",
		"version": "R1",
		"preferred": ("union_fast", "union_depth", "union_daily"),
		"benchmarks": ("union_daily", R1_BENCHMARK_NAME),
		"rerun_hint": "uv run --no-sync --with lightgbm==4.6.0 python -m scripts.research_attack_husky audit",
		"description": (
			"- **口径说明**：R1 首轮复现为**每年独立 100 万元空仓起资**（非跨年连续复投），主图展示 2026-01-05 至 2026-11-30 检验期（219 交易日）；2025 验证期与 2021–2026 逐年压力复核请查看下方明细标签页。\n"
			"- **核心结论**：按 2025 年验证结果正式预选的日线模型 `union_daily` 在 2026 年亏 8.64%（最大回撤 -24.11%）；加入盘口资金流与动态退出的事后候选 `union_fast` 同期收益 +7.96%（回撤 -7.27%）。"
		),
	},
}

_R17_SPECS = (
	("K5_ml_exit", "r17_combine/K5_ml_exit/base_nav.csv", "r17_combine/K5_ml_exit/trades.csv", "新正式研究基准：原前五买单 + 10:00 扩张 LightGBM 卖出与涨停锁仓连板续持"),
	("K5_deep_sw20", "r17_combine/K5_deep_sw20/base_nav.csv", "r17_combine/K5_deep_sw20/trades.csv", "全段收益最高：独立深低开甜区集成 + ind20 限价 + ml_sell_t2late"),
	("K5_deep_pay20", "r17_combine/K5_deep_pay20/base_nav.csv", "r17_combine/K5_deep_pay20/trades.csv", "DEV 胜出：确认深低开 + ind20 限价 + ml_sell_t2late"),
	("K5_deep_ens20", "r17_combine/K5_deep_ens20/base_nav.csv", "r17_combine/K5_deep_ens20/trades.csv", "低回撤独立深低开集成 + ind20 限价 + ml_sell_t2late"),
	("K5_ens20_pos345", "r17_combine/K5_ens20_pos345/base_nav.csv", "r17_combine/K5_ens20_pos345/trades.csv", "低回撤均衡版：3–5 位收紧 +1.0% 限价 + 深低开集成"),
	("E0_base_take", "r17_combine/E0_base_take/base_nav.csv", "r17_combine/E0_base_take/trades.csv", "上轮正式基准：R11 修正前五逆波动 + 旧 10 点规则分流止盈"),
)

_R12_SPECS = (
	("strict", "path/strict/base_nav.csv", "path/strict/trades.csv", "严格深低开替补：买压正 + 尾段回升 + 回款领先第五名超 0.5pp"),
	("strict_q80", "path/strict_q80/base_nav.csv", "path/strict_q80/trades.csv", "严格深低开替补 + 80% 条件分位报价"),
	("base", "path/base/base_nav.csv", "path/base/trades.csv", "上轮研究基准：R11 修正前五逆波动"),
	("replace", "path/replace/base_nav.csv", "path/replace/trades.csv", "宽松深低开替补：预测回款高于第五名即替换"),
	("weak", "path/weak/base_nav.csv", "path/weak/trades.csv", "弱市盘前预算减半"),
	("loss_weak", "path/loss_weak/base_nav.csv", "path/loss_weak/trades.csv", "隔夜风险加权 + 弱市减半"),
	("filter", "path/filter/base_nav.csv", "path/filter/trades.csv", "前二十剔除隔夜风险最高五分之一后递补"),
)

_R8_SPECS = (
	("adjusted_fixed_vol", "retention/pricing/adjusted_fixed_vol/base_nav.csv", "retention/pricing/adjusted_fixed_vol/trades.csv", "retention/pricing/adjusted_fixed_vol/results.csv", "base", "R11 主候选：修正前五 + 预测价+1.5% 限价 + 逆波动预算"),
	("adjusted_three", "retention/pricing/adjusted_three/base_nav.csv", "retention/pricing/adjusted_three/trades.csv", "retention/pricing/adjusted_three/results.csv", "base", "R11 集中对照：修正前三等权 + 预测价+1.5% 限价"),
	("equal_control", "retention/pricing/adjusted_fixed_vol/equal_control_nav.csv", None, "retention/pricing/adjusted_fixed_vol/results.csv", "equal_control", "R11 修正前五等权对照"),
	("price15", "retention/pricing/price15/base_nav.csv", "retention/pricing/price15/trades.csv", "retention/pricing/price15/results.csv", "base", "原排序前五 + 预测价+1.5% 限价"),
	("price05", "retention/pricing/price05/base_nav.csv", "retention/pricing/price05/trades.csv", "retention/pricing/price05/results.csv", "base", "原排序前五 + 预测价+0.5% 紧限价"),
	("frozen", "retention/continuous/frozen_nav.csv", "retention/continuous/trades.csv", "retention/continuous/results.csv", "frozen", "R10 冻结方案：深低开一席 + 逆波动分配"),
	("anchor", "retention/continuous/anchor_nav.csv", None, "retention/continuous/results.csv", "anchor", "上轮基线：双快照混合前五宽限价 + 10 点规则止盈"),
	("pred_night", "retention/continuous/pred_night_nav.csv", None, "retention/continuous/results.csv", "pred_night", "隔夜预测 25% 加权对照（证伪：日间收益大幅折损）"),
)

_R4_SPECS = (
	("blend5_take", "repair/ten/continuous/blend5/take_nav.csv", "repair/ten/continuous/blend5/take_trades.csv", "repair/ten/continuous/blend5/stress.csv", ("case", "take"), "双快照混合前五 + 10 点规则分流与 9%/18% 止盈"),
	("blend5_buffer", "repair/ten/continuous/blend5/buffer_nav.csv", None, "repair/ten/continuous/blend5/stress.csv", ("case", "buffer"), "混合前五 + 规则止盈及 14:40 尾盘缓冲"),
	("blend5_learned", "repair/ten/continuous/blend5/learned_nav.csv", "repair/ten/continuous/blend5/learned_trades.csv", "repair/ten/continuous/blend5/stress.csv", ("case", "learned"), "混合前五 + 10 点 LightGBM 卖出模型及止盈缓冲"),
	("blend5_old", "repair/main/blend5/old_nav.csv", None, "repair/main/stress.csv", ("scenario", "old"), "混合前五 + 上轮两段 VWAP 成交代理对照"),
	("blend10_take", "repair/controls/blend/take_nav.csv", "repair/controls/blend/trades.csv", "repair/controls/stress.csv", ("variant_scenario", ("blend", "take")), "混合前十 + 10 点规则分流与止盈"),
	("deep_take", "repair/ten/continuous/deep_model/take_nav.csv", "repair/ten/continuous/deep_model/take_trades.csv", "repair/ten/continuous/deep_model/stress.csv", ("case", "take"), "深低开增强模型 + 10 点规则分流与止盈"),
	("deep_learned", "repair/ten/continuous/deep_model/learned_nav.csv", "repair/ten/continuous/deep_model/learned_trades.csv", "repair/ten/continuous/deep_model/stress.csv", ("case", "learned"), "深低开增强模型 + 10 点卖出模型与止盈"),
)

_R2_SPECS = (
	("consensus_blend", "volume/consensus/ledger.csv", "volume/consensus/trades.csv", "volume/consensus/stress.csv", "双快照混合前十：09:24:54/57 双有效 + 原三池 ±3% + 模型与规则等权"),
	("volume_annual", "volume/ledger.csv", "volume/trades.csv", "volume/stress.csv", "年更量价前十：扩展回调池 67 特征 LightGBM 年度滚动回归"),
)

_R1_LABELS = {
	"union_fast": "R1 事后候选：三池并集 + 盘口资金流 + 动态退出",
	"union_depth": "R1 三池并集 + 日线/竞价/盘口资金流模型",
	"union_blend": "R1 三池并集双因子排序",
	"union_daily": "R1 正式预选：三池并集日线模型（2025 选优）",
	"union_quotes": "R1 三池并集 + 日线与竞价价量模型",
	"u1_blend": "R1 回调池 U1 双因子排序",
	"union_random": "R1 三池并集竞价过滤后随机十只（种子 42）",
	"active": "R1 活跃池随机对照",
}

_MILESTONE_SPECS = (
	("R2-3 年更量价", "R2-3", "volume/ledger.csv", "volume/trades.csv", "volume/stress.csv", ("period_scenario", ("continuous", "main")), "扩展池 67 特征年度滚动量价模型，每日最多 10 只"),
	("R2-3 双快照混合", "R2-3", "volume/consensus/ledger.csv", "volume/consensus/trades.csv", "volume/consensus/stress.csv", ("year_variant_scenario", ("continuous", "blend", "main")), "双时点（54s/57s）有效混合前十，原三池 ±3%"),
	("R4-7 混合前五·规则止盈", "R4-7", "repair/ten/continuous/blend5/take_nav.csv", "repair/ten/continuous/blend5/take_trades.csv", "repair/ten/continuous/blend5/stress.csv", ("case", "take"), "双快照混合前五 + 逐分钟 1% 容量模拟 + 10 点规则分流止盈"),
	("R8-11 修正前五·逆波动", "R8-11", "retention/pricing/adjusted_fixed_vol/base_nav.csv", "retention/pricing/adjusted_fixed_vol/trades.csv", "retention/pricing/adjusted_fixed_vol/results.csv", ("scenario", "base"), "竞价漂移预测 + 预测价+1.5% 限价 + 逆波动预算分配（上轮基准 E0）"),
	("R8-11 修正前三·等权", "R8-11", "retention/pricing/adjusted_three/base_nav.csv", "retention/pricing/adjusted_three/trades.csv", "retention/pricing/adjusted_three/results.csv", ("scenario", "base"), "修正排序前三等权集中版（开发段年化 103.77%）"),
	("R12-16 严格深低开替补", "R12-16", "path/strict/base_nav.csv", "path/strict/trades.csv", "path/strict/results.csv", ("scenario", "base"), "97 特征竞价路径模型，严格深低开替补第五名"),
	("R17-21 纯卖出模型基准 (K5_ml_exit)", "R17-21", "r17_combine/K5_ml_exit/base_nav.csv", "r17_combine/K5_ml_exit/trades.csv", "r17_combine/K5_ml_exit/results.csv", ("scenario", "base"), "新正式研究基准：原前五买单 + 10:00 扩张 LightGBM 卖出与涨停锁仓连板续持"),
	("R17-21 深低开甜区融合 (K5_deep_sw20)", "R17-21", "r17_combine/K5_deep_sw20/base_nav.csv", "r17_combine/K5_deep_sw20/trades.csv", "r17_combine/K5_deep_sw20/results.csv", ("scenario", "base"), "全段年化最高：独立深低开甜区集成 + ind20 限价 + 因果卖出模型"),
	("R17-21 低回撤均衡 (K5_ens20_pos345)", "R17-21", "r17_combine/K5_ens20_pos345/base_nav.csv", "r17_combine/K5_ens20_pos345/trades.csv", "r17_combine/K5_ens20_pos345/results.csv", ("scenario", "base"), "低回撤均衡版：3–5 位收紧 +1.0% 限价，全段最大回撤压至 -16.74%"),
)

_SCENARIO_LABELS = {
	"base": "正常基准 (base)",
	"main": "正常基准 (main)",
	"take": "正常基准 (take)",
	"early": "提前 3 秒 (54s)",
	"earlier": "提前 3 秒 (54s)",
	"impact10": "买入冲击 +10bp",
	"cost30": "卖出滑点 30bp",
	"cap05": "竞价容量 5%",
	"combined": "四项联合压力",
	"take_stress": "四项联合压力",
	"capital5m": "初始资金 500 万",
	"residual": "余单延迟撤销",
	"trim": "去最高 1% 盈利重放",
	"take_trim": "去最高 1% 盈利重放",
	"undisclosed": "去全部披露日重放",
	"2026": "2026 独立 100 万",
	"undisclosed_2026": "2026 去披露日独立 100 万",
	"2026dec": "2026-12 留出 (12日)",
}


@dataclass(frozen=True)
class AttackHuskyPanelFrames:
	version: str
	metrics: pd.DataFrame
	returns: pd.DataFrame
	cumulative: pd.DataFrame
	drawdown: pd.DataFrame
	details: dict[str, pd.DataFrame]
	accounts: dict[str, pd.DataFrame]
	trade_paths: dict[str, Path]
	metadata: dict[str, Any]


def _read_csv(path: Path) -> pd.DataFrame:
	return pd.read_csv(path, encoding="utf-8-sig") if path.is_file() else pd.DataFrame()


def _nav_returns(nav: pd.Series, initial_nav: float = 1.0) -> pd.Series:
	values = pd.to_numeric(nav, errors="coerce")
	if values.empty:
		return pd.Series(dtype=float)
	shifted = values.shift(1).fillna(initial_nav)
	return values / shifted - 1.0


def _read_ledger_nav(path: Path) -> tuple[pd.Series, pd.Series | None, pd.DataFrame]:
	frame = _read_csv(path)
	if frame.empty or "date" not in frame or "nav" not in frame:
		raise ValueError(f"{path} 缺少 date 或 nav 列")
	dates = pd.to_datetime(frame["date"], errors="coerce").dt.strftime("%Y-%m-%d")
	if dates.isna().any() or dates.duplicated().any():
		raise ValueError(f"{path} 存在无效或重复日期")
	raw_nav = pd.to_numeric(frame["nav"], errors="coerce")
	if raw_nav.isna().any() or (raw_nav <= 0).any():
		raise ValueError(f"{path} 存在非正或缺失净值")
	norm_nav = pd.Series(raw_nav.to_numpy(dtype=float) / INITIAL_CAPITAL, index=dates)
	bench = None
	if "benchmark" in frame:
		raw_bench = pd.to_numeric(frame["benchmark"], errors="coerce")
		if raw_bench.notna().all() and (raw_bench > 0).all():
			bench = pd.Series(raw_bench.to_numpy(dtype=float), index=dates)
	account = pd.DataFrame({"Date": dates, "组合总市值": raw_nav.to_numpy(dtype=float)})
	if "cash" in frame:
		account["现金"] = pd.to_numeric(frame["cash"], errors="coerce").to_numpy(dtype=float)
	return norm_nav, bench, account


def _match_stat_row(frame: pd.DataFrame, matcher: tuple[str, Any]) -> dict[str, Any]:
	if frame.empty:
		return {}
	kind, target = matcher
	if kind == "scenario" and "scenario" in frame:
		matched = frame.loc[frame["scenario"].astype(str) == str(target)]
	elif kind == "case" and "case" in frame:
		matched = frame.loc[frame["case"].astype(str) == str(target)]
	elif kind == "variant_scenario" and {"variant", "scenario"} <= set(frame):
		v, s = target
		matched = frame.loc[(frame["variant"].astype(str) == str(v)) & (frame["scenario"].astype(str) == str(s))]
	elif kind == "period_scenario" and {"period", "scenario"} <= set(frame):
		p, s = target
		matched = frame.loc[(frame["period"].astype(str) == str(p)) & (frame["scenario"].astype(str) == str(s))]
	elif kind == "year_variant_scenario" and {"year", "variant", "scenario"} <= set(frame):
		y, v, s = target
		matched = frame.loc[
			(frame["year"].astype(str) == str(y))
			& (frame["variant"].astype(str) == str(v))
			& (frame["scenario"].astype(str) == str(s))
		]
	else:
		return {}
	return matched.iloc[0].to_dict() if not matched.empty else {}


def _build_metric_row(
	name: str,
	version_label: str,
	nav: pd.Series,
	stat: dict[str, Any],
	description: str,
) -> dict[str, Any]:
	rets = _nav_returns(nav, initial_nav=1.0)
	ev = evaluate_returns(rets.to_numpy(dtype=float), periods_per_year=PERIODS_PER_YEAR)
	m = ev.metrics
	s = ev.scoring

	def _opt_float(key: str) -> float | None:
		val = stat.get(key)
		if val is None or pd.isna(val):
			return None
		return float(val)

	def _opt_int(key: str) -> int | None:
		val = stat.get(key)
		if val is None or pd.isna(val):
			return None
		return int(round(float(val)))

	total_ret = m["total_return"]
	return {
		"策略": name,
		"版本": version_label,
		"累计收益率": total_ret,
		"期末净值": (1.0 + total_ret) if total_ret is not None else None,
		"年化收益率": m["annual_return"],
		"最大回撤": m["max_drawdown"],
		"年化波动率": m["annual_volatility"],
		"夏普比率": m["sharpe"],
		"卡尔马比率": m["calmar"],
		"已平仓胜率": _opt_float("wins"),
		"平均收盘仓位": _opt_float("exposure"),
		"年化Alpha": _opt_float("alpha"),
		"日均超额": _opt_float("excess"),
		"成交笔数": _opt_int("filled"),
		"入选次数": _opt_int("orders"),
		"score": s["score"],
		"score_grade": s["score_grade"],
		"return_points": s["return_points"],
		"drawdown_points": s["drawdown_points"],
		"sharpe_points": s["sharpe_points"],
		"score_version": s["score_version"],
		"score_note": s["score_note"],
		"说明": description,
	}


def _yearly_table_from_returns(returns_df: pd.DataFrame) -> pd.DataFrame:
	if returns_df.empty or "Date" not in returns_df:
		return pd.DataFrame()
	work = returns_df.copy()
	work["年份"] = pd.to_datetime(work["Date"], errors="coerce").dt.year
	value_cols = [c for c in returns_df.columns if c != "Date"]
	rows = []
	for year, group in work.groupby("年份", sort=True):
		if pd.isna(year):
			continue
		entry: dict[str, Any] = {"年份": int(year)}
		for col in value_cols:
			series = pd.to_numeric(group[col], errors="coerce").dropna()
			entry[col] = float((1.0 + series).prod() - 1.0) if not series.empty else None
		rows.append(entry)
	return pd.DataFrame(rows)


def _assemble_continuous_frames(
	version_label: str,
	entries: list[tuple[str, str, pd.Series, dict[str, Any], str, pd.DataFrame, Path | None]],
	benchmark_series: pd.Series | None,
	benchmark_name: str,
	details: dict[str, pd.DataFrame],
	metadata: dict[str, Any],
) -> AttackHuskyPanelFrames | None:
	if not entries:
		return None
	common_dates = entries[0][2].index
	for _, _, nav, _, _, _, _ in entries[1:]:
		common_dates = common_dates.intersection(nav.index, sort=False)
	if common_dates.empty:
		raise ValueError(f"{version_label} 缺少共同交易日")

	metric_rows = []
	cum_cols: dict[str, Any] = {"Date": list(common_dates)}
	ret_cols: dict[str, Any] = {"Date": list(common_dates)}
	dd_cols: dict[str, Any] = {"Date": list(common_dates)}
	accounts: dict[str, pd.DataFrame] = {}
	trade_paths: dict[str, Path] = {}

	for name, row_version, nav, stat, desc, account, trade_path in entries:
		aligned = nav.reindex(common_dates)
		rets = _nav_returns(aligned, initial_nav=1.0)
		dd = drawdown_from_nav(aligned, initial_peak=1.0)
		metric_rows.append(_build_metric_row(name, row_version, aligned, stat, desc))
		cum_cols[name] = aligned.to_numpy(dtype=float)
		ret_cols[name] = rets.to_numpy(dtype=float)
		dd_cols[name] = dd.to_numpy(dtype=float)
		accounts[name] = account
		if trade_path is not None and trade_path.is_file():
			trade_paths[name] = trade_path

	if benchmark_series is not None:
		b_aligned = benchmark_series.reindex(common_dates)
		if b_aligned.notna().all():
			cum_cols[benchmark_name] = b_aligned.to_numpy(dtype=float)
			ret_cols[benchmark_name] = _nav_returns(b_aligned, initial_nav=1.0).to_numpy(dtype=float)
			dd_cols[benchmark_name] = drawdown_from_nav(b_aligned, initial_peak=1.0).to_numpy(dtype=float)

	metrics = pd.DataFrame(metric_rows)
	cumulative = pd.DataFrame(cum_cols)
	returns = pd.DataFrame(ret_cols)
	drawdown = pd.DataFrame(dd_cols)

	full_details = {"yearly": _yearly_table_from_returns(returns), **details}
	return AttackHuskyPanelFrames(
		version=version_label,
		metrics=metrics,
		returns=returns,
		cumulative=cumulative,
		drawdown=drawdown,
		details=full_details,
		accounts=accounts,
		trade_paths=trade_paths,
		metadata=metadata,
	)


def _format_stress_table(frame: pd.DataFrame) -> pd.DataFrame:
	if frame.empty:
		return frame
	out = frame.copy()
	for col in ("scenario", "case"):
		if col in out:
			out[col] = out[col].astype(str).map(lambda x: _SCENARIO_LABELS.get(x, x))
	return out


def _load_overview(root: Path) -> AttackHuskyPanelFrames | None:
	entries = []
	benchmark_series = None
	stress_rows = []
	for name, stage, nav_rel, trade_rel, stat_rel, matcher, desc in _MILESTONE_SPECS:
		nav_path = root / nav_rel
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat_df = _read_csv(root / stat_rel)
		stat = _match_stat_row(stat_df, matcher)
		trade_path = (root / trade_rel) if trade_rel else None
		entries.append((name, stage, nav, stat, desc, account, trade_path))
		if not stat_df.empty:
			sub = stat_df.copy()
			if "period" in sub:
				sub = sub.loc[sub["period"].astype(str) == "continuous"]
			if "year" in sub:
				sub = sub.loc[sub["year"].astype(str) == "continuous"]
			scen_col = "scenario" if "scenario" in sub else ("case" if "case" in sub else None)
			if scen_col is not None:
				keep = {"base", "main", "take", "early", "earlier", "impact10", "cost30", "cap05", "combined", "take_stress", "capital5m", "residual", "trim", "take_trim", "undisclosed", "2026", "2026dec"}
				sub = sub.loc[sub[scen_col].astype(str).isin(keep)].copy()
				if not sub.empty:
					sub.insert(0, "策略", name)
					sub.insert(1, "情景", sub[scen_col].astype(str).map(lambda x: _SCENARIO_LABELS.get(x, x)))
					cols = [c for c in ("策略", "情景", "annual", "net", "drawdown", "sharpe", "wins", "exposure", "filled") if c in sub]
					stress_rows.append(sub[cols])

	details: dict[str, pd.DataFrame] = {}
	if stress_rows:
		details["stress"] = pd.concat(stress_rows, ignore_index=True)
	r1_stress = _read_csv(root / "candidate" / "stress.csv")
	if not r1_stress.empty and "scenario" in r1_stress:
		details["r1_reference"] = r1_stress.loc[r1_stress["scenario"].astype(str) == "base"].copy()
	details["paired"] = _read_csv(root / "r17_combine" / "paired.csv")
	details["drawdown_attr"] = _read_csv(root / "r17_combine" / "drawdowns.csv")
	return _assemble_continuous_frames(
		"R1–R21",
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{
			"root": str(root),
			"initial_cash": INITIAL_CAPITAL,
			"periods_per_year": PERIODS_PER_YEAR,
			"note": "同时间轴连续复投里程碑横比（2021–2026-11）；R1 为每年独立起资，单列于 R1 独立年起资明细。",
		},
	)


def _load_r17_combine(root: Path) -> AttackHuskyPanelFrames | None:
	comp = _read_csv(root / "r17_combine" / "comparison.csv")
	entries = []
	benchmark_series = None
	for name, nav_rel, trade_rel, desc in _R17_SPECS:
		nav_path = root / nav_rel
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat = _match_stat_row(comp, ("variant_scenario", (name, "base")))
		if not stat:
			stat = _match_stat_row(_read_csv(nav_path.parent / "results.csv"), ("scenario", "base"))
		entries.append((name, "R17-21", nav, stat, desc, account, root / trade_rel))

	examples_frames = [
		df for df in (_read_csv(root / "deep" / "examples_2026.csv"), _read_csv(root / "deep" / "examples_2026dec.csv"))
		if not df.empty
	]
	details = {
		"stress": _format_stress_table(comp),
		"paired": _read_csv(root / "r17_combine" / "paired.csv"),
		"drawdown_attr": _read_csv(root / "r17_combine" / "drawdowns.csv"),
		"exit_ablation": _read_csv(root / "exit" / "full_exits.csv"),
		"r21_full": _read_csv(root / "r17_combine" / "r21_full.csv"),
		"examples": pd.concat(examples_frames, ignore_index=True) if examples_frames else pd.DataFrame(),
	}
	return _assemble_continuous_frames(
		"R17–R21",
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{"root": str(root / "r17_combine"), "initial_cash": INITIAL_CAPITAL, "periods_per_year": PERIODS_PER_YEAR},
	)


def _load_r12_path(root: Path) -> AttackHuskyPanelFrames | None:
	comp = _read_csv(root / "path" / "comparison.csv")
	entries = []
	benchmark_series = None
	for name, nav_rel, trade_rel, desc in _R12_SPECS:
		nav_path = root / nav_rel
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat = _match_stat_row(comp, ("variant_scenario", (name, "base")))
		if not stat:
			stat = _match_stat_row(_read_csv(nav_path.parent / "results.csv"), ("scenario", "base"))
		entries.append((name, "R12-16", nav, stat, desc, account, root / trade_rel))

	details = {
		"stress": _format_stress_table(comp),
		"paired": _read_csv(root / "path" / "paired.csv"),
		"drawdown_attr": _read_csv(root / "path" / "drawdowns.csv"),
		"development": _read_csv(root / "path" / "development.csv"),
		"guard": _read_csv(root / "path" / "guard.csv"),
		"quality": _read_csv(root / "path" / "quality.csv"),
		"examples": _read_csv(root / "path" / "examples.csv"),
	}
	return _assemble_continuous_frames(
		"R12–R16",
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{"root": str(root / "path"), "initial_cash": INITIAL_CAPITAL, "periods_per_year": PERIODS_PER_YEAR},
	)


def _load_r8_retention(root: Path) -> AttackHuskyPanelFrames | None:
	entries = []
	benchmark_series = None
	stress_parts = []
	seen_stat_files: set[Path] = set()
	for name, nav_rel, trade_rel, stat_rel, scen, desc in _R8_SPECS:
		nav_path = root / nav_rel
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat_path = root / stat_rel
		stat_df = _read_csv(stat_path)
		stat = _match_stat_row(stat_df, ("scenario", scen))
		entries.append((name, "R8-11", nav, stat, desc, account, (root / trade_rel) if trade_rel else None))
		if stat_path not in seen_stat_files and not stat_df.empty and stat_path.parent.parent.name == "pricing":
			seen_stat_files.add(stat_path)
			part = stat_df.copy()
			part.insert(0, "variant", stat_path.parent.name)
			stress_parts.append(part)

	details = {
		"stress": _format_stress_table(pd.concat(stress_parts, ignore_index=True)) if stress_parts else pd.DataFrame(),
		"limit_attr": _read_csv(root / "retention" / "limit_attribution.csv"),
		"paired": _read_csv(root / "retention" / "paired.csv").rename(columns={"Unnamed: 0": "对照"}),
		"entry_eval": _read_csv(root / "retention" / "entry.csv"),
		"alloc_eval": _read_csv(root / "retention" / "allocation.csv"),
		"pricing_sel": _read_csv(root / "retention" / "pricing" / "selection.csv"),
		"examples": _read_csv(root / "retention" / "examples.csv"),
	}
	return _assemble_continuous_frames(
		"R8–R11",
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{"root": str(root / "retention"), "initial_cash": INITIAL_CAPITAL, "periods_per_year": PERIODS_PER_YEAR},
	)


def _load_r4_repair(root: Path) -> AttackHuskyPanelFrames | None:
	entries = []
	benchmark_series = None
	for name, nav_rel, trade_rel, stat_rel, matcher, desc in _R4_SPECS:
		nav_path = root / nav_rel
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat = _match_stat_row(_read_csv(root / stat_rel), matcher)
		entries.append((name, "R4-7", nav, stat, desc, account, (root / trade_rel) if trade_rel else None))

	stress_parts = [
		df for df in (
			_read_csv(root / "repair" / "ten" / "continuous" / "blend5" / "stress.csv"),
			_read_csv(root / "repair" / "ten" / "continuous" / "deep_model" / "stress.csv"),
		)
		if not df.empty
	]
	details = {
		"stress": _format_stress_table(pd.concat(stress_parts, ignore_index=True)) if stress_parts else pd.DataFrame(),
		"exit_methods": _read_csv(root / "repair" / "main" / "stress.csv"),
		"exit_ranking": _read_csv(root / "repair" / "exit_ranking.csv"),
		"entry_scores": _read_csv(root / "repair" / "scores.csv"),
		"gaps": _read_csv(root / "repair" / "gaps.csv"),
		"paired": _read_csv(root / "repair" / "differences.csv").rename(columns={"Unnamed: 0": "对照"}),
		"december": _read_csv(root / "repair" / "december" / "stress.csv"),
	}
	return _assemble_continuous_frames(
		"R4–R7",
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{"root": str(root / "repair"), "initial_cash": INITIAL_CAPITAL, "periods_per_year": PERIODS_PER_YEAR},
	)


def _load_r2_volume(root: Path) -> AttackHuskyPanelFrames | None:
	entries = []
	benchmark_series = None
	stress_parts = []
	for name, nav_rel, trade_rel, stat_rel, desc in _R2_SPECS:
		nav_path = root / nav_rel
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat_df = _read_csv(root / stat_rel)
		if name == "consensus_blend":
			stat = _match_stat_row(stat_df, ("year_variant_scenario", ("continuous", "blend", "main")))
			sub = stat_df.loc[stat_df["year"].astype(str) == "continuous"].copy() if "year" in stat_df else pd.DataFrame()
		else:
			stat = _match_stat_row(stat_df, ("period_scenario", ("continuous", "main")))
			sub = stat_df.loc[stat_df["period"].astype(str) == "continuous"].copy() if "period" in stat_df else pd.DataFrame()
		if not sub.empty:
			sub.insert(0, "版本方案", name)
			stress_parts.append(sub)
		entries.append((name, "R2-3", nav, stat, desc, account, root / trade_rel))

	holdout_parts = []
	for label, rel in (("volume_annual", "volume/holdout/stress.csv"), ("consensus_blend", "volume/consensus/holdout/stress.csv")):
		df = _read_csv(root / rel)
		if not df.empty:
			df.insert(0, "版本方案", label)
			holdout_parts.append(df)

	details = {
		"stress": _format_stress_table(pd.concat(stress_parts, ignore_index=True)) if stress_parts else pd.DataFrame(),
		"holdout": pd.concat(holdout_parts, ignore_index=True) if holdout_parts else pd.DataFrame(),
		"tail": _read_csv(root / "volume" / "tail.csv"),
		"selection": _read_csv(root / "volume" / "selection.csv"),
		"yearly_grid": _read_csv(root / "volume" / "summary.csv"),
	}
	return _assemble_continuous_frames(
		"R2–R3",
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{"root": str(root / "volume"), "initial_cash": INITIAL_CAPITAL, "periods_per_year": PERIODS_PER_YEAR},
	)


def _load_r1_baseline(root: Path) -> AttackHuskyPanelFrames | None:
	nav_path = root / "2026" / "nav.csv"
	sum26_path = root / "2026" / "summary.csv"
	if not nav_path.is_file() or not sum26_path.is_file():
		return None
	nav_raw = _read_csv(nav_path)
	if nav_raw.empty:
		return None
	date_col = "date" if "date" in nav_raw else nav_raw.columns[0]
	dates = pd.to_datetime(nav_raw[date_col], errors="coerce").dt.strftime("%Y-%m-%d")
	if dates.isna().any() or dates.duplicated().any():
		raise ValueError(f"{nav_path} 存在无效或重复日期")

	sum26 = _read_csv(sum26_path).rename(columns={"Unnamed: 0": "variant"})
	sum25 = _read_csv(root / "2025" / "summary.csv").rename(columns={"Unnamed: 0": "variant"})
	stat_map = {str(row["variant"]): row.to_dict() for _, row in sum26.iterrows()} if "variant" in sum26 else {}

	entries = []
	for key, desc in _R1_LABELS.items():
		if key not in nav_raw:
			continue
		values = pd.to_numeric(nav_raw[key], errors="coerce")
		if values.isna().any() or (values <= 0).any():
			continue
		norm_nav = pd.Series(values.to_numpy(dtype=float) / INITIAL_CAPITAL, index=dates)
		account = pd.DataFrame({"Date": dates, "组合总市值": values.to_numpy(dtype=float)})
		entries.append((key, "R1(2026检验)", norm_nav, stat_map.get(key, {}), desc, account, None))

	benchmark_series = None
	if "benchmark" in nav_raw:
		bvals = pd.to_numeric(nav_raw["benchmark"], errors="coerce")
		if bvals.notna().all() and (bvals > 0).all():
			benchmark_series = pd.Series(bvals.to_numpy(dtype=float) / INITIAL_CAPITAL, index=dates)

	details = {
		"summary_2025": sum25,
		"summary_2026": sum26,
		"candidate_stress": _format_stress_table(_read_csv(root / "candidate" / "stress.csv")),
		"development": _read_csv(root / "development.csv"),
	}
	return _assemble_continuous_frames(
		"R1",
		entries,
		benchmark_series,
		R1_BENCHMARK_NAME,
		details,
		{
			"root": str(root),
			"initial_cash": INITIAL_CAPITAL,
			"periods_per_year": PERIODS_PER_YEAR,
			"note": "R1 为每年独立 100 万元起资，主图展示 2026 年 1–11 月检验期；2025 验证期与 2021–2026 逐年复核见明细表。",
		},
	)


_LOADERS = {
	"overview": _load_overview,
	"r17_combine": _load_r17_combine,
	"r12_path": _load_r12_path,
	"r8_retention": _load_r8_retention,
	"r4_repair": _load_r4_repair,
	"r2_volume": _load_r2_volume,
	"r1_baseline": _load_r1_baseline,
}


def load_attack_husky_panel_results(root: Path, view_key: str) -> AttackHuskyPanelFrames | None:
	"""按版本视图键读取本地 Attack Husky 研究归档。"""
	loader = _LOADERS.get(view_key)
	if loader is None:
		raise ValueError(f"未知的 Attack Husky 视图键: {view_key!r}")
	if not root.is_dir():
		return None
	return loader(root)


def read_attack_husky_trades(path: Path | None) -> pd.DataFrame:
	"""读取单版本的平仓成交明细并转换为策略日历所需列名。"""
	if path is None or not path.is_file():
		return pd.DataFrame()
	frame = _read_csv(path)
	if frame.empty or "entry" not in frame:
		return pd.DataFrame()
	out = pd.DataFrame({
		"Date": pd.to_datetime(frame["entry"], errors="coerce").dt.strftime("%Y-%m-%d"),
		"标的": frame.get("ts_code", ""),
		"卖出日": pd.to_datetime(frame["end"], errors="coerce").dt.strftime("%Y-%m-%d") if "end" in frame else "",
		"数量": pd.to_numeric(frame["shares"], errors="coerce") if "shares" in frame else None,
		"买入金额": pd.to_numeric(frame["gross"], errors="coerce") if "gross" in frame else None,
		"净盈亏": pd.to_numeric(frame["pnl"], errors="coerce") if "pnl" in frame else None,
		"净收益率": pd.to_numeric(frame["net_return"], errors="coerce") if "net_return" in frame else None,
	})
	return out.loc[out["Date"].notna()].reset_index(drop=True)
