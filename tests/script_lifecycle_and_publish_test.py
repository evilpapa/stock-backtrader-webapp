import sys
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from scripts import fetch_citic_industry_by_stock
from scripts import fetch_citic_industry_history
from scripts import fetch_csi500_history
from scripts import prepare_intraday_refresh
from scripts import sector_rotation_dual_weekly
from scripts import sync_qmt_minute
from examples import intraday_execution
from examples import intraday_factors
from examples import qmt_order_lifecycle


def test_sync_qmt_minute_closes_sqlite_when_service_build_fails_or_service_close_fails(tmp_path, monkeypatch):
    # Case 1: build_service() raises -> sqlite db must still be closed
    closed = []

    class FakeDB:
        def executescript(self, sql):
            pass

        def close(self):
            closed.append("db")

    monkeypatch.setattr(sync_qmt_minute.sqlite3, "connect", lambda path: FakeDB())
    monkeypatch.setattr(sync_qmt_minute, "build_service", Mock(side_effect=RuntimeError("bridge down")))
    monkeypatch.setattr(sys, "argv", ["sync_qmt_minute.py", "--state-dir", str(tmp_path / "state"), "--output-dir", str(tmp_path / "out")])

    with pytest.raises(RuntimeError, match="bridge down"):
        sync_qmt_minute.main()
    assert closed == ["db"]

    # Case 2: service.close() raises -> db.close() must still execute and first error propagates
    closed.clear()

    class FailingCloseService:
        def close(self):
            closed.append("service")
            raise OSError("service close boom")

    monkeypatch.setattr(sync_qmt_minute, "build_service", lambda: FailingCloseService())
    monkeypatch.setattr(sync_qmt_minute, "run", lambda args, db, service: 0)

    with pytest.raises(OSError, match="service close boom"):
        sync_qmt_minute.main()
    assert closed == ["service", "db"]


def test_fetch_citic_industry_by_stock_closes_all_clients_even_when_first_close_fails(tmp_path):
    events = []
    created = []

    class FakeClient:
        def __init__(self, idx: int, fail_close: bool):
            self.idx = idx
            self.fail_close = fail_close

        def query(self, *args, **kwargs):
            code = kwargs["options"]["ts_code"]
            return pd.DataFrame({"ts_code": [code], "l1_name": ["银行"], "in_date": ["20200101"], "out_date": [None]})

        def close(self):
            events.append(self.idx)
            if self.fail_close:
                raise OSError(f"close fail {self.idx}")

    def factory():
        idx = len(created)
        c = FakeClient(idx, fail_close=(idx == 0))
        created.append(c)
        return c

    with pytest.raises(OSError, match="close fail 0"):
        fetch_citic_industry_by_stock.fetch_all(
            ["000001.SZ", "000002.SZ", "600000.SH", "600036.SH"],
            client_factory=factory,
            batch_dir=tmp_path / "batches",
            workers=2,
            retries=1,
        )
    assert len(created) >= 1
    assert set(events) == {c.idx for c in created}


def test_fetch_csi500_history_closes_repository_when_create_service_fails(tmp_path, monkeypatch):
    closed = []

    class FakeRepo:
        def __init__(self, path):
            self.path = path

        def close(self):
            closed.append("repo")

    monkeypatch.setattr(fetch_csi500_history, "SQLiteRepository", FakeRepo)
    monkeypatch.setattr(fetch_csi500_history, "create_service", Mock(side_effect=RuntimeError("tushare config error")))
    monkeypatch.setattr(
        sys, "argv",
        ["fetch_csi500_history.py", "--start", "20250101", "--end", "20250131", "--output-dir", str(tmp_path / "csi500")],
    )

    with pytest.raises(RuntimeError, match="tushare config error"):
        fetch_csi500_history.main()
    assert closed == ["repo"]


