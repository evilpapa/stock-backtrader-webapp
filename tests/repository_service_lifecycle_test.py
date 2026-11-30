"""本地 DataHub 服务的组装、所有权和研究任务异常清理。"""

import contextlib
import io
import hashlib
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

import pandas as pd

from src.datahub import bootstrap
from src.datahub.service import MarketDataService
from src.datahub.duckdb_frames import write_frame
from src.strategy.intraday_artifacts import LEGACY_MINUTE_BUILDER_SHA256, load_factors, matches_intraday_code_version, sha
from scripts import build_auction_factor_history, refresh_intraday_factors


class RepositoryServiceTest(unittest.TestCase):
    def test_local_factory_does_not_create_providers_or_load_configuration(self):
        repository = Mock()
        with patch.object(bootstrap, "load_config") as config, patch.object(bootstrap, "ProviderFactory") as providers:
            service = bootstrap.create_repository_service(repository)
            self.assertIs(service.repository, repository)
            self.assertEqual(service.router.providers, {})
            self.assertIsNone(service.cache)
            config.assert_not_called()
            providers.create_enabled.assert_not_called()
            repository.close.assert_not_called()
            service.close()
        repository.close.assert_called_once_with()

    def test_failed_factory_closes_adopted_repository_and_preserves_original_error(self):
        repository = Mock()
        repository.close.side_effect = OSError("close failure")
        failure = ValueError("normalizer failure")
        with patch.object(bootstrap, "MarketDataService", side_effect=failure):
            with self.assertRaises(ValueError) as raised:
                bootstrap.create_repository_service(repository)
        self.assertIs(raised.exception, failure)
        self.assertIn("close failure", " ".join(failure.__notes__))
        repository.close.assert_called_once_with()

    def test_failed_minute_connection_configuration_closes_connection(self):
        from src.datahub.local_minute_repository import LocalMinuteRepository
        connection = Mock()
        failure = ValueError("threads failure")
        connection.execute.side_effect = failure
        with patch("src.datahub.local_minute_repository.duckdb.connect", return_value=connection):
            with self.assertRaises(ValueError) as raised:
                LocalMinuteRepository("/mock")
        self.assertIs(raised.exception, failure)
        connection.close.assert_called_once_with()


class RefreshLifecycleTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.closed = []
        self.minute = Mock()
        self.auction = Mock()
        self.minute.close.side_effect = lambda: self.closed.append("minute")
        self.auction.close.side_effect = lambda: self.closed.append("auction")
        self.minute.query.return_value = None
        self.auction.query.return_value = None
        self.snapshot = pd.DataFrame({"con_code": ["000001.SZ"], "trade_date": ["20260101"]})
        self.calendar = pd.DataFrame({"date": [pd.Timestamp("2026-03-31")]})

    def invoke(self, *, constructor_error=None, auction_error=None, cached=False, mkdir_error=None, base_root=None, factor_metadata=None):
        module = refresh_intraday_factors
        failure_on = 0
        def construct(*args, **kwargs):
            nonlocal failure_on
            failure_on += 1
            if constructor_error is not None and failure_on == constructor_error[0]:
                raise constructor_error[1]
            return MarketDataService(*args, **kwargs)
        with contextlib.ExitStack() as stack:
            stack.enter_context(patch.object(module, "promote_frame", side_effect=lambda path: path))
            stack.enter_context(patch.object(module, "read_frame", side_effect=[self.snapshot, self.snapshot, self.calendar]))
            stack.enter_context(patch.object(module, "sha", return_value="mock-sha"))
            stack.enter_context(patch.object(module, "LocalMinuteRepository", return_value=self.minute))
            stack.enter_context(patch.object(module, "AuctionTickRepository", return_value=self.auction, side_effect=auction_error))
            stack.enter_context(patch.object(bootstrap, "MarketDataService", side_effect=construct))
            if hasattr(module, "MarketDataService"):
                stack.enter_context(patch.object(module, "MarketDataService", side_effect=construct))
            stack.enter_context(patch.object(module, "frame_exists", return_value=cached))
            stack.enter_context(patch.object(module, "load_factors", return_value=(self.snapshot, factor_metadata or {"mode": "reused"})))
            arguments = ["refresh", "--root", str(self.root), "--end", "2026-03-31"]
            if base_root is not None:
                arguments += ["--base-root", str(base_root)]
            stack.enter_context(patch.object(sys, "argv", arguments))
            stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
            if mkdir_error is not None:
                stack.enter_context(patch.object(Path, "mkdir", side_effect=mkdir_error))
            if cached:
                (self.root / "minute").mkdir()
                (self.root / "auction/daily").mkdir(parents=True)
                (self.root / "minute/20260331.json").write_text("{}")
                (self.root / "auction/daily/20260331.json").write_text("{}")
            module.main()

    def test_partial_service_construction_closes_only_acquired_repositories(self):
        for stage, expected in ((1, ["minute"]), (2, ["minute", "auction"])):
            with self.subTest(stage=stage):
                self.closed.clear()
                failure = ValueError("construction")
                with self.assertRaises(ValueError) as raised:
                    self.invoke(constructor_error=(stage, failure))
                self.assertIs(raised.exception, failure)
                self.assertCountEqual(self.closed, expected)

    def test_second_repository_failure_releases_minute_service(self):
        with self.assertRaisesRegex(ValueError, "auction init"):
            self.invoke(auction_error=ValueError("auction init"))
        self.assertEqual(self.closed, ["minute"])

    def test_cleanup_failure_does_not_skip_other_service(self):
        self.minute.close.side_effect = OSError("minute close")
        with self.assertRaisesRegex(OSError, "minute close"):
            self.invoke()
        self.minute.close.assert_called_once_with()
        self.auction.close.assert_called_once_with()

    def test_output_directory_failure_releases_services(self):
        with self.assertRaisesRegex(OSError, "mkdir failure"):
            self.invoke(mkdir_error=OSError("mkdir failure"))
        self.assertEqual(self.closed, ["minute", "auction"])

    def test_cached_batch_closes_in_existing_order_and_preserves_manifest(self):
        self.invoke(cached=True)
        self.assertEqual(self.closed, ["minute", "auction"])
        self.minute.query.assert_not_called()
        self.auction.query.assert_not_called()
        self.assertTrue((self.root / "factor_manifest.json").exists())

    def test_compatible_parent_versions_survive_a_manifest_refresh_but_unknown_drift_does_not(self):
        base = self.root / "base"
        base.mkdir()
        current = sha("scripts/refresh_intraday_factors.py")
        (base / "factor_manifest.json").write_text(json.dumps({"end": "2026-03-31", "refresh_builder_sha256": current}))
        previous = "8fe4374a854a7410b9b372a9ac171b247e801f4678034e0af91614df0c4327e9"
        for version, accepted in ((previous, True), ("unknown", False)):
            with self.subTest(version=version):
                metadata = {
                    "refresh_builder_sha256": version, "auction_data_version": "auction-version",
                    "input_sha256": "minute-version", "source_path": "minute.parquet",
                }
                with patch.object(refresh_intraday_factors.os, "link"):
                    if accepted:
                        self.invoke(base_root=base, factor_metadata=metadata)
                    else:
                        with self.assertRaisesRegex(ValueError, "父缓存构建版本"):
                            self.invoke(base_root=base, factor_metadata=metadata)


