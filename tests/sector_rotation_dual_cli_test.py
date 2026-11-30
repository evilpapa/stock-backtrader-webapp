"""双轮研究入口的池文件、凭证和查询生命周期契约（仅使用模拟数据）。"""

import contextlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
from importlib import import_module
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

from src.strategy.sector_rotation_dual import TushareSectorRotationLoader, make_mock_data


class PoolFileTest(unittest.TestCase):
	def setUp(self):
		self.directory = tempfile.TemporaryDirectory()
		self.addCleanup(self.directory.cleanup)
		self.path = Path(self.directory.name) / "pool.csv"
		self.pool = pd.DataFrame({"etf": ["510001.SH"], "index_code": ["I1.CSI"], "industry": ["行业A"]})
		self.loader = TushareSectorRotationLoader(Mock())
		self.loader.build_pool = Mock(return_value=self.pool)

	def test_reuses_existing_pool_without_queries_or_rewriting(self):
		self.pool.to_csv(self.path, index=False, encoding="utf-8-sig")
		original = self.path.read_bytes()
		loaded = self.loader.load_pool("20200103", self.path, top_k_per_industry=2)
		pd.testing.assert_frame_equal(loaded, self.pool)
		self.loader.build_pool.assert_not_called()
		self.assertEqual(self.path.read_bytes(), original)

	def test_missing_and_refreshed_pool_preserve_encoding_and_parameters(self):
		for encoding in ("utf-8", "utf-8-sig"):
			with self.subTest(encoding=encoding):
				self.path.unlink(missing_ok=True)
				for refresh in (False, True):
					loaded = self.loader.load_pool(
						"2020-01-03", self.path, top_k_per_industry=2, refresh=refresh, encoding=encoding
					)
					pd.testing.assert_frame_equal(loaded, self.pool)
					self.assertEqual(self.path.read_bytes(), self.pool.to_csv(index=False).encode(encoding))
					self.loader.build_pool.assert_called_with("2020-01-03", top_k_per_industry=2)

	def test_refresh_failure_preserves_previous_file(self):
		self.pool.to_csv(self.path, index=False)
		original = self.path.read_bytes()
		failure = ValueError("空池")
		self.loader.build_pool.side_effect = failure
		with self.assertRaises(ValueError) as raised:
			self.loader.load_pool("20200103", self.path, refresh=True)
		self.assertIs(raised.exception, failure)
		self.assertEqual(self.path.read_bytes(), original)

	def test_partial_write_never_replaces_previous_file(self):
		self.pool.to_csv(self.path, index=False)
		original = self.path.read_bytes()
		def fail_write(frame, destination, **kwargs):
			self.assertEqual(self.path.read_bytes(), original)
			Path(destination).write_text("partial")
			raise OSError("disk failure")
		with patch.object(pd.DataFrame, "to_csv", fail_write):
			with self.assertRaisesRegex(OSError, "disk failure"):
				self.loader.load_pool("20200103", self.path, refresh=True)
		self.assertEqual(self.path.read_bytes(), original)
		self.assertEqual(list(self.path.parent.iterdir()), [self.path])

	def test_corrupt_existing_file_does_not_silently_rebuild(self):
		self.path.write_bytes(b"")
		with self.assertRaises(pd.errors.EmptyDataError):
			self.loader.load_pool("20200103", self.path)
		self.loader.build_pool.assert_not_called()


class LoaderOwnershipTest(unittest.TestCase):
	def test_default_client_is_closed_once(self):
		with patch("src.strategy.sector_rotation_dual.tushare_loader.DataHubClient") as factory:
			loader = TushareSectorRotationLoader()
			loader.close()
			loader.close()
			factory.return_value.close.assert_called_once_with()

	def test_injected_falsey_query_client_is_borrowed(self):
		class Client:
			def __bool__(self):
				return False
			def query(self, api_name, **kwargs):
				return pd.DataFrame()
		client = Client()
		with patch("src.strategy.sector_rotation_dual.tushare_loader.DataHubClient") as factory:
			loader = TushareSectorRotationLoader(client)
			self.assertIs(loader.client, client)
			loader.close()
			factory.assert_not_called()

	def test_invalid_constructor_options_do_not_create_client(self):
		with patch("src.strategy.sector_rotation_dual.tushare_loader.DataHubClient") as factory:
			for options, error in (({"cache_dir": None}, TypeError), ({"retries": 0}, ValueError)):
				with self.subTest(options=options), self.assertRaises(error):
					TushareSectorRotationLoader(**options)
			factory.assert_not_called()


