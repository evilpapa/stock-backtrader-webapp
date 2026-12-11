"""Small Cap V51 竞价与 09:30 执行对照测试（仅使用合成数据）。"""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pandas as pd

from src.utils import small_cap_execution_timing


class SmallCapExecutionTimingTest(unittest.TestCase):
	def test_load_0930_prices_uses_first_minute_vwap_and_exact_target_pairs(self):
		with tempfile.TemporaryDirectory() as directory:
			root = Path(directory)
			year_dir = root / "year=2024"
			year_dir.mkdir()
			pd.DataFrame(
				[
					{
						"ts_code": "000001.SZ",
						"trade_time": "2024-01-02 09:30:00",
						"open": 10.0,
						"close": 10.01,
						"vol": 100.0,
						"amount": 1000.4,
					},
					{
						"ts_code": "000001.SZ",
						"trade_time": "2024-01-02 09:31:00",
						"open": 10.01,
						"close": 10.2,
						"vol": 200.0,
						"amount": 2040.0,
					},
					{
						"ts_code": "600000.SH",
						"trade_time": "2024-01-02 09:30:00",
						"open": 8.0,
						"close": 8.1,
						"vol": 100.0,
						"amount": 800.0,
					},
				]
			).to_parquet(year_dir / "2024.parquet")
			targets = pd.DataFrame(
				[
					{"trade_date": "2024-01-02", "symbol": "000001.SZ"},
					{"trade_date": "2024-01-03", "symbol": "600000.SH"},
				]
			)

			prices, audit = small_cap_execution_timing.load_0930_execution_prices(
				targets,
				minute_dir=root,
			)

			self.assertEqual(prices.to_dict("records"), [{"trade_date": "2024-01-02", "symbol": "000001.SZ", "price": 10.0}])
			second_day = audit.loc[audit["trade_date"].eq("2024-01-03")].iloc[0]
			self.assertEqual(second_day["requested_symbols"], 1)
			self.assertEqual(second_day["matched_symbols"], 0)

	def test_auction_loader_uses_last_nonzero_open_snapshot(self):
		targets = pd.DataFrame([{"trade_date": "2026-01-05", "symbol": "600000.SH"}])
		result = SimpleNamespace(
			source="auction_tick_parquet",
			metadata={"data_version": "synthetic-version"},
			data=pd.DataFrame(
				[
					{"security_id": "600000.SH", "md_time": 92459000, "open": 0.0},
					{"security_id": "600000.SH", "md_time": 92500000, "open": 12.47},
					{"security_id": "600000.SH", "md_time": 92503000, "open": 12.47},
				]
			),
		)
		repository = SimpleNamespace(query=lambda *args, **kwargs: result)
		with patch.object(small_cap_execution_timing, "AuctionTickRepository", return_value=repository):
			prices, audit = small_cap_execution_timing.load_auction_execution_prices(targets)

		self.assertEqual(prices.to_dict("records"), [{"trade_date": "2026-01-05", "symbol": "600000.SH", "price": 12.47}])
		self.assertEqual(audit.loc[0, "coverage"], 1.0)

	def test_runner_compares_sleeves_and_blend_with_shared_targets(self):
		with tempfile.TemporaryDirectory() as directory:
			root = Path(directory)
			for sleeve in ("s1", "s4"):
				pd.DataFrame(
					[
						{"signal_date": "2024-01-01", "trade_date": "2024-01-02", "symbol": "000001.SZ", "target_weight": 0.5, "strategy_id": "small_cap"},
						{"signal_date": "2024-01-02", "trade_date": "2024-01-03", "symbol": "000001.SZ", "target_weight": 0.5, "strategy_id": "small_cap"},
					]
				).to_csv(root / f"{sleeve}.csv", index=False)
			price_table = pd.DataFrame(
				[
					{"trade_date": "2024-01-02", "symbol": "000001.SZ", "price": 10.0},
					{"trade_date": "2024-01-03", "symbol": "000001.SZ", "price": 10.0},
				]
			)
			audit_table = pd.DataFrame([{"trade_date": "2024-01-02", "coverage": 1.0}])

			def fake_replay(_target, _reference, replay_dir, **_kwargs):
				path = Path(replay_dir)
				path.mkdir(parents=True)
				pd.DataFrame(
					[
						{"date": "2024-01-02", "equity": 1_000_000.0},
						{"date": "2024-01-03", "equity": 1_010_000.0},
					]
				).to_csv(path / "nav.csv", index=False)
				return {
					"orders": 1,
					"fills": 1,
					"rejected": 0,
					"final_equity": 1_010_000.0,
					"total_commission": 5.0,
				}

			with (
				patch.object(
					small_cap_execution_timing,
					"load_auction_execution_prices",
					return_value=(price_table, audit_table.copy()),
				),
				patch.object(
					small_cap_execution_timing,
					"load_0930_execution_prices",
					return_value=(price_table, audit_table.copy()),
				),
				patch.object(small_cap_execution_timing, "run_replay", side_effect=fake_replay),
			):
				bundle = small_cap_execution_timing.run_small_cap_v5_execution_timing_research(
					targets_by_sleeve={
						"V5_S1": root / "s1.csv",
						"V5_S4": root / "s4.csv",
					},
					reference_dir=root / "reference",
					output_dir=root / "out",
					start_date="2024-01-02",
					end_date="2024-01-03",
				)

			self.assertEqual(set(bundle.comparison["策略"]), {"V5_S1", "V5_S4", "V5_Blend50_QE"})
			self.assertEqual(len(bundle.comparison), 6)
			self.assertEqual(len(bundle.execution_delta), 3)
			self.assertTrue((root / "out/comparison_metrics.csv").is_file())


if __name__ == "__main__":
	unittest.main()
