import datetime
import json
from dataclasses import MISSING, fields
from pathlib import Path
from unittest.mock import Mock

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

import app
from src.frames import strategy_pages
from src.utils.cycle_agnostic_backtest import CycleAgnosticFrames
from src.utils.etf_momentum_backtest import EtfMomentumFrames
from src.utils.mysterious_spiral_backtest import MysteriousSpiralFrames
from src.utils.research_strategy_backtest import (
    FreeCashFlowFrames,
    MicroCapTimingFrames,
    SectorRotationDualFrames,
    TurnoverStabilityFrames,
)
from src.utils.rotation_backtest import RotationFrames
from src.utils.small_cap_live import DEFAULT_SIM_ACCOUNT_ID, LEGACY_STRATEGY_IDS, STRATEGY_ID, load_v5_daily_profit
from src.utils.turtle_backtest import TurtleFrames


PAGES = [
    (app, "render_etf_momentum_page()", "etf_momentum", EtfMomentumFrames, "etf_momentum"),
    (app, "render_rotation_page(ROTATION_SPECS['LeadingRotation'])", "rotation", RotationFrames, "LeadingRotation"),
    (app, "render_rotation_page(ROTATION_SPECS['SectorRotation'])", "rotation", RotationFrames, "SectorRotation"),
    (app, "render_turtle_page()", "turtle", TurtleFrames, "turtle"),
    (strategy_pages, "render_mysterious_spiral_page()", "mysterious_spiral", MysteriousSpiralFrames, "mysterious_spiral"),
    (strategy_pages, "render_cycle_agnostic_page()", "cycle_agnostic", CycleAgnosticFrames, "cycle_agnostic"),
    (strategy_pages, "render_sector_rotation_dual_page()", "sector_rotation_dual", SectorRotationDualFrames, "sector_rotation_dual"),
    (strategy_pages, "render_free_cash_flow_page()", "free_cash_flow", FreeCashFlowFrames, "free_cash_flow"),
    (strategy_pages, "render_micro_cap_timing_page()", "micro_cap_timing", MicroCapTimingFrames, "micro_cap_timing"),
    (strategy_pages, "render_turnover_stability_page()", "turnover_stability", TurnoverStabilityFrames, "turnover_stability"),
]


def owner_return(owner):
    return sum(ord(character) for character in owner) / 1000


def make_result(result_type, owner, *, curves=None, periods=None, source_flags=None):
    required = {
        item.name: pd.DataFrame()
        for item in fields(result_type)
        if item.default is MISSING and item.default_factory is MISSING
    }
    dates = ["2024-01-02", "2024-01-03"]
    total_return = owner_return(owner)
    curves = ["strategy"] if curves is None else curves
    periods = ["全区间"] if periods is None else periods
    metrics = {"owner": owner, "策略": "strategy", "组合": "strategy", "total_return": total_return}
    required["metrics"] = pd.DataFrame([metrics | {"区间": period} for period in periods])
    if "cumulative" in required:
        required["cumulative"] = pd.DataFrame({"Date": dates} | {name: [1.0, 1.0 + total_return] for name in curves})
        required["drawdown"] = pd.DataFrame({"Date": dates} | {name: [0.0, 0.0] for name in curves})
    if result_type is TurtleFrames:
        required["equity"] = pd.DataFrame({
            "date": dates, "owner": [owner, owner], "close": [10.0, 10.0 * (1.0 + total_return)],
            "value": [100.0, 100.0 * (1.0 + total_return)],
            "position": [10, 10], "returns": [0.0, total_return], "drawdown": [0.0, 0.0],
        })
    if result_type is SectorRotationDualFrames:
        required["source_flags"] = {"heat": owner} if source_flags is None else source_flags
    if result_type is MicroCapTimingFrames:
        required["signals"] = pd.DataFrame({"Date": dates, "position": [1, 1], "detail_owner": [owner, owner]})
    return result_type(**required)


def new_page(module, expression):
    return AppTest.from_string(f"from {module.__name__} import *\n{expression}\n")


