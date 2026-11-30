import sys
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest

from scripts import fetch_citic_industry_by_stock
from scripts import fetch_citic_industry_history
from scripts import fetch_csi500_history
from scripts import sector_rotation_dual_weekly
from scripts import sync_qmt_minute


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
