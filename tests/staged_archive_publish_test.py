import json
from pathlib import Path

import pandas as pd
import pytest

from src.atomic_file import atomic_file_batch
from src.utils import backtest_common
from src.utils import intraday_all_factor_backtest as intraday_bt
from src.utils import turnover_stability_backtest as turnover_bt
from src.utils import turtle_backtest


def _snapshot_files(directory: Path) -> dict[str, bytes]:
    return {p.name: p.read_bytes() for p in sorted(directory.iterdir()) if p.is_file()}


def _no_staging_dirs(directory: Path) -> bool:
    return not any(p.name.startswith(".publish-") for p in directory.iterdir())


# ---------------------------------------------------------------------------
# 1. Core atomic_file_batch contract
# ---------------------------------------------------------------------------


def test_atomic_file_batch_publishes_in_registration_order(tmp_path, monkeypatch):
    replaced: list[str] = []
    original_replace = Path.replace

    def track_replace(self: Path, target: Path):
        replaced.append(Path(target).name)
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", track_replace)
    with atomic_file_batch(tmp_path) as batch:
        batch.path("detail.csv").write_text("a\n1\n", encoding="utf-8")
        batch.path("nav.csv").write_text("date,nav\n2026-01-02,1.0\n", encoding="utf-8")
        batch.path("metrics.json").write_text('{"ok": true}\n', encoding="utf-8")

    assert replaced == ["detail.csv", "nav.csv", "metrics.json"]
    assert _no_staging_dirs(tmp_path)
    assert (tmp_path / "metrics.json").read_text(encoding="utf-8") == '{"ok": true}\n'


def test_atomic_file_batch_failure_preserves_existing_files_and_cleans_staging(tmp_path):
    (tmp_path / "detail.csv").write_text("old_detail\n", encoding="utf-8")
    (tmp_path / "metrics.json").write_text('{"version": 1}\n', encoding="utf-8")
    before = _snapshot_files(tmp_path)

    with pytest.raises(RuntimeError, match="mid-write boom"):
        with atomic_file_batch(tmp_path) as batch:
            batch.path("detail.csv").write_text("new_detail\n", encoding="utf-8")
            raise RuntimeError("mid-write boom")

    assert _snapshot_files(tmp_path) == before
    assert _no_staging_dirs(tmp_path)


def test_atomic_file_batch_rejects_unwritten_registered_file_without_touching_destination(tmp_path):
    (tmp_path / "a.csv").write_text("old_a\n", encoding="utf-8")
    before = _snapshot_files(tmp_path)

    with pytest.raises(FileNotFoundError, match="b.csv"):
        with atomic_file_batch(tmp_path) as batch:
            batch.path("a.csv").write_text("new_a\n", encoding="utf-8")
            batch.path("b.csv")  # registered but never written

    assert _snapshot_files(tmp_path) == before
    assert _no_staging_dirs(tmp_path)


@pytest.mark.parametrize("bad_name", ["../escape.csv", "sub/a.csv", "/tmp/abs.csv", ".", "..", ""])
def test_atomic_file_batch_rejects_non_basename_or_duplicate_targets(tmp_path, bad_name):
    with pytest.raises(ValueError):
        with atomic_file_batch(tmp_path) as batch:
            batch.path(bad_name)

    with pytest.raises(ValueError, match="duplicate"):
        with atomic_file_batch(tmp_path) as batch:
            batch.path("same.csv")
            batch.path("same.csv")


# ---------------------------------------------------------------------------
# 2. Production writers: mid-batch failure leaves prior archive byte-for-byte intact
# ---------------------------------------------------------------------------


def test_save_results_stages_before_publish_and_commits_metrics_last(tmp_path, monkeypatch):
    df = pd.DataFrame({"Date": ["2025-01-02"], "策略": [1.0]})
    metrics = pd.DataFrame({"策略": ["A"], "年化收益率": [0.1]})
    backtest_common.save_results(tmp_path, metrics, df, df, df, df)
    before = _snapshot_files(tmp_path)

    # Inject failure on performance_metrics.csv write -> nothing in tmp_path changes
    original_to_csv = pd.DataFrame.to_csv

    def fail_on_metrics(self, path_or_buf=None, *args, **kwargs):
        if isinstance(path_or_buf, Path) and path_or_buf.name == "performance_metrics.csv":
            raise OSError("simulated metrics write failure")
        return original_to_csv(self, path_or_buf, *args, **kwargs)

    new_df = pd.DataFrame({"Date": ["2025-01-02"], "策略": [9.9]})
    monkeypatch.setattr(pd.DataFrame, "to_csv", fail_on_metrics)
    with pytest.raises(OSError, match="simulated metrics write failure"):
        backtest_common.save_results(tmp_path, metrics, new_df, new_df, new_df, new_df)
    assert _snapshot_files(tmp_path) == before
    assert _no_staging_dirs(tmp_path)

    # Normal publish commits performance_metrics.csv last
    monkeypatch.setattr(pd.DataFrame, "to_csv", original_to_csv)
    replaced: list[str] = []
    original_replace = Path.replace

    def track_replace(self: Path, target: Path):
        replaced.append(Path(target).name)
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", track_replace)
    backtest_common.save_results(tmp_path, metrics, new_df, new_df, new_df, new_df)
    assert replaced[-1] == "performance_metrics.csv"