def test_small_cap_daily_profit_view(tmp_path, monkeypatch):
    monkeypatch.setattr(strategy_pages, "load_v5_daily_profit", lambda: load_v5_daily_profit(tmp_path))
    load = Mock(return_value=None)
    monkeypatch.setattr(strategy_pages, "load_small_cap_panel_results", load)
    page = new_page(strategy_pages, "render_small_cap_page()").run(timeout=10)
    page.segmented_control(key="small_cap_view").set_value("V5 模拟盘盈亏").run()
    assert not page.exception and "暂无" in page.info[0].value
    assert any("16:00" in caption.value for caption in page.sidebar.caption)
    rows = pd.DataFrame({
        "trade_date": ["2026-12-09", "2026-12-07", "2026-12-10", "2026-12-10", "2026-12-11"],
        "account_id": [DEFAULT_SIM_ACCOUNT_ID] * 4 + ["other"],
        "strategy_id": [STRATEGY_ID, LEGACY_STRATEGY_IDS[0], STRATEGY_ID, STRATEGY_ID, STRATEGY_ID],
        "equity": [1010000, 1001000, 1000000, 999900, 900000],
        "reconciliation_ok": [False, True, True, True, True],
        "unresolved_count": [0, 0, 0, 1, 0],
    })
    rows["nav"] = rows.equity / 1000000
    (tmp_path / "signal_20261209.json").write_text('{"signal_date":"2026-12-08"}')
    rows.to_csv(tmp_path / "daily_nav_log.csv", index=False, encoding="utf-8-sig")
    page.button(key="small_cap_profit_refresh").click().run()
    assert not page.exception
    assert "2026-12-08" in page.info[0].value
    assert [metric.value for metric in page.metric] == ["-10,100.00", "-1.00%", "-100.00", "999,900.00"]
    table = page.dataframe[0].value
    assert table["盈亏（元）"].tolist() == [-10100, 9000, 1000]
    assert table["计算区间"].tolist() == ["单日", "自 2026-12-07 收盘", "自启动"]
    assert table["对账状态"].tolist() == ["委托未决", "对账异常", "已对账"]
    rows.loc[3, ["updated_at", "equity", "nav", "unresolved_count"]] = [
        "2026-12-10T08:00:04+00:00", 1002000, 1.002, 0,
    ]
    rows.to_csv(tmp_path / "daily_nav_log.csv", index=False, encoding="utf-8-sig")
    page.run()
    assert not page.exception and not page.error
    assert any("2026-12-10 16:00:04" in caption.value for caption in page.caption)
    assert page.metric[0].value == "-8,000.00"
    assert page.dataframe[0].value["交易日"].tolist() == ["2026-12-10", "2026-12-09", "2026-12-07"]
    load.assert_called_once_with(strategy_pages.SMALL_CAP_OUTPUT_DIR / "v3_panel")


def run_button(page):
    return next(button for button in page.button if "回测" in button.label and "运行" in button.label)


def reload_button(page):
    return next(button for button in page.button if button.label == "重新读取已保存结果")


def assert_owner(page, owner):
    assert not page.exception
    result_tables = [table.value for table in page.dataframe if "owner" in table.value.columns]
    assert len(result_tables) == 1
    table = result_tables[0]
    assert table["owner"].unique().tolist() == [owner]
    if "total_return" in table:
        assert table["total_return"].iloc[0] == pytest.approx(owner_return(owner))
        chart_name, expected_nav = "strategy", 1.0 + owner_return(owner)
    else:
        expected_nav = 100.0 * (1.0 + owner_return(owner))
        assert table["value"].iloc[-1] == pytest.approx(expected_nav)
        chart_name = "Equity"
    chart = page.get("echarts_chart")[0]
    series = json.loads(chart.proto.spec)["series"]
    if chart.proto.alt == "策略 vs 基准累计收益":
        chart_name, expected_nav = "策略", owner_return(owner) * 100.0
    nav = next(item for item in series if item["name"] == chart_name)
    assert nav["data"][-1][-1] == pytest.approx(expected_nav)
    for detail in page.dataframe:
        if "detail_owner" in detail.value:
            assert detail.value["detail_owner"].unique().tolist() == [owner]


@pytest.fixture(params=PAGES, ids=[page[-1] for page in PAGES])
def page_case(request, monkeypatch):
    module, expression, service, result_type, key = request.param
    saved = make_result(result_type, "saved", source_flags={})
    successful = make_result(result_type, "successful")
    load = Mock(return_value=saved)
    run = Mock(return_value=successful)
    monkeypatch.setattr(module, f"load_{service}_results", load)
    monkeypatch.setattr(module, f"run_{service}_backtest", run)
    return module, expression, result_type, key, load, run


