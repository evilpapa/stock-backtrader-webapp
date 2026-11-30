"""历史 IC 方向只可使用持有期已结束的观测。"""
import json
import inspect
import sys
import unittest
from copy import deepcopy
from dataclasses import fields, is_dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from examples.intraday_all_factor_backtest import main as run_intraday_cli
from src.datahub.duckdb_frames import file_sha256, read_frame, write_frame
from src.utils import intraday_all_factor_backtest, research_strategy_backtest
from src.utils.intraday_all_factor_backtest import training_directions, weekly_execution_dates


BASELINE_CSV_SHA256 = {
    "directions.csv": "b166911afe62ef0d70d1d230daee5bb8a152a1184e6bd48bdec5e56d494cf86e",
    "latest_holdings.csv": "ca2f618b1b9adf9a11523e8d385297e6144b03122a4eeedf17dc237a94d780ec",
    "latest_selection.csv": "4e2aab8e9e6398550c7755cf89238d16efc983c29cd2ebfc1e02e06f3f2b54b7",
    "nav.csv": "6cb13670f36b26a41b9d91145a4adab838db56a678f7da0c5f4979e1035e00cb",
    "targets.csv": "d2e77ffafaa91ebf918155bfa213072b6c64331344f9c47f407c59b40b1f5c7f",
    "trades.csv": "b573d3c6c919ee21cd9149f5c4a50df571c24f7f228e268d3c8ea300c5f438fc",
    "training_windows.csv": "3c07e86aa5f6169559fc7f55c203b396b8e9459757e69006cd867da0ad3520d7",
}


class DirectionTimingTest(unittest.TestCase):
    def test_excludes_future_exit_and_requires_full_window(self):
        history=pd.DataFrame({'exit_date':pd.to_datetime(['2022-01-03','2022-01-10','2022-01-17']), 'rank_ic':[0.2,0.1,-0.9]})
        byfactor={'factor':history}
        self.assertEqual(training_directions(byfactor,pd.Timestamp('2022-01-09'),window=2),{})
        self.assertEqual(training_directions(byfactor,pd.Timestamp('2022-01-10'),window=2),{'factor':1})
        self.assertEqual(training_directions(byfactor,pd.Timestamp('2022-01-17'),window=2),{'factor':-1})

    def test_weekly_schedule_excludes_partial_week_and_handles_closed_friday(self):
        days = pd.DatetimeIndex(['2026-11-19', '2026-11-23', '2026-11-24', '2026-11-27', '2026-11-30'])
        end = pd.Timestamp('2026-11-23')
        self.assertEqual(weekly_execution_dates(days, end, pd.Timestamp('2026-11-24')),
                         {pd.Timestamp('2026-11-19'): end})


@pytest.fixture
def weekly_artifact_inputs(tmp_path, monkeypatch):
    dates = pd.bdate_range("2021-01-04", periods=6)
    symbols = [f"{600000 + index}.SH" for index in range(20)]
    snapshots = tmp_path / "csi500" / "snapshots.duckdb"
    calendar = tmp_path / "calendar.duckdb"
    coverage = tmp_path / "coverage.duckdb"
    history = tmp_path / "history.csv"
    reference_dir = tmp_path / "quotes"
    write_frame(snapshots, pd.DataFrame({"con_code": symbols}))
    write_frame(calendar, pd.DataFrame({"date": dates}))
    coverage_rows = pd.MultiIndex.from_product([symbols, dates[:-1]], names=["symbol", "date"]).to_frame(index=False)
    write_frame(coverage, coverage_rows.assign(eligible=True))
    write_frame(reference_dir / "reference/stock_basic.duckdb", pd.DataFrame({
        "ts_code": symbols, "name": symbols,
    }))
    write_frame(reference_dir / "reference/index_000905.SH.duckdb", pd.DataFrame({
        "trade_date": dates.strftime("%Y%m%d"), "open": 200.0,
    }))
    for day in dates:
        write_frame(reference_dir / "raw/daily" / f"{day:%Y%m%d}.duckdb", pd.DataFrame({
            "ts_code": symbols, "trade_date": day.strftime("%Y%m%d"),
            "open": 10.0, "close": 10.0, "pre_close": 10.0, "vol": 1000,
        }))

    auction_fields = intraday_all_factor_backtest.FACTOR_COLUMNS
    minute_fields = [f"minute_{index}" for index in range(46 - len(auction_fields))]
    exit_dates = pd.date_range(end="2021-01-01", periods=52, freq="W-FRI")
    history_rows = pd.MultiIndex.from_product(
        [minute_fields + auction_fields, exit_dates], names=["factor", "exit_date"],
    ).to_frame(index=False)
    history_rows.assign(
        signal_date=history_rows["exit_date"] - pd.Timedelta(days=3), rank_ic=0.1,
    ).to_csv(history, index=False)

    def fake_factors(path, day, selected_symbols, snapshot_path, *, auction=False):
        columns = auction_fields if auction else minute_fields
        values = {field: range(len(selected_symbols)) for field in columns}
        return pd.DataFrame({"symbol": selected_symbols, "date": day, **values}), {}

    def reject_remote_calendar():
        raise AssertionError("expected the local exchange calendar")

    monkeypatch.setattr(intraday_all_factor_backtest, "load_factors", fake_factors)
    monkeypatch.setattr(intraday_all_factor_backtest, "create_service", reject_remote_calendar)
    paths = {
        "factor_dir": tmp_path / "minute", "auction_dir": tmp_path / "auction",
        "coverage": coverage, "history": history, "snapshots": snapshots, "reference_dir": reference_dir,
    }
    return {"paths": paths, "calendar": calendar, "dates": dates}


