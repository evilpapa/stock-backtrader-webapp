import json
from dataclasses import fields
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from src.strategy.micro_cap_timing_plus import MicroCapTimingParams
from src.strategy_evaluation import SCORE_COLUMNS, SCORE_VERSION, summarize_research_returns
from src.utils import research_strategy_backtest as research
from src.utils.turnover_stability_backtest import TurnoverStabilityResult


RUNNERS = ("free_cash_flow", "micro_cap_timing", "turnover_stability")
OPTIONAL_TURNOVER_FILES = {
    "index_universe_summary": "index_universe_summary.csv",
    "param_sensitivity_is": "param_sensitivity_is.csv",
    "param_sensitivity_oos": "param_sensitivity_oos.csv",
}


def assert_frame_equal(actual, expected):
    pd.testing.assert_frame_equal(
        actual, expected, check_dtype=True, check_exact=False,
        rtol=1e-10, atol=1e-12, check_names=True,
    )


def assert_result_equal(actual, expected):
    assert type(actual) is type(expected)
    for result_field in fields(expected):
        actual_value = getattr(actual, result_field.name)
        expected_value = getattr(expected, result_field.name)
        if isinstance(expected_value, pd.DataFrame):
            assert_frame_equal(actual_value, expected_value)
        else:
            assert actual_value == expected_value


@pytest.fixture
def fake_inputs(monkeypatch, tmp_path):
    dates = pd.bdate_range("2023-02-01", periods=130, name="trade_date")
    symbols = pd.Index(
        ["000001.SZ", "600000.SH", "000651.SZ", "600036.SH", "600519.SH", "000333.SZ"],
        name="symbol",
    )
    sample = np.arange(len(dates), dtype=float)
    returns = pd.DataFrame(
        {symbol: 0.002 * np.sin(sample / (offset + 2)) + 0.0005
         for offset, symbol in enumerate(symbols)}, index=dates,
    )
    panels = {
        "returns": returns,
        "total_mv": pd.DataFrame(1e9, index=dates, columns=symbols),
        "avg_amount": pd.DataFrame(1e6, index=dates, columns=symbols),
        "pb": pd.DataFrame(1.5, index=dates, columns=symbols),
        "is_st": pd.DataFrame(False, index=dates, columns=symbols),
    }
    basic = pd.DataFrame({"list_date": pd.Timestamp("2000-01-01")}, index=symbols)
    members = pd.DataFrame({
        "ts_code": symbols, "l1_name": "制造业", "in_date": "2000-01-01", "out_date": None,
    })
    reference = tmp_path / "fake_reference"
    monkeypatch.setattr(research, "FCF_DATA_DIR", reference)
    monkeypatch.setattr(research, "FCF_BENCHMARKS", {"模拟基准": "000300.SH"})
    monkeypatch.setattr(research, "load_panels", lambda *args: panels)
    monkeypatch.setattr(research, "load_financials", lambda: (pd.DataFrame(), pd.DataFrame()))
    monkeypatch.setattr(research, "load_stock_basic", lambda: basic)

    def read_reference(path):
        assert path == reference / "reference" / "citic_member.duckdb"
        return members.copy(deep=True)

    monkeypatch.setattr(research, "read_frame", read_reference)
    monkeypatch.setattr(
        research, "frame_exists",
        lambda path: path == reference / "reference" / "index_000300.SH.duckdb",
    )
    monkeypatch.setattr(research, "load_index", lambda code: 100 * (1 + returns.iloc[:, 0]).cumprod())

    def candidate_pool(cutoff, market, fundamentals, annual, params):
        assert cutoff in dates
        assert market.index.equals(symbols)
        scores = np.arange(1, len(symbols) + 1, dtype=float)
        if cutoff.month >= 5:
            scores = scores[::-1]
        return pd.DataFrame({
            **{factor: scores for factor in ("fcf_yield", *research.FCF_FACTORS, "composite")},
            "fcf_ttm": scores * 100, "industry": "制造业",
        }, index=symbols)

    monkeypatch.setattr(research, "fcf_candidate_pool", candidate_pool)
    close = 100 + 0.08 * sample + 4 * np.sin(sample / 5)
    index = pd.DataFrame({
        "open": close * (1 + 0.002 * np.cos(sample)),
        "high": close * 1.01, "low": close * 0.99, "close": close, "n": 6,
    }, index=dates)
    factors = pd.DataFrame({
        "flow_breadth": 0.55 + 0.1 * np.sin(sample / 3),
        "main_net_ratio": 0.01 * np.cos(sample / 4),
        "diffusion": 0.65 + 0.3 * np.sin(sample / 7),
    }, index=dates)
    gap = pd.Series(0.01 * np.sin(sample / 9), index=dates)
    dataset = (index, factors, gap, pd.DataFrame())
    monkeypatch.setattr(research, "build_timing_dataset", lambda **kwargs: dataset)
    turnover_calls = []

    def calculate_turnover(**kwargs):
        turnover_calls.append(kwargs)
        daily = returns.iloc[30:60, :2].copy()
        daily.columns = ["模拟SCR", "模拟STR"]
        metrics = pd.DataFrame([
            {"组合": name, "区间": kwargs["full_period_label"]}
            | summarize_research_returns(daily[name])
            | {"月均单边换手": 0.25}
            for name in daily
        ])
        detail = pd.DataFrame({"G1": [0.03, 0.04], "G10": [-0.01, -0.02]}, index=pd.Index(["scr", "str"]))
        grid = pd.DataFrame([[0.12, 0.14], [0.16, 0.18]], index=[10, 30], columns=[20, 40])
        tables = {
            "performance_metrics": metrics,
            "cumulative_returns": (1 + daily).cumprod(),
            "factor_summary": pd.DataFrame({"因子": ["scr"], "区间": ["全区间"], "RankIC均值": [0.07]}),
            "decile_annual_returns": detail,
            "group_dispersion": detail / 10,
            "yearly_scr": pd.DataFrame({"收益": [0.05]}, index=pd.Index([2023], name="年份")),
            "yearly_str": pd.DataFrame({"收益": [0.04]}, index=pd.Index([2023], name="年份")),
            "yearly_pure_scr": pd.DataFrame({"收益": [0.02]}, index=pd.Index([2023], name="年份")),
            "latest_scr_top50": pd.Series([0.1, 0.2], index=symbols[:2].rename("ts_code"), name="scr_zscore"),
            "index_universe_summary": pd.DataFrame({"样本空间": ["模拟300"], "RankIC均值": [0.08]})
            if kwargs["include_index_universes"] else pd.DataFrame(),
            "param_sensitivity_is": grid if kwargs["include_param_grid"] else pd.DataFrame(),
            "param_sensitivity_oos": grid / 2 if kwargs["include_param_grid"] else pd.DataFrame(),
        }
        metadata = {
            "data_range": {"start": str(dates[0].date()), "end": str(dates[-1].date())},
            "rebalance_months": 2, "commission": kwargs["params"].commission,
            "latest_signal_date": str(daily.index[-1].date()),
        }
        return TurnoverStabilityResult(tables, {}, daily, None, {}, metadata)

    monkeypatch.setattr(research, "calculate_turnover_stability", calculate_turnover)
    return {"dataset": dataset, "turnover_calls": turnover_calls}


