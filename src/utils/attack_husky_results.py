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
		"version": "跨版本",
		"preferred": (
			"milestone-2 (joint)",
			"R44-45 联合方案 (joint)",
			"R42-43 组合方案 (joint)",
			"R36-37 容量换票 (r37)",
			"R23-25 锁定方案 (selected)",
			"R26-28 严格修复 (repair)",
			"R22 分层限价 (K5_ens20_pos345)",
			"R17-21 纯卖出模型基准 (K5_ml_exit)",
		),
		"benchmarks": ("R22 原卖法 (E0_base_take)", BENCHMARK_NAME),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND44_RESULTS.md",
		"description": "沪深 A 股集合竞价反抽，100 万元连续复投，242 日复利年化。各轮成本与成交假设不同，请在同一轮内比较。历史区间已用于多轮研究。",
	},
	"milestone-2": {
		"key": "milestone-2",
		"version": "milestone-2",
		"preferred": ("joint", "mixed", "capital5m", "early", "pressure"),
		"benchmarks": (BENCHMARK_NAME,),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND44_RESULTS.md",
		"description": "R42 按竞价承接与流动性配权，R45 按可用预算复核第五席，R44 在次日低开修复失败时提前卖出。主情景以 100 万元起步，假设两市均可在 09:24:57 决策。历史数据已多次参与选参。",
	},
	"R44-45 快卖否决": {
		"key": "r44",
		"version": "R44–R45",
		"preferred": ("joint", "r45", "r44", "r42"),
		"benchmarks": ("r42", BENCHMARK_NAME),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND44_RESULTS.md",
		"description": "以 R42 为核心基准，检验 R44 次日低开修复快卖（failed）与 R45 第五席预算否决（margin25）及两者联合方案（joint），同步 57 秒口径下完成 milestone-2 冻结。",
	},
	"R42-43 承接流动性": {
		"key": "r42",
		"version": "R42–R43",
		"preferred": ("joint", "r42", "r43", "r37"),
		"benchmarks": ("r37", BENCHMARK_NAME),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND42_RESULTS.md",
		"description": "在 R37 基准上检验 R42 竞价承接与流动性配权及 R43 第五席机会成本否决，R42 成为独立增量最大的核心模块。",
	},
	"R40-41 弱市切换": {
		"key": "r40",
		"version": "R40–R41",
		"preferred": ("r37", "r40", "r41"),
		"benchmarks": ("r37", BENCHMARK_NAME),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND40_RESULTS.md",
		"description": "检验 R40 弱市减仓与 R41 竞价时点切换，比较收益和回撤。",
	},
	"R38-39 多点校准": {
		"key": "r38",
		"version": "R38–R39",
		"preferred": ("r37", "r39", "r38"),
		"benchmarks": ("r37", BENCHMARK_NAME),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND38_RESULTS.md",
		"description": "检验 R38 多时点换票与 R39 深低开报价校准。R39 在沪 57 深 54 时差情景占优，同步 57 秒仍以 R37 领先。",
	},
	"R36-37 容量换票": {
		"key": "r36",
		"version": "R36–R37",
		"preferred": ("r37", "r36"),
		"benchmarks": (BENCHMARK_NAME,),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND36_RESULTS.md",
		"description": "检验 R36 深低开跳价与 R37 按成交容量换票。",
	},
	"R34-35 延迟替补": {
		"key": "r34",
		"version": "R34–R35",
		"preferred": ("deep_wide", "raw18", "base"),
		"benchmarks": ("base", BENCHMARK_NAME),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND34_RESULTS.md",
		"description": "检验 R34 竞价末包延迟路由与 R35 第五席替换（raw18）；R35 收窄回撤但提前决策与近期重置落后，维持 milestone-1。",
	},
	"R32-33 深池扩池": {
		"key": "r32",
		"version": "R32–R33",
		"preferred": ("deep_wide", "all_dynamic", "base"),
		"benchmarks": ("base", BENCHMARK_NAME),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND32_RESULTS.md",
		"description": "检验 R32 深低开限价放宽与 R33 触板回落扩池。",
	},
	"R29-31 触板修复": {
		"key": "r29",
		"version": "R29–R31",
		"preferred": ("history", "base"),
		"benchmarks": ("base", BENCHMARK_NAME),
		"rerun_hint": "docs/archive/strategies/attack_husky/ROUND29_RESULTS.md",
		"description": "检验盘中触板回落、竞价修复重排及多时点行情时差。",
	},
	"milestone-1": {
		"key": "milestone-1",
		"version": "milestone-1",
		"preferred": ("pay20",),
		"benchmarks": (BENCHMARK_NAME,),
		"rerun_hint": "uv run python -m scripts.attack_husky_milestone_1",
		"description": "冻结 R23–25 的 selected 组合。主池前五，深低开确认候选最多替换一只。每日最多半仓，按逆波动配权，每个卖出分片独立计费。历史已用于多轮研究。每日模拟盘使用 milestone-1 独立账本。",
	},
	"R26-28 动态修复": {
		"key": "r26",
		"version": "R26–R28",
		"preferred": ("repair", "selected", "night", "inverse", "defensive", "base"),
		"benchmarks": ("base", BENCHMARK_NAME),
		"rerun_hint": "uv run python -m scripts.archive.attack_husky.r26_dynamic_report",
		"description": "检验容量反向步长、盘中提前卖出、隔夜跳空尾部模型与深低开严格修复（量比≥2倍、买压不平衡≥3%）。本轮未通过升级门槛，保留 R23 作为研究基准。",
	},
	"R23-25 佣金分批": {
		"key": "r23",
		"version": "R23–R25",
		"preferred": ("selected", "night", "pos345_batch", "return", "pay20"),
		"benchmarks": ("pay20", BENCHMARK_NAME),
		"rerun_hint": "uv run python -m scripts.attack_husky.r23_batch_report",
		"description": "按最低佣金门槛（约 58,548 元）合并卖出分片，并检验隔夜倾斜加权与仓位风控。锁定方案 selected（pay20 + 佣金门槛分批）为当前研究基准。",
	},
	"R22 分片复核": {
		"key": "r22",
		"version": "R22",
		"preferred": ("K5_deep_pay20", "K5_ens20_pos345", "K5_ml_exit", "K5_deep_sw20"),
		"benchmarks": ("E0_base_take", BENCHMARK_NAME),
		"rerun_hint": "uv run python -m scripts.attack_husky.r22_audit",
		"description": "修正前一根已完成分钟封板、炸板两分钟后卖出、分片按单计费（最低 5 元）、卖出滑点 15 bp、参与率上限 1% 及深低开预测全覆盖后的同口径复核。",
	},
	"R17-21 卖出融合": {
		"key": "r17_combine",
		"version": "R17–R21",
		"preferred": ("K5_ml_exit", "K5_deep_sw20", "K5_deep_pay20"),
		"benchmarks": ("E0_base_take", BENCHMARK_NAME),
		"rerun_hint": "# 旧版归档见 docs/archive/strategies/attack_husky/ROUND17_RESULTS.md。按修正口径重放 R22\nuv run python -m scripts.attack_husky.r22_audit",
		"description": "历史归档。该轮使用同分钟收盘价判断封板，按上午和下午合并计费。R22 已修正时序、分片佣金和深低开预测覆盖。",
	},
	"R12-16 路径替补": {
		"key": "r12_path",
		"version": "R12–R16",
		"preferred": ("strict", "base", "strict_q80"),
		"benchmarks": ("base", BENCHMARK_NAME),
		"rerun_hint": "uv run python -m scripts.attack_husky.r16_path_review",
		"description": "使用 09:20 至 09:24:51 的竞价路径，检验深低开替补、隔夜风险过滤与弱市减仓。",
	},
	"R8-11 漂移限价": {
		"key": "r8_retention",
		"version": "R8–R11",
		"preferred": ("adjusted_fixed_vol", "adjusted_three", "price15"),
		"benchmarks": ("anchor", BENCHMARK_NAME),
		"rerun_hint": "uv run python -m scripts.attack_husky.r11_retention_review",
		"description": "用 81 项特征估计竞价漂移、流动性、当日收盘、次日开盘和隔夜下行。对照预测价限价和逆波动预算分配。",
	},
	"R4-7 修复卖出": {
		"key": "r4_repair",
		"version": "R4–R7",
		"preferred": ("blend5_take", "blend5_buffer", "blend5_learned"),
		"benchmarks": ("blend5_old", BENCHMARK_NAME),
		"rerun_hint": "uv run python -m scripts.attack_husky.r07_repair_review",
		"description": "用 54 秒和 57 秒的报价变化估计修复幅度，在 229 根分钟线上对照次日规则退出与模型卖出。",
	},
	"R2-3 量价混合": {
		"key": "r2_volume",
		"version": "R2–R3",
		"preferred": ("consensus_blend", "volume_annual"),
		"benchmarks": ("volume_annual", BENCHMARK_NAME),
		"rerun_hint": "uv run python -m scripts.archive.attack_husky.r03_volume_review",
		"description": "在活跃回调池对比 67 项量价和资金流特征，检验 09:24:54 和 09:24:57 双快照排序。",
	},
	"R1 首轮复现": {
		"key": "r1_baseline",
		"version": "R1",
		"preferred": ("union_fast", "union_depth", "union_daily"),
		"benchmarks": ("union_daily", R1_BENCHMARK_NAME),
		"rerun_hint": "uv run python -m scripts.attack_husky.r01_research audit",
		"description": "每年独立以 100 万元空仓起步，逐年核对日线模型、盘口资金流和动态退出。",
	},
}

