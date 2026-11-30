import json
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import Mock, call

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from src.frames import strategy_pages
from src.utils.research_strategy_backtest import IntradayAllFactorFrames


DETAIL_FIELDS = (
    "latest_selection",
    "latest_holdings",
    "nav_detail",
    "factor_summary",
    "directions",
    "targets",
    "trades",
)


def make_result(result_dir, owner, *, empty_details=()):
    marker = sum(ord(character) for character in owner)
    total_return = marker / 10000
    max_drawdown = total_return / 10
    dates = ["2026-11-23", "2026-11-24", "2026-11-25"]
    cumulative = pd.DataFrame({
        "Date": dates,
        "46因子策略": [1.0, 1.0 - max_drawdown, 1.0 + total_return],
        "中证500基准": [1.0, 1.0 - max_drawdown / 2, 1.0 + total_return / 2],
        "相对净值": [
            1.0, (1.0 - max_drawdown) / (1.0 - max_drawdown / 2),
            (1.0 + total_return) / (1.0 + total_return / 2),
        ],
    })
    drawdown = pd.DataFrame({
        "Date": dates,
        "46因子策略": [0.0, -max_drawdown, 0.0],
        "中证500基准": [0.0, -max_drawdown / 2, 0.0],
    })
    details = {
        name: pd.DataFrame() if name in empty_details else pd.DataFrame({
            "detail_kind": [name], "detail_owner": [owner], "value": [marker],
        })
        for name in DETAIL_FIELDS
    }
    return IntradayAllFactorFrames(
        result_dir=result_dir,
        metrics=pd.DataFrame([{
            "策略": "46因子策略", "owner": owner, "累计收益": total_return,
            "年化收益": total_return * 2, "年化波动": total_return / 2,
            "最大回撤": max_drawdown, "夏普比率": total_return * 10,
            "卡玛比率": total_return * 20,
        }]),
        cumulative=cumulative,
        drawdown=drawdown,
        raw_metrics={
            "first_trade_date": dates[0], "end_date": dates[-1],
            "latest_signal_date": owner, "rebalance_count": marker,
        },
        **details,
    )


@dataclass
class MockIntradayResults:
    root: Path = Path("/mock/intraday-result-ownership/root")
    output_dir: Path = Path("/mock/intraday-result-ownership/custom/backtest")
    archives: list[Path] = field(default_factory=list)
    saved: dict[Path, IntradayAllFactorFrames | None] = field(default_factory=dict)
    nav_dirs: set[Path] = field(default_factory=set)
    load: Mock = field(default_factory=Mock)
    run: Mock = field(default_factory=Mock)
    discover: Mock = field(default_factory=Mock)
    renderer: Mock = field(default_factory=Mock)

    @property
    def default_dir(self):
        return self.root / "all_factor_backtest"

    @property
    def latest_dir(self):
        return self.root / "refresh_20261124" / "backtest"

    def save(self, result, *, discoverable=False):
        self.saved[result.result_dir] = result
        self.nav_dirs.add(result.result_dir)
        if discoverable and result.result_dir not in self.archives:
            self.archives.append(result.result_dir)

    def delete_nav(self, result_dir):
        self.nav_dirs.discard(result_dir)
        self.saved.pop(result_dir, None)

    def read(self, output_dir=None):
        assert output_dir is not None, "The page must never rediscover results in a different root"
        return self.saved.get(output_dir)

    def discover_saved(self, root):
        assert root == self.root
        return [path for path in self.archives if path in self.nav_dirs]