def test_script_manifests_and_weekly_state_use_atomic_file_publish(tmp_path, monkeypatch):
    # Verify atomic_file is imported and used by the four manifest/state scripts
    import ast
    for mod in (
        fetch_citic_industry_by_stock,
        fetch_citic_industry_history,
        fetch_csi500_history,
        sector_rotation_dual_weekly,
    ):
        source = Path(mod.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        calls = [n.func for n in ast.walk(tree) if isinstance(n, ast.Call)]
        assert any(isinstance(fn, ast.Name) and fn.id == "atomic_file" for fn in calls), mod.__name__


def test_sync_qmt_minute_build_service_releases_provider_on_assembly_failure(monkeypatch):
    provider = Mock()
    provider.close.side_effect = OSError("close failed")
    failure = RuntimeError("normalizer assembly boom")
    monkeypatch.setattr(sync_qmt_minute, "load_config", lambda: Mock(ticker_mapper=Mock(), units={}))
    monkeypatch.setattr(sync_qmt_minute.ProviderFactory, "create", lambda *args, **kwargs: provider)
    monkeypatch.setattr(sync_qmt_minute, "Normalizer", Mock(side_effect=failure))

    with pytest.raises(RuntimeError) as exc_info:
        sync_qmt_minute.build_service()
    assert exc_info.value is failure
    provider.close.assert_called_once_with()


def test_prepare_intraday_refresh_closes_sqlite_repo_when_create_service_fails(tmp_path, monkeypatch):
    base_root = tmp_path / "base"
    root = tmp_path / "refresh"
    (base_root / "csi500").mkdir(parents=True)
    (root / "csi500_new").mkdir(parents=True)
    from src.datahub.duckdb_frames import write_frame

    codes = [f"{i:06d}.SH" for i in range(1, 501)]
    write_frame(base_root / "csi500" / "snapshots.duckdb", pd.DataFrame({"trade_date": "20260930", "con_code": codes, "weight": 0.2}))
    write_frame(root / "csi500_new" / "snapshots.duckdb", pd.DataFrame({"trade_date": "20261030", "con_code": codes, "weight": 0.2}))

    closed = []

    class FakeRepo:
        def __init__(self, path):
            self.path = path

        def close(self):
            closed.append("repo")

    monkeypatch.setattr(prepare_intraday_refresh, "SQLiteRepository", FakeRepo)
    monkeypatch.setattr(prepare_intraday_refresh, "create_service", Mock(side_effect=RuntimeError("service init failed")))
    monkeypatch.setattr(
        sys, "argv",
        ["prepare_intraday_refresh.py", "--root", str(root), "--base-root", str(base_root), "--end", "2026-10-30"],
    )

    with pytest.raises(RuntimeError, match="service init failed"):
        prepare_intraday_refresh.main()
    assert closed == ["repo"]


def test_intraday_factors_closes_unselected_popped_provider(tmp_path, monkeypatch):
    tushare_provider = Mock()
    xtquant_provider = Mock()
    service = Mock()
    service.router.providers = {"tushare": tushare_provider, "xtquant": xtquant_provider}
    service.get_minute.side_effect = RuntimeError("fetch failed")
    service.close.side_effect = lambda: [p.close() for p in service.router.providers.values()]

    monkeypatch.setattr(intraday_factors, "create_service", lambda: service)
    monkeypatch.setattr(
        sys, "argv",
        ["intraday_factors.py", "--symbol", "600000.SH", "--date", "2026-01-05", "--output", str(tmp_path / "out.csv")],
    )

    with pytest.raises(RuntimeError, match="fetch failed"):
        intraday_factors.main()
    xtquant_provider.close.assert_called_once_with()
    service.close.assert_called_once_with()


def test_intraday_execution_closes_broker_on_ledger_failure_and_closes_all_resources_on_close_error(tmp_path, monkeypatch):
    targets_csv = tmp_path / "targets.csv"
    pd.DataFrame({
        "signal_date": ["2026-11-20"],
        "trade_date": ["2026-11-23"],
        "symbol": ["000001.SZ"],
        "target_weight": [1.0],
    }).to_csv(targets_csv, index=False)

    # Case 1: PortfolioLedger construction fails -> broker must still be closed
    broker = Mock()
    monkeypatch.setattr(intraday_execution, "QmtTradingProvider", lambda *args, **kwargs: broker)
    monkeypatch.setattr(intraday_execution, "PortfolioLedger", Mock(side_effect=RuntimeError("ledger init failed")))
    monkeypatch.setattr(
        sys, "argv",
        ["intraday_execution.py", "watch", "--targets", str(targets_csv), "--ledger", str(tmp_path / "l.sqlite")],
    )
    with pytest.raises(RuntimeError, match="ledger init failed"):
        intraday_execution.main()
    broker.close.assert_called_once_with()

    # Case 2: engine.close() raises -> ledger.close() must still run
    closed = []
    broker2 = Mock()
    ledger2 = Mock()
    ledger2.close.side_effect = lambda: closed.append("ledger")
    engine2 = Mock()
    engine2.sync.side_effect = RuntimeError("sync boom")
    engine2.close.side_effect = lambda: (closed.append("engine"), (_ for _ in ()).throw(OSError("engine close boom")))
    monkeypatch.setattr(intraday_execution, "QmtTradingProvider", lambda *args, **kwargs: broker2)
    monkeypatch.setattr(intraday_execution, "PortfolioLedger", lambda *args, **kwargs: ledger2)
    monkeypatch.setattr(intraday_execution, "ExecutionEngine", lambda *args, **kwargs: engine2)
    with pytest.raises(OSError, match="engine close boom"):
        intraday_execution.main()
    assert closed == ["engine", "ledger"]


def test_qmt_order_lifecycle_closes_service_even_when_broker_close_fails(tmp_path, monkeypatch):
    closed = []
    broker = Mock()
    broker.account_id = "12345678"
    broker.health.return_value = {"account_type": "STOCK"}
    broker.snapshot.return_value = {"cash": 1000.0, "frozen_cash": 0.0, "positions": [], "orders": []}
    broker.poll.return_value = []
    broker.close.side_effect = lambda: (closed.append("broker"), (_ for _ in ()).throw(OSError("broker close boom")))

    service = Mock()
    service.close.side_effect = lambda: closed.append("service")

    monkeypatch.setattr(qmt_order_lifecycle, "QmtTradingProvider", lambda *args, **kwargs: broker)
    monkeypatch.setattr(qmt_order_lifecycle, "create_service", lambda *args, **kwargs: service)
    monkeypatch.setattr(qmt_order_lifecycle, "live_quotes", Mock(side_effect=RuntimeError("quote boom")))

    with pytest.raises(OSError, match="broker close boom"):
        qmt_order_lifecycle.main(["--output-dir", str(tmp_path / "out")])
    assert closed == ["broker", "service"]