def test_successful_result_survives_input_edits_external_replacement_and_failed_run(page_case):
    module, expression, result_type, key, load, run = page_case
    first = new_page(module, expression).run()
    assert_owner(first, "saved")
    run_button(first).click().run()
    assert_owner(first, "successful")
    load.return_value = make_result(result_type, "other session")
    second = new_page(module, expression).run()
    assert_owner(second, "other session")
    control = first.sidebar.number_input[-1]
    control.set_value(control.value + control.step).run()
    date_control = first.sidebar.date_input[0]
    date_control.set_value(date_control.value + datetime.timedelta(days=1)).run()
    load.side_effect = RuntimeError("external saved files were damaged")
    first.run()
    assert_owner(first, "successful")
    run.side_effect = RuntimeError("fake run failed")
    run_button(first).click().run()
    assert_owner(first, "successful")
    assert any("fake run failed" in error.value for error in first.error)
    assert first.session_state[f"{key}_result"] is run.return_value
    assert load.call_count == 2
    assert "结果来源: 当前会话最后成功回测" in [caption.value for caption in first.caption]
    if result_type is SectorRotationDualFrames:
        assert "heat: successful" in [caption.value for caption in first.caption]


def test_new_success_and_explicit_reload_have_distinct_ownership(page_case):
    module, expression, result_type, key, load, run = page_case
    page = new_page(module, expression).run()
    run_button(page).click().run()
    run.return_value = make_result(result_type, "replacement")
    run_button(page).click().run()
    page.run()
    assert_owner(page, "replacement")
    load.assert_called_once()
    load.return_value = make_result(result_type, "reloaded", source_flags={})
    reload_button(page).click().run()
    assert_owner(page, "reloaded")
    assert f"{key}_result" not in page.session_state
    assert "结果来源: 已保存回测结果" in [caption.value for caption in page.caption]
    assert run.call_count == 2
    assert load.call_count == 2
    if result_type is SectorRotationDualFrames:
        assert not any("heat: " in caption.value for caption in page.caption)


@pytest.mark.parametrize("missing", [False, True])
def test_reload_failure_preserves_success_but_missing_files_restore_empty_state(page_case, missing):
    module, expression, _, key, load, _ = page_case
    page = new_page(module, expression).run()
    run_button(page).click().run()
    if missing:
        load.return_value = None
    else:
        load.side_effect = ValueError("fake invalid saved file")
    reload_button(page).click().run()
    assert not page.exception
    if missing:
        assert f"{key}_result" not in page.session_state
        assert not any("owner" in table.value.columns for table in page.dataframe)
    else:
        assert_owner(page, "successful")
        assert any("fake invalid saved file" in error.value for error in page.error)
        load.side_effect = RuntimeError("do not read again")
        page.run()
        assert_owner(page, "successful")
    assert load.call_count == 2


def test_initial_failure_and_missing_files_do_not_create_session_results(page_case):
    module, expression, _, key, load, run = page_case
    load.return_value = None
    run.side_effect = RuntimeError("first run failed")
    page = new_page(module, expression).run()
    run_button(page).click().run()
    assert not page.exception
    assert not any("owner" in table.value.columns for table in page.dataframe)
    assert f"{key}_result" not in page.session_state
    assert not any(button.label == "重新读取已保存结果" for button in page.button)
    assert any("first run failed" in error.value for error in page.error)


def test_first_success_without_saved_files_is_owned_by_session(page_case):
    module, expression, _, key, load, run = page_case
    load.return_value = None
    page = new_page(module, expression).run()
    run_button(page).click().run()
    page.run()
    assert_owner(page, "successful")
    assert page.session_state[f"{key}_result"] is run.return_value
    load.assert_called_once()