@pytest.fixture
def intraday_case(monkeypatch):
    case = MockIntradayResults()
    case.save(make_result(case.latest_dir, "saved"), discoverable=True)
    case.load.side_effect = case.read
    case.discover.side_effect = case.discover_saved
    case.run.return_value = make_result(case.output_dir, "successful")
    case.renderer = Mock(wraps=strategy_pages.render_backtest_result)
    monkeypatch.setattr(strategy_pages, "DEFAULT_INTRADAY_ROOT", case.root)
    monkeypatch.setattr(strategy_pages, "DEFAULT_INTRADAY_BACKTEST_DIR", case.default_dir)
    monkeypatch.setattr(strategy_pages, "discover_intraday_result_dirs", case.discover)
    monkeypatch.setattr(strategy_pages, "load_intraday_all_factor_results", case.load)
    monkeypatch.setattr(strategy_pages, "run_intraday_all_factor_backtest", case.run)
    monkeypatch.setattr(strategy_pages, "render_backtest_result", case.renderer)
    original_is_file = Path.is_file

    def is_file(path):
        if path.is_relative_to(case.root.parent):
            return path.name == "nav.csv" and path.parent in case.nav_dirs
        return original_is_file(path)

    monkeypatch.setattr(Path, "is_file", is_file)
    return case


def new_page():
    return AppTest.from_string(
        "from src.frames.strategy_pages import render_intraday_all_factor_page\n"
        "render_intraday_all_factor_page()\n",
        default_timeout=10,
    )


def run_button(page):
    return next(button for button in page.button if button.label == "重新运行高频 46 因子周频回测")


def reload_button(page):
    return next(button for button in page.button if button.label == "重新读取已保存结果")


def selector(page):
    return page.sidebar.selectbox(key="intraday_result_dir")


def text_input(page, label):
    return next(control for control in page.sidebar.text_input if control.label == label)


def start_success(case, *, page=None):
    page = new_page().run() if page is None else page
    text_input(page, "重跑输出目录").set_value(str(case.run.return_value.result_dir))
    run_button(page).click().run()
    return page


def assert_rendered(page, result, *, owned):
    assert not page.exception
    metric_tables = [table.value for table in page.dataframe if "owner" in table.value.columns]
    assert len(metric_tables) == 1
    pd.testing.assert_frame_equal(metric_tables[0], result.metrics)
    detail_tables = {
        table.value["detail_kind"].iloc[0]: table.value
        for table in page.dataframe if "detail_kind" in table.value.columns
    }
    expected_details = {name for name in DETAIL_FIELDS if not getattr(result, name).empty}
    assert set(detail_tables) == expected_details
    for name in expected_details:
        pd.testing.assert_frame_equal(detail_tables[name], getattr(result, name))
    charts = page.get("echarts_chart")
    assert len(charts) == 2
    for chart, expected in zip(charts, (result.cumulative, result.drawdown)):
        spec = json.loads(chart.proto.spec)
        series = {item["name"]: item["data"] for item in spec["series"]}
        assert set(series) == set(expected.columns) - {"Date"}
        for name, values in series.items():
            assert [point[0] for point in values] == expected["Date"].tolist()
            assert [point[-1] for point in values] == pytest.approx(expected[name].tolist(), abs=1e-6)
    captions = [caption.value for caption in page.caption]
    source = "当前会话最后成功回测" if owned else "已保存回测结果"
    assert [value for value in captions if value.startswith("结果来源:")] == [f"结果来源: {source}"]
    metadata = result.raw_metrics
    assert [value for value in captions if value.startswith("结果目录:")] == [
        f"结果目录: {result.result_dir} · "
        f"区间 {metadata['first_trade_date']} ~ {metadata['end_date']} · "
        f"最新信号日 {metadata['latest_signal_date']} · 调仓次数 {metadata['rebalance_count']}",
    ]
    summary = "\n".join(element.value for element in page.markdown)
    row = result.metrics.iloc[0]
    assert f"{row['年化收益'] * 100:.2f}%" in summary
    assert f"累计收益 {(result.cumulative['46因子策略'].iloc[-1] - 1) * 100:.2f}%" in summary
    assert f"{-row['最大回撤'] * 100:.2f}%" in summary
    assert f"{row['夏普比率']:.3f}" in summary
    assert f"{row['卡玛比率']:.3f}" in summary
    if owned:
        assert page.session_state["intraday_result"] is result
    else:
        assert "intraday_result" not in page.session_state
    assert selector(page).value == result.result_dir