def run_fake(runner, directory, **kwargs):
    arguments = {"start_date": "2023-03-15", "end_date": "2023-08-01", "output_dir": directory}
    if runner == "free_cash_flow":
        arguments.update(size=3, weight_cap=0.5)
    elif runner == "turnover_stability":
        arguments.update(k_window=13, x_window=29)
    return getattr(research, f"run_{runner}_backtest")(**(arguments | kwargs))


def load_archive(runner, directory):
    return getattr(research, f"load_{runner}_results")(directory)


def seed_overlap(directory):
    directory.mkdir(parents=True, exist_ok=True)
    pd.DataFrame({"date": ["2023-03-10"], "overlap": [0.37]}).to_csv(
        directory / "official_overlap.csv", index=False, encoding="utf-8-sig",
    )


@pytest.mark.parametrize("runner", RUNNERS)
def test_current_result_matches_archive_display_contract_without_competition(runner, fake_inputs, tmp_path):
    directory = tmp_path / runner
    if runner == "free_cash_flow":
        seed_overlap(directory)
    result = run_fake(runner, directory)
    archive = load_archive(runner, directory)
    assert archive is not None
    assert_result_equal(result, archive)
    assert set(SCORE_COLUMNS).issubset(result.metrics.columns)
    assert result.metrics["score_version"].eq(SCORE_VERSION).all()
    assert result.metrics["score"].notna().any()
    assert result.cumulative["Date"].str.fullmatch(r"\d{4}-\d{2}-\d{2}").all()
    assert list(result.drawdown.columns) == list(result.cumulative.columns)
    if runner == "free_cash_flow":
        assert result.official_overlap["overlap"].tolist() == [0.37]
    elif runner == "micro_cap_timing":
        assert "position" in result.signals
    else:
        assert result.metadata["k_window"] == 13
        assert result.metadata["x_window"] == 29
        assert result.metadata["latest_signal_date"] == "2023-04-25"