def test_write_intraday_backtest_results_preserves_archive_on_mid_publish_error(tmp_path, monkeypatch):
    def make_res(val: float) -> intraday_bt.IntradayBacktestResult:
        return intraday_bt.IntradayBacktestResult(
            metrics={"rebalance_count": int(val)},
            nav=pd.DataFrame({"date": ["2026-11-23"], "nav": [val]}),
            trades=pd.DataFrame({"date": ["2026-11-23"], "symbol": ["000001.SZ"]}),
            targets=pd.DataFrame({"signal_date": ["2026-11-20"], "symbol": ["000001.SZ"]}),
            directions=pd.DataFrame({"signal_date": ["2026-11-20"], "f1": [1]}),
            scores=pd.DataFrame({"signal_date": ["2026-11-20"], "symbol": ["000001.SZ"], "score": [val]}),
            training_windows=pd.DataFrame({"signal_date": ["2026-11-20"], "factor": ["f1"]}),
            latest_selection=pd.DataFrame({"symbol": ["000001.SZ"], "rank": [1]}),
            latest_holdings=pd.DataFrame({"symbol": ["000001.SZ"], "actual_weight": [1.0]}),
        )

    intraday_bt.write_intraday_backtest_results(make_res(1.0), tmp_path)
    before = _snapshot_files(tmp_path)

    original_write_text = Path.write_text

    def fail_metrics_json(self: Path, data: str, *args, **kwargs):
        if self.name == "metrics.json":
            raise OSError("simulated metrics.json failure")
        return original_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_metrics_json)
    with pytest.raises(OSError, match="simulated metrics.json failure"):
        intraday_bt.write_intraday_backtest_results(make_res(2.0), tmp_path)

    assert _snapshot_files(tmp_path) == before
    assert _no_staging_dirs(tmp_path)

    # Normal publish commits nav.csv and metrics.json last
    monkeypatch.setattr(Path, "write_text", original_write_text)
    replaced: list[str] = []
    original_replace = Path.replace

    def track_replace(self: Path, target: Path):
        if Path(target).parent == tmp_path:
            replaced.append(Path(target).name)
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", track_replace)
    intraday_bt.write_intraday_backtest_results(make_res(2.0), tmp_path)
    assert replaced[-3:] == ["scores.duckdb", "nav.csv", "metrics.json"]
    assert json.loads((tmp_path / "metrics.json").read_text(encoding="utf-8"))["rebalance_count"] == 2


def test_write_turnover_stability_results_preserves_archive_on_mid_publish_error(tmp_path, monkeypatch):
    def make_res(val: float) -> turnover_bt.TurnoverStabilityResult:
        return turnover_bt.TurnoverStabilityResult(
            tables={
                "factor_summary": pd.DataFrame({"因子": ["SCR"], "IC": [val]}),
                "performance_metrics": pd.DataFrame({"组合": ["A"], "年化收益": [val]}),
                "cumulative_returns": pd.DataFrame({"A": [1.0, val]}, index=pd.Index(["2025-01-02", "2025-01-03"], name="trade_date")),
                "index_universe_summary": pd.DataFrame(),
            },
            factor_evaluations={},
            long_daily=pd.DataFrame(),
            csi300_daily=None,
            targets={},
            metadata={"latest_signal_date": f"2025-01-0{int(val)}"},
        )

    turnover_bt.write_turnover_stability_results(make_res(1.0), tmp_path, encoding="utf-8-sig", summary_fields={"k": 1})
    before = _snapshot_files(tmp_path)

    original_write_text = Path.write_text

    def fail_summary(self: Path, data: str, *args, **kwargs):
        if self.name == "summary.json":
            raise OSError("simulated summary.json failure")
        return original_write_text(self, data, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_summary)
    with pytest.raises(OSError, match="simulated summary.json failure"):
        turnover_bt.write_turnover_stability_results(make_res(2.0), tmp_path, encoding="utf-8-sig", summary_fields={"k": 2})

    assert _snapshot_files(tmp_path) == before
    assert _no_staging_dirs(tmp_path)

    monkeypatch.setattr(Path, "write_text", original_write_text)
    replaced: list[str] = []
    original_replace = Path.replace

    def track_replace(self: Path, target: Path):
        replaced.append(Path(target).name)
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", track_replace)
    turnover_bt.write_turnover_stability_results(make_res(2.0), tmp_path, encoding="utf-8-sig", summary_fields={"k": 2})
    assert replaced[-2:] == ["performance_metrics.csv", "summary.json"]


