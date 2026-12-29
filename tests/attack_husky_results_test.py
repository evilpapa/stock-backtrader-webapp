"""Attack Husky 各版本回测归档加载与 Streamlit 页面展示测试（仅使用临时目录模拟数据）。"""

import json
from pathlib import Path

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from src.frames import strategy_pages
from src.utils import attack_husky_live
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
	_write_ledger(root / "milestone-1/pay20/base_nav.csv", [1_020_000.0, 1_060_000.0, 1_710_000.0])
	_write_trades(root / "milestone-1/pay20/trades.csv")
	pd.DataFrame([
		{"name": "pay20", "scenario": "base", "net": 0.71, "filled": 84},
		{"name": "pay20", "scenario": "combined", "net": 0.32, "filled": 65},
	]).to_csv(root / "milestone-1/comparison.csv", index=False)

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

	# R29-31 (scenario/variant)
	_write_ledger(root / "r29/full_57/history/nav.csv", [1_075_000.0, 1_065_000.0, 1_820_000.0])
	_write_ledger(root / "r29/full_57/base/nav.csv", [1_070_000.0, 1_060_000.0, 1_700_000.0])
	_write_trades(root / "r29/full_57/history/trades.csv")
	pd.DataFrame([
		{"variant": "history", "scenario": "full_57", "net": 0.82, "annual": 0.84, "drawdown": -0.01, "sharpe": 2.28, "wins": 0.48, "exposure": 0.41, "alpha": 0.63, "excess": 0.0025, "filled": 83, "orders": 100},
		{"variant": "base", "scenario": "full_57", "net": 0.70, "annual": 0.87, "drawdown": -0.01, "sharpe": 2.36, "wins": 0.48, "exposure": 0.41, "alpha": 0.65, "excess": 0.0026, "filled": 84, "orders": 100},
	]).to_csv(root / "r29/comparison.csv", index=False)
	pd.DataFrame([{"scenario": "full_57", "daily_diff_bp": -0.8, "t_stat": -0.5, "ci_lo_bp": -2.1, "ci_hi_bp": 0.5}]).to_csv(root / "r29/paired.csv", index=False)

	# R32-33 (scenario/name)
	_write_ledger(root / "r32/base/deep_wide/nav.csv", [1_082_000.0, 1_072_000.0, 1_840_000.0])
	_write_ledger(root / "r32/base/all_dynamic/nav.csv", [1_074_000.0, 1_068_000.0, 1_760_000.0])
	_write_ledger(root / "r32/base/base/nav.csv", [1_070_000.0, 1_060_000.0, 1_700_000.0])
	_write_trades(root / "r32/base/deep_wide/trades.csv")
	pd.DataFrame([
		{"name": "deep_wide", "scenario": "base", "net": 0.84, "annual": 0.91, "drawdown": -0.01, "sharpe": 2.40, "wins": 0.48, "exposure": 0.41, "alpha": 0.66, "excess": 0.0027, "filled": 84, "orders": 100},
		{"name": "all_dynamic", "scenario": "base", "net": 0.76, "annual": 0.86, "drawdown": -0.01, "sharpe": 2.35, "wins": 0.48, "exposure": 0.40, "alpha": 0.64, "excess": 0.0026, "filled": 82, "orders": 100},
		{"name": "base", "scenario": "base", "net": 0.70, "annual": 0.87, "drawdown": -0.01, "sharpe": 2.36, "wins": 0.48, "exposure": 0.41, "alpha": 0.65, "excess": 0.0026, "filled": 84, "orders": 100},
	]).to_csv(root / "r32/comparison.csv", index=False)
	pd.DataFrame([{"scenario": "base", "new": "deep_wide", "reference": "base", "daily_diff_bp": 1.1, "t_stat": 1.5, "ci_lo_bp": -0.2, "ci_hi_bp": 2.4}]).to_csv(root / "r32/paired.csv", index=False)

	# R34-35 (stage/mode)
	_write_ledger(root / "r34/full/deep_wide/nav.csv", [1_082_000.0, 1_072_000.0, 1_840_000.0])
	_write_ledger(root / "r34/full/raw18/nav.csv", [1_076_000.0, 1_070_000.0, 1_780_000.0])
	_write_ledger(root / "r34/full/base/nav.csv", [1_070_000.0, 1_060_000.0, 1_700_000.0])
	_write_trades(root / "r34/full/raw18/trades.csv")
	pd.DataFrame([
		{"stage": "full", "mode": "deep_wide", "net": 0.84, "annual": 0.91, "drawdown": -0.01, "sharpe": 2.40, "wins": 0.48, "exposure": 0.41, "alpha": 0.66, "excess": 0.0027, "filled": 84, "orders": 100},
		{"stage": "full", "mode": "raw18", "net": 0.78, "annual": 0.86, "drawdown": -0.01, "sharpe": 2.28, "wins": 0.48, "exposure": 0.40, "alpha": 0.63, "excess": 0.0025, "filled": 82, "orders": 100},
		{"stage": "full", "mode": "base", "net": 0.70, "annual": 0.87, "drawdown": -0.01, "sharpe": 2.36, "wins": 0.48, "exposure": 0.41, "alpha": 0.65, "excess": 0.0026, "filled": 84, "orders": 100},
	]).to_csv(root / "r34/comparison.csv", index=False)
	pd.DataFrame([{"stage": "full", "mode": "raw18", "daily_diff_bp": -0.4, "t_stat": -0.3, "ci_lo_bp": -1.8, "ci_hi_bp": 1.0}]).to_csv(root / "r34/paired.csv", index=False)

	# R36-37 (stage/mode; comparison also has base/deep_wide without local nav)
	_write_ledger(root / "r36/full/r37/nav.csv", [1_085_000.0, 1_075_000.0, 1_860_000.0])
	_write_ledger(root / "r36/full/r36/nav.csv", [1_080_000.0, 1_070_000.0, 1_810_000.0])
	_write_trades(root / "r36/full/r37/trades.csv")
	pd.DataFrame([
		{"stage": "full", "mode": "base", "net": 0.70, "annual": 0.87, "drawdown": -0.01, "sharpe": 2.36, "wins": 0.48, "exposure": 0.41, "alpha": 0.65, "excess": 0.0026, "filled": 84, "orders": 100},
		{"stage": "full", "mode": "r36", "net": 0.81, "annual": 0.89, "drawdown": -0.01, "sharpe": 2.40, "wins": 0.48, "exposure": 0.41, "alpha": 0.66, "excess": 0.0027, "filled": 84, "orders": 100},
		{"stage": "full", "mode": "r37", "net": 0.86, "annual": 0.93, "drawdown": -0.01, "sharpe": 2.48, "wins": 0.48, "exposure": 0.41, "alpha": 0.68, "excess": 0.0028, "filled": 85, "orders": 100},
	]).to_csv(root / "r36/comparison.csv", index=False)
	pd.DataFrame([{"stage": "full", "arm": "r37", "control": "base", "daily_diff_bp": 1.6, "t_stat": 2.1, "ci_lo_bp": 0.2, "ci_hi_bp": 3.0}]).to_csv(root / "r36/paired.csv", index=False)

	# R38-39 (stage/mode)
	_write_ledger(root / "r38/full/r37/nav.csv", [1_085_000.0, 1_075_000.0, 1_860_000.0])
	_write_ledger(root / "r38/full/r39/nav.csv", [1_083_000.0, 1_073_000.0, 1_850_000.0])
	_write_ledger(root / "r38/full/r38/nav.csv", [1_081_000.0, 1_072_000.0, 1_830_000.0])
	_write_trades(root / "r38/full/r39/trades.csv")
	pd.DataFrame([
		{"stage": "full", "mode": "r37", "net": 0.86, "annual": 0.93, "drawdown": -0.01, "sharpe": 2.48, "wins": 0.48, "exposure": 0.41, "alpha": 0.68, "excess": 0.0028, "filled": 85, "orders": 100},
		{"stage": "full", "mode": "r39", "net": 0.85, "annual": 0.91, "drawdown": -0.01, "sharpe": 2.42, "wins": 0.48, "exposure": 0.41, "alpha": 0.67, "excess": 0.0027, "filled": 85, "orders": 100},
		{"stage": "full", "mode": "r38", "net": 0.83, "annual": 0.90, "drawdown": -0.01, "sharpe": 2.44, "wins": 0.48, "exposure": 0.40, "alpha": 0.66, "excess": 0.0027, "filled": 84, "orders": 100},
	]).to_csv(root / "r38/comparison.csv", index=False)
	pd.DataFrame([{"stage": "full", "arm": "r39", "base": "r37", "daily_diff_bp": -0.3, "t_stat": -0.4, "ci_lo_bp": -1.5, "ci_hi_bp": 0.9}]).to_csv(root / "r38/paired.csv", index=False)

	# R40-41 (stage/mode)
	_write_ledger(root / "r40/full/r37/nav.csv", [1_085_000.0, 1_075_000.0, 1_860_000.0])
	_write_ledger(root / "r40/full/r40/nav.csv", [1_072_000.0, 1_068_000.0, 1_750_000.0])
	_write_ledger(root / "r40/full/r41/nav.csv", [1_071_000.0, 1_066_000.0, 1_740_000.0])
	_write_trades(root / "r40/full/r40/trades.csv")
	pd.DataFrame([
		{"stage": "full", "mode": "r37", "net": 0.86, "annual": 0.93, "drawdown": -0.01, "sharpe": 2.48, "wins": 0.48, "exposure": 0.41, "alpha": 0.68, "excess": 0.0028, "filled": 85, "orders": 100},
		{"stage": "full", "mode": "r40", "net": 0.75, "annual": 0.84, "drawdown": -0.01, "sharpe": 2.45, "wins": 0.48, "exposure": 0.37, "alpha": 0.63, "excess": 0.0025, "filled": 80, "orders": 100},
		{"stage": "full", "mode": "r41", "net": 0.74, "annual": 0.83, "drawdown": -0.01, "sharpe": 2.43, "wins": 0.48, "exposure": 0.38, "alpha": 0.62, "excess": 0.0025, "filled": 81, "orders": 100},
	]).to_csv(root / "r40/comparison.csv", index=False)
	pd.DataFrame([{"stage": "full", "arm": "r40", "control": "r37", "daily_diff_bp": -1.2, "t_stat": -1.4, "ci_lo_bp": -2.8, "ci_hi_bp": 0.4}]).to_csv(root / "r40/paired.csv", index=False)

	# R42-43 (stage/mode + drawdown_legs.csv)
	_write_ledger(root / "r42/full/joint/nav.csv", [1_090_000.0, 1_080_000.0, 1_900_000.0])
	_write_ledger(root / "r42/full/r42/nav.csv", [1_088_000.0, 1_078_000.0, 1_880_000.0])
	_write_ledger(root / "r42/full/r43/nav.csv", [1_086_000.0, 1_076_000.0, 1_865_000.0])
	_write_ledger(root / "r42/full/r37/nav.csv", [1_085_000.0, 1_075_000.0, 1_860_000.0])
	_write_trades(root / "r42/full/joint/trades.csv")
	pd.DataFrame([
		{"mode": "joint", "stage": "full", "net": 0.90, "annual": 1.00, "drawdown": -0.01, "sharpe": 2.52, "wins": 0.49, "exposure": 0.41, "alpha": 0.71, "excess": 0.0029, "filled": 85, "orders": 100},
		{"mode": "r42", "stage": "full", "net": 0.88, "annual": 0.98, "drawdown": -0.01, "sharpe": 2.48, "wins": 0.49, "exposure": 0.41, "alpha": 0.70, "excess": 0.0029, "filled": 85, "orders": 100},
		{"mode": "r43", "stage": "full", "net": 0.865, "annual": 0.94, "drawdown": -0.01, "sharpe": 2.51, "wins": 0.48, "exposure": 0.41, "alpha": 0.69, "excess": 0.0028, "filled": 84, "orders": 100},
		{"mode": "r37", "stage": "full", "net": 0.86, "annual": 0.93, "drawdown": -0.01, "sharpe": 2.48, "wins": 0.48, "exposure": 0.41, "alpha": 0.68, "excess": 0.0028, "filled": 85, "orders": 100},
	]).to_csv(root / "r42/comparison.csv", index=False)
	pd.DataFrame([{"stage": "full", "arm": "joint", "control": "r37", "daily_diff_bp": 1.9, "t_stat": 2.5, "ci_lo_bp": 0.4, "ci_hi_bp": 3.4}]).to_csv(root / "r42/paired.csv", index=False)
	pd.DataFrame([{"arm": "joint", "period": "full", "peak": "2024-01-02", "trough": "2024-01-03", "drawdown": -0.01, "entry": 0.01, "first_night": -0.01, "other": -0.01}]).to_csv(root / "r42/drawdown_legs.csv", index=False)

	# R44-45 (stage/arm + drawdowns.csv)
	_write_ledger(root / "r44/full/joint/nav.csv", [1_095_000.0, 1_085_000.0, 1_950_000.0])
	_write_ledger(root / "r44/full/r45/nav.csv", [1_093_000.0, 1_083_000.0, 1_930_000.0])
	_write_ledger(root / "r44/full/r44/nav.csv", [1_089_000.0, 1_082_000.0, 1_890_000.0])
	_write_ledger(root / "r44/full/r42/nav.csv", [1_088_000.0, 1_078_000.0, 1_880_000.0])
	_write_trades(root / "r44/full/joint/trades.csv")
	pd.DataFrame([
		{"stage": "full", "arm": "joint", "net": 0.95, "annual": 1.02, "drawdown": -0.01, "sharpe": 2.61, "wins": 0.49, "exposure": 0.42, "alpha": 0.72, "excess": 0.0030, "filled": 85, "orders": 100},
		{"stage": "full", "arm": "r45", "net": 0.93, "annual": 1.01, "drawdown": -0.01, "sharpe": 2.56, "wins": 0.49, "exposure": 0.42, "alpha": 0.71, "excess": 0.0030, "filled": 85, "orders": 100},
		{"stage": "full", "arm": "r44", "net": 0.89, "annual": 0.98, "drawdown": -0.01, "sharpe": 2.53, "wins": 0.49, "exposure": 0.41, "alpha": 0.70, "excess": 0.0029, "filled": 85, "orders": 100},
		{"stage": "full", "arm": "r42", "net": 0.88, "annual": 0.98, "drawdown": -0.01, "sharpe": 2.48, "wins": 0.49, "exposure": 0.41, "alpha": 0.70, "excess": 0.0029, "filled": 85, "orders": 100},
	]).to_csv(root / "r44/comparison.csv", index=False)
	pd.DataFrame([{"stage": "full", "arm": "joint", "ref": "r42", "daily_diff_bp": 1.1, "t_stat": 2.2, "ci_lo_bp": 0.1, "ci_hi_bp": 2.1}]).to_csv(root / "r44/paired.csv", index=False)
	pd.DataFrame([{"arm": "joint", "peak": "2024-01-02", "trough": "2024-01-03", "drawdown": -0.01, "entry": 0.01, "first_night": -0.01, "other": -0.01}]).to_csv(root / "r44/drawdowns.csv", index=False)

	# milestone-2 (R42+44+45, arm=joint + multiple scenarios including 5M capital & shorter recent)
	_write_ledger(root / "milestone-2/full/joint/nav.csv", [1_096_000.0, 1_086_000.0, 1_960_000.0])
	_write_ledger(root / "milestone-2/mixed/joint/nav.csv", [1_060_000.0, 1_050_000.0, 1_620_000.0])
	_write_ledger(root / "milestone-2/capital5m/joint/nav.csv", [5_250_000.0, 5_200_000.0, 7_500_000.0])
	_write_ledger(root / "milestone-2/early/joint/nav.csv", [1_050_000.0, 1_040_000.0, 1_520_000.0])
	_write_ledger(root / "milestone-2/pressure/joint/nav.csv", [1_030_000.0, 1_020_000.0, 1_320_000.0])
	_write_ledger(root / "milestone-2/recent/joint/nav.csv", [1_010_000.0, 1_150_000.0])
	_write_trades(root / "milestone-2/full/joint/trades.csv")
	pd.DataFrame([
		{"stage": "full", "arm": "r42", "net": 0.88, "annual": 0.98, "drawdown": -0.01, "sharpe": 2.48, "wins": 0.49, "exposure": 0.41, "alpha": 0.70, "excess": 0.0029, "filled": 85, "orders": 100},
		{"stage": "full", "arm": "joint", "net": 0.96, "annual": 1.02, "drawdown": -0.01, "sharpe": 2.61, "wins": 0.49, "exposure": 0.42, "alpha": 0.72, "excess": 0.0030, "filled": 85, "orders": 100},
		{"stage": "mixed", "arm": "joint", "net": 0.62, "annual": 0.80, "drawdown": -0.01, "sharpe": 2.18, "wins": 0.48, "exposure": 0.41, "alpha": 0.60, "excess": 0.0024, "filled": 84, "orders": 100},
		{"stage": "capital5m", "arm": "joint", "net": 0.50, "annual": 0.78, "drawdown": -0.01, "sharpe": 2.66, "wins": 0.48, "exposure": 0.39, "alpha": 0.58, "excess": 0.0023, "filled": 84, "orders": 100},
		{"stage": "early", "arm": "joint", "net": 0.52, "annual": 0.66, "drawdown": -0.01, "sharpe": 1.99, "wins": 0.47, "exposure": 0.40, "alpha": 0.51, "excess": 0.0021, "filled": 82, "orders": 100},
		{"stage": "pressure", "arm": "joint", "net": 0.32, "annual": 0.48, "drawdown": -0.01, "sharpe": 1.54, "wins": 0.46, "exposure": 0.38, "alpha": 0.39, "excess": 0.0016, "filled": 80, "orders": 100},
		{"stage": "recent", "arm": "joint", "net": 0.15, "annual": 0.64, "drawdown": -0.01, "sharpe": 1.67, "wins": 0.47, "exposure": 0.41, "alpha": 0.45, "excess": 0.0019, "filled": 20, "orders": 24},
	]).to_csv(root / "milestone-2/comparison.csv", index=False)
	pd.DataFrame([{"stage": "full", "arm": "joint", "ref": "r42", "daily_diff_bp": 1.1, "t_stat": 2.2, "ci_lo_bp": 0.1, "ci_hi_bp": 2.1}]).to_csv(root / "milestone-2/paired.csv", index=False)
	pd.DataFrame([{"arm": "joint", "peak": "2024-01-02", "trough": "2024-01-03", "drawdown": -0.01, "entry": 0.01, "first_night": -0.01, "other": -0.01}]).to_csv(root / "milestone-2/drawdowns.csv", index=False)
	(root / "milestone-2/release.json").write_text(
		json.dumps({"version": "milestone-2", "strategy_id": "attack_husky_milestone_2", "start": "2026-12-30", "capital": 1_000_000, "source": "r44", "arm": "joint"}),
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

	# Verify milestone-2 normalizes capital5m by 5M and keeps full 3-day horizon without recent truncation
	m2 = load_attack_husky_panel_results(root, "milestone-2")
	assert m2 is not None
	assert len(m2.cumulative) == 3
	m2_cap5m = m2.metrics.loc[m2.metrics["策略"] == "capital5m"].iloc[0]
	assert m2_cap5m["累计收益率"] == pytest.approx(0.50)
	assert len(m2.details["recent_nav"]) == 2
	assert set(m2.details["stress"]["arm"]) == {"joint"}
	assert m2.metadata["release"]["strategy_id"] == "attack_husky_milestone_2"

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
	assert views.options[0] == "跨版本对比"
	assert views.options.index("milestone-1") == views.options.index("R26-28 动态修复") - 1
	assert views.value == "milestone-2"

	def chart_end() -> float:
		return json.loads(page.get("echarts_chart")[0].proto.spec)["series"][0]["data"][-1][-1]

	def show(view: str) -> list[str]:
		page.segmented_control(key="attack_husky_view").set_value(view).run()
		assert not page.exception and not page.error
		return [tab.label for tab in page.tabs]

	# Default view is milestone-2 (joint: 1.96 -> +96%)
	assert page.selectbox(key="attack_husky_milestone-2_primary").value == "joint"
	assert chart_end() == pytest.approx(96.0)
	m2_tabs = [tab.label for tab in page.tabs]
	assert {"绩效对比", "年度收益", "压力测试", "方案消融对照", "2026 近期重置", "配对检验", "回撤归因"} <= set(m2_tabs)

	# Switch to overview: cross-version summary table + preferred milestone-2 (joint)
	show("跨版本对比")
	assert page.dataframe[0].value["版本"].tolist() == [
		"R2-3", "R2-3", "R4-7", "R8-11", "R12-16", "R17-21", "R17-21",
		"R22", "R22", "R22", "R23-25", "R23-25", "R26-28", "R26-28",
		"R29-31", "R32-33", "R34-35", "R36-37", "R38-39", "R40-41", "R42-43", "R44-45", "milestone-2",
	]
	assert page.selectbox(key="attack_husky_overview_primary").value == "milestone-2 (joint)"
	assert chart_end() == pytest.approx(96.0)
	# Switch primary strategy in overview
	page.selectbox(key="attack_husky_overview_primary").set_value("R26-28 严格修复 (repair)").run()
	assert chart_end() == pytest.approx(80.0)

	assert {"年度收益", "压力测试", "累计净值"} <= set(show("milestone-1"))
	assert chart_end() == pytest.approx(71.0)

	# Switch through R44-45 down to R29-31
	for view_name, view_key, expected_primary, expected_end in (
		("R44-45 快卖否决", "r44", "joint", 95.0),
		("R42-43 承接流动性", "r42", "joint", 90.0),
		("R40-41 弱市切换", "r40", "r37", 86.0),
		("R38-39 多点校准", "r38", "r37", 86.0),
		("R36-37 容量换票", "r36", "r37", 86.0),
		("R34-35 延迟替补", "r34", "deep_wide", 84.0),
		("R32-33 深池扩池", "r32", "deep_wide", 84.0),
		("R29-31 触板修复", "r29", "history", 82.0),
	):
		tabs = show(view_name)
		assert {"绩效对比", "年度收益", "压力测试", "配对检验"} <= set(tabs)
		assert page.selectbox(key=f"attack_husky_{view_key}_primary").value == expected_primary
		assert chart_end() == pytest.approx(expected_end)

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

	# 切换到模拟盘盈亏页（无归档时优雅提示，milestone-2 显示待运行）
	m2_state_dir = tmp_path / "trading" / attack_husky_live.MILESTONE_2_STRATEGY_ID
	monkeypatch.setattr(strategy_pages, "MILESTONE_2_STATE_DIR", m2_state_dir)
	monkeypatch.setattr(strategy_pages, "PAPER_STATE_DIR", tmp_path / "trading" / "milestone_1_empty")
	show("模拟盘盈亏")
	paper_box = page.selectbox(key="attack_husky_paper_version")
	assert paper_box.value == "milestone-1"
	assert {"milestone-1", "milestone-2", "v2_vol50_shadow", "R22 历史"} <= set(paper_box.options)
	assert any("暂无模拟盘净值记录" in item.value for item in page.info)

	# 切换到 milestone-2（2026-12-30 开跑，无净值时显示待运行）
	paper_box.set_value("milestone-2").run()
	assert not page.exception and not page.error
	assert any("待运行" in item.value and "2026-12-30" in item.value for item in page.info)

	# 写入合成净值后，milestone-2 正确从独立目录与标识读取并展示盈亏
	m2_state_dir.mkdir(parents=True, exist_ok=True)
	pd.DataFrame([
		{
			"trade_date": "2026-12-30",
			"account_id": strategy_pages.DEFAULT_SIM_ACCOUNT_ID,
			"strategy_id": attack_husky_live.MILESTONE_2_STRATEGY_ID,
			"initial_cash": 1_000_000.0,
			"units": 1_000_000.0,
			"net_flow": 0.0,
			"equity": 1_012_500.0,
			"nav": 1.0125,
			"unresolved_count": 0,
			"reconciliation_ok": True,
			"updated_at": "2026-12-30T16:05:00+08:00",
		}
	]).to_csv(m2_state_dir / "daily_nav_log.csv", index=False)
	page.run()
	assert not page.exception and not page.error
	assert any(m.label == "累计盈亏" and "+12,500.00" in m.value for m in page.metric)


def test_attack_husky_highlighted_options_match_each_research_view():
	assert strategy_pages._attack_husky_highlighted_options(
		"milestone-2", ["joint", "mixed", "capital5m"]
	) == ["joint"]
	assert strategy_pages._attack_husky_highlighted_options(
		"overview",
		["R2-3 年更量价", "milestone-2 (joint)", "R44-45 联合方案 (joint)", "R23-25 锁定方案 (selected)", "R26-28 严格修复 (repair)", "R26-28 分层限价 (defensive)"],
	) == ["milestone-2 (joint)", "R44-45 联合方案 (joint)", "R23-25 锁定方案 (selected)", "R26-28 严格修复 (repair)", "R26-28 分层限价 (defensive)"]
	assert strategy_pages._attack_husky_highlighted_options(
		"r44", ["joint", "r45", "r44", "r42"]
	) == ["joint", "r45", "r44"]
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