@pytest.mark.parametrize("runner", RUNNERS)
def test_runner_numeric_metrics_support_numpy_and_numeric_column_selection(runner, fake_inputs, tmp_path):
    directory = tmp_path / runner
    result = run_fake(runner, directory)
    archive = load_archive(runner, directory)
    assert archive is not None
    np.testing.assert_array_equal(
        np.isfinite(result.metrics["score"].to_numpy()),
        np.isfinite(archive.metrics["score"].to_numpy()),
    )
    numeric = result.metrics.select_dtypes(include=[np.number])
    archived_numeric = archive.metrics.select_dtypes(include=[np.number])
    assert "score" in numeric.columns
    assert numeric.columns.tolist() == archived_numeric.columns.tolist()
    assert_frame_equal(numeric, archived_numeric)
    np.testing.assert_array_equal(np.isfinite(numeric.to_numpy()), np.isfinite(archived_numeric.to_numpy()))


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("sample_kind", ["empty", "invalid", "long"])
def test_metric_missing_values_and_empty_notes_match_archive_without_changing_raw_writes(
    runner, sample_kind, fake_inputs, monkeypatch, tmp_path,
):
    long_returns = 0.002 * np.sin(np.arange(300, dtype=float) / 3) + 0.0005
    sample_returns = {
        "empty": np.array([], dtype=float),
        "invalid": np.array([0.01, np.nan]),
        "long": long_returns,
    }[sample_kind]
    raw_summary = summarize_research_returns(sample_returns)
    numeric_columns = [
        name for name, value in summarize_research_returns(long_returns).items()
        if isinstance(value, (int, float))
    ]
    if sample_kind == "long":
        assert raw_summary["score_note"] == ""
    else:
        assert all(raw_summary[name] is None for name in numeric_columns)
        assert raw_summary["score_note"] == {
            "empty": "没有收益样本", "invalid": "存在无效收益",
        }[sample_kind]

    if runner == "free_cash_flow":
        monkeypatch.setattr(research, "fcf_performance", lambda returns: raw_summary.copy())
    elif runner == "micro_cap_timing":
        original_summary = research.summarize_timing_variants

        def summarize_raw_metrics(*args, **kwargs):
            metrics, returns, variants = original_summary(*args, **kwargs)
            raw_metrics = pd.DataFrame({
                name: raw_summary | {"持仓天数占比": row["持仓天数占比"]}
                for name, row in metrics.iterrows()
            }).T
            return raw_metrics, returns, variants

        monkeypatch.setattr(research, "summarize_timing_variants", summarize_raw_metrics)
    else:
        original_calculate = research.calculate_turnover_stability

        def calculate_raw_metrics(**kwargs):
            result = original_calculate(**kwargs)
            result.tables["performance_metrics"] = pd.DataFrame([
                {"组合": row["组合"], "区间": row["区间"]}
                | raw_summary | {"月均单边换手": row["月均单边换手"]}
                for row in result.tables["performance_metrics"].to_dict("records")
            ])
            return result

        monkeypatch.setattr(research, "calculate_turnover_stability", calculate_raw_metrics)

    original_csv = pd.DataFrame.to_csv
    raw_publications = []

    def capture_raw_metrics(frame, path_or_buf=None, *args, **kwargs):
        if isinstance(path_or_buf, Path) and path_or_buf.name == "performance_metrics.csv":
            raw_publications.append((frame, frame.copy(deep=True)))
        return original_csv(frame, path_or_buf, *args, **kwargs)

    monkeypatch.setattr(pd.DataFrame, "to_csv", capture_raw_metrics)
    directory = tmp_path / runner
    result = run_fake(runner, directory)
    archive = load_archive(runner, directory)
    assert archive is not None
    assert len(raw_publications) == 1
    published, raw_snapshot = raw_publications[0]
    assert_frame_equal(published, raw_snapshot)
    if sample_kind == "long":
        assert raw_snapshot["score_note"].eq("").all()
    else:
        for column in numeric_columns:
            assert all(value is None for value in raw_snapshot[column])

    if runner == "micro_cap_timing":
        exported_metrics, exported_signals = research.export_micro_cap_timing_backtest(
            start_date="2023-03-15", end_date="2023-08-01", size=400, min_listed_days=60,
            large_code="000300.SH", small_code="932000.CSI", params=MicroCapTimingParams(),
            output_dir=tmp_path / "raw_cli", encoding="utf-8",
        )
        assert_frame_equal(exported_metrics, raw_snapshot)
        assert "position" not in exported_signals

    assert_frame_equal(result.metrics, archive.metrics)
    for column in numeric_columns:
        assert result.metrics[column].dtype == archive.metrics[column].dtype == np.dtype("float64")
    numeric = result.metrics[numeric_columns]
    assert set(numeric_columns).issubset(result.metrics.select_dtypes(include=[np.number]).columns)
    if sample_kind == "long":
        assert np.isfinite(numeric.to_numpy()).all()
        assert result.metrics["score_note"].dtype == archive.metrics["score_note"].dtype == np.dtype("float64")
        assert result.metrics["score_note"].isna().all()
    else:
        assert numeric.isna().all().all()
        assert not np.isfinite(numeric.to_numpy()).any()


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("interference", ["overwrite", "delete"])
def test_completed_writes_do_not_rebind_current_result_to_changed_archive(
    runner, interference, fake_inputs, monkeypatch, tmp_path,
):
    reference = tmp_path / "reference"
    competing = tmp_path / "competing"
    if runner == "free_cash_flow":
        seed_overlap(reference)
        seed_overlap(competing)
    expected = run_fake(runner, reference)
    original_csv = pd.DataFrame.to_csv
    changed = []

    def change_completed_archive():
        for path in competing.glob("*.csv"):
            if path.name == "official_overlap.csv":
                continue
            changed.append(path.name)
            if interference == "delete":
                path.unlink()
            else:
                frame = pd.read_csv(path, encoding="utf-8-sig")
                for column in frame:
                    if pd.api.types.is_numeric_dtype(frame[column]):
                        frame[column] = frame[column] * 10 + 77
                original_csv(frame, path, index=False, encoding="utf-8-sig")
        summary = competing / "summary.json"
        if summary.exists():
            if interference == "delete":
                summary.unlink()
            else:
                summary.write_text(json.dumps({"k_window": 999, "x_window": 999,
                                               "latest_signal_date": "2099-01-01"}), encoding="utf-8")

    if runner == "turnover_stability":
        original_writer = research.write_turnover_stability_results

        def competing_writer(*args, **kwargs):
            original_writer(*args, **kwargs)
            change_completed_archive()

        monkeypatch.setattr(research, "write_turnover_stability_results", competing_writer)
    else:
        original_replace = Path.replace

        def competing_replace(staged, target):
            published = original_replace(staged, target)
            if Path(target) == competing / "performance_metrics.csv":
                change_completed_archive()
            return published

        monkeypatch.setattr(Path, "replace", competing_replace)
    actual = run_fake(runner, competing)
    assert "performance_metrics.csv" in changed
    assert "cumulative_returns.csv" in changed
    assert_result_equal(actual, expected)