_R17_SPECS = (
	("K5_ml_exit", "r17_combine/K5_ml_exit/base_nav.csv", "r17_combine/K5_ml_exit/trades.csv", "原前五买单 + 10:00 扩张 LightGBM 卖出与涨停锁仓连板续持"),
	("K5_deep_sw20", "r17_combine/K5_deep_sw20/base_nav.csv", "r17_combine/K5_deep_sw20/trades.csv", "独立深低开甜区集成 + ind20 限价 + ml_sell_t2late"),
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
	("R8-11 修正前三·等权", "R8-11", "retention/pricing/adjusted_three/base_nav.csv", "retention/pricing/adjusted_three/trades.csv", "retention/pricing/adjusted_three/results.csv", ("scenario", "base"), "修正排序前三等权集中版"),
	("R12-16 严格深低开替补", "R12-16", "path/strict/base_nav.csv", "path/strict/trades.csv", "path/strict/results.csv", ("scenario", "base"), "97 特征竞价路径模型，严格深低开替补第五名"),
	("R17-21 纯卖出模型基准 (K5_ml_exit)", "R17-21", "r17_combine/K5_ml_exit/base_nav.csv", "r17_combine/K5_ml_exit/trades.csv", "r17_combine/K5_ml_exit/results.csv", ("scenario", "base"), "原前五买单 + 10:00 扩张 LightGBM 卖出与涨停锁仓连板续持"),
	("R17-21 深低开甜区融合 (K5_deep_sw20)", "R17-21", "r17_combine/K5_deep_sw20/base_nav.csv", "r17_combine/K5_deep_sw20/trades.csv", "r17_combine/K5_deep_sw20/results.csv", ("scenario", "base"), "独立深低开甜区集成 + ind20 限价 + 因果卖出模型"),
	("R17-21 低回撤均衡 (K5_ens20_pos345)", "R17-21", "r17_combine/K5_ens20_pos345/base_nav.csv", "r17_combine/K5_ens20_pos345/trades.csv", "r17_combine/K5_ens20_pos345/results.csv", ("scenario", "base"), "低回撤均衡版：3–5 位收紧 +1.0% 限价"),
)

