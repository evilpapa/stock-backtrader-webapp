"""Attack Husky 各版本回测归档加载与 Streamlit 页面展示测试（仅使用临时目录模拟数据）。"""

import json
from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from src.frames import strategy_pages
from src.utils.attack_husky_results import (
	ATTACK_HUSKY_VIEWS,
	load_attack_husky_panel_results,
	read_attack_husky_trades,
)


def _write_ledger(path: Path, navs: list[float], bench: list[float] | None = None) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	dates = ["2024-01-02", "2024-01-03", "2024-01-04"][: len(navs)]
	frame = pd.DataFrame({
		"date": dates,
		"cash": [v * 0.5 for v in navs],
		"nav": navs,
		"lots": [5] * len(navs),
		"overdue": [0] * len(navs),
		"benchmark": bench or [1.01, 1.00, 1.02][: len(navs)],
		"drawdown": [0.0, -0.02, 0.0][: len(navs)],
	})
	frame.to_csv(path, index=False)


def _write_trades(path: Path) -> None:
	path.parent.mkdir(parents=True, exist_ok=True)
	pd.DataFrame({
		"entry": ["2024-01-02"],
		"ts_code": ["000001.SZ"],
		"gross": [100000.0],
		"fees": [50.0],
		"shares": [10000],
		"proceeds": [102000.0],
		"sold": [10000],
		"end": ["2024-01-03"],
		"pnl": [1950.0],
		"net_return": [0.0195],
	}).to_csv(path, index=False)