@pytest.mark.parametrize("runner", RUNNERS)
@pytest.mark.parametrize("read_boundary", ["loader", "csv"])
def test_runner_does_not_reload_current_computation_through_archive_reads(
    runner, read_boundary, fake_inputs, monkeypatch, tmp_path,
):
    reference = tmp_path / "reference"
    output = tmp_path / "current"
    if runner == "free_cash_flow":
        seed_overlap(reference)
        seed_overlap(output)
    expected = run_fake(runner, reference)
    if read_boundary == "loader":
        def forbidden_loader(*args, **kwargs):
            raise AssertionError("runner must not invoke its archive loader")

        monkeypatch.setattr(research, f"load_{runner}_results", forbidden_loader)
    else:
        original_read = pd.read_csv

        def forbidden_current_csv(path, *args, **kwargs):
            if isinstance(path, (str, Path)):
                source = Path(path)
                if source.parent == output and source.name != "official_overlap.csv":
                    raise AssertionError("current computation must not be read back from CSV")
            return original_read(path, *args, **kwargs)

        monkeypatch.setattr(pd, "read_csv", forbidden_current_csv)
    assert_result_equal(run_fake(runner, output), expected)


def test_fcf_overlap_is_independently_read_before_current_csv_publication(fake_inputs, monkeypatch, tmp_path):
    output = tmp_path / "fcf"
    seed_overlap(output)
    original_csv = pd.DataFrame.to_csv
    original_replace = Path.replace
    original_read = pd.read_csv
    publications = []
    overlap_reads = []

    def read_overlap(path, *args, **kwargs):
        if isinstance(path, (str, Path)) and Path(path) == output / "official_overlap.csv":
            overlap_reads.append(len(publications))
        return original_read(path, *args, **kwargs)

    def replace_overlap_after_publication(staged, target):
        published = original_replace(staged, target)
        target_path = Path(target)
        if target_path.parent == output:
            publications.append(target_path.name)
            if len(publications) == 1:
                original_csv(pd.DataFrame({"date": ["2023-03-10"], "overlap": [0.91]}),
                             output / "official_overlap.csv", index=False, encoding="utf-8-sig")
        return published

    monkeypatch.setattr(Path, "replace", replace_overlap_after_publication)
    monkeypatch.setattr(pd, "read_csv", read_overlap)
    result = run_fake("free_cash_flow", output)
    assert len(publications) == 6
    assert overlap_reads == [0]
    assert result.official_overlap["Date"].tolist() == ["2023-03-10"]
    assert result.official_overlap["overlap"].tolist() == [0.37]
    assert pd.read_csv(output / "official_overlap.csv")["overlap"].tolist() == [0.91]