@pytest.mark.parametrize("service,result_type,key", [
    ("free_cash_flow", FreeCashFlowFrames, "free_cash_flow_benchmarks_select"),
    ("turnover_stability", TurnoverStabilityFrames, "turnover_stability_benchmarks_select"),
])
def test_result_dependent_controls_preserve_only_valid_selections(monkeypatch, service, result_type, key):
    load = Mock(return_value=make_result(result_type, "saved", curves=["strategy", "keep", "old"], periods=["old period", "keep period"]))
    run = Mock(return_value=make_result(result_type, "new", curves=["strategy", "keep", "new"], periods=["new period", "keep period"]))
    monkeypatch.setattr(strategy_pages, f"load_{service}_results", load)
    monkeypatch.setattr(strategy_pages, f"run_{service}_backtest", run)
    page = new_page(strategy_pages, f"render_{service}_page()").run()
    page.multiselect(key=key).set_value(["keep", "old"]).run()
    if service == "turnover_stability":
        page.selectbox(key="turnover_period").set_value("keep period").run()
    run_button(page).click().run()
    assert not page.exception
    assert page.multiselect(key=key).value == ["keep"]
    assert not any("default value" in warning.value for warning in page.warning)
    if service == "turnover_stability":
        assert page.selectbox(key="turnover_period").value == "keep period"
        run.return_value = make_result(result_type, "third", curves=["strategy", "keep", "new"], periods=["third period"])
        run_button(page).click().run()
        assert not page.exception
        assert page.selectbox(key="turnover_period").value == "third period"
    page.multiselect(key=key).set_value([]).run()
    assert not page.exception
    series = json.loads(page.get("echarts_chart")[0].proto.spec)["series"]
    assert [item["name"] for item in series] == ["策略"]


def test_rotation_variants_keep_separate_results(monkeypatch):
    load = Mock(return_value=make_result(RotationFrames, "saved"))
    run = Mock(side_effect=[make_result(RotationFrames, "leading"), make_result(RotationFrames, "sector")])
    monkeypatch.setattr(app, "load_rotation_results", load)
    monkeypatch.setattr(app, "run_rotation_backtest", run)
    page = AppTest.from_string(
        "import streamlit as st\n"
        "from app import render_rotation_page, ROTATION_SPECS\n"
        "key = 'SectorRotation' if st.checkbox('Sector variant', key='variant') else 'LeadingRotation'\n"
        "render_rotation_page(ROTATION_SPECS[key])\n"
    ).run()
    run_button(page).click().run()
    page.checkbox(key="variant").check().run()
    run_button(page).click().run()
    assert_owner(page, "sector")
    page.checkbox(key="variant").uncheck().run()
    assert_owner(page, "leading")
    assert page.session_state["LeadingRotation_result"] is not page.session_state["SectorRotation_result"]


def test_fcf_account_view_does_not_discard_research_result(monkeypatch):
    load = Mock(return_value=None)
    run = Mock(return_value=make_result(FreeCashFlowFrames, "research"))
    monkeypatch.setattr(strategy_pages, "load_free_cash_flow_results", load)
    monkeypatch.setattr(strategy_pages, "run_free_cash_flow_backtest", run)
    monkeypatch.setattr(strategy_pages, "discover_free_cash_flow_account_dirs", Mock(return_value=[Path("fake_account")]))
    account_load = Mock(return_value=None)
    monkeypatch.setattr(strategy_pages, "load_free_cash_flow_account_results", account_load)
    page = new_page(strategy_pages, "render_free_cash_flow_page()").run()
    run_button(page).click().run()
    page.radio[0].set_value("约束账户模拟").run()
    assert not page.exception
    account_load.assert_called_once_with(Path("fake_account"))
    page.radio[0].set_value("研报策略复现").run()
    assert_owner(page, "research")
    load.assert_called_once()


@pytest.mark.parametrize("service,result_type", [
    ("free_cash_flow", FreeCashFlowFrames),
    ("turnover_stability", TurnoverStabilityFrames),
])
def test_date_only_curves_and_null_periods_are_valid_partial_results(monkeypatch, service, result_type):
    result = make_result(result_type, "partial", curves=[], periods=[None])
    monkeypatch.setattr(strategy_pages, f"load_{service}_results", Mock(return_value=result))
    monkeypatch.setattr(strategy_pages, f"run_{service}_backtest", Mock(return_value=result))
    page = new_page(strategy_pages, f"render_{service}_page()").run()
    assert not page.exception
    run_button(page).click().run()
    page.run()
    assert not page.exception
    assert not page.get("echarts_chart")
    assert not any(control.key == "turnover_period" for control in page.selectbox)


def test_small_cap_missing_panel_ignores_custom_snapshot(tmp_path, monkeypatch):
    monkeypatch.setattr(strategy_pages, "SMALL_CAP_OUTPUT_DIR", tmp_path)
    (tmp_path / "universe_snapshot.csv").write_text("code\n000001.SZ\n")
    page = new_page(strategy_pages, "render_small_cap_page()").run()
    assert not page.exception and not page.error
    assert "v3_panel" in page.info[0].value and "--mode panel" in page.code[0].value
    assert not page.dataframe and not page.sidebar.button and not page.sidebar.number_input