def _build_mock_archive(root: Path) -> Path:
	# R2-3
	_write_ledger(root / "volume/ledger.csv", [1_020_000.0, 1_010_000.0, 1_100_000.0])
	_write_trades(root / "volume/trades.csv")
	pd.DataFrame([{
		"period": "continuous", "scenario": "main", "net": 0.10, "annual": 0.48, "drawdown": -0.01,
		"sharpe": 1.34, "wins": 0.46, "exposure": 0.47, "alpha": 0.42, "excess": 0.0017, "filled": 100, "orders": 110,
	}]).to_csv(root / "volume/stress.csv", index=False)

	_write_ledger(root / "volume/consensus/ledger.csv", [1_010_000.0, 1_030_000.0, 1_120_000.0])
	_write_trades(root / "volume/consensus/trades.csv")
	pd.DataFrame([{
		"year": "continuous", "variant": "blend", "scenario": "main", "net": 0.12, "annual": 0.47,
		"drawdown": -0.02, "sharpe": 1.47, "wins": 0.47, "exposure": 0.47, "alpha": 0.41, "excess": 0.0016,
		"filled": 99, "orders": 110,
	}]).to_csv(root / "volume/consensus/stress.csv", index=False)

	# R4-7
	_write_ledger(root / "repair/ten/continuous/blend5/take_nav.csv", [1_020_000.0, 1_000_000.0, 1_200_000.0])
	_write_trades(root / "repair/ten/continuous/blend5/take_trades.csv")
	pd.DataFrame([{
		"variant": "blend5", "case": "take", "net": 0.20, "annual": 0.67, "drawdown": -0.02,
		"sharpe": 1.72, "wins": 0.47, "exposure": 0.46, "alpha": 0.55, "excess": 0.0022, "filled": 90, "orders": 100,
	}]).to_csv(root / "repair/ten/continuous/blend5/stress.csv", index=False)

	# R8-11
	_write_ledger(root / "retention/pricing/adjusted_fixed_vol/base_nav.csv", [1_030_000.0, 1_020_000.0, 1_300_000.0])
	_write_trades(root / "retention/pricing/adjusted_fixed_vol/trades.csv")
	pd.DataFrame([{
		"scenario": "base", "net": 0.30, "annual": 0.81, "drawdown": -0.01, "sharpe": 2.29,
		"wins": 0.48, "exposure": 0.40, "alpha": 0.61, "excess": 0.0025, "filled": 85, "orders": 100,
	}]).to_csv(root / "retention/pricing/adjusted_fixed_vol/results.csv", index=False)

	# R12-16
	_write_ledger(root / "path/strict/base_nav.csv", [1_040_000.0, 1_030_000.0, 1_350_000.0])
	_write_ledger(root / "path/base/base_nav.csv", [1_030_000.0, 1_020_000.0, 1_300_000.0])
	_write_trades(root / "path/strict/trades.csv")
	pd.DataFrame([
		{"variant": "strict", "scenario": "base", "net": 0.35, "annual": 0.85, "drawdown": -0.01, "sharpe": 2.36, "wins": 0.48, "exposure": 0.40, "alpha": 0.64, "excess": 0.0026, "filled": 84, "orders": 100},
		{"variant": "base", "scenario": "base", "net": 0.30, "annual": 0.81, "drawdown": -0.01, "sharpe": 2.29, "wins": 0.48, "exposure": 0.40, "alpha": 0.61, "excess": 0.0025, "filled": 85, "orders": 100},
	]).to_csv(root / "path/comparison.csv", index=False)
	pd.DataFrame([{"variant": "strict", "peak": "2024-01-02", "trough": "2024-01-03", "drawdown": -0.01, "entry": 0.01, "first_night": -0.01, "other": -0.01}]).to_csv(root / "path/drawdowns.csv", index=False)

	# R17-21
	_write_ledger(root / "r17_combine/K5_ml_exit/base_nav.csv", [1_050_000.0, 1_040_000.0, 1_500_000.0])
	_write_ledger(root / "r17_combine/K5_deep_sw20/base_nav.csv", [1_060_000.0, 1_050_000.0, 1_600_000.0])
	_write_ledger(root / "r17_combine/E0_base_take/base_nav.csv", [1_030_000.0, 1_020_000.0, 1_300_000.0])
	_write_trades(root / "r17_combine/K5_ml_exit/trades.csv")
	pd.DataFrame([
		{"variant": "K5_ml_exit", "scenario": "base", "net": 0.50, "annual": 0.92, "drawdown": -0.01, "sharpe": 2.52, "calmar": 3.87, "wins": 0.48, "exposure": 0.40, "alpha": 0.67, "excess": 0.0027, "filled": 85, "orders": 100},
		{"variant": "K5_deep_sw20", "scenario": "base", "net": 0.60, "annual": 0.95, "drawdown": -0.01, "sharpe": 2.61, "calmar": 3.85, "wins": 0.48, "exposure": 0.39, "alpha": 0.69, "excess": 0.0028, "filled": 82, "orders": 100},
		{"variant": "E0_base_take", "scenario": "base", "net": 0.30, "annual": 0.81, "drawdown": -0.01, "sharpe": 2.29, "calmar": 3.13, "wins": 0.48, "exposure": 0.40, "alpha": 0.61, "excess": 0.0025, "filled": 85, "orders": 100},
	]).to_csv(root / "r17_combine/comparison.csv", index=False)
	pd.DataFrame([{"variant": "K5_ml_exit", "scenario": "base", "daily_diff_bp": 2.39, "t_stat": 2.68, "ci_lo_bp": 0.39, "ci_hi_bp": 4.47}]).to_csv(root / "r17_combine/paired.csv", index=False)
	pd.DataFrame([{"variant": "K5_ml_exit", "peak": "2024-01-02", "trough": "2024-01-03", "drawdown": -0.01, "entry": 0.01, "first_night": -0.01, "other": -0.01}]).to_csv(root / "r17_combine/drawdowns.csv", index=False)
	(root / "r17_combine/K5_ml_exit/results.csv").write_text(
		"variant,scenario,net,annual,drawdown,sharpe,wins,exposure,filled,orders\n"
		"K5_ml_exit,base,0.50,0.92,-0.01,2.52,0.48,0.40,85,100\n"
		"K5_ml_exit,combined,0.15,0.41,-0.05,1.20,0.45,0.36,80,100\n",
		encoding="utf-8",
	)

	# R22
	_write_ledger(root / "r22/K5_deep_pay20/base_nav.csv", [1_055_000.0, 1_045_000.0, 1_550_000.0])
	_write_ledger(root / "r22/K5_ens20_pos345/base_nav.csv", [1_045_000.0, 1_040_000.0, 1_450_000.0])
	_write_ledger(root / "r22/E0_base_take/base_nav.csv", [1_025_000.0, 1_015_000.0, 1_250_000.0])
	_write_trades(root / "r22/K5_deep_pay20/trades.csv")
	pd.DataFrame([
		{"variant": "K5_deep_pay20", "scenario": "base", "net": 0.55, "annual": 0.69, "drawdown": -0.01, "sharpe": 1.94, "calmar": 2.30, "wins": 0.47, "exposure": 0.40, "alpha": 0.55, "excess": 0.0022, "filled": 84, "orders": 100},
		{"variant": "K5_ens20_pos345", "scenario": "base", "net": 0.45, "annual": 0.65, "drawdown": -0.01, "sharpe": 1.98, "calmar": 2.65, "wins": 0.47, "exposure": 0.39, "alpha": 0.52, "excess": 0.0021, "filled": 82, "orders": 100},
		{"variant": "E0_base_take", "scenario": "base", "net": 0.25, "annual": 0.48, "drawdown": -0.01, "sharpe": 1.50, "calmar": 1.35, "wins": 0.46, "exposure": 0.40, "alpha": 0.40, "excess": 0.0017, "filled": 85, "orders": 100},
	]).to_csv(root / "r22/comparison.csv", index=False)
	pd.DataFrame([{"variant": "K5_deep_pay20", "scenario": "base", "daily_diff_bp": 5.28, "t_stat": 3.80, "ci_lo_bp": 2.53, "ci_hi_bp": 7.89}]).to_csv(root / "r22/paired.csv", index=False)
	pd.DataFrame([{"variant": "K5_deep_pay20", "peak": "2024-01-02", "trough": "2024-01-03", "drawdown": -0.01, "entry": 0.01, "first_night": -0.01, "other": -0.01}]).to_csv(root / "r22/drawdowns.csv", index=False)
	for v, n in (("K5_deep_pay20", 0.55), ("K5_ens20_pos345", 0.45), ("E0_base_take", 0.25)):
		pd.DataFrame([{"variant": v, "scenario": "base", "net": n, "annual": 0.65, "drawdown": -0.01, "sharpe": 1.95, "wins": 0.47, "exposure": 0.40, "filled": 84, "orders": 100}]).to_csv(root / f"r22/{v}/results.csv", index=False)

	# This release must read its own ledger even if the research archives are present.
	_write_ledger(root / "milesone-1/pay20/base_nav.csv", [1_020_000.0, 1_060_000.0, 1_710_000.0])
	_write_trades(root / "milesone-1/pay20/trades.csv")
	pd.DataFrame([
		{"name": "pay20", "scenario": "base", "net": 0.71, "filled": 84},
		{"name": "pay20", "scenario": "combined", "net": 0.32, "filled": 65},
	]).to_csv(root / "milesone-1/comparison.csv", index=False)

	# R23-25
	_write_ledger(root / "r23/selected/base_nav.csv", [1_070_000.0, 1_060_000.0, 1_700_000.0])
	_write_ledger(root / "r23/pos345_batch/base_nav.csv", [1_065_000.0, 1_060_000.0, 1_650_000.0])
	_write_ledger(root / "r23/pay20/base_nav.csv", [1_055_000.0, 1_045_000.0, 1_550_000.0])
	_write_trades(root / "r23/selected/trades.csv")
	pd.DataFrame([
		{"name": "selected", "scenario": "base", "entry": "pay20", "batch": "fee", "weight": "vol", "risk": "full", "net": 0.70, "annual": 0.87, "drawdown": -0.01, "sharpe": 2.36, "calmar": 3.63, "wins": 0.48, "exposure": 0.41, "alpha": 0.65, "excess": 0.0026, "filled": 84, "orders": 100, "sell_fee_bp": 10.49},
		{"name": "pos345_batch", "scenario": "base", "entry": "pos345", "batch": "fee", "weight": "vol", "risk": "full", "net": 0.65, "annual": 0.81, "drawdown": -0.01, "sharpe": 2.35, "calmar": 4.67, "wins": 0.48, "exposure": 0.40, "alpha": 0.62, "excess": 0.0025, "filled": 82, "orders": 100, "sell_fee_bp": 10.60},
		{"name": "pay20", "scenario": "base", "entry": "pay20", "batch": "minute", "weight": "vol", "risk": "full", "net": 0.55, "annual": 0.69, "drawdown": -0.01, "sharpe": 1.94, "calmar": 2.30, "wins": 0.47, "exposure": 0.40, "alpha": 0.55, "excess": 0.0022, "filled": 84, "orders": 100, "sell_fee_bp": 15.91},
	]).to_csv(root / "r23/comparison.csv", index=False)
	pd.DataFrame([{"name": "selected", "reference": "pay20", "scenario": "base", "daily_diff_bp": 4.24, "t_stat": 5.50, "ci_lo_bp": 2.67, "ci_hi_bp": 5.65}]).to_csv(root / "r23/paired.csv", index=False)
	pd.DataFrame([{"name": "selected", "peak": "2024-01-02", "trough": "2024-01-03", "drawdown": -0.01, "entry": 0.01, "first_night": -0.01, "other": -0.01}]).to_csv(root / "r23/drawdowns.csv", index=False)
	pd.DataFrame([{"entry": "pay20", "batch": "fee", "fixed_fills": 5901, "slices": 394485, "saving": 1562156.0, "proceeds_delta": 191682.0, "net_delta": 1753838.0}]).to_csv(root / "r23/fixed.csv", index=False)
	pd.DataFrame([{"name": "selected", "first_bp": -21.36, "later_bp": 3.20, "all_bp": -18.15, "carry_weight": 0.0688, "missing": 15, "worst_bp": -149.90}]).to_csv(root / "r23/nights.csv", index=False)
	pd.DataFrame([{"date": "2024-01-04", "name": "selected", "nav": 1_700_000.0, "cash": 1_700_000.0, "lots": 0}]).to_csv(root / "r23/runoff.csv", index=False)

	# R26-28
	_write_ledger(root / "r26/repair/base_nav.csv", [1_080_000.0, 1_070_000.0, 1_800_000.0])
	_write_ledger(root / "r26/selected/base_nav.csv", [1_068_000.0, 1_058_000.0, 1_680_000.0])
	_write_ledger(root / "r26/base/base_nav.csv", [1_070_000.0, 1_060_000.0, 1_700_000.0])
	_write_trades(root / "r26/repair/trades.csv")
	pd.DataFrame([
		{"name": "repair", "scenario": "base", "flow": "fee", "timing": "exit_15", "weight": "vol", "deep": "repair", "net": 0.80, "annual": 0.88, "drawdown": -0.01, "sharpe": 2.42, "calmar": 4.12, "wins": 0.49, "exposure": 0.41, "alpha": 0.65, "excess": 0.00265, "filled": 84, "orders": 100},
		{"name": "selected", "scenario": "base", "flow": "fee", "timing": "exit_15", "weight": "vol", "deep": "pay20", "net": 0.68, "annual": 0.87, "drawdown": -0.01, "sharpe": 2.39, "calmar": 3.85, "wins": 0.49, "exposure": 0.41, "alpha": 0.64, "excess": 0.00260, "filled": 84, "orders": 100},
		{"name": "base", "scenario": "base", "flow": "fee", "timing": "off", "weight": "vol", "deep": "pay20", "net": 0.70, "annual": 0.87, "drawdown": -0.01, "sharpe": 2.36, "calmar": 3.63, "wins": 0.48, "exposure": 0.41, "alpha": 0.65, "excess": 0.00264, "filled": 84, "orders": 100},
	]).to_csv(root / "r26/comparison.csv", index=False)
	pd.DataFrame([{"name": "repair", "scenario": "base", "daily_diff_bp": 0.15, "t_stat": 0.20, "ci_lo_bp": -1.32, "ci_hi_bp": 1.58}]).to_csv(root / "r26/paired.csv", index=False)
	pd.DataFrame([{"name": "repair", "peak": "2024-01-02", "trough": "2024-01-03", "drawdown": -0.01, "entry": 0.01, "first_night": -0.01, "other": -0.01}]).to_csv(root / "r26/drawdowns.csv", index=False)
	pd.DataFrame([{"name": "repair", "filled": 5901, "slices": 533077, "fee_saving": 93300.0, "gross_delta": -1855600.0, "net_delta": -1762300.0}]).to_csv(root / "r26/fixed.csv", index=False)
	pd.DataFrame([{"date": "2024-01-02", "name": "repair", "ts_code": "300001.SZ", "per_order": 0.019, "control_per_order": -0.003, "delta": 0.022}]).to_csv(root / "r26/pairs.csv", index=False)
	pd.DataFrame([{"year": 2026, "cutoff": 57, "model": "opening", "rows": 1000, "labels": 1000, "ic": 0.216, "last_train_exit": "2025-12-31"}]).to_csv(root / "r26/quality.csv", index=False)
	pd.DataFrame([{"date": "2024-01-04", "name": "repair", "nav": 1_800_000.0, "cash": 1_800_000.0, "lots": 0}]).to_csv(root / "r26/runoff.csv", index=False)

	# R1
	(root / "2026").mkdir(parents=True, exist_ok=True)
	pd.DataFrame({
		"Unnamed: 0": ["2026-01-05", "2026-01-06"],
		"union_fast": [1_010_000.0, 1_080_000.0],
		"union_daily": [990_000.0, 914_000.0],
		"benchmark": [1_005_000.0, 940_000.0],
	}).to_csv(root / "2026/nav.csv", index=False)
	pd.DataFrame([
		{"Unnamed: 0": "union_fast", "net": 0.08, "drawdown": -0.07, "sharpe": 0.82, "exposure": 0.12, "filled": 50, "orders": 200},
		{"Unnamed: 0": "union_daily", "net": -0.086, "drawdown": -0.24, "sharpe": -0.48, "exposure": 0.22, "filled": 80, "orders": 200},
	]).to_csv(root / "2026/summary.csv", index=False)
	(root / "candidate").mkdir(parents=True, exist_ok=True)
	pd.DataFrame([{"year": 2026, "scenario": "base", "net": 0.08, "drawdown": -0.07, "sharpe": 0.82}]).to_csv(root / "candidate/stress.csv", index=False)
	return root


