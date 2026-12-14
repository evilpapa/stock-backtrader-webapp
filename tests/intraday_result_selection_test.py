import json
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from src.frames import strategy_pages
from src.utils import research_strategy_backtest as research


def write_result(path: Path, *, complete: bool = True, nav: float = 1.1) -> Path:
    path.mkdir(parents=True)
    pd.DataFrame({"date": ["2026-11-23", "2026-11-24"], "nav": [1.0, nav]}).to_csv(
        path / "nav.csv", index=False,
    )
    if complete:
        (path / "metrics.json").write_text(json.dumps({"rebalance_count": 1}), encoding="utf-8")
    return path


@pytest.mark.parametrize("complete_default", [False, True])
def test_intraday_discovery_prefers_complete_results_then_newest_refresh(tmp_path, complete_default):
    latest = write_result(tmp_path / "refresh_20261124" / "backtest")
    older = write_result(tmp_path / "refresh_20261030" / "backtest")
    default = write_result(tmp_path / "all_factor_backtest", complete=complete_default)
    partial = write_result(tmp_path / "refresh_20261125" / "backtest", complete=False)
    ignored = tmp_path / "refresh_20261126" / "backtest"
    ignored.mkdir(parents=True)
    (ignored / "metrics.json").write_text("{}", encoding="utf-8")

    expected = [latest, older, default, partial] if complete_default else [latest, older, partial, default]
    assert research.discover_intraday_result_dirs(tmp_path) == expected


def test_intraday_loader_uses_the_shared_default_selection(tmp_path, monkeypatch):
    latest = write_result(tmp_path / "refresh_20261124" / "backtest", nav=1.2)
    write_result(tmp_path / "refresh_20261030" / "backtest", nav=1.1)
    discover = research.discover_intraday_result_dirs
    monkeypatch.setattr(research, "discover_intraday_result_dirs", lambda: discover(tmp_path))

    frames = research.load_intraday_all_factor_results()

    assert frames is not None and frames.result_dir == latest
    assert frames.cumulative["46因子策略"].iloc[-1] == 1.2


@pytest.fixture
def result_page(tmp_path, monkeypatch):
    root = tmp_path / "intraday"
    root.mkdir()
    monkeypatch.setattr(strategy_pages, "DEFAULT_INTRADAY_ROOT", root)
    monkeypatch.setattr(strategy_pages, "DEFAULT_INTRADAY_BACKTEST_DIR", root / "all_factor_backtest")
    page = AppTest.from_string(
        "from src.frames.strategy_pages import render_intraday_all_factor_page\n"
        "render_intraday_all_factor_page()\n",
    )
    return root, page


def selector(page):
    return next(control for control in page.sidebar.selectbox if control.label == "结果目录")


def result_caption(page):
    return next(caption.value for caption in page.caption if caption.value.startswith("结果目录:"))


def test_intraday_page_keeps_a_manual_selection_when_a_batch_is_added(result_page):
    root, page = result_page
    chosen = write_result(root / "refresh_20261030" / "backtest")
    write_result(root / "refresh_20261124" / "backtest")
    page.run()
    selector(page).set_value(chosen).run()
    write_result(root / "refresh_20261125" / "backtest")

    page.run()

    assert not page.exception
    assert str(selector(page).value) == str(chosen)
    assert str(chosen) in result_caption(page)


@pytest.mark.parametrize("with_previous_result", [False, True])
def test_intraday_page_keeps_the_successful_output_across_reruns(
    result_page, tmp_path, monkeypatch, with_previous_result,
):
    root, page = result_page
    if with_previous_result:
        previous = write_result(root / "refresh_20261124" / "backtest")
    output = tmp_path / "custom" / "backtest"

    def backtest(**kwargs):
        assert kwargs["output_dir"] == output
        write_result(output, nav=1.3)
        return research.load_intraday_all_factor_results(output)

    run = Mock(side_effect=backtest)
    monkeypatch.setattr(strategy_pages, "run_intraday_all_factor_backtest", run)
    page.run()
    next(control for control in page.sidebar.text_input if control.label == "重跑输出目录").set_value(str(output))
    page.sidebar.button[0].click().run()
    assert not page.exception and page.success
    assert str(output) in result_caption(page)

    next(control for control in page.sidebar.text_input if control.label == "分钟因子目录").set_value("other factors").run()

    assert not page.exception
    assert str(selector(page).value) == str(output)
    assert str(output) in result_caption(page)
    assert page.dataframe[0].value.iloc[0]["累计收益"] == pytest.approx(0.3)
    assert run.call_count == 1
    if with_previous_result:
        selector(page).set_value(previous).run()
        assert not page.exception and str(previous) in result_caption(page)
        assert str(output) in selector(page).options
        selector(page).set_value(output).run()
        assert not page.exception and str(output) in result_caption(page)
        assert run.call_count == 1


def test_intraday_failed_run_keeps_the_selected_saved_result(result_page, monkeypatch):
    root, page = result_page
    chosen = write_result(root / "refresh_20261030" / "backtest")
    write_result(root / "refresh_20261124" / "backtest")
    monkeypatch.setattr(
        strategy_pages, "run_intraday_all_factor_backtest", Mock(side_effect=RuntimeError("fake failure")),
    )
    page.run()
    selector(page).set_value(chosen).run()
    page.sidebar.button[0].click().run()

    assert not page.exception and "fake failure" in page.error[0].value
    assert str(chosen) in result_caption(page)
    page.run()
    assert not page.exception and str(selector(page).value) == str(chosen)


def test_intraday_page_falls_back_when_the_selected_nav_is_removed(result_page):
    root, page = result_page
    fallback = write_result(root / "refresh_20261124" / "backtest", complete=False)
    chosen = write_result(root / "refresh_20261030" / "backtest")
    page.run()
    selector(page).set_value(chosen).run()
    (chosen / "nav.csv").unlink()

    page.run()

    assert not page.exception
    assert str(selector(page).value) == str(fallback)
    assert str(fallback) in result_caption(page)


def test_intraday_page_without_candidates_does_not_load_another_root(result_page, monkeypatch):
    page = result_page[1]
    loader = Mock(side_effect=AssertionError("unexpected automatic result discovery"))
    monkeypatch.setattr(strategy_pages, "load_intraday_all_factor_results", loader)

    page.run()

    assert not page.exception
    assert not page.sidebar.selectbox
    assert "未找到高频" in page.info[0].value
    loader.assert_not_called()