def test_turtle_save_outputs_preserves_archive_on_mid_publish_error(tmp_path, monkeypatch):
    equity = pd.DataFrame({
        "date": pd.to_datetime(["2025-01-02", "2025-01-03"]),
        "value": [100000.0, 101000.0],
        "close": [10.0, 10.1],
        "position": [0, 100],
        "returns": [0.0, 0.01],
        "cummax": [100000.0, 101000.0],
        "drawdown": [0.0, 0.0],
    })
    trades = pd.DataFrame({"date": ["2025-01-03"], "action": ["BUY"], "price": [10.1]})
    cfg = turtle_backtest.TurtleBacktestConfig(output_dir=tmp_path)
    metrics = turtle_backtest.build_turtle_metrics(equity)
    turtle_backtest.save_outputs(equity, trades, cfg, metrics_df=metrics)
    before = _snapshot_files(tmp_path)

    original_to_csv = pd.DataFrame.to_csv

    def fail_metrics(self, path_or_buf=None, *args, **kwargs):
        if isinstance(path_or_buf, Path) and path_or_buf.name == "performance_metrics.csv":
            raise OSError("simulated turtle metrics failure")
        return original_to_csv(self, path_or_buf, *args, **kwargs)

    new_equity = equity.assign(value=[100000.0, 120000.0])
    monkeypatch.setattr(pd.DataFrame, "to_csv", fail_metrics)
    with pytest.raises(OSError, match="simulated turtle metrics failure"):
        turtle_backtest.save_outputs(new_equity, trades, cfg, metrics_df=metrics)

    assert _snapshot_files(tmp_path) == before
    assert _no_staging_dirs(tmp_path)


def test_trading_replay_publishes_audit_files_via_atomic_batch_and_commits_metrics_last(tmp_path, monkeypatch):
    from src.datahub.duckdb_frames import write_frame
    from src.trading import replay

    ref_dir = tmp_path / "ref"
    targets_csv = tmp_path / "targets.csv"
    out_dir = tmp_path / "replay_out"
    pd.DataFrame({
        "signal_date": ["2026-11-20"],
        "trade_date": ["2026-11-23"],
        "symbol": ["000001.SZ"],
        "target_weight": [0.5],
        "strategy_id": ["intraday46"],
    }).to_csv(targets_csv, index=False)
    write_frame(
        ref_dir / "raw" / "daily" / "20261123.duckdb",
        pd.DataFrame({
            "ts_code": ["000001.SZ"],
            "trade_date": ["20261123"],
            "open": [10.0],
            "close": [10.2],
            "pre_close": [10.0],
            "vol": [100000],
        }),
    )

    replaced: list[str] = []
    original_replace = Path.replace

    def track_replace(self: Path, target: Path):
        if Path(target).parent == out_dir:
            replaced.append(Path(target).name)
        return original_replace(self, target)

    monkeypatch.setattr(Path, "replace", track_replace)
    metrics = replay.run_replay(targets_csv, ref_dir, out_dir, initial_cash=100_000.0)
    assert metrics["orders"] >= 1
    assert _no_staging_dirs(out_dir)
    assert replaced[-4:] == ["nav.csv", "data_versions.json", "execution_price_audit.csv", "metrics.json"]
    assert set(replaced) == {
        "orders.csv", "fills.csv", "corporate_action_proxies.csv",
        "latest_holdings.csv", "rebalances.csv", "nav.csv",
        "data_versions.json", "execution_price_audit.csv", "metrics.json",
    }


def test_write_targets_and_native_weights_preserve_existing_file_on_write_failure(tmp_path, monkeypatch):
    from src.execution_targets import TargetPortfolio, write_targets
    from src.trading.strategies import write_native_weights

    target_file = tmp_path / "targets.csv"
    target_file.write_text("original_targets\n", encoding="utf-8")
    native_file = tmp_path / "native.csv"
    native_file.write_text("original_native\n", encoding="utf-8")

    def boom_csv(self, *args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(pd.DataFrame, "to_csv", boom_csv)
    portfolio = TargetPortfolio("intraday46", "2026-11-20", "2026-11-23", {"000001.SZ": 1.0})
    with pytest.raises(OSError, match="disk full"):
        write_targets([portfolio], target_file)
    assert target_file.read_text(encoding="utf-8") == "original_targets\n"

    with pytest.raises(OSError, match="disk full"):
        write_native_weights({"2026-11-20": {"000001.SZ": 1.0}}, native_file)
    assert native_file.read_text(encoding="utf-8") == "original_native\n"


def test_atomic_file_exist_ok_false_raises_without_overwriting(tmp_path):
    from src.atomic_file import atomic_file

    target = tmp_path / "selection.csv"
    target.write_text("existing\n", encoding="utf-8")
    with pytest.raises(FileExistsError):
        with atomic_file(target, replace=False, exist_ok=False) as staged:
            staged.write_text("new\n", encoding="utf-8")
    assert target.read_text(encoding="utf-8") == "existing\n"
    assert [p.name for p in tmp_path.iterdir()] == ["selection.csv"]