def test_micro_exporter_keeps_raw_tuple_and_cli_encoding_while_service_adds_position(fake_inputs, tmp_path):
    index, factors, gap, _ = fake_inputs["dataset"]
    params = MicroCapTimingParams()
    expected_signals = research.micro_compute_signals(index, factors, gap, params)
    expected_metrics, _, variants = research.summarize_timing_variants(
        index, expected_signals, params, "2023-03-15", "2023-08-01",
    )
    cli_directory = tmp_path / "cli"
    exported = research.export_micro_cap_timing_backtest(
        start_date="2023-03-15", end_date="2023-08-01", size=400, min_listed_days=60,
        large_code="000300.SH", small_code="932000.CSI", params=params,
        output_dir=cli_directory, encoding="utf-8",
    )
    assert isinstance(exported, tuple) and len(exported) == 2
    assert_frame_equal(exported[0], expected_metrics)
    assert_frame_equal(exported[1], expected_signals)
    assert "position" not in exported[1]
    result = run_fake("micro_cap_timing", tmp_path / "service")
    assert "position" in result.signals
    np.testing.assert_array_equal(result.signals["position"], variants["MA15+底部+顶部"])
    for path in cli_directory.glob("*.csv"):
        cli_bytes = path.read_bytes()
        assert not cli_bytes.startswith(b"\xef\xbb\xbf")
        assert (tmp_path / "service" / path.name).read_bytes() == b"\xef\xbb\xbf" + cli_bytes


def test_micro_empty_requested_period_matches_archive_all_frames_and_preserves_raw_exports(fake_inputs, tmp_path):
    index, factors, gap, _ = fake_inputs["dataset"]
    start_date, end_date = "2025-01-01", "2025-12-31"
    assert index.index.max() < pd.Timestamp(start_date)
    params = MicroCapTimingParams()
    expected_signals = research.micro_compute_signals(index, factors, gap, params)
    expected_metrics, returns, variants = research.summarize_timing_variants(
        index, expected_signals, params, start_date, end_date,
    )
    assert returns.empty
    assert not expected_metrics.empty
    assert set(SCORE_COLUMNS).issubset(expected_metrics.columns)
    assert expected_metrics["score_note"].eq("没有收益样本").all()
    assert all(value is None for value in expected_metrics["score"])

    cli_directory = tmp_path / "cli"
    exported = research.export_micro_cap_timing_backtest(
        start_date=start_date, end_date=end_date, size=400, min_listed_days=60,
        large_code="000300.SH", small_code="932000.CSI", params=params,
        output_dir=cli_directory, encoding="utf-8",
    )
    assert isinstance(exported, tuple) and len(exported) == 2
    assert_frame_equal(exported[0], expected_metrics)
    assert_frame_equal(exported[1], expected_signals)
    assert "position" not in exported[1]

    directory = tmp_path / "service"
    result = run_fake("micro_cap_timing", directory, start_date=start_date, end_date=end_date)
    archive = load_archive("micro_cap_timing", directory)
    assert archive is not None
    assert result.cumulative.empty
    assert result.drawdown.empty
    assert result.metrics["score_note"].eq("没有收益样本").all()
    assert result.metrics["score"].isna().all()
    assert "position" in result.signals
    np.testing.assert_array_equal(result.signals["position"], variants["MA15+底部+顶部"])
    filenames = {path.name for path in cli_directory.glob("*.csv")}
    assert filenames == {
        "performance_metrics.csv", "cumulative_returns.csv", "signals.csv", "micro_cap_index.csv",
    }
    assert filenames == {path.name for path in directory.glob("*.csv")}
    for filename in filenames:
        cli_bytes = (cli_directory / filename).read_bytes()
        assert not cli_bytes.startswith(b"\xef\xbb\xbf")
        assert (directory / filename).read_bytes() == b"\xef\xbb\xbf" + cli_bytes
    assert (directory / "cumulative_returns.csv").read_text(encoding="utf-8-sig").splitlines() == [
        ",".join(["trade_date", *returns.columns]),
    ]
    assert_result_equal(result, archive)
    assert result.cumulative.columns.tolist() == ["trade_date", *returns.columns]
    assert result.cumulative.dtypes.eq(np.dtype("object")).all()