R22_VIEW = ATTACK_HUSKY_VIEWS["R22 分片复核"]

_R22_MILESTONES = (
	("E0_base_take", "原卖法", "R22 同口径原卖法：R11 修正前五逆波动 + 旧 10 点规则分流止盈"),
	("K5_deep_pay20", "预期收益替补", "R22 收益最高：确认深低开按预期收益替补 + ind20 限价 + 因果次日模型"),
	("K5_ens20_pos345", "分层限价", "R22 低回撤均衡：3–5 位收紧 +1.0% 限价 + 深低开集成"),
)

_R23_SPECS = (
	("selected", "锁定方案：pay20 买单 + 逆波动仓位 + 5.85 万最低佣金门槛分批卖出（研究基准）"),
	("night", "隔夜倾斜对照：在逆波动权重上叠加隔夜预测指数倾斜 + 佣金门槛分批"),
	("return", "大步长对照：12 万元分片步长 + pay20 买单 + 逆波动仓位"),
	("pos345_batch", "分层限价对照：pos345 主池 3–5 位收紧 + 佣金门槛分批（最低回撤）"),
	("drawdown", "回撤降仓对照：影子净值回撤超 10% 后七折仓位"),
	("night10", "首夜风控对照：近 10 日首夜均值亏超 35 bp 后七折仓位"),
	("vol25", "波动目标 25%：按 T-1 影子净值 20 日波动率缩放至 25%"),
	("defensive", "波动目标 20%：按 T-1 影子净值 20 日波动率缩放至 20%"),
	("pay20", "R22 基线对照：pay20 逐分钟分片卖出（未合批）"),
	("pos345", "R22 基线对照：pos345 逐分钟分片卖出（未合批）"),
)