def assert_empty(page):
    assert not page.exception
    assert "intraday_result" not in page.session_state
    assert not page.dataframe
    assert not page.get("echarts_chart")
    assert not any(caption.value.startswith(("结果来源:", "结果目录:")) for caption in page.caption)
    assert any("未找到高频" in message.value for message in page.info)


def test_success_stores_exact_runner_frame_in_non_widget_key_and_uses_shared_renderer(intraday_case):
    case = intraday_case
    page = start_success(case)

    assert_rendered(page, case.run.return_value, owned=True)
    controls = [*page.sidebar.selectbox, *page.sidebar.text_input, *page.button]
    assert "intraday_result" not in {control.key for control in controls}
    assert selector(page).key == "intraday_result_dir"
    case.load.assert_called_once_with(case.latest_dir)
    assert case.renderer.call_args.args[0] == "intraday_result"
    assert case.renderer.call_args.kwargs["result"] is case.run.return_value
    assert page.success


@pytest.mark.parametrize("edited_input", [
    None, "分钟因子目录", "竞价因子目录", "资格覆盖表", "历史周度 IC 表", "重跑输出目录",
])
def test_reruns_and_every_input_edit_keep_exact_success_without_reading_files(intraday_case, edited_input):
    case = intraday_case
    page = start_success(case)
    case.load.side_effect = AssertionError("Owned results must not be loaded again")

    if edited_input is None:
        page.run()
    else:
        text_input(page, edited_input).set_value("/mock/changed-input").run()
    assert_rendered(page, case.run.return_value, owned=True)
    page.run()
    assert_rendered(page, case.run.return_value, owned=True)
    case.load.assert_called_once_with(case.latest_dir)
    case.run.assert_called_once()


def test_two_sessions_keep_their_own_frames_after_same_path_overwrite_and_deletion(intraday_case):
    case = intraday_case
    case.archives.clear()
    case.save(make_result(case.default_dir, "original disk"), discoverable=True)
    first_result = make_result(case.default_dir, "first session")
    second_result = make_result(case.default_dir, "second session")
    case.run.return_value = first_result
    first = start_success(case)
    case.save(make_result(case.default_dir, "external replacement"))
    second = new_page().run()
    assert_rendered(second, case.saved[case.default_dir], owned=False)
    case.run.return_value = second_result
    run_button(second).click().run()
    case.save(make_result(case.default_dir, "another overwrite"))
    first.run()
    assert_rendered(first, first_result, owned=True)
    assert_rendered(second, second_result, owned=True)

    case.delete_nav(case.default_dir)
    case.load.side_effect = RuntimeError("Deleted or corrupted external files")
    first.run()
    second.run()

    assert_rendered(first, first_result, owned=True)
    assert_rendered(second, second_result, owned=True)
    assert first.session_state["intraday_result"] is not second.session_state["intraday_result"]
    assert case.load.call_args_list == [call(case.default_dir), call(case.default_dir)]
    assert case.run.call_count == 2


@pytest.mark.parametrize("with_fallback", [False, True])
def test_owned_result_remains_selected_when_its_nav_disappears(intraday_case, with_fallback):
    case = intraday_case
    result_dir = case.latest_dir
    if with_fallback:
        case.save(make_result(case.default_dir, "fallback"), discoverable=True)
    case.run.return_value = make_result(result_dir, "owned deleted archive")
    page = start_success(case)
    case.delete_nav(result_dir)
    case.load.side_effect = AssertionError("Deleted owned NAV must not trigger a fallback read")

    page.run()

    assert_rendered(page, case.run.return_value, owned=True)
    assert result_dir not in case.nav_dirs
    assert not (result_dir / "nav.csv").is_file()
    assert str(result_dir.relative_to(case.root)) in selector(page).options
    if with_fallback:
        assert str(case.default_dir.relative_to(case.root)) in selector(page).options
    case.load.assert_called_once_with(case.latest_dir)