def assert_intraday_frames_equal(actual, expected):
    assert type(actual) is type(expected)
    for result_field in fields(expected):
        if result_field.name == "result_dir":
            continue
        actual_value = getattr(actual, result_field.name)
        expected_value = getattr(expected, result_field.name)
        if isinstance(expected_value, pd.DataFrame):
            pd.testing.assert_frame_equal(
                actual_value, expected_value, check_dtype=True, check_exact=False,
                rtol=1e-10, atol=1e-12, check_names=True,
            )
        else:
            assert actual_value == expected_value


def seed_factor_summary(output_dir):
    summary_path = output_dir.parent / "factor_research" / "factor_summary.csv"
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({
        "factor": ["minute_0", "auction_legacy"], "RankIC均值": [0.12, -0.03],
        "observations": [52, 104], "legacy_note": ["独立历史研究", "非本次组合计算"],
    }).to_csv(summary_path, index=False, encoding="utf-8-sig")
    return summary_path


def run_weekly_page(inputs, output_dir):
    return research_strategy_backtest.run_intraday_all_factor_backtest(
        output_dir=output_dir, **inputs["paths"],
    )


def test_weekly_research_cli_and_page_use_the_same_artifact_pipeline(tmp_path, weekly_artifact_inputs):
    paths = weekly_artifact_inputs["paths"]
    calendar = weekly_artifact_inputs["calendar"]
    dates = weekly_artifact_inputs["dates"]
    cli_dir = tmp_path / "cli"
    page_dir = tmp_path / "page"
    summary_path = seed_factor_summary(page_dir)
    summary_bytes = summary_path.read_bytes()
    argv = [flag for key, value in paths.items() for flag in (f"--{key.replace('_', '-')}", str(value))]
    run_intraday_cli(argv + [
        "--output-dir", str(cli_dir), "--calendar", str(calendar), "--valuation-end", "2021-01-11",
    ])

    argv_before = sys.argv
    frames = research_strategy_backtest.run_intraday_all_factor_backtest(output_dir=page_dir, **paths)
    assert sys.argv is argv_before
    assert not frames.nav_detail.empty
    page_metrics = json.loads((page_dir / "metrics.json").read_text())
    assert page_metrics["code_sha256"] == file_sha256(intraday_all_factor_backtest.__file__)
    assert page_metrics["rebalance_count"] == 1
    assert page_metrics["latest_trade_date"] == "2021-01-11"
    assert len(page_metrics["daily_source_versions"]) == len(dates)
    assert {path.name for path in page_dir.iterdir()} == {path.name for path in cli_dir.iterdir()}
    for path in page_dir.glob("*.csv"):
        assert path.read_bytes() == (cli_dir / path.name).read_bytes()
        assert file_sha256(path) == BASELINE_CSV_SHA256[path.name]
    assert {path.name for path in page_dir.glob("*.csv")} == set(BASELINE_CSV_SHA256)
    pd.testing.assert_frame_equal(read_frame(page_dir / "scores.duckdb"), read_frame(cli_dir / "scores.duckdb"))
    assert page_metrics == json.loads((cli_dir / "metrics.json").read_text())
    archive = research_strategy_backtest.load_intraday_all_factor_results(page_dir)
    assert archive is not None
    assert frames.result_dir == archive.result_dir == page_dir
    assert_intraday_frames_equal(frames, archive)
    assert frames.raw_metrics == page_metrics
    for table_name, columns in (
        ("nav_detail", ("Date",)), ("latest_selection", ("signal_date", "trade_date")),
        ("latest_holdings", ("valuation_date",)), ("trades", ("date",)),
        ("targets", ("signal_date", "trade_date")), ("directions", ("signal_date",)),
    ):
        table = getattr(frames, table_name)
        assert table.index.equals(pd.RangeIndex(len(table)))
        for column in columns:
            assert table[column].dtype == np.dtype("object")
            assert table[column].str.fullmatch(r"\d{4}-\d{2}-\d{2}").all()
    pd.testing.assert_frame_equal(frames.factor_summary, pd.read_csv(summary_path, encoding="utf-8-sig"))
    assert summary_path.read_bytes() == summary_bytes