def test_loader_covers_all_views_and_handles_missing_and_invalid(tmp_path):
	assert load_attack_husky_panel_results(tmp_path / "missing", "overview") is None
	with pytest.raises(ValueError, match="未知"):
		load_attack_husky_panel_results(tmp_path, "unknown_view")

	root = _build_mock_archive(tmp_path / "attack_husky")
	for spec in ATTACK_HUSKY_VIEWS.values():
		frames = load_attack_husky_panel_results(root, spec["key"])
		assert frames is not None, spec["key"]
		assert not frames.metrics.empty
		assert "Date" in frames.cumulative
		assert "Date" in frames.drawdown
		assert "score" in frames.metrics

	trades = read_attack_husky_trades(root / "r17_combine/K5_ml_exit/trades.csv")
	assert trades["标的"].tolist() == ["000001.SZ"]
	assert trades["数量"].tolist() == [10000]
	assert read_attack_husky_trades(root / "nonexistent.csv").empty

	# Invalid nav should raise ValueError
	bad_root = tmp_path / "bad"
	_write_ledger(bad_root / "volume/ledger.csv", [1_000_000.0, -10.0])
	with pytest.raises(ValueError, match="非正"):
		load_attack_husky_panel_results(bad_root, "r2_volume")


def test_attack_husky_streamlit_page_switching_and_fallback(tmp_path, monkeypatch):
	root = _build_mock_archive(tmp_path / "attack_husky")
	monkeypatch.setattr(strategy_pages, "ATTACK_HUSKY_OUTPUT_DIR", root)

	page = AppTest.from_string("from src.frames.strategy_pages import render_attack_husky_page\nrender_attack_husky_page()")
	page.run(timeout=10)
	assert not page.exception and not page.error

	views = page.segmented_control(key="attack_husky_view")
	assert views.options == [*ATTACK_HUSKY_VIEWS, "模拟盘盈亏"]
	assert views.value == "跨版本对比"
	# Cross-version summary table is rendered above the hero dashboard
	assert page.dataframe[0].value["版本"].tolist() == [
		"R2-3", "R2-3", "R4-7", "R8-11", "R12-16", "R17-21", "R17-21",
		"R22", "R22", "R22", "R23-25", "R23-25", "R26-28", "R26-28",
	]

	def chart_end() -> float:
		return json.loads(page.get("echarts_chart")[0].proto.spec)["series"][0]["data"][-1][-1]

	def show(view: str) -> list[str]:
		page.segmented_control(key="attack_husky_view").set_value(view).run()
		assert not page.exception and not page.error
		return [tab.label for tab in page.tabs]

	# Default primary in overview is R23-25 锁定方案 (selected) (1.70 -> +70%)
	assert chart_end() == pytest.approx(70.0)
	# Switch primary strategy in overview
	page.selectbox(key="attack_husky_overview_primary").set_value("R26-28 严格修复 (repair)").run()
	assert chart_end() == pytest.approx(80.0)

	assert {"年度收益", "压力测试", "累计净值"} <= set(show("milesone-1"))
	assert chart_end() == pytest.approx(71.0)

	# Switch through R26-28, R23-25, R22 and earlier version views
	r26_tabs = show("R26-28 动态修复")
	assert {"绩效对比", "年度收益", "压力测试", "配对检验", "回撤归因", "固定买单归因", "第五名配对", "期末余仓追踪", "模型质量"} <= set(r26_tabs)
	assert page.selectbox(key="attack_husky_r26_primary").value == "repair"
	assert chart_end() == pytest.approx(80.0)

	r23_tabs = show("R23-25 佣金分批")
	assert {"绩效对比", "年度收益", "压力测试", "配对检验", "回撤归因", "固定买单归因", "隔夜损益分解", "期末余仓追踪"} <= set(r23_tabs)
	assert page.selectbox(key="attack_husky_r23_primary").value == "selected"
	assert chart_end() == pytest.approx(70.0)

	r22_tabs = show("R22 分片复核")
	assert {"绩效对比", "年度收益", "压力测试", "配对检验", "回撤归因", "累计净值"} <= set(r22_tabs)
	assert page.selectbox(key="attack_husky_r22_primary").value == "K5_deep_pay20"
	assert chart_end() == pytest.approx(55.0)

	r17_tabs = show("R17-21 卖出融合")
	assert {"绩效对比", "年度收益", "压力测试", "配对检验", "回撤归因", "累计净值"} <= set(r17_tabs)
	assert page.selectbox(key="attack_husky_r17_combine_primary").value == "K5_ml_exit"
	assert chart_end() == pytest.approx(50.0)

	# Verify percent column formatting on metrics dataframe
	metrics_table = next(item for item in page.dataframe if "年化收益率" in item.value)
	assert json.loads(metrics_table.proto.columns)["年化收益率"]["type_config"]["format"] == "percent"

	assert "回撤归因" in show("R12-16 路径替补")
	assert "绩效对比" in show("R8-11 漂移限价")
	assert "压力测试" in show("R4-7 修复卖出")
	assert "年度收益" in show("R2-3 量价混合")
	r1_tabs = show("R1 首轮复现")
	assert {"R1 2026 检验", "R1 独立年起资"} <= set(r1_tabs)
	assert chart_end() == pytest.approx(8.0)

	# Missing directory fallback renders info + code without error
	monkeypatch.setattr(strategy_pages, "ATTACK_HUSKY_OUTPUT_DIR", tmp_path / "empty_dir")
	page.segmented_control(key="attack_husky_view").set_value("R17-21 卖出融合").run()
	assert not page.exception and not page.error
	assert not page.get("echarts_chart")
	assert "scripts.attack_husky.r22_audit" in page.code[0].value

	# 切换到模拟盘盈亏页（无归档时优雅提示）
	monkeypatch.setattr(strategy_pages, "load_attack_husky_daily_profit", lambda *args, **kwargs: pd.DataFrame())
	show("模拟盘盈亏")
	assert page.selectbox(key="attack_husky_paper_version").value == "milesone-1"
	assert any("暂无模拟盘净值记录" in item.value for item in page.info)