def test_failed_run_preserves_success_even_after_attempting_a_different_output(intraday_case):
    case = intraday_case
    successful = case.run.return_value
    page = start_success(case)
    case.save(make_result(successful.result_dir, "external failed-run files"))
    text_input(page, "重跑输出目录").set_value(str(case.root / "failed_run"))
    case.run.side_effect = RuntimeError("fake run failed")
    case.load.side_effect = AssertionError("Failure must retain the runner frame")

    run_button(page).click().run()

    assert_rendered(page, successful, owned=True)
    assert any("fake run failed" in message.value for message in page.error)
    page.run()
    assert_rendered(page, successful, owned=True)
    case.load.assert_called_once_with(case.latest_dir)
    assert case.run.call_count == 2


@pytest.mark.parametrize("same_directory", [False, True])
def test_new_success_replaces_snapshot_and_all_displayed_tables(intraday_case, same_directory):
    case = intraday_case
    first = case.run.return_value
    page = start_success(case)
    result_dir = first.result_dir if same_directory else case.root / "new_output"
    replacement = make_result(result_dir, "replacement", empty_details=("trades", "directions"))
    case.run.return_value = replacement
    text_input(page, "重跑输出目录").set_value(str(result_dir))

    run_button(page).click().run()
    page.run()

    assert_rendered(page, replacement, owned=True)
    assert page.session_state["intraday_result"] is not first
    case.load.assert_called_once_with(case.latest_dir)
    assert case.run.call_count == 2


def test_selection_uses_returned_result_directory_instead_of_requested_output(intraday_case):
    case = intraday_case
    page = new_page().run()
    requested = case.root / "requested_output"
    text_input(page, "重跑输出目录").set_value(str(requested))

    run_button(page).click().run()

    assert case.run.call_args.kwargs["output_dir"] == requested
    assert_rendered(page, case.run.return_value, owned=True)
    page.run()
    assert_rendered(page, case.run.return_value, owned=True)


def test_manual_selection_discards_snapshot_and_returning_reads_disk_without_per_directory_cache(intraday_case):
    case = intraday_case
    page = start_success(case)
    output_dir = case.run.return_value.result_dir
    first_disk = make_result(output_dir, "disk after success")
    case.save(first_disk)

    selector(page).set_value(case.latest_dir).run()

    assert_rendered(page, case.saved[case.latest_dir], owned=False)
    assert not any(button.label == "重新读取已保存结果" for button in page.button)
    selector(page).set_value(output_dir).run()
    assert_rendered(page, first_disk, owned=False)
    refreshed = make_result(output_dir, "disk refreshed again")
    case.save(refreshed)
    page.run()
    assert_rendered(page, refreshed, owned=False)
    assert case.load.call_args_list == [
        call(case.latest_dir), call(case.latest_dir), call(output_dir), call(output_dir),
    ]
    case.run.assert_called_once()


def test_switching_away_from_deleted_owned_directory_discards_it_until_files_reappear(intraday_case):
    case = intraday_case
    page = start_success(case)
    owned_dir = case.run.return_value.result_dir
    case.delete_nav(owned_dir)

    selector(page).set_value(case.latest_dir).run()
    page.run()

    assert_rendered(page, case.saved[case.latest_dir], owned=False)
    assert str(owned_dir) not in selector(page).options
    recreated = make_result(owned_dir, "recreated disk")
    case.save(recreated)
    page.run()
    selector(page).set_value(owned_dir).run()
    assert_rendered(page, recreated, owned=False)
    case.load.assert_called_with(owned_dir)