_R23_MILESTONES = (
	("selected", "锁定方案", "pay20 买单 + 逆波动仓位 + 按最低佣金门槛（约 5.85 万）分批卖出"),
	("night", "隔夜倾斜", "pay20 买单 + 隔夜预测倾斜权重 + 佣金门槛分批卖出"),
	("pos345_batch", "分层限价", "pos345 分层限价买单 + 佣金门槛分批卖出（全段低回撤）"),
)

_R26_SPECS = (
	("repair", "严格修复对照：深低开额外要求量比 ≥2x 且不平衡 ≥3% + 盘中提前卖出"),
	("selected", "开发锁定方案：佣金门槛分批 + 盘中预测低于 -15 bp 提前全仓卖出"),
	("night", "温和隔夜倾斜：旧相对隔夜预测倾斜权重 + 提前卖出"),
	("inverse", "容量反向步长：按近 5 分钟成交容量反向缩放步长（0.5–3 倍）"),
	("base", "R23 基准对照：pay20 买单 + 固定佣金门槛分批卖出"),
	("return", "双向盘中择时：预测低于 -15 bp 提前卖、高于 +15 bp 暂缓新增卖量"),
	("penalty", "跳涨惩罚对照：深低开替补加入跳涨未成交机会成本惩罚"),
	("no_deep", "取消深低开对照：仅保留主池前五 + 提前卖出"),
	("defensive", "分层限价对照：pos345 主池 3–5 位收紧 + 提前卖出（全段最低回撤）"),
	("joint_gap", "跳空与尾部联合：新隔夜缺口与 -2% 尾部概率联合权重 + 提前卖出"),
)

_R26_MILESTONES = (
	("selected", "提前卖出", "开发锁定：佣金门槛分批 + 盘中预测低于 -15 bp 提前全仓卖出"),
	("repair", "严格修复", "深低开严格修复（量比 ≥2x、不平衡 ≥3%）+ 盘中提前卖出"),
	("defensive", "分层限价", "pos345 分层限价 + 盘中提前卖出（全段最低回撤）"),
)

_R29_SPECS = (
	("history", "触板与回落重排候选（全段 57s，主池前 20 重排）"),
	("base", "milestone-1 同口径对照基准"),
)

_R32_SPECS = (
	("deep_wide", "R32 深低开限价放宽候选"),
	("all_dynamic", "R33 叠加触板回落扩池候选"),
	("base", "milestone-1 同口径对照基准"),
)

_R34_SPECS = (
	("deep_wide", "R32 深低开限价放宽对照"),
	("raw18", "R35 第五席替换候选（raw18）"),
	("base", "milestone-1 / R34 基准对照"),
)

_R36_SPECS = (
	("r37", "R37 按成交容量换票候选"),
	("r36", "R36 深低开跳价候选"),
)

_R38_SPECS = (
	("r37", "R37 同步 57s 研究基准"),
	("r39", "R39 深低开报价校准（沪 57 深 54 占优）"),
	("r38", "R38 多时点换票"),
)

_R40_SPECS = (
	("r37", "R37 同步 57s 研究基准"),
	("r40", "R40 弱市减仓候选"),
	("r41", "R41 竞价时点切换候选"),
)

_R42_SPECS = (
	("joint", "R42+R43 组合候选（承接流动性 + 第五席机会成本否决）"),
	("r42", "R42 竞价承接与流动性配权（核心增量模块）"),
	("r43", "R43 第五席机会成本否决"),
	("r37", "R37 上轮研究基准"),
)

_R44_SPECS = (
	("joint", "R42+R44+R45 联合方案（milestone-2 来源）"),
	("r45", "R45 第五席预算否决（margin25）"),
	("r44", "R44 次日低开修复快卖（failed）"),
	("r42", "R42 承接与流动性基准"),
)