class ResearchCliTest(unittest.TestCase):
	@classmethod
	def setUpClass(cls):
		cls.data = make_mock_data(n_days=400)
		cls.pool = pd.DataFrame({
			"etf": cls.data.close.columns, "index_code": cls.data.close.columns, "industry": cls.data.industry.values
		})

	def setUp(self):
		self.directory = tempfile.TemporaryDirectory()
		self.addCleanup(self.directory.cleanup)
		self.path = Path(self.directory.name)
		self.pool.to_csv(self.path / "pool.csv", index=False)
		self.client = Mock()
		self.loader = TushareSectorRotationLoader(self.client)
		self.loader.build_pool = Mock(return_value=self.pool)
		self.loader.load = Mock(return_value=self.data)
		self.loader.amount_panels = Mock(return_value=(self.data.close, self.data.close))
		self.loader.constituents = Mock(return_value={})
		self.names = pd.DataFrame({"ts_code": self.data.close.columns, "csname": self.data.close.columns})
		self.loader._call = Mock(return_value=self.names)

	def invoke(self, module_name, arguments, constructor_error=None):
		module = import_module(module_name)
		output_name = "LIVE" if module_name.startswith("scripts.") else "OUT"
		with contextlib.ExitStack() as stack:
			stack.enter_context(patch.object(module, output_name, self.path))
			factory = stack.enter_context(patch.object(module, "DataHubClient", return_value=self.client))
			stack.enter_context(patch.object(
				module, "TushareSectorRotationLoader", return_value=self.loader, side_effect=constructor_error
			))
			resolver = stack.enter_context(patch.object(module, "resolve_tushare_token", return_value="test-token"))
			stack.enter_context(patch.object(sys, "argv", [module_name, *arguments]))
			stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
			stack.enter_context(contextlib.redirect_stderr(io.StringIO()))
			result = module.main()
		factory.assert_called_once_with(token="test-token")
		resolver.assert_called_once()
		return result

	def test_cli_help_imports_without_data_access(self):
		for module in (
			"examples.sector_rotation_dual", "examples.sector_rotation_dual_heat", "scripts.sector_rotation_dual_weekly"
		):
			with self.subTest(module=module):
				result = subprocess.run(
					[sys.executable, "-m", module, "--help"], capture_output=True, text=True, timeout=30
				)
				self.assertEqual(result.returncode, 0, result.stderr)
				self.assertIn("usage:", result.stdout)

	def test_backtest_success_and_pool_reuse_close_client(self):
		self.invoke("examples.sector_rotation_dual", ["--no-dtw"])
		self.client.close.assert_called_once_with()
		self.loader.build_pool.assert_not_called()
		self.assertTrue((self.path / "weights.csv").exists())
		import matplotlib.pyplot as plt
		plt.close("all")

	def test_cli_query_and_construction_failures_close_client(self):
		for module, arguments in (
			("examples.sector_rotation_dual", ["--no-dtw"]),
			("examples.sector_rotation_dual_heat", ["--skip-hot", "--skip-turnover"]),
			("scripts.sector_rotation_dual_weekly", ["--asof", str(self.data.close.index[-1].date()), "--no-dtw"]),
		):
			for stage in ("construction", "load"):
				with self.subTest(module=module, stage=stage):
					self.client.close.reset_mock()
					failure = ValueError(stage)
					self.loader.load.side_effect = failure if stage == "load" else None
					with self.assertRaises(ValueError) as raised:
						self.invoke(module, arguments, failure if stage == "construction" else None)
					self.assertIs(raised.exception, failure)
					self.client.close.assert_called_once_with()

	def test_pool_rebuild_failure_closes_client(self):
		self.loader.build_pool.side_effect = ValueError("空池")
		for module in ("examples.sector_rotation_dual", "scripts.sector_rotation_dual_weekly"):
			with self.subTest(module=module):
				self.client.close.reset_mock()
				arguments = ["--refresh-pool"]
				if module.startswith("scripts."):
					arguments += ["--asof", str(self.data.close.index[-1].date())]
				with self.assertRaisesRegex(ValueError, "空池"):
					self.invoke(module, arguments)
				self.client.close.assert_called_once_with()

	def test_weekly_early_return_closes_without_publishing(self):
		result = self.invoke("scripts.sector_rotation_dual_weekly", ["--asof", "2020-01-03", "--no-dtw"])
		self.assertEqual(result, 2)
		self.client.close.assert_called_once_with()
		self.assertEqual(list(self.path.iterdir()), [self.path / "pool.csv"])

	def test_weekly_names_query_occurs_before_close_and_commit_is_explicit(self):
		def names_query(*args, **kwargs):
			self.client.close.assert_not_called()
			return self.names
		self.loader._call.side_effect = names_query
		arguments = ["--asof", str(self.data.close.index[-1].date()), "--no-dtw"]
		self.assertEqual(self.invoke("scripts.sector_rotation_dual_weekly", arguments), 0)
		self.assertFalse((self.path / "state.json").exists())
		self.client.close.assert_called_once_with()
		self.client.close.reset_mock()
		self.assertEqual(self.invoke("scripts.sector_rotation_dual_weekly", [*arguments, "--commit"]), 0)
		self.assertTrue((self.path / "state.json").exists())
		self.client.close.assert_called_once_with()

	def test_heat_final_query_failure_closes_client(self):
		self.loader.amount_panels.side_effect = ValueError("amount failure")
		with self.assertRaisesRegex(ValueError, "amount failure"):
			self.invoke("examples.sector_rotation_dual_heat", ["--skip-hot", "--skip-turnover"])
		self.client.close.assert_called_once_with()

	def test_heat_all_candidates_are_loaded_before_client_closes(self):
		self.loader.constituents.return_value = {code: [code] for code in self.data.close.columns}
		self.loader.daily_turnover = Mock(return_value=self.data.close)
		self.loader.hot_rank = Mock(return_value=pd.DataFrame({
			"trade_date": ["20190102"], "ts_code": [self.data.close.columns[0]], "hot": [100.0], "rank": [1]
		}))
		def last_query(*args):
			self.client.close.assert_not_called()
			return self.data.close
		self.loader.build_heat = Mock(side_effect=last_query)
		self.invoke("examples.sector_rotation_dual_heat", [])
		self.client.close.assert_called_once_with()
		self.loader.daily_turnover.assert_called_once()
		self.assertEqual(self.loader.hot_rank.call_count, 2)
		self.loader.build_heat.assert_called_once()
		self.assertEqual(len(pd.read_csv(self.path / "heat_ic.csv")), 6)

	def test_page_pool_policy_preserves_bom_and_releases_client(self):
		from src.utils import research_strategy_backtest as service
		with (
			patch.object(service, "DataHubClient", return_value=self.client),
			patch.object(service, "TushareSectorRotationLoader", return_value=self.loader),
			patch.object(service, "resolve_tushare_token", return_value="test-token"),
			patch.object(self.loader, "load_pool", wraps=self.loader.load_pool) as load_pool,
		):
			frames = service.run_sector_rotation_dual_backtest(
				end_date="2020-01-03", top_k=2, use_dtw=False, refresh_pool=True, output_dir=self.path
			)
		load_pool.assert_called_once_with(
			"2020-01-03", self.path / "pool.csv", top_k_per_industry=2, refresh=True, encoding="utf-8-sig"
		)
		self.client.close.assert_called_once_with()
		self.assertEqual(
			(self.path / "pool.csv").read_bytes(), self.pool.to_csv(index=False).encode("utf-8-sig")
		)
		pd.testing.assert_frame_equal(frames.pool, self.pool)

	def test_page_load_failure_releases_without_publishing_results(self):
		from src.utils import research_strategy_backtest as service
		self.loader.load.side_effect = ValueError("page query")
		with (
			patch.object(service, "DataHubClient", return_value=self.client),
			patch.object(service, "TushareSectorRotationLoader", return_value=self.loader),
			patch.object(service, "resolve_tushare_token", return_value="test-token"),
		):
			with self.assertRaisesRegex(ValueError, "page query"):
				service.run_sector_rotation_dual_backtest(output_dir=self.path)
		self.client.close.assert_called_once_with()
		self.assertEqual(list(self.path.iterdir()), [self.path / "pool.csv"])

	def test_heat_resolves_dotenv_without_mutating_process_environment(self):
		module = import_module("examples.sector_rotation_dual_heat")
		with (
			patch.dict(os.environ, {}, clear=True),
			patch.object(module, "OUT", self.path),
			patch.object(module, "DataHubClient", return_value=self.client) as factory,
			patch.object(module, "TushareSectorRotationLoader", return_value=self.loader),
			patch.object(sys, "argv", ["heat", "--skip-hot", "--skip-turnover"]),
			patch("src.datahub.config.Path.read_text", return_value="TUSHARE_TOKEN=test-dotenv-token"),
			patch("src.datahub.config.Path.exists", return_value=True),
			contextlib.redirect_stdout(io.StringIO()),
		):
			module.main()
			factory.assert_called_once_with(token="test-dotenv-token")
			self.assertNotIn("TUSHARE_TOKEN", os.environ)
		self.client.close.assert_called_once_with()