@pytest.mark.parametrize("table_name, result_field", [
    ("yearly_scr", "yearly_scr"),
    ("yearly_str", "yearly_str"),
    ("yearly_pure_scr", "yearly_pure_scr"),
    ("latest_scr_top50", "latest_top"),
])
def test_turnover_header_only_indexed_tables_match_archive_dtype_without_changing_writer(
    table_name, result_field, fake_inputs, monkeypatch, tmp_path,
):
    original_calculate = research.calculate_turnover_stability
    raw_tables = []

    def calculate_with_empty_table(**kwargs):
        result = original_calculate(**kwargs)
        empty_table = result.tables[table_name].iloc[:0].copy(deep=True)
        raw_tables.append((empty_table, empty_table.copy(deep=True)))
        result.tables[table_name] = empty_table
        return result

    monkeypatch.setattr(research, "calculate_turnover_stability", calculate_with_empty_table)
    directory = tmp_path / "turnover"
    result = run_fake("turnover_stability", directory)
    archive = load_archive("turnover_stability", directory)
    assert archive is not None
    assert len(raw_tables) == 1
    raw_table, raw_snapshot = raw_tables[0]
    if isinstance(raw_table, pd.Series):
        pd.testing.assert_series_equal(raw_table, raw_snapshot, check_dtype=True)
    else:
        assert_frame_equal(raw_table, raw_snapshot)
    saved_path = directory / f"{table_name}.csv"
    assert saved_path.read_bytes() == raw_snapshot.to_csv().encode("utf-8-sig")
    saved_header = pd.read_csv(saved_path, encoding="utf-8-sig")
    assert saved_header.empty
    assert saved_header.dtypes.eq(np.dtype("object")).all()
    current = getattr(result, result_field)
    assert current.empty
    assert_frame_equal(current, saved_header)
    assert_result_equal(result, archive)


@pytest.mark.parametrize("include_optional", [False, True])
def test_turnover_optional_archive_files_do_not_leak_into_a_disabled_current_run(
    include_optional, fake_inputs, tmp_path,
):
    directory = tmp_path / "turnover"
    directory.mkdir()
    for filename in OPTIONAL_TURNOVER_FILES.values():
        pd.DataFrame({"old_experiment": [123]}).to_csv(directory / filename, index=False)
    result = run_fake(
        "turnover_stability", directory,
        include_index_universes=include_optional, include_param_grid=include_optional,
    )
    archive = load_archive("turnover_stability", directory)
    for field_name, filename in OPTIONAL_TURNOVER_FILES.items():
        current = getattr(result, field_name)
        saved = getattr(archive, field_name)
        if include_optional:
            assert not current.empty
            assert "old_experiment" not in current
            assert_frame_equal(current, saved)
            if field_name.startswith("param_sensitivity"):
                assert current.columns.tolist() == ["Unnamed: 0", "20", "40"]
                assert current.index.equals(pd.RangeIndex(2))
                assert current["Unnamed: 0"].tolist() == [10, 30]
        else:
            assert current.empty, f"{field_name} must belong to this computation, not the older archive"
            assert saved["old_experiment"].tolist() == [123]
            assert (directory / filename).exists()
    assert result.metadata["k_window"] == 13
    assert result.metadata["x_window"] == 29
    assert result.metadata["latest_signal_date"] == "2023-04-25"
    assert fake_inputs["turnover_calls"][-1]["include_param_grid"] is include_optional
