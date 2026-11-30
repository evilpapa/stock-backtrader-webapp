from unittest.mock import Mock

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from src.frames import strategy_pages
from src.strategy_evaluation import drawdown_from_nav, evaluate_returns
from src.utils.research_strategy_backtest import IndexTimingFrames


def make_result(symbol: str, periods: dict[str, float]) -> IndexTimingFrames:
    bundles = {}
    for period, final_nav in periods.items():
        cumulative = pd.DataFrame({"Date": ["2024-01-02", "2024-01-03"], "MA": [1.0, final_nav]})
        evaluation = evaluate_returns([0.0, final_nav - 1.0])
        bundles[period] = {
            "metrics": pd.DataFrame([{"策略": "MA"} | evaluation.metrics | evaluation.scoring]),
            "cumulative": cumulative,
            "drawdown": pd.DataFrame({"Date": cumulative["Date"], "MA": drawdown_from_nav(cumulative["MA"])}),
            "daily": pd.DataFrame({"Date": cumulative["Date"], "close": [100.0, 100.0 * final_nav]}),
        }
    return IndexTimingFrames(periods=bundles, metadata={"symbol": symbol, "source": "injected"})


def new_page() -> AppTest:
    return AppTest.from_string(
        "from src.frames.strategy_pages import render_index_timing_page\n"
        "render_index_timing_page()\n",
    )


def run_button(page):
    return next(button for button in page.button if button.label == "运行自定义参数指数择时回测")


def restore_button(page):
    return next(button for button in page.button if button.label == "清除自定义回测，恢复归档结果")


def assert_result(page, symbol: str, period: str, final_nav: float):
    assert not page.exception
    assert any(f"标的 {symbol}" in caption.value for caption in page.caption)
    assert page.selectbox(key="index_timing_period").value == period
    assert page.dataframe[0].value.iloc[0]["total_return"] == pytest.approx(final_nav - 1.0)
    assert page.dataframe[2].value["MA"].iloc[-1] == pytest.approx(final_nav)


@pytest.fixture
def results(monkeypatch):
    archived = make_result("000300.SH", {"historical": 1.1, "post_publication": 1.2})
    custom = make_result("000905.SH", {"custom": 1.3})
    load = Mock(return_value=archived)
    run = Mock(return_value=custom)
    monkeypatch.setattr(strategy_pages, "load_index_timing_results", load)
    monkeypatch.setattr(strategy_pages, "run_index_timing_backtest", run)
    return archived, custom, load, run


@pytest.mark.parametrize("has_archive", [False, True])
def test_custom_index_result_survives_input_edits_and_reruns(results, has_archive):
    archived, _, load, run = results
    load.return_value = archived if has_archive else None
    page = new_page().run()
    run_button(page).click().run()
    assert_result(page, "000905.SH", "custom", 1.3)

    next(control for control in page.sidebar.number_input if control.label == "MA 慢线周期").set_value(25).run()
    page.run()

    assert_result(page, "000905.SH", "custom", 1.3)
    run.assert_called_once()
    load.assert_called_once()
    assert "结果来源: 当前会话自定义回测" in [caption.value for caption in page.caption]


def test_failed_index_run_preserves_the_last_successful_custom_result(results):
    _, _, load, run = results
    page = new_page().run()
    run_button(page).click().run()
    run.side_effect = RuntimeError("fake backtest failure")

    run_button(page).click().run()

    assert "fake backtest failure" in page.error[0].value
    assert_result(page, "000905.SH", "custom", 1.3)
    page.run()
    assert_result(page, "000905.SH", "custom", 1.3)
    assert run.call_count == 2
    load.assert_called_once()


def test_index_archive_period_is_preserved_before_any_successful_custom_run(results):
    _, _, _, run = results
    run.side_effect = RuntimeError("fake backtest failure")
    page = new_page().run()
    page.selectbox(key="index_timing_period").set_value("post_publication").run()

    run_button(page).click().run()

    assert "fake backtest failure" in page.error[0].value
    assert_result(page, "000300.SH", "post_publication", 1.2)
    assert "index_timing_result" not in page.session_state
    assert not any(button.label == "清除自定义回测，恢复归档结果" for button in page.button)


def test_new_successful_index_result_replaces_the_previous_session_result(results):
    _, _, _, run = results
    page = new_page().run()
    run_button(page).click().run()
    replacement = make_result("000001.SH", {"new custom": 1.4})
    run.return_value = replacement

    run_button(page).click().run()
    page.run()

    assert_result(page, "000001.SH", "new custom", 1.4)
    assert page.selectbox(key="index_timing_period").options == ["new custom"]
    assert page.session_state["index_timing_result"] is replacement
    assert run.call_count == 2


def test_restoring_index_archive_discards_only_the_session_result(results):
    archived, _, load, run = results
    page = new_page().run()
    page.selectbox(key="index_timing_period").set_value("post_publication").run()
    run_button(page).click().run()
    updated_archive = make_result("000300.SH", {"updated archive": 1.5})
    load.return_value = updated_archive

    restore_button(page).click().run()
    page.run()

    assert_result(page, "000300.SH", "updated archive", 1.5)
    assert "index_timing_result" not in page.session_state
    assert "结果来源: 已保存复现结果" in [caption.value for caption in page.caption]
    assert list(archived.periods) == ["historical", "post_publication"]
    run.assert_called_once()


def test_restoring_missing_index_archive_does_not_retain_custom_frames(results):
    _, _, load, _ = results
    page = new_page().run()
    run_button(page).click().run()
    load.return_value = None

    restore_button(page).click().run()

    assert not page.exception
    assert "未找到指数择时" in page.info[0].value
    assert "index_timing_result" not in page.session_state
    assert not any(control.label == "回测区间" for control in page.selectbox)


def test_custom_index_result_is_not_shared_with_another_session(results):
    _, _, _, run = results
    first_page = new_page().run()
    run_button(first_page).click().run()

    second_page = new_page().run()

    assert_result(first_page, "000905.SH", "custom", 1.3)
    assert_result(second_page, "000300.SH", "historical", 1.1)
    assert "index_timing_result" not in second_page.session_state
    run.assert_called_once()