def test_attack_husky_highlighted_options_match_each_research_view():
	assert strategy_pages._attack_husky_highlighted_options(
		"overview",
		["R2-3 年更量价", "R23-25 锁定方案 (selected)", "R26-28 严格修复 (repair)", "R26-28 分层限价 (defensive)"],
	) == ["R23-25 锁定方案 (selected)", "R26-28 严格修复 (repair)", "R26-28 分层限价 (defensive)"]
	assert strategy_pages._attack_husky_highlighted_options(
		"r26", ["repair", "selected", "base", "defensive", "joint_gap"]
	) == ["repair", "selected", "defensive"]
	assert strategy_pages._attack_husky_highlighted_options(
		"r23", ["selected", "night", "pos345_batch", "pay20"]
	) == ["selected", "night", "pos345_batch"]
	assert strategy_pages._attack_husky_highlighted_options(
		"r22", ["K5_ml_exit", "K5_deep_pay20", "K5_ens20_pos345", "E0_base_take"]
	) == ["K5_deep_pay20", "K5_ens20_pos345"]
	assert strategy_pages._attack_husky_highlighted_options(
		"r1_baseline", ["union_fast", "union_depth", "union_daily", "active"]
	) == ["union_fast", "union_depth"]

	# 跨版本对比表 Styler 对优胜里程碑整行应用粗体样式，其余行保持常规字重
	table = pd.DataFrame([
		{"策略": "R2-3 年更量价", "版本": "R2-3", "年化收益率": 0.48},
		{"策略": "R23-25 锁定方案 (selected)", "版本": "R23-25", "年化收益率": 0.87},
		{"策略": "R26-28 分层限价 (defensive)", "版本": "R26-28", "年化收益率": 0.80},
	])
	rendered_css = strategy_pages._style_attack_husky_comparison(table).to_html()
	assert "font-weight: 700" in rendered_css
	assert "_row0_col0" not in rendered_css.split("</style>")[0]
	for row_idx in (1, 2):
		for col_idx in (0, 1, 2):
			assert f"_row{row_idx}_col{col_idx}" in rendered_css.split("</style>")[0]
