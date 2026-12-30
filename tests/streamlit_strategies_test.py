"""所有接入 Streamlit 页面的策略配置、服务层与渲染分发单元测试（仅使用模拟数据）。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
from streamlit.testing.v1 import AppTest

import app
from src.charts.results import draw_multi_line
from src.frames.summary import (
	_annual_return_from_row,
	_cumulative_return_from_row,
	_max_drawdown_from_row,
	_ratio_from_row,
)
from src.strategy_catalog import APP_STRATEGIES, STRATEGIES
from src.strategy_evaluation import evaluate_returns
from src.utils.datahub_universe import StockUniverseSnapshot
from src.utils.load import load_strategy
from src.utils.mysterious_spiral_backtest import (
	load_mysterious_spiral_results,
	run_mysterious_spiral_backtest,
)
from src.utils.research_strategy_backtest import (
	discover_intraday_result_dirs,
	load_free_cash_flow_account_results,
	load_free_cash_flow_results,
	load_index_timing_results,
	load_intraday_all_factor_results,
	load_micro_cap_timing_results,
	load_sector_rotation_dual_results,
	load_turnover_stability_results,
	run_index_timing_backtest,
)
from src.utils.schemas import DataSourceParams
from src.utils.small_cap_backtest import (
	load_small_cap_results,
	run_small_cap_page_backtest,
)


def _make_upper_ohlcv(closes: list[float], start: str = "2023-01-02") -> pd.DataFrame:
	dates = pd.bdate_range(start, periods=len(closes))
	close = np.array(closes, dtype=float)
	return pd.DataFrame(
		{
			"Open": close * 0.999,
			"High": close * 1.01,
			"Low": close * 0.99,
			"Close": close,
			"Volume": 1_000_000.0,
		},
		index=dates,
	)


def _make_small_cap_bar(base: float, daily_ret: float, periods: int = 80) -> pd.DataFrame:
	dates = pd.bdate_range("2024-01-02", periods=periods)
	closes = [base * (1.0 + daily_ret) ** i for i in range(periods)]
	return pd.DataFrame(
		{
			"date": dates,
			"open": closes,
			"high": [c * 1.01 for c in closes],
			"low": [c * 0.99 for c in closes],
			"close": closes,
			"volume": [10_000_000.0 / c for c in closes],
			"amount": 10_000_000.0,
		}
	)


class StreamlitStrategiesIntegrationTest(unittest.TestCase):
	"""验证 strategy.yaml、app.py 策略分发以及新增策略服务层。"""

	def test_single_symbol_page_caches_data_and_backtest_by_input(self):
		prices = _make_small_cap_bar(100.0, 0.01)
		prices["date"] += pd.Timedelta(hours=15)
		app._cached_stock_df.clear()
		app._cached_backtrader.clear()
		self.addCleanup(app._cached_stock_df.clear)
		self.addCleanup(app._cached_backtrader.clear)
		with (
			patch("src.utils.processing.DataHubClient.history_ohlcv", return_value=prices) as fetch,
			patch("src.utils.etf_momentum_backtest.load_etf_momentum_results", return_value=None),
			patch("src.utils.processing.DataHubClient.close") as close,
			patch("src.utils.processing.evaluate_returns", wraps=evaluate_returns) as evaluate,
		):
			page = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run()
			self.assertFalse(page.exception)
			self.assertEqual(page.sidebar.selectbox[0].options[-2:], ["Ma · 单均线", "MaCross · 双均线"])
			page.sidebar.selectbox[0].set_value("Ma").run()
			self.assertFalse(page.exception)
			self.assertEqual(len(page.get("echarts_chart")), 1)
			next(control for control in page.number_input if control.label == "max maperiod").set_value(12)
			page.button[0].click().run()
			self.assertFalse(page.exception)
			self.assertEqual(len(page.get("echarts_chart")), 4)
			page.multiselect(key="scan_Ma_benchmarks_select").unselect("标的买入持有").run()
			self.assertFalse(page.exception)
			self.assertEqual(len(page.get("echarts_chart")), 4)
			self.assertEqual(len(page.dataframe[0].value), 2)
			self.assertEqual((fetch.call_count, evaluate.call_count), (1, 2))

			page.button[0].click().run()
			self.assertFalse(page.exception)
			self.assertEqual((fetch.call_count, evaluate.call_count), (1, 2))

			next(control for control in page.sidebar.number_input if control.label == "stake").set_value(110)
			page.button[0].click().run()
			self.assertFalse(page.exception)
			self.assertEqual((fetch.call_count, evaluate.call_count), (1, 4))
			close.assert_called_once_with()
			page.sidebar.selectbox[0].set_value("MaCross").run()
			page.button[0].click().run()
			self.assertFalse(page.exception)
			self.assertEqual(len(page.get("echarts_chart")), 4)

	def test_backtest_result_renderers_preserve_native_chart_options(self):
		def render_results():
			import pandas as pd

			from app import render_strategy_result_frames
			from src.frames.strategy_pages import _render_nav_and_drawdown
			from src.utils.etf_momentum_backtest import EtfMomentumFrames

			dates = ["2024-01-02", "2024-01-03"]
			cumulative = pd.DataFrame({"Date": dates, "模拟策略": [1.0, 0.9]})
			drawdown = pd.DataFrame({"Date": dates, "模拟策略": [0.0, -0.1]})
			weights = pd.DataFrame({"Date": dates, "模拟标的": [0.5, 0.8], "权重合计": [0.5, 0.8]})
			render_strategy_result_frames(
				EtfMomentumFrames(pd.DataFrame(), pd.DataFrame(), cumulative, drawdown, weights),
			)
			_render_nav_and_drawdown(cumulative, drawdown, nav_title="研究净值", dd_title="研究回撤")

		rendered = AppTest.from_function(render_results).run()

		self.assertFalse(rendered.exception)
		specs = {chart.proto.alt: json.loads(chart.proto.spec) for chart in rendered.get("echarts_chart")}
		self.assertCountEqual(specs, ["累计净值", "回撤", "每日持仓权重", "研究净值", "研究回撤"])
		self.assertEqual(specs["每日持仓权重"]["series"][0]["stack"], "weights")
		self.assertEqual([item["type"] for item in specs["累计净值"]["dataZoom"]], ["inside", "slider"])
		self.assertEqual(specs["研究回撤"]["series"][0]["data"][-1], ["2024-01-03", -0.1])

	def test_all_yaml_strategies_have_valid_dispatch_and_labels(self):
		"""每个配置在 strategy.yaml 的策略都必须有对应自定义页面或有效单标的策略类。"""
		yaml_strategies = load_strategy("src/config/strategy.yaml")
		self.assertEqual(set(yaml_strategies), set(APP_STRATEGIES))
		self.assertEqual(set(yaml_strategies), set(app.STRATEGY_LABELS))
		self.assertLessEqual(set(app.CUSTOM_STRATEGY_RENDERERS), set(yaml_strategies))
		strategy_module = import_module("src.strategy")
		for key, definition in APP_STRATEGIES.items():
			self.assertEqual(definition.strategy_id in STRATEGIES, definition.kind is not None)
			if key not in app.CUSTOM_STRATEGY_RENDERERS:
				self.assertEqual(definition.class_name, f"{key}Strategy")
				strategy_class = getattr(strategy_module, definition.class_name)
				parameters = set(strategy_class.params._getkeys())
				configured = [entry["name"] for entry in yaml_strategies[key]]
				self.assertEqual(len(configured), len(set(configured)), key)
				self.assertLessEqual(set(configured), parameters, key)

	def test_strategy_pages_show_the_preserved_profile_identity_and_labels(self):
		with (
			patch("src.utils.processing.DataHubClient.history_ohlcv", return_value=_make_small_cap_bar(100.0, 0.01)),
			patch("src.utils.etf_momentum_backtest.load_etf_momentum_results", return_value=None),
			patch("src.frames.strategy_management.load_profiles", side_effect=lambda defaults, path: defaults),
			patch("src.frames.strategy_management.portfolio_accounts", return_value={}),
		):
			page = AppTest.from_file(Path(__file__).resolve().parents[1] / "app.py").run()
			self.assertFalse(page.exception)
			self.assertIn("SmallCap · 全市场小市值选股", page.sidebar.selectbox[0].options)
			self.assertFalse(page.sidebar.radio)
			page.segmented_control(key="app_page").set_value("策略管理").run()
			self.assertFalse(page.exception)
			profiles = page.selectbox(key="managed_strategy")
			self.assertIn("量稳换手率(STR/SCR) · turnover_stability", profiles.options)
			profiles.set_value("small_cap").run()
			self.assertFalse(page.exception)
			self.assertEqual(page.subheader[0].value, "全市场小市值选股")

	def test_summary_metric_parsers_handle_research_and_backtrader_schemas(self):
		"""摘要卡片字段解析需兼容研究脚本（中文简称）与 Backtrader 输出。"""
		research_row = {"年化收益": 0.18, "累计收益": 1.25, "最大回撤": 0.22, "夏普": 1.4, "卡玛": 0.82}
		self.assertAlmostEqual(_annual_return_from_row(research_row), 0.18)
		self.assertAlmostEqual(_cumulative_return_from_row(research_row), 1.25)
		self.assertAlmostEqual(_max_drawdown_from_row(research_row), -0.22)
		self.assertAlmostEqual(_ratio_from_row(research_row, ["夏普比率", "夏普"]), 1.4)
		self.assertAlmostEqual(_ratio_from_row(research_row, ["卡玛比率", "卡玛"]), 0.82)

		nav_row = {"累计净值": 2.5}
		self.assertAlmostEqual(_cumulative_return_from_row(nav_row), 1.5)

	def test_draw_multi_line_converts_nan_to_none(self):
		"""折线图序列化前应把 NaN 转为 None，防止前端 JSON 解析失败。"""
		df = pd.DataFrame({"Date": ["2024-01-01", "2024-01-02"], "val": [np.nan, 1.23]})
		chart = draw_multi_line(df, "test")
		series_data = chart.options["series"][0]["data"]
		self.assertIsNone(series_data[0][1])
		self.assertAlmostEqual(series_data[1][1], 1.23)

	def test_mysterious_spiral_backtest_and_reload(self):
		"""神秘螺旋回测服务应输出完整结果表并支持重新加载。"""
		with tempfile.TemporaryDirectory() as tmp:
			out = Path(tmp)
			assets = [
				{"symbol": "AAA.SH", "name": "标的A"},
				{"symbol": "BBB.SZ", "name": "标的B"},
				{"symbol": "CCC.SH", "name": "标的C"},
			]
			price_data = {
				"AAA.SH": _make_upper_ohlcv([10.0 * (1.003 ** i) for i in range(140)]),
				"BBB.SZ": _make_upper_ohlcv([10.0 * (1.001 ** i) for i in range(140)]),
				"CCC.SH": _make_upper_ohlcv([10.0 * (0.999 ** i) for i in range(140)]),
			}
			frames = run_mysterious_spiral_backtest(
				assets=assets,
				start_date="2023-01-02",
				end_date="2023-07-20",
				initial_cash=500_000.0,
				rps_window=20,
				td_lookback=10,
				td_bonus=25.0,
				top_n=2,
				output_dir=out,
				price_data=price_data,
			)
			self.assertEqual(frames.metrics["策略"].tolist(), ["神秘螺旋策略", "等权重组合"])
			self.assertTrue(frames.metrics["score"].between(0, 100).all())
			self.assertFalse(frames.cumulative.empty)
			self.assertFalse(frames.drawdown.empty)
			reloaded = load_mysterious_spiral_results(out)
			self.assertIsNotNone(reloaded)
			self.assertEqual(reloaded.metrics["策略"].tolist(), ["神秘螺旋策略", "等权重组合"])

	def test_small_cap_page_backtest_and_reload(self):
		"""Small Cap V3 页面回测服务应生成指标、净值、回撤并落盘复用。"""
		with tempfile.TemporaryDirectory() as tmp:
			out = Path(tmp)
			as_of = pd.Timestamp("2024-03-01")
			snapshot = StockUniverseSnapshot(
				as_of,
				pd.DataFrame(
					[
						{
							"code": "600001.SH",
							"name": "小盘A",
							"listing_date": "20200101",
							"is_st": False,
							"is_suspended": False,
							"is_delisted": False,
							"float_shares": 1e8,
							"float_market_cap": 10.0,
						},
						{
							"code": "600002.SH",
							"name": "小盘B",
							"listing_date": "20200101",
							"is_st": False,
							"is_suspended": False,
							"is_delisted": False,
							"float_shares": 1e8,
							"float_market_cap": 18.0,
						},
					]
				),
			)
			price_data = {
				"600001.SH": _make_small_cap_bar(10.0, 0.002, periods=80),
				"600002.SH": _make_small_cap_bar(12.0, 0.001, periods=80),
			}
			frames = run_small_cap_page_backtest(
				start_date="2024-03-01",
				end_date="2024-04-25",
				initial_cash=200_000.0,
				stock_num=1,
				pool_num=10,
				rebalance_days=5,
				min_cap=5.0,
				max_cap=50.0,
				output_dir=out,
				price_data=price_data,
				snapshots={as_of: snapshot},
			)
			self.assertEqual(len(frames.metrics), 1)
			self.assertFalse(frames.cumulative.empty)
			self.assertTrue((out / "performance_metrics.csv").exists())
			reloaded = load_small_cap_results(out)
			self.assertIsNotNone(reloaded)
			self.assertFalse(reloaded.universe_snapshot.empty)

	def test_research_loaders_with_synthetic_files(self):
		"""验证 6 个研究型策略的结果加载与评分补算逻辑（完全使用临时模拟文件）。"""
		dates = pd.bdate_range("2024-01-02", periods=60)
		nav_a = np.cumprod(np.full(len(dates), 1.002))
		nav_b = np.cumprod(np.full(len(dates), 1.001))

		with tempfile.TemporaryDirectory() as tmp:
			root = Path(tmp)

			# 1. SectorRotationDual
			dual_dir = root / "dual"
			dual_dir.mkdir()
			pd.DataFrame({"策略": ["双轮配置"], "总收益": [0.2], "年化收益": [0.1], "最大回撤": [-0.1], "夏普": [1.0]}).to_csv(
				dual_dir / "summary.csv", index=False
			)
			pd.DataFrame({"Date": dates.strftime("%Y-%m-%d"), "双轮配置": nav_a}).to_csv(dual_dir / "nav.csv", index=False)
			pd.DataFrame({"Date": dates.strftime("%Y-%m-%d"), "w": 0.5, "heat_active": 1.0}).to_csv(
				dual_dir / "weights.csv", index=False
			)
			dual = load_sector_rotation_dual_results(dual_dir)
			self.assertIsNotNone(dual)
			self.assertIn("score", dual.metrics.columns)

			# 2. FreeCashFlow + Account
			fcf_dir = root / "fcf"
			fcf_dir.mkdir()
			pd.DataFrame({"Unnamed: 0": ["增强-FCF加权"], "年化收益": [0.15], "最大回撤": [0.2], "夏普比率": [1.1], "卡玛比率": [0.75]}).to_csv(
				fcf_dir / "performance_metrics.csv", index=False
			)
			pd.DataFrame({"trade_date": dates.strftime("%Y-%m-%d"), "增强-FCF加权": nav_a}).to_csv(
				fcf_dir / "cumulative_returns.csv", index=False
			)
			fcf = load_free_cash_flow_results(fcf_dir)
			self.assertIsNotNone(fcf)
			self.assertTrue(fcf.metrics["score"].notna().all())

			acc_dir = fcf_dir / "account_sim"
			acc_dir.mkdir()
			pd.DataFrame({"scenario": ["25只-约束"], "年化收益": [0.14], "最大回撤": [0.2], "夏普比率": [1.0], "卡玛比率": [0.7]}).to_csv(
				acc_dir / "metrics.csv", index=False
			)
			pd.DataFrame({"date": dates.strftime("%Y-%m-%d"), "scenario": "25只-约束", "nav": nav_a * 200_000}).to_csv(
				acc_dir / "daily.csv", index=False
			)
			acc = load_free_cash_flow_account_results(acc_dir)
			self.assertIsNotNone(acc)
			self.assertIn("25只-约束", acc.cumulative.columns)

			# 3. MicroCapTimingPlus
			micro_dir = root / "micro"
			micro_dir.mkdir()
			pd.DataFrame({"Unnamed: 0": ["MA15+底部+顶部"], "年化收益": [0.2], "最大回撤": [0.15], "夏普比率": [1.3], "卡玛比率": [1.3]}).to_csv(
				micro_dir / "performance_metrics.csv", index=False
			)
			pd.DataFrame({"trade_date": dates.strftime("%Y-%m-%d"), "MA15+底部+顶部": nav_a}).to_csv(
				micro_dir / "cumulative_returns.csv", index=False
			)
			micro = load_micro_cap_timing_results(micro_dir)
			self.assertIsNotNone(micro)
			self.assertTrue(micro.metrics["score"].notna().all())

			# 4. TurnoverStability
			turn_dir = root / "turnover"
			turn_dir.mkdir()
			pd.DataFrame(
				{"组合": ["全A_SCR_Top10%"], "区间": ["全区间(2013-2026)"], "年化收益": [0.25], "最大回撤": [0.3], "夏普比率": [1.0], "卡玛比率": [0.83]}
			).to_csv(turn_dir / "performance_metrics.csv", index=False)
			pd.DataFrame({"trade_date": dates.strftime("%Y-%m-%d"), "全A_SCR_Top10%": nav_a}).to_csv(
				turn_dir / "cumulative_returns.csv", index=False
			)
			turn = load_turnover_stability_results(turn_dir)
			self.assertIsNotNone(turn)
			self.assertTrue(turn.metrics["score"].notna().all())

			# 5. IntradayAllFactor
			intra_root = root / "intraday"
			bt_dir = intra_root / "refresh_20261124" / "backtest"
			bt_dir.mkdir(parents=True)
			pd.DataFrame(
				{"date": dates.strftime("%Y-%m-%d"), "nav": nav_a, "benchmark_nav": nav_b, "relative_nav": nav_a / nav_b}
			).to_csv(bt_dir / "nav.csv", index=False)
			(bt_dir / "metrics.json").write_text(json.dumps({"rebalance_count": 12, "total_commission": 120.0}), encoding="utf-8")
			discovered = discover_intraday_result_dirs(intra_root)
			self.assertEqual(discovered, [bt_dir])
			intra = load_intraday_all_factor_results(bt_dir)
			self.assertIsNotNone(intra)
			self.assertEqual(intra.metrics["策略"].tolist(), ["46因子策略", "中证500基准"])

			# 6. IndexTiming (load + run with injected synthetic bars)
			idx_dir = root / "index_timing"
			idx_dir.mkdir()
			bars = pd.DataFrame(
				{
					"open": 3000.0 * nav_a,
					"high": 3030.0 * nav_a,
					"low": 2970.0 * nav_a,
					"close": 3005.0 * nav_a,
				},
				index=pd.bdate_range("2023-01-02", periods=len(dates)),
			)
			run_res = run_index_timing_backtest(
				symbol="000300.SH",
				start_date=str(bars.index[25].date()),
				end_date=str(bars.index[-1].date()),
				ma_window=10,
				fast_ma=5,
				rsrs_window=10,
				zscore_window=15,
				bars=bars,
			)
			self.assertEqual(len(run_res.periods), 1)
			bundle = next(iter(run_res.periods.values()))
			self.assertIn("RSRS_zscore", bundle["cumulative"].columns)
			self.assertTrue(bundle["metrics"]["score"].notna().all())

			# Verify loader reads summary.json + daily.parquet
			(idx_dir / "summary.json").write_text(
				json.dumps({"data": {"symbol": "000300.SH"}, "periods": {"sample": {"strategies": {"MA20": {"annual_return": 0.1, "score": 70.0}}}}}),
				encoding="utf-8",
			)
			pd.DataFrame({"date": dates, "period": "sample", "nav_MA20": nav_a}).to_parquet(idx_dir / "daily.parquet", index=False)
			loaded_idx = load_index_timing_results(idx_dir)
			self.assertIsNotNone(loaded_idx)
			self.assertIn("sample", loaded_idx.periods)


def test_index_timing_passes_token_without_changing_process_environment(tmp_path, monkeypatch):
	research = import_module("src.utils.research_strategy_backtest")
	dates = pd.bdate_range("2023-01-02", periods=60)
	close = np.linspace(3000.0, 3200.0, len(dates))
	bars = pd.DataFrame({
		"trade_date": dates, "open": close, "high": close * 1.01, "low": close * 0.99, "close": close,
	})
	request_tokens = []

	class IndexDataService:
		def get_cached(self, *args, **kwargs):
			return bars.copy()

		def close(self):
			pass

	def create_service(*, repository, tushare_token):
		request_tokens.append(tushare_token)
		repository.close()
		return IndexDataService()

	monkeypatch.setenv("TUSHARE_TOKEN", "process-default")
	monkeypatch.setattr(research, "create_service", create_service)
	for token in ("session-a", "session-b"):
		result = run_index_timing_backtest(
			start_date="2023-01-02", end_date="2023-03-24", output_dir=tmp_path,
			data_source_params=DataSourceParams(tushare_token=token),
		)
		assert result.metadata["bars"] == len(bars)

	assert request_tokens == ["session-a", "session-b"]
	assert os.environ["TUSHARE_TOKEN"] == "process-default"


def test_calendar_history_and_snapshot_reload(tmp_path):
	from src.utils.etf_momentum_backtest import load_etf_momentum_results, run_etf_momentum_backtest

	assets = [{"symbol": "000001", "name": "模拟A"}, {"symbol": "000002", "name": "模拟B"}]
	prices = {asset["symbol"]: _make_upper_ohlcv([10 + day * 0.05 for day in range(70)]) for asset in assets}
	frames = run_etf_momentum_backtest(assets, "000001", "模拟基准", "20230101", "20230430", 100000, 5, 5,
	                                  output_dir=tmp_path, price_data=prices)
	loaded = load_etf_momentum_results(tmp_path)
	assert "000001" in set(loaded.positions["代码"].dropna())
	assert set(loaded.positions["代码"].dropna()) <= {"000001", "000002"}
	assert loaded.positions["买卖"].ne("—").any()
	np.testing.assert_allclose(loaded.positions.groupby("Date")["组合权重"].sum(), 1)
	pd.testing.assert_frame_equal(frames.positions.fillna(""), loaded.positions.fillna(""), check_dtype=False)


def test_calendar_periods_and_no_future_target():
	page = AppTest.from_string('''
import pandas as pd
from src.frames.strategy_calendar import render_strategy_calendar
nav = pd.DataFrame({"Date": ["2024-12-31", "2025-01-02", "2025-01-03"], "组合": [1., 1.1, .99]})
weights = pd.DataFrame({"Date": ["2025-01-03"], "模拟": [.75]})
render_strategy_calendar("example", nav, "组合", weights=weights)
''').run()
	assert not page.exception
	assert "25.00%" in page.get("html")[-1].proto.body
	assert page.button(key="example_2025-01_1").disabled
	page.button(key="example_2025-01_2").click().run()
	assert not page.exception
	assert "暂无" in page.caption[-1].value
	assert "+10.00%" in page.get("html")[0].proto.body
	for mode in ("月", "年"):
		page.segmented_control(key="example_mode").set_value(mode).run()
		assert not page.exception
		assert f"当{mode}收益" in page.get("html")[0].proto.body
		assert "-1.00%" in page.get("html")[0].proto.body


def test_calendar_heatmap_weekly_totals_and_excess_math():
	page = AppTest.from_string('''
import pandas as pd
from src.frames.strategy_calendar import render_strategy_calendar
nav = pd.DataFrame({
	"Date": [
		"2026-11-30",
		"2026-12-01", "2026-12-02", "2026-12-03", "2026-12-04",
		"2026-12-07", "2026-12-08", "2026-12-09", "2026-12-10", "2026-12-11",
	],
	"组合": [1.0, 1.001, 1.002001, 1.0002976, 0.9805917, 0.9877500, 1.0039491, 0.9877855, 0.9986512, 1.0065405],
	"中证2000": [1.0, 0.9853, 1.0026413, 1.0051479, 0.9580065, 0.9385590, 0.9764768, 0.9658332, 0.9815763, 0.9820671],
})
render_strategy_calendar("heat", nav, "组合", benchmark_col="中证2000")
''').run()
	assert not page.exception
	headers = [m.value for m in page.markdown if 'class="stpl-cal-head"' in m.value]
	assert headers == [
		'<div class="stpl-cal-head">周一</div>',
		'<div class="stpl-cal-head">周二</div>',
		'<div class="stpl-cal-head">周三</div>',
		'<div class="stpl-cal-head">周四</div>',
		'<div class="stpl-cal-head">周五</div>',
		'<div class="stpl-cal-head">周合计</div>',
	]
	day1 = page.button(key="heat_2026-12_1")
	assert "+0.10%" in day1.label
	assert "2000 -1.47%" in day1.label
	assert "超额 +1.57%" in day1.label
	day8 = page.button(key="heat_2026-12_8")
	assert "+1.64%" in day8.label
	assert "2000 +4.04%" in day8.label
	assert "超额 -2.40%" in day8.label
	week_cards = [m.value for m in page.markdown if 'class="stpl-cal-week' in m.value]
	assert len(week_cards) == 2
	assert "周合计(部分)" in week_cards[0]
	assert "-1.94%" in week_cards[0] and "2000 -4.20%" in week_cards[0] and "超额 +2.36%" in week_cards[0]
	assert '<div class="stpl-cal-week-title">周合计</div>' in week_cards[1]
	assert "+2.65%" in week_cards[1] and "2000 +2.51%" in week_cards[1]
	# 验证动态底色 CSS 已注入且正红负绿
	style_text = " ".join(m.value for m in page.markdown if "<style>" in m.value)
	assert ".st-key-heat_2026-12_1 button" in style_text
	assert ".st-key-heat_2026-12_4 button" in style_text


def test_etf_momentum_template_helpers_and_charts():
	from src.charts.results import build_drawdown_comparison_chart, build_return_comparison_chart
	from src.frames.strategy_template import (
		compute_window_drawdowns_pct,
		filter_by_time_range,
		format_asset_display_code,
		rebase_cumulative_returns_pct,
	)

	assert format_asset_display_code("510300") == "510300.SH"
	assert format_asset_display_code("159915") == "159915.SZ"

	dates = pd.bdate_range("2024-01-02", "2026-06-30")
	cum = pd.DataFrame({
		"Date": dates.strftime("%Y-%m-%d"),
		"动量策略": np.linspace(1.0, 2.0, len(dates)),
		"沪深300ETF": np.linspace(1.0, 1.5, len(dates)),
	})
	dd = pd.DataFrame({
		"Date": dates.strftime("%Y-%m-%d"),
		"动量策略": np.linspace(0.0, -0.10, len(dates)),
		"沪深300ETF": np.linspace(0.0, -0.08, len(dates)),
	})

	ytd = filter_by_time_range(cum, "今年以来")
	assert pd.to_datetime(ytd["Date"]).min() >= pd.Timestamp("2026-01-01")
	assert len(filter_by_time_range(cum, "近1月")) < len(filter_by_time_range(cum, "近1年"))

	rebased = rebase_cumulative_returns_pct(ytd, "动量策略", "沪深300ETF")
	assert rebased["动量策略"].iloc[0] == 0.0
	assert rebased["沪深300ETF"].iloc[0] == 0.0
	assert "__excess__" in rebased.columns

	ret_spec = build_return_comparison_chart(
		rebased,
		[("动量策略", "策略", "strategy"), ("沪深300ETF", "沪深300ETF", "benchmark"), ("__excess__", "超额", "excess")],
	)
	assert ret_spec["yAxis"]["position"] == "right"
	assert [s["name"] for s in ret_spec["series"]] == ["策略", "沪深300ETF", "超额"]
	assert ret_spec["series"][0]["markLine"]["label"]["backgroundColor"] == "#ef4444"
	assert [z["type"] for z in ret_spec["dataZoom"]] == ["inside", "slider"]

	dd_pct = compute_window_drawdowns_pct(cum, dd, "全部", "动量策略", "沪深300ETF")
	assert dd_pct["动量策略"].iloc[-1] == -10.0
	dd_spec = build_drawdown_comparison_chart(
		dd_pct,
		[("动量策略", "策略", "strategy"), ("沪深300ETF", "沪深300ETF", "benchmark")],
	)
	assert dd_spec["yAxis"]["position"] == "right"
	assert dd_spec["yAxis"]["max"] == 0
	assert dd_spec["series"][0]["markLine"]["label"]["formatter"] == "-10.0%"


def test_etf_momentum_template_renders_hero_universe_and_curves():
	def render_template():
		import pandas as pd

		from src.frames.strategy_template import StrategyTemplateConfig, render_strategy_dashboard
		from src.utils.etf_momentum_backtest import DEFAULT_ASSETS, EtfMomentumFrames

		dates = ["2025-01-02", "2025-06-02", "2026-01-02", "2026-06-30"]
		metrics = pd.DataFrame([
			{
				"策略": "动量策略",
				"累计收益率": 0.42,
				"年化收益率": 0.18,
				"年化波动率": 0.11,
				"夏普比率": 1.25,
				"最大回撤": -0.09,
				"卡尔马比率": 2.0,
				"score": 78.5,
				"score_grade": "B",
			}
		])
		returns = pd.DataFrame({"Date": dates, "动量策略": [0.0, 0.1, 0.1, 0.1], "沪深300ETF": [0.0, 0.05, 0.05, 0.05]})
		cumulative = pd.DataFrame({
			"Date": dates,
			"动量策略": [1.0, 1.15, 1.30, 1.42],
			"沪深300ETF": [1.0, 1.05, 1.10, 1.20],
			"等权重组合": [1.0, 1.08, 1.16, 1.28],
		})
		drawdown = pd.DataFrame({
			"Date": dates,
			"动量策略": [0.0, -0.02, -0.09, -0.04],
			"沪深300ETF": [0.0, -0.03, -0.08, -0.05],
			"等权重组合": [0.0, -0.02, -0.06, -0.03],
		})
		weights = pd.DataFrame({"Date": dates, "纳指ETF": [0.5, 0.5, 0.5, 0.5], "沪深300ETF": [0.5, 0.5, 0.5, 0.5], "权重合计": [1.0, 1.0, 1.0, 1.0]})
		frames = EtfMomentumFrames(metrics=metrics, returns=returns, cumulative=cumulative, drawdown=drawdown, weights=weights)
		config = StrategyTemplateConfig(
			key="etf_momentum",
			title="ETF动量轮动",
			category="均衡",
			universe_items=list(DEFAULT_ASSETS),
			preferred_benchmarks=("沪深300ETF",),
		)
		render_strategy_dashboard(
			config,
			metrics=frames.metrics,
			cumulative=frames.cumulative,
			drawdown=frames.drawdown,
			weights=frames.weights,
		)

	rendered = AppTest.from_function(render_template).run()
	assert not rendered.exception
	markdown_blob = "\n".join(item.value for item in rendered.markdown)
	assert "ETF动量轮动" in markdown_blob
	assert "ACTIVE" in markdown_blob
	assert "stpl-rating-card stpl-grade-b" in markdown_blob
	assert "stpl-badge-score" not in markdown_blob
	assert "78.5" in markdown_blob
	assert "18.00%" in markdown_blob
	assert "42.00%" in markdown_blob
	assert "-9.00%" in markdown_blob
	assert "11.00%" in markdown_blob
	assert "1.25" in markdown_blob
	assert "2.00" in markdown_blob
	assert "510300.SH" in markdown_blob

	charts = {chart.proto.alt: json.loads(chart.proto.spec) for chart in rendered.get("echarts_chart")}
	assert set(charts) == {"策略 vs 基准累计收益", "策略 vs 基准回撤", "每日持仓权重"}
	assert [s["name"] for s in charts["策略 vs 基准累计收益"]["series"]] == ["策略", "沪深300ETF"]
	assert charts["策略 vs 基准累计收益"]["series"][0]["data"][-1][-1] == 42.0
	assert charts["策略 vs 基准回撤"]["series"][0]["data"][-1][-1] == -4.0

	rendered.multiselect(key="etf_momentum_benchmarks_select").select("等权重组合").run()
	assert not rendered.exception
	multi_charts = {chart.proto.alt: json.loads(chart.proto.spec) for chart in rendered.get("echarts_chart")}
	ret_series = multi_charts["策略 vs 基准累计收益"]["series"]
	dd_series = multi_charts["策略 vs 基准回撤"]["series"]
	assert [s["name"] for s in ret_series] == ["策略", "沪深300ETF", "等权重组合"]
	assert [s["name"] for s in dd_series] == ["策略", "沪深300ETF", "等权重组合"]
	assert ret_series[1]["lineStyle"]["color"] != ret_series[2]["lineStyle"]["color"]


def test_strategy_template_hero_html_has_no_indented_code_block_when_optional_blocks_empty():
	def render_unscored():
		import pandas as pd

		from src.frames.strategy_template import StrategyTemplateConfig, render_strategy_dashboard

		dates = ["2025-01-02", "2025-06-02"]
		metrics = pd.DataFrame([{"策略": "无评分策略", "累计收益率": 0.12, "年化收益率": 0.08, "最大回撤": -0.05}])
		cumulative = pd.DataFrame({"Date": dates, "无评分策略": [1.0, 1.12]})
		drawdown = pd.DataFrame({"Date": dates, "无评分策略": [0.0, -0.05]})
		config = StrategyTemplateConfig(
			key="unscored_demo",
			title="无评分策略",
			category="测试",
			subtitle="",
			status="",
			universe_items=[{"symbol": "510300", "name": "沪深300ETF"}],
		)
		render_strategy_dashboard(config, metrics=metrics, cumulative=cumulative, drawdown=drawdown)

	rendered = AppTest.from_function(render_unscored).run()
	assert not rendered.exception
	html_blocks = [
		item.value
		for item in rendered.markdown
		if 'class="stpl-hero-card"' in item.value or 'class="stpl-universe-header"' in item.value
	]
	assert len(html_blocks) == 2
	for block in html_blocks:
		assert "\n" not in block
		assert not any(line.startswith(("\t", "    ")) for line in block.splitlines())


if __name__ == "__main__":
	unittest.main()
