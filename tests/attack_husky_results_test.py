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
	assert page.dataframe[0].value["版本"].tolist() == ["R2-3", "R2-3", "R4-7", "R8-11", "R12-16", "R17-21", "R17-21"]

	def chart_end() -> float:
		return json.loads(page.get("echarts_chart")[0].proto.spec)["series"][0]["data"][-1][-1]

	def show(view: str) -> list[str]:
		page.segmented_control(key="attack_husky_view").set_value(view).run()
		assert not page.exception and not page.error
		return [tab.label for tab in page.tabs]

	# Default primary in overview is K5_ml_exit (1.50 -> +50%)
	assert chart_end() == pytest.approx(50.0)
	# Switch primary strategy in overview
	page.selectbox(key="attack_husky_overview_primary").set_value("R17-21 深低开甜区融合 (K5_deep_sw20)").run()
	assert chart_end() == pytest.approx(60.0)

	# Switch through individual version views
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
	assert "attack_husky_r17_audit" in page.code[0].value

	# 切换到模拟盘盈亏页（无归档时优雅提示）
	monkeypatch.setattr(strategy_pages, "load_attack_husky_daily_profit", lambda: pd.DataFrame())
	show("模拟盘盈亏")
	assert any("暂无模拟盘净值记录" in item.value for item in page.info)