_MILESTONE_2_SCENARIOS = (
	("joint", "full", INITIAL_CAPITAL, "milestone-2 主情景：R42+R44+R45 联合方案（100 万元，双市 57s 同步）"),
	("mixed", "mixed", INITIAL_CAPITAL, "沪 57s / 深 54s 行情时差情景（100 万元）"),
	("capital5m", "capital5m", 5_000_000.0, "初始资金 500 万元容量压力情景"),
	("early", "early", INITIAL_CAPITAL, "双市提前 3 秒（54s）情景（100 万元）"),
	("pressure", "pressure", INITIAL_CAPITAL, "联合成本与冲击压力情景（100 万元）"),
)

_STAGED_MILESTONES = (
	("r29", "R29-31 触板修复 (history)", "R29-31", "full_57", "scenario", "variant", "history", "盘中触板回落与竞价修复重排"),
	("r32", "R32-33 深池放宽 (deep_wide)", "R32-33", "base", "scenario", "name", "deep_wide", "放宽原版深低开限价报价"),
	("r34", "R34-35 第五席替换 (raw18)", "R34-35", "full", "stage", "mode", "raw18", "第五席替换候选（低回撤）"),
	("r36", "R36-37 容量换票 (r37)", "R36-37", "full", "stage", "mode", "r37", "按成交容量换票（同步 57s 研究基准）"),
	("r38", "R38-39 报价校准 (r39)", "R38-39", "full", "stage", "mode", "r39", "深低开报价校准（时差情景改善）"),
	("r40", "R40-41 弱市减仓 (r40)", "R40-41", "full", "stage", "mode", "r40", "弱市减仓风控对照"),
	("r42", "R42-43 组合方案 (joint)", "R42-43", "full", "stage", "mode", "joint", "R42 承接流动性 + R43 第五席机会成本否决"),
	("r44", "R44-45 联合方案 (joint)", "R44-45", "full", "stage", "arm", "joint", "R42 + R44 低开修复快卖 + R45 预算否决"),
	("milestone-2", "milestone-2 (joint)", "milestone-2", "full", "stage", "arm", "joint", "首选发布版：冻结 R42+R44+R45 联合方案（100 万元，双市 57s）"),
)