def test_custom_archive_outside_discovery_can_be_reopened_by_restoring_output_path(intraday_case):
    case = intraday_case
    page = start_success(case)
    output_dir = case.run.return_value.result_dir
    archive = make_result(output_dir, "reopened custom archive")
    case.save(archive)
    text_input(page, "重跑输出目录").set_value(str(case.root / "another_output")).run()
    assert_rendered(page, case.run.return_value, owned=True)

    selector(page).set_value(case.latest_dir).run()
    page.run()

    assert_rendered(page, case.saved[case.latest_dir], owned=False)
    assert str(output_dir) not in selector(page).options
    text_input(page, "重跑输出目录").set_value(str(output_dir)).run()
    assert str(output_dir) in selector(page).options
    selector(page).set_value(output_dir).run()
    assert_rendered(page, archive, owned=False)
    case.load.assert_called_with(output_dir)
    case.run.assert_called_once()


def test_saved_file_mode_reloads_on_each_rerun_and_keeps_selection_when_new_archive_appears(intraday_case):
    case = intraday_case
    page = new_page().run()
    assert_rendered(page, case.saved[case.latest_dir], owned=False)
    updated = make_result(case.latest_dir, "external refresh")
    case.save(updated)
    newer_dir = case.root / "refresh_20261130" / "backtest"
    case.save(make_result(newer_dir, "newest archive"), discoverable=True)
    case.archives.insert(0, case.archives.pop())

    page.run()

    assert_rendered(page, updated, owned=False)
    text_input(page, "分钟因子目录").set_value("edited factors").run()
    assert_rendered(page, updated, owned=False)
    assert case.load.call_args_list == [call(case.latest_dir)] * 3
    case.run.assert_not_called()


@pytest.mark.parametrize("with_fallback", [False, True])
def test_deleted_selected_archive_falls_back_or_returns_empty_without_owning_saved_frames(intraday_case, with_fallback):
    case = intraday_case
    older_dir = case.root / "refresh_20261030" / "backtest"
    case.save(make_result(older_dir, "manual archive"), discoverable=True)
    page = new_page().run()
    selector(page).set_value(older_dir).run()
    assert_rendered(page, case.saved[older_dir], owned=False)
    case.delete_nav(older_dir)
    if not with_fallback:
        case.delete_nav(case.latest_dir)

    page.run()

    if with_fallback:
        assert_rendered(page, case.saved[case.latest_dir], owned=False)
        assert case.load.call_args_list == [call(case.latest_dir), call(older_dir), call(case.latest_dir)]
    else:
        assert_empty(page)
        assert not page.sidebar.selectbox
        assert "intraday_result_dir" not in page.session_state
        assert case.load.call_args_list == [call(case.latest_dir), call(older_dir)]
    case.run.assert_not_called()


def test_first_success_without_saved_files_is_owned_and_does_not_read_any_other_root(intraday_case):
    case = intraday_case
    case.delete_nav(case.latest_dir)
    case.load.side_effect = AssertionError("No local candidate must never invoke automatic discovery")
    page = new_page().run()
    assert_empty(page)
    assert not any(button.label == "重新读取已保存结果" for button in page.button)

    page = start_success(case, page=page)
    page.run()

    assert_rendered(page, case.run.return_value, owned=True)
    case.load.assert_not_called()
    assert case.discover.call_args_list == [call(case.root)] * 3


def test_first_failed_run_without_candidates_stays_empty_without_loading_another_root(intraday_case):
    case = intraday_case
    case.delete_nav(case.latest_dir)
    case.load.side_effect = AssertionError("No candidates in the current root")
    case.run.side_effect = RuntimeError("first run failed")
    page = new_page().run()

    run_button(page).click().run()
    assert any("first run failed" in message.value for message in page.error)
    page.run()

    assert_empty(page)
    assert not any(button.label == "重新读取已保存结果" for button in page.button)
    assert not page.sidebar.selectbox
    assert "intraday_result_dir" not in page.session_state
    case.load.assert_not_called()
    case.run.assert_called_once()