@pytest.mark.parametrize("interference", ["overwrite", "delete"])
def test_weekly_runner_owns_current_frames_after_completed_metrics_publication(
    interference, tmp_path, monkeypatch, weekly_artifact_inputs,
):
    reference_dir = tmp_path / "reference_run" / "backtest"
    output_dir = tmp_path / "current_run" / "backtest"
    seed_factor_summary(reference_dir)
    summary_path = seed_factor_summary(output_dir)
    summary_bytes = summary_path.read_bytes()
    run_weekly_page(weekly_artifact_inputs, reference_dir)
    expected = research_strategy_backtest.load_intraday_all_factor_results(reference_dir)
    assert expected is not None
    original_replace = Path.replace
    original_write = Path.write_text
    original_csv = pd.DataFrame.to_csv
    publications = []
    changed = []

    def interfere_after_metrics_publish(staged, target):
        published = original_replace(staged, target)
        target_path = Path(target)
        if target_path == output_dir / "metrics.json":
            publications.append(json.loads(target_path.read_text(encoding="utf-8")))
            for csv_path in output_dir.glob("*.csv"):
                changed.append(csv_path.name)
                if interference == "delete":
                    csv_path.unlink()
                else:
                    frame = pd.read_csv(csv_path)
                    for column in frame:
                        if pd.api.types.is_numeric_dtype(frame[column]):
                            frame[column] = frame[column] * 10 + 99
                    original_csv(frame, csv_path, index=False)
            changed.append(target_path.name)
            if interference == "delete":
                target_path.unlink()
            else:
                original_write(target_path, json.dumps({
                    "rebalance_count": 999, "total_commission": 98765.0,
                    "latest_signal_date": "2099-01-01", "competing_writer": True,
                }), encoding="utf-8")
        return published

    monkeypatch.setattr(Path, "replace", interfere_after_metrics_publish)
    actual = run_weekly_page(weekly_artifact_inputs, output_dir)
    assert len(publications) == 1
    assert set(changed) == {
        "nav.csv", "trades.csv", "targets.csv", "directions.csv", "training_windows.csv",
        "latest_selection.csv", "latest_holdings.csv", "metrics.json",
    }
    assert actual.result_dir == output_dir
    assert actual.raw_metrics == publications[0] == expected.raw_metrics
    assert_intraday_frames_equal(actual, expected)
    assert summary_path.read_bytes() == summary_bytes