_SCENARIO_LABELS = {
	"base": "正常基准 (base)",
	"main": "正常基准 (main)",
	"take": "正常基准 (take)",
	"full": "全段主情景 (57s)",
	"full_57": "全段 57s (full_57)",
	"full_54": "全段 54s (full_54)",
	"early": "提前 3 秒 (54s)",
	"earlier": "提前 3 秒 (54s)",
	"mixed": "沪57/深54时差 (mixed)",
	"pressure": "联合成本压力 (pressure)",
	"impact10": "买入冲击 +10bp",
	"cost30": "卖出滑点 30bp",
	"cap05": "竞价容量 5%",
	"combined": "四项联合压力",
	"combined_54": "54s 联合压力",
	"take_stress": "四项联合压力",
	"capital5m": "初始资金 500 万",
	"residual": "余单延迟撤销",
	"trim": "去最高 1% 盈利重放",
	"take_trim": "去最高 1% 盈利重放",
	"undisclosed": "去全部披露日重放",
	"recent": "2026 近期重置 (219日)",
	"recent_57": "2026 近期 57s (219日)",
	"recent_54": "2026 近期 54s (219日)",
	"recent_48": "2026 近期 48s (219日)",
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


def _read_ledger_nav(path: Path, initial_capital: float = INITIAL_CAPITAL) -> tuple[pd.Series, pd.Series | None, pd.DataFrame]:
	frame = _read_csv(path)
	if frame.empty or "date" not in frame or "nav" not in frame:
		raise ValueError(f"{path} 缺少 date 或 nav 列")
	dates = pd.to_datetime(frame["date"], errors="coerce").dt.strftime("%Y-%m-%d")
	if dates.isna().any() or dates.duplicated().any():
		raise ValueError(f"{path} 存在无效或重复日期")
	raw_nav = pd.to_numeric(frame["nav"], errors="coerce")
	if raw_nav.isna().any() or (raw_nav <= 0).any():
		raise ValueError(f"{path} 存在非正或缺失净值")
	norm_nav = pd.Series(raw_nav.to_numpy(dtype=float) / initial_capital, index=dates)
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
	elif kind == "name_scenario" and {"name", "scenario"} <= set(frame):
		n, s = target
		matched = frame.loc[(frame["name"].astype(str) == str(n)) & (frame["scenario"].astype(str) == str(s))]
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
	elif kind == "cols" and set(target) <= set(frame):
		mask = pd.Series(True, index=frame.index)
		for col, val in target.items():
			mask &= frame[col].astype(str) == str(val)
		matched = frame.loc[mask]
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
	for col in ("scenario", "case", "stage"):
		if col in out:
			out[col] = out[col].astype(str).map(lambda x: _SCENARIO_LABELS.get(x, x))
	return out


def _load_overview(root: Path) -> AttackHuskyPanelFrames | None:
	entries = []
	benchmark_series = None
	stress_rows = []
	milestones = list(_MILESTONE_SPECS)
	if (root / "r22/comparison.csv").is_file():
		for variant, label, desc in _R22_MILESTONES:
			folder = f"r22/{variant}"
			milestones.append((
				f"R22 {label} ({variant})", "R22", f"{folder}/base_nav.csv", f"{folder}/trades.csv",
				f"{folder}/results.csv", ("scenario", "base"), desc,
			))
	if (root / "r23/comparison.csv").is_file():
		for variant, label, desc in _R23_MILESTONES:
			folder = f"r23/{variant}"
			milestones.append((
				f"R23-25 {label} ({variant})", "R23-25", f"{folder}/base_nav.csv", f"{folder}/trades.csv",
				"r23/comparison.csv", ("name_scenario", (variant, "base")), desc,
			))
	if (root / "r26/comparison.csv").is_file():
		for variant, label, desc in _R26_MILESTONES:
			folder = f"r26/{variant}"
			milestones.append((
				f"R26-28 {label} ({variant})", "R26-28", f"{folder}/base_nav.csv", f"{folder}/trades.csv",
				"r26/comparison.csv", ("name_scenario", (variant, "base")), desc,
			))
	for folder, label, stage_ver, main_stage, stage_col, arm_col, arm_val, desc in _STAGED_MILESTONES:
		if (root / folder / "comparison.csv").is_file():
			milestones.append((
				label, stage_ver, f"{folder}/{main_stage}/{arm_val}/nav.csv",
				f"{folder}/{main_stage}/{arm_val}/trades.csv",
				f"{folder}/comparison.csv", ("cols", {stage_col: main_stage, arm_col: arm_val}), desc,
			))
	for name, stage, nav_rel, trade_rel, stat_rel, matcher, desc in milestones:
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
			if matcher[0] == "name_scenario" and "name" in sub:
				sub = sub.loc[sub["name"].astype(str) == str(matcher[1][0])]
			elif matcher[0] == "cols":
				for col, val in matcher[1].items():
					if col not in ("scenario", "case", "stage") and col in sub:
						sub = sub.loc[sub[col].astype(str) == str(val)]
			if "period" in sub:
				sub = sub.loc[sub["period"].astype(str) == "continuous"]
			if "year" in sub:
				sub = sub.loc[sub["year"].astype(str) == "continuous"]
			scen_col = next((c for c in ("scenario", "case", "stage") if c in sub), None)
			if scen_col is not None:
				keep = {
					"base", "main", "take", "full", "full_57", "full_54", "early", "earlier", "mixed", "pressure",
					"impact10", "cost30", "cap05", "combined", "combined_54", "take_stress", "capital5m",
					"residual", "trim", "take_trim", "undisclosed", "recent", "recent_57", "2026", "2026dec",
				}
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
	latest = next(
		(folder for folder in ("milestone-2", "r44", "r42", "r26", "r23", "r22", "r17_combine") if (root / folder / "comparison.csv").is_file()),
		"r17_combine",
	)
	details["paired"] = _read_csv(root / latest / "paired.csv")
	dd_file = "drawdowns.csv" if (root / latest / "drawdowns.csv").is_file() else "drawdown_legs.csv"
	details["drawdown_attr"] = _read_csv(root / latest / dd_file)
	return _assemble_continuous_frames(
		"跨版本",
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{
			"root": str(root),
			"initial_cash": INITIAL_CAPITAL,
			"periods_per_year": PERIODS_PER_YEAR,
			"note": "同时间轴连续复投里程碑横比（2021–2026-11，覆盖 R2 至 R45 与 milestone-2）；R1 为每年独立起资，单列于 R1 独立年起资明细。",
		},
	)


def _load_batch_archive(
	root: Path,
	folder: str,
	version_label: str,
	specs: tuple[tuple[str, str], ...],
) -> AttackHuskyPanelFrames | None:
	comp = _read_csv(root / folder / "comparison.csv")
	entries = []
	benchmark_series = None
	for name, desc in specs:
		nav_path = root / folder / name / "base_nav.csv"
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat = _match_stat_row(comp, ("name_scenario", (name, "base")))
		entries.append((name, version_label, nav, stat, desc, account, nav_path.parent / "trades.csv"))

	details = {
		"stress": _format_stress_table(comp),
		"paired": _read_csv(root / folder / "paired.csv"),
		"drawdown_attr": _read_csv(root / folder / "drawdowns.csv"),
		"development": _read_csv(root / folder / "development.csv"),
		"fixed": _read_csv(root / folder / "fixed.csv"),
		"nights": _read_csv(root / folder / "nights.csv"),
		"pairs": _read_csv(root / folder / "pairs.csv"),
		"quality": _read_csv(root / folder / "quality.csv"),
		"runoff": _read_csv(root / folder / "runoff.csv"),
	}
	return _assemble_continuous_frames(
		version_label,
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{"root": str(root / folder), "initial_cash": INITIAL_CAPITAL, "periods_per_year": PERIODS_PER_YEAR},
	)


def _load_r17_combine(root: Path, folder: str = "r17_combine") -> AttackHuskyPanelFrames | None:
	comp = _read_csv(root / folder / "comparison.csv")
	entries = []
	benchmark_series = None
	version = "R22" if folder == "r22" else "R17-21"
	for name, _, _, desc in _R17_SPECS:
		nav_path = root / folder / name / "base_nav.csv"
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat = _match_stat_row(comp, ("variant_scenario", (name, "base")))
		if not stat:
			stat = _match_stat_row(_read_csv(nav_path.parent / "results.csv"), ("scenario", "base"))
		entries.append((name, version, nav, stat, desc, account, nav_path.parent / "trades.csv"))

	examples_frames = [
		df for df in (_read_csv(root / "deep" / "examples_2026.csv"), _read_csv(root / "deep" / "examples_2026dec.csv"))
		if not df.empty
	]
	details = {
		"stress": _format_stress_table(comp),
		"paired": _read_csv(root / folder / "paired.csv"),
		"drawdown_attr": _read_csv(root / folder / "drawdowns.csv"),
		"exit_ablation": _read_csv(root / "exit" / "full_exits.csv") if folder != "r22" else pd.DataFrame(),
		"r21_full": _read_csv(root / folder / "r21_full.csv"),
		"examples": pd.concat(examples_frames, ignore_index=True) if examples_frames else pd.DataFrame(),
	}
	return _assemble_continuous_frames(
		version,
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{"root": str(root / folder), "initial_cash": INITIAL_CAPITAL, "periods_per_year": PERIODS_PER_YEAR},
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


def _load_staged_archive(
	root: Path,
	folder: str,
	version_label: str,
	main_stage: str,
	stage_col: str,
	arm_col: str,
	specs: tuple[tuple[str, str], ...],
	*,
	extra_files: tuple[tuple[str, str], ...] = (),
) -> AttackHuskyPanelFrames | None:
	folder_root = root / folder
	comp = _read_csv(folder_root / "comparison.csv")
	entries = []
	benchmark_series = None
	for arm, desc in specs:
		nav_path = folder_root / main_stage / arm / "nav.csv"
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat = _match_stat_row(comp, ("cols", {stage_col: main_stage, arm_col: arm}))
		entries.append((arm, version_label, nav, stat, desc, account, nav_path.parent / "trades.csv"))

	details: dict[str, pd.DataFrame] = {
		"stress": _format_stress_table(comp),
		"paired": _format_stress_table(_read_csv(folder_root / "paired.csv")),
	}
	for detail_key, filename in extra_files:
		details[detail_key] = _read_csv(folder_root / filename)
	return _assemble_continuous_frames(
		version_label,
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		{
			"root": str(folder_root),
			"initial_cash": INITIAL_CAPITAL,
			"periods_per_year": PERIODS_PER_YEAR,
			"main_scenario": main_stage,
		},
	)


def _load_milestone_2(root: Path) -> AttackHuskyPanelFrames | None:
	import json

	folder_root = root / "milestone-2"
	comp = _read_csv(folder_root / "comparison.csv")
	joint_comp = comp.loc[comp["arm"].astype(str) == "joint"].copy() if "arm" in comp else comp
	entries = []
	benchmark_series = None
	for name, stage, cap, desc in _MILESTONE_2_SCENARIOS:
		nav_path = folder_root / stage / "joint" / "nav.csv"
		if not nav_path.is_file():
			continue
		nav, bench, account = _read_ledger_nav(nav_path, initial_capital=cap)
		if benchmark_series is None and bench is not None:
			benchmark_series = bench
		stat = _match_stat_row(joint_comp, ("cols", {"stage": stage, "arm": "joint"}))
		trade_path = nav_path.parent / "trades.csv"
		entries.append((name, "milestone-2", nav, stat, desc, account, trade_path if trade_path.is_file() else None))

	recent_df = pd.DataFrame()
	recent_path = folder_root / "recent" / "joint" / "nav.csv"
	if recent_path.is_file():
		r_nav, r_bench, _ = _read_ledger_nav(recent_path, initial_capital=INITIAL_CAPITAL)
		r_dd = drawdown_from_nav(r_nav, initial_peak=1.0)
		recent_df = pd.DataFrame({
			"Date": list(r_nav.index),
			"净值": r_nav.to_numpy(dtype=float),
			"累计收益率": r_nav.to_numpy(dtype=float) - 1.0,
			"回撤": r_dd.to_numpy(dtype=float),
		})
		if r_bench is not None:
			recent_df[BENCHMARK_NAME] = r_bench.to_numpy(dtype=float)

	meta: dict[str, Any] = {
		"root": str(folder_root),
		"initial_cash": INITIAL_CAPITAL,
		"periods_per_year": PERIODS_PER_YEAR,
		"arm": "joint",
		"main_scenario": "full",
	}
	release_path = folder_root / "release.json"
	if release_path.is_file():
		try:
			release = json.loads(release_path.read_text(encoding="utf-8"))
			meta["release"] = {k: v for k, v in release.items() if k != "files"}
		except Exception:
			pass

	details: dict[str, pd.DataFrame] = {
		"stress": _format_stress_table(joint_comp),
		"milestone_arms": _format_stress_table(comp),
		"paired": _format_stress_table(_read_csv(folder_root / "paired.csv")),
		"drawdown_attr": _read_csv(folder_root / "drawdowns.csv"),
		"recent_nav": recent_df,
	}
	return _assemble_continuous_frames(
		"milestone-2",
		entries,
		benchmark_series,
		BENCHMARK_NAME,
		details,
		meta,
	)


_LOADERS = {
	"milestone-2": _load_milestone_2,
	"overview": _load_overview,
	"milestone-1": lambda root: _load_batch_archive(
		root, "milestone-1", "milestone-1", (("pay20", "深低开确认替补 · 逆波动配权 · 按最低佣金门槛分批卖出"),),
	),
	"r44": lambda root: _load_staged_archive(
		root, "r44", "R44–R45", "full", "stage", "arm", _R44_SPECS,
		extra_files=(("drawdown_attr", "drawdowns.csv"),),
	),
	"r42": lambda root: _load_staged_archive(
		root, "r42", "R42–R43", "full", "stage", "mode", _R42_SPECS,
		extra_files=(("drawdown_attr", "drawdown_legs.csv"),),
	),
	"r40": lambda root: _load_staged_archive(
		root, "r40", "R40–R41", "full", "stage", "mode", _R40_SPECS,
	),
	"r38": lambda root: _load_staged_archive(
		root, "r38", "R38–R39", "full", "stage", "mode", _R38_SPECS,
	),
	"r36": lambda root: _load_staged_archive(
		root, "r36", "R36–R37", "full", "stage", "mode", _R36_SPECS,
		extra_files=(("examples", "examples.csv"),),
	),
	"r34": lambda root: _load_staged_archive(
		root, "r34", "R34–R35", "full", "stage", "mode", _R34_SPECS,
		extra_files=(("pairs", "pairs.csv"), ("examples", "examples.csv")),
	),
	"r32": lambda root: _load_staged_archive(
		root, "r32", "R32–R33", "base", "scenario", "name", _R32_SPECS,
		extra_files=(("examples", "examples.csv"),),
	),
	"r29": lambda root: _load_staged_archive(
		root, "r29", "R29–R31", "full_57", "scenario", "variant", _R29_SPECS,
		extra_files=(("development", "development.csv"), ("examples", "examples.csv")),
	),
	"r26": lambda root: _load_batch_archive(root, "r26", "R26–R28", _R26_SPECS),
	"r23": lambda root: _load_batch_archive(root, "r23", "R23–R25", _R23_SPECS),
	"r22": lambda root: _load_r17_combine(root, "r22"),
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