def test_explicit_reload_releases_snapshot_and_future_reruns_follow_saved_files(intraday_case):
    case = intraday_case
    page = start_success(case)
    output_dir = case.run.return_value.result_dir
    reloaded = make_result(output_dir, "explicit reload", empty_details=DETAIL_FIELDS)
    case.save(reloaded)

    reload_button(page).click().run()

    assert_rendered(page, reloaded, owned=False)
    updated = make_result(output_dir, "external after reload")
    case.save(updated)
    page.run()
    assert_rendered(page, updated, owned=False)
    assert not any(button.label == "重新读取已保存结果" for button in page.button)
    assert case.load.call_args_list == [call(case.latest_dir), call(output_dir), call(output_dir)]
    case.run.assert_called_once()


def test_explicit_reload_returning_none_clears_snapshot_and_next_rerun_uses_file_mode(intraday_case):
    case = intraday_case
    page = start_success(case)
    output_dir = case.run.return_value.result_dir
    case.nav_dirs.add(output_dir)
    case.saved[output_dir] = None

    reload_button(page).click().run()

    assert_empty(page)
    assert selector(page).value == output_dir
    reappeared = make_result(output_dir, "files after empty reload")
    case.save(reappeared)
    page.run()
    assert_rendered(page, reappeared, owned=False)
    assert case.load.call_args_list == [call(case.latest_dir), call(output_dir), call(output_dir)]


@pytest.mark.parametrize("error_type", [ValueError, OSError])
def test_explicit_reload_error_preserves_exact_snapshot_and_source_caption(intraday_case, error_type):
    case = intraday_case
    successful = case.run.return_value
    page = start_success(case)
    case.delete_nav(successful.result_dir)
    case.load.side_effect = error_type("fake invalid saved file")

    reload_button(page).click().run()

    assert_rendered(page, successful, owned=True)
    assert any("fake invalid saved file" in message.value for message in page.error)
    page.run()
    assert_rendered(page, successful, owned=True)
    text_input(page, "历史周度 IC 表").set_value("edited after failed reload").run()
    assert_rendered(page, successful, owned=True)
    assert case.load.call_args_list == [call(case.latest_dir), call(successful.result_dir)]
    case.run.assert_called_once()


def test_empty_reload_after_owned_nav_deletion_only_reads_selected_directory_then_falls_back(intraday_case):
    case = intraday_case
    page = start_success(case)
    output_dir = case.run.return_value.result_dir
    case.delete_nav(output_dir)

    reload_button(page).click().run()

    assert_empty(page)
    assert case.load.call_args_list == [call(case.latest_dir), call(output_dir)]
    page.run()
    assert_rendered(page, case.saved[case.latest_dir], owned=False)
    assert case.load.call_args_list == [call(case.latest_dir), call(output_dir), call(case.latest_dir)]


@pytest.mark.parametrize("empty_details", [DETAIL_FIELDS, ("latest_selection", "factor_summary", "targets")])
def test_partial_runner_results_keep_only_their_own_optional_tables(intraday_case, empty_details):
    case = intraday_case
    case.run.return_value = make_result(case.output_dir, "partial success", empty_details=empty_details)
    page = start_success(case)
    case.save(make_result(case.output_dir, "full disk replacement"))

    page.run()

    assert_rendered(page, case.run.return_value, owned=True)
    case.load.assert_called_once_with(case.latest_dir)


def test_saved_file_read_error_can_recover_without_creating_session_snapshot(intraday_case):
    case = intraday_case
    case.load.side_effect = ValueError("damaged archive")
    page = new_page().run()
    assert_empty(page)
    assert any("damaged archive" in message.value for message in page.error)
    recovered = make_result(case.latest_dir, "recovered archive")
    case.save(recovered)
    case.load.side_effect = case.read

    page.run()

    assert_rendered(page, recovered, owned=False)
    assert case.load.call_args_list == [call(case.latest_dir)] * 2
    case.run.assert_not_called()