class AuctionBuilderLifecycleTest(unittest.TestCase):
    def test_missing_partition_closes_calendar_and_local_services(self):
        module = build_auction_factor_history
        calendar = pd.DataFrame({"trade_date": ["20260331"], "is_open": [1]})
        calendar.attrs["source"] = "tushare"
        remote = Mock()
        remote.get_trade_calendar.return_value = calendar
        repository = Mock()
        repository.query.return_value = None
        with tempfile.TemporaryDirectory() as directory, patch.object(module, "read_frame", return_value=pd.DataFrame({"con_code": ["000001.SZ"]})), patch.object(module, "create_service", return_value=remote), patch.object(module, "AuctionTickRepository", return_value=repository), patch.object(sys, "argv", ["auction", "--output-dir", directory]):
            with self.assertRaisesRegex(ValueError, "竞价分区缺失"):
                module.main()
        remote.close.assert_called_once_with()
        repository.close.assert_called_once_with()


class MinuteCacheCompatibilityTest(unittest.TestCase):
    def test_known_code_versions_and_current_sources_are_accepted_but_unknown_hashes_are_not(self):
        versions = {
            "scripts/build_local_minute_factors.py": "8a4798575c87afe7078a0f28c6b5b120c50cabfb9ae329917dd07261fedcfcdc",
            "src/datahub/local_minute_repository.py": "14f672aa63b3fd06e0b322338206289e257ebfcb1e9362492d364e9cbe5a1e1d",
            "scripts/refresh_intraday_factors.py": "8fe4374a854a7410b9b372a9ac171b247e801f4678034e0af91614df0c4327e9",
        }
        for path, previous in versions.items():
            with self.subTest(path=path):
                self.assertTrue(matches_intraday_code_version(path, previous))
                self.assertTrue(matches_intraday_code_version(path, sha(path)))
                self.assertFalse(matches_intraday_code_version(path, "unknown"))

    def test_preexisting_minute_and_refresh_artifacts_remain_readable_with_strict_provenance(self):
        day = pd.Timestamp("2026-03-31")
        symbols = ["000001.SZ"]
        data = pd.DataFrame({"symbol": symbols, "date": [day], "factor": [1.0]})
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            snapshots = root / "snapshots.duckdb"
            write_frame(snapshots, pd.DataFrame({"con_code": symbols}))
            for mode in ("minute", "refresh", "legacy"):
                with self.subTest(mode=mode):
                    path = root / (mode + (".parquet" if mode == "legacy" else ".duckdb"))
                    if mode == "legacy":
                        data.to_parquet(path, index=False)
                    else:
                        write_frame(path, data)
                    info = {
                        "rows": 1, "output_sha256": sha(path), "symbols": symbols,
                        "snapshot_sha256": sha(snapshots), "implementation_sha256": sha("src/strategy/intraday_factors.py"),
                        "repository_sha256": "14f672aa63b3fd06e0b322338206289e257ebfcb1e9362492d364e9cbe5a1e1d",
                        "builder_sha256": LEGACY_MINUTE_BUILDER_SHA256 if mode == "legacy" else "8a4798575c87afe7078a0f28c6b5b120c50cabfb9ae329917dd07261fedcfcdc",
                    }
                    if mode == "refresh":
                        info.update(schema_version=2, mode="computed",
                                    symbols_sha256=hashlib.sha256("\n".join(symbols).encode()).hexdigest(),
                                    fast_implementation_sha256=sha("src/strategy/intraday_factors_fast.py"))
                    metadata_path = path.with_suffix(".json")
                    metadata_path.write_text(json.dumps(info))
                    loaded, metadata = load_factors(path, day, symbols, snapshots)
                    pd.testing.assert_frame_equal(loaded, data)
                    self.assertEqual(metadata, info)
                    for field in ("repository_sha256", "implementation_sha256", "snapshot_sha256"):
                        metadata_path.write_text(json.dumps({**info, field: "unknown"}))
                        with self.subTest(field=field), self.assertRaises(ValueError):
                            load_factors(path, day, symbols, snapshots)
                    metadata_path.write_text(json.dumps(info))