@pytest.mark.parametrize("read_boundary", ["loader", "csv", "metrics_json"])
def test_weekly_runner_does_not_reload_current_computation_from_published_artifacts(
    read_boundary, tmp_path, monkeypatch, weekly_artifact_inputs,
):
    reference_dir = tmp_path / "reference_run" / "backtest"
    output_dir = tmp_path / "current_run" / "backtest"
    seed_factor_summary(reference_dir)
    summary_path = seed_factor_summary(output_dir)
    run_weekly_page(weekly_artifact_inputs, reference_dir)
    expected = research_strategy_backtest.load_intraday_all_factor_results(reference_dir)
    assert expected is not None
    if read_boundary == "loader":
        def forbidden_loader(*args, **kwargs):
            raise AssertionError("current runner must not invoke its archive loader")

        monkeypatch.setattr(research_strategy_backtest, "load_intraday_all_factor_results", forbidden_loader)
    elif read_boundary == "csv":
        original_read = pd.read_csv

        def forbid_current_csv(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and Path(path).parent == output_dir:
                raise AssertionError("current computation must not be reconstructed from published CSV")
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(pd, "read_csv", forbid_current_csv)
    else:
        original_read = Path.read_text

        def forbid_current_metrics(path, *args, **kwargs):
            if path == output_dir / "metrics.json":
                raise AssertionError("current metrics must not be reconstructed from published JSON")
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", forbid_current_metrics)
    actual = run_weekly_page(weekly_artifact_inputs, output_dir)
    assert actual.result_dir == output_dir
    assert_intraday_frames_equal(actual, expected)
    assert actual.factor_summary.columns.tolist() == ["factor", "RankIC均值", "observations", "legacy_note"]
    pd.testing.assert_frame_equal(actual.factor_summary, pd.read_csv(summary_path, encoding="utf-8-sig"))


def test_weekly_calculation_returns_raw_result_without_creating_or_writing_outputs(
    tmp_path, monkeypatch, weekly_artifact_inputs,
):
    calculate = intraday_all_factor_backtest.calculate_intraday_backtest
    execute_signature = inspect.signature(intraday_all_factor_backtest.execute_intraday_backtest)
    calculate_signature = inspect.signature(calculate)
    assert list(calculate_signature.parameters) == [
        name for name in execute_signature.parameters if name != "output_dir"
    ]
    for name, parameter in calculate_signature.parameters.items():
        assert parameter == execute_signature.parameters[name]
    before = {
        str(path.relative_to(tmp_path)): file_sha256(path) if path.is_file() else None
        for path in tmp_path.rglob("*")
    }

    def forbidden_publish(*args, **kwargs):
        raise AssertionError("calculate must not publish output artifacts")

    with monkeypatch.context() as guard:
        guard.setattr(pd.DataFrame, "to_csv", forbidden_publish)
        guard.setattr(Path, "write_text", forbidden_publish)
        guard.setattr(Path, "mkdir", forbidden_publish)
        guard.setattr(intraday_all_factor_backtest, "write_frame", forbidden_publish)
        result = calculate(
            **weekly_artifact_inputs["paths"], calendar_path=weekly_artifact_inputs["calendar"],
            valuation_end="2021-01-11",
        )
    assert before == {
        str(path.relative_to(tmp_path)): file_sha256(path) if path.is_file() else None
        for path in tmp_path.rglob("*")
    }
    assert is_dataclass(result)
    assert isinstance(result, intraday_all_factor_backtest.IntradayBacktestResult)
    assert [result_field.name for result_field in fields(result)] == [
        "metrics", "nav", "trades", "targets", "directions", "scores", "training_windows",
        "latest_selection", "latest_holdings",
    ]
    assert isinstance(result.metrics, dict)
    assert result.metrics["rebalance_count"] == 1
    assert len(result.scores) == 20
    assert len(result.training_windows) == 46
    assert len(result.latest_selection) == len(result.latest_holdings) == 2
    assert np.isfinite(result.nav["nav"].to_numpy()).all()
    assert np.isclose(
        result.latest_holdings["market_value"].sum() + result.metrics["final_cash"],
        result.metrics["final_equity"],
    )
    assert pd.api.types.is_datetime64_any_dtype(result.nav["date"])
    tables = result.csv_tables()
    assert [name for name, table in tables] == [
        "nav", "trades", "targets", "directions", "training_windows", "latest_selection", "latest_holdings",
    ]
    for name, table in tables:
        assert table is getattr(result, name)


def test_weekly_writer_and_execute_preserve_legacy_artifacts_and_do_not_mutate_calculation(
    tmp_path, weekly_artifact_inputs,
):
    arguments = weekly_artifact_inputs["paths"] | {
        "calendar_path": weekly_artifact_inputs["calendar"], "valuation_end": "2021-01-11",
    }
    result = intraday_all_factor_backtest.calculate_intraday_backtest(**arguments)
    snapshot = {
        result_field.name: deepcopy(getattr(result, result_field.name))
        for result_field in fields(result)
    }
    output_dir = tmp_path / "published"
    assert not output_dir.exists()
    assert intraday_all_factor_backtest.write_intraday_backtest_results(result, output_dir) is None
    assert {path.name for path in output_dir.iterdir()} == set(BASELINE_CSV_SHA256) | {
        "scores.duckdb", "metrics.json",
    }
    for name, table in result.csv_tables():
        path = output_dir / f"{name}.csv"
        assert path.read_bytes() == table.to_csv(index=False).encode("utf-8")
        assert file_sha256(path) == BASELINE_CSV_SHA256[path.name]
    assert (output_dir / "metrics.json").read_bytes() == json.dumps(
        result.metrics, ensure_ascii=False, indent=2,
    ).encode("utf-8")
    for name, value in snapshot.items():
        current = getattr(result, name)
        if isinstance(value, pd.DataFrame):
            pd.testing.assert_frame_equal(current, value, check_dtype=True, check_exact=True)
        else:
            assert current == value
    execute_dir = tmp_path / "execute"
    metrics = intraday_all_factor_backtest.execute_intraday_backtest(output_dir=execute_dir, **arguments)
    assert isinstance(metrics, dict)
    assert metrics == result.metrics == json.loads((execute_dir / "metrics.json").read_text(encoding="utf-8"))
    for filename in set(BASELINE_CSV_SHA256) | {"metrics.json"}:
        assert (execute_dir / filename).read_bytes() == (output_dir / filename).read_bytes()
    pd.testing.assert_frame_equal(
        read_frame(execute_dir / "scores.duckdb"), read_frame(output_dir / "scores.duckdb"), check_dtype=True,
    )


def test_weekly_runner_keeps_independent_factor_summary_snapshot_before_publication(
    tmp_path, monkeypatch, weekly_artifact_inputs,
):
    output_dir = tmp_path / "backtest"
    summary_path = seed_factor_summary(output_dir)
    original_summary = pd.read_csv(summary_path, encoding="utf-8-sig")
    replacement = original_summary.assign(legacy_note="后来写入的独立实验")
    original_read = pd.read_csv
    original_replace = Path.replace
    events = []

    def read_summary(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and Path(path) == summary_path:
            events.append("factor_summary_read")
        return original_read(path, *args, **kwargs)

    def replace_summary_after_publication(staged, target):
        published = original_replace(staged, target)
        if Path(target) == output_dir / "metrics.json":
            events.append("metrics_published")
            replacement.to_csv(summary_path, index=False, encoding="utf-8-sig")
        return published

    monkeypatch.setattr(pd, "read_csv", read_summary)
    monkeypatch.setattr(Path, "replace", replace_summary_after_publication)
    current = run_weekly_page(weekly_artifact_inputs, output_dir)
    assert events == ["factor_summary_read", "metrics_published"]
    pd.testing.assert_frame_equal(current.factor_summary, original_summary, check_dtype=True)
    archive = research_strategy_backtest.load_intraday_all_factor_results(output_dir)
    assert archive is not None
    pd.testing.assert_frame_equal(archive.factor_summary, replacement, check_dtype=True)


@pytest.mark.parametrize("selected_names", [
    pytest.param((None, None), id="all_none"),
    pytest.param((None, "保留名称"), id="partial_none"),
    pytest.param(("", ""), id="all_empty"),
    pytest.param(("", "保留名称"), id="partial_empty"),
    pytest.param(("NA", "NaN"), id="csv_na_nan"),
    pytest.param(("NULL", "N/A"), id="csv_null_na"),
    pytest.param(("null", "nan"), id="csv_lowercase"),
    pytest.param(("<NA>", "None"), id="csv_angle_na_none"),
    pytest.param(("#N/A", "#N/A N/A"), id="csv_hash_na"),
    pytest.param(("#NA", "n/a"), id="csv_na_variants"),
    pytest.param(("-NaN", "-nan"), id="csv_negative_nan"),
    pytest.param(("-1.#IND", "-1.#QNAN"), id="csv_negative_ind"),
    pytest.param(("1.#IND", "1.#QNAN"), id="csv_ind"),
    pytest.param(("NA", "保留名称"), id="partial_csv_marker"),
    pytest.param(("NAx", "NULLx"), id="non_missing_literals"),
])
def test_weekly_missing_names_match_archive_display_without_changing_raw_result_or_writer(
    selected_names, tmp_path, monkeypatch, weekly_artifact_inputs,
):
    paths = weekly_artifact_inputs["paths"]
    basic_path = paths["reference_dir"] / "reference" / "stock_basic.duckdb"
    basic = read_frame(basic_path)
    selected_symbols = basic["ts_code"].tolist()[-2:]
    expected_raw_names = dict(zip(selected_symbols, selected_names, strict=True))
    for symbol, name in expected_raw_names.items():
        basic.loc[basic["ts_code"].eq(symbol), "name"] = name
    write_frame(basic_path, basic)

    raw_result = intraday_all_factor_backtest.calculate_intraday_backtest(**paths)
    raw_tables = {
        field_name: getattr(raw_result, field_name).copy(deep=True)
        for field_name in ("latest_selection", "latest_holdings")
    }
    for table in raw_tables.values():
        assert set(table["symbol"]) == set(selected_symbols)
        assert table["name"].dtype == np.dtype("object")
        for symbol, expected_name in expected_raw_names.items():
            value = table.loc[table["symbol"].eq(symbol), "name"].item()
            if expected_name is None:
                assert value is None
            else:
                assert value == expected_name

    raw_dir = tmp_path / "raw_publication"
    intraday_all_factor_backtest.write_intraday_backtest_results(raw_result, raw_dir)
    for name, table in raw_tables.items():
        assert (raw_dir / f"{name}.csv").read_bytes() == table.to_csv(index=False).encode("utf-8")
        pd.testing.assert_frame_equal(getattr(raw_result, name), table, check_dtype=True, check_exact=True)

    original_calculate = research_strategy_backtest.calculate_intraday_backtest
    calculations = []

    def capture_real_calculation(*args, **kwargs):
        result = original_calculate(*args, **kwargs)
        snapshots = {
            field_name: getattr(result, field_name).copy(deep=True)
            for field_name in raw_tables
        }
        calculations.append((result, snapshots))
        return result

    monkeypatch.setattr(research_strategy_backtest, "calculate_intraday_backtest", capture_real_calculation)
    output_dir = tmp_path / "runner"
    current = run_weekly_page(weekly_artifact_inputs, output_dir)
    archive = research_strategy_backtest.load_intraday_all_factor_results(output_dir)
    assert archive is not None
    assert current.result_dir == archive.result_dir == output_dir
    assert_intraday_frames_equal(current, archive)
    assert current.raw_metrics == raw_result.metrics
    assert len(calculations) == 1
    calculated, snapshots = calculations[0]
    for field_name, raw_snapshot in snapshots.items():
        pd.testing.assert_frame_equal(
            getattr(calculated, field_name), raw_snapshot, check_dtype=True, check_exact=True,
        )
        pd.testing.assert_frame_equal(raw_snapshot, raw_tables[field_name], check_dtype=True, check_exact=True)
        current_names = getattr(current, field_name)["name"]
        archive_names = getattr(archive, field_name)["name"]
        pd.testing.assert_series_equal(current_names, archive_names, check_dtype=True, check_exact=True)
        pd.testing.assert_series_equal(current_names.isna(), archive_names.isna())
        missing_values = current_names.loc[archive_names.isna()].tolist()
        assert all(isinstance(value, float) and np.isnan(value) for value in missing_values)
        if archive_names.isna().all():
            assert current_names.dtype == np.dtype("float64")
        else:
            assert current_names.dtype == np.dtype("object")
    for filename in set(BASELINE_CSV_SHA256) | {"metrics.json"}:
        assert (output_dir / filename).read_bytes() == (raw_dir / filename).read_bytes()


if __name__=='__main__':unittest.main()
