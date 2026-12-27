"""小市值历史面板展示只依赖临时目录内的模拟归档。"""

import json

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from src.frames import strategy_pages
from src.utils.small_cap_backtest import STRATEGY_NAME
from src.utils.small_cap_results import load_small_cap_panel_results


def _panel(root, folder, names):
    directory = root / folder
    directory.mkdir()
    v3 = folder == "v3_panel"
    table = pd.DataFrame({
        "策略" if v3 else "实验臂": names,
        "年化收益率": [0.1 * i for i in range(1, len(names) + 1)],
    })
    table.to_csv(directory / ("performance_metrics.csv" if v3 else "comparison_metrics.csv"), index=False)
    nav = pd.DataFrame({"Date": ["2024-01-02", "2024-01-03"]})
    for i, name in enumerate(names, 1):
        nav[name] = [0.99, 1.0 - i / 10]
    nav.to_csv(directory / "cumulative_returns.csv", index=False)
    (directory / "manifest.json").write_text('{"initial_cash": 1000000}', encoding="utf-8")
    return directory


def test_v3_panel_with_legacy_names_and_risk_history(tmp_path):
    directory = _panel(tmp_path, "v3_panel", ["小市值策略(Small3)"])
    (directory / "risk_log.csv").write_text("date,target_exposure,actual_exposure\n2024-01-02,0.5,0.48\n")
    (directory / "ablation_metrics.csv").write_text("策略,年化收益率\n无风控,0.2\n")
    (directory / "rebalance_history.json").write_text('[{"date":"2024-01-02","selected_names":["A"]}]')
    (directory / "drawdowns.csv").write_text("Date,小市值策略(Small3)\n2024-01-02,0\n2024-01-03,-0.1\n")
    result = load_small_cap_panel_results(directory)
    assert result.metrics["策略"].tolist() == [STRATEGY_NAME]
    assert result.drawdown[STRATEGY_NAME].tolist() == [0, -0.1]
    assert result.details["ablation"]["策略"].tolist() == ["无风控"]
    assert result.details["risk"].actual_exposure.tolist() == [0.48]
    assert result.details["rebalances"]["入选数量"].tolist() == [1]


def test_missing_metrics_and_daily_only_curves(tmp_path):
    assert load_small_cap_panel_results(tmp_path / "v5_panel") is None
    directory = _panel(tmp_path, "v5_panel", ["V05_Blend50_QE(S1+S4)"])
    (directory / "cumulative_returns.csv").unlink()
    (directory / "daily_returns.csv").write_text("Date,V05_Blend50_QE(S1+S4)\n2024-01-02,-0.1\n2024-01-03,0.2\n")
    result = load_small_cap_panel_results(directory)
    name = "V5_Blend50_QE(S1+S4)"
    assert result.metrics["策略"].tolist() == [name]
    assert result.cumulative[name].tolist() == pytest.approx([0.9, 1.08])
    assert result.drawdown[name].tolist() == pytest.approx([-0.1, 0.0])
    (directory / "comparison_metrics.csv").write_text("实验臂,年化收益率\n")
    with pytest.raises(ValueError, match="绩效表"):
        load_small_cap_panel_results(directory)


def test_default_full_market_and_switch_panel_and_primary(tmp_path, monkeypatch):
    _panel(tmp_path, "v3_panel", ["小市值策略(Small3)"])
    v4 = _panel(tmp_path, "v4_panel", ["V03_Base", "V04_C2_PureMicroTiming_NoMonth"])
    (v4 / "yearly_returns.csv").write_text("年份,V03_Base\n2024,0.1\n")
    (v4 / "split_metrics.csv").write_text("实验臂,区间\nV03_Base,Dev\n")
    audit = tmp_path / "v4_followup/replay_audit"
    audit.mkdir(parents=True)
    (audit / "replay_audit_summary.csv").write_text("scenario,rep_ann%\nV03_Base,10\n")
    v5 = _panel(tmp_path, "v5_panel", ["V3_Base", "V5_Blend50_QE(S1+S4)"])
    (v5 / "replay_audit").mkdir()
    (v5 / "replay_audit/replay_blend_summary.csv").write_text("scenario,ann_ret\nV05_ReplayBlend,0.2\n")
    _panel(tmp_path, "v31_panel", ["V03_Base", "V04_Blend50_QE(V03+C2)", "V05_Blend50_QE(S1+S4)"])
    monkeypatch.setattr(strategy_pages, "SMALL_CAP_OUTPUT_DIR", tmp_path)
    page = AppTest.from_string("from src.frames.strategy_pages import render_small_cap_page\nrender_small_cap_page()")
    page.run(timeout=10)
    assert not page.exception and not page.error
    views = page.segmented_control(key="small_cap_view")
    assert views.options == ["V3 全市场", "V4 微盘择时", "V5 价值增强", "跨版本对比", "V5 模拟盘盈亏"]
    assert views.value == "V3 全市场"
    assert not page.sidebar.number_input and not page.sidebar.button and not page.sidebar.date_input

    def show(view):
        page.segmented_control(key="small_cap_view").set_value(view).run()
        assert not page.exception and not page.error
        assert not page.sidebar.number_input
        return [tab.label for tab in page.tabs]

    def chart_end():
        return json.loads(page.get("echarts_chart")[0].proto.spec)["series"][0]["data"][-1][-1]

    def number_format(column):
        table = next(item for item in page.dataframe if column in item.value)
        return json.loads(table.proto.columns)[column]["type_config"]["format"]

    assert "累计净值" in [tab.label for tab in page.tabs]
    assert chart_end() == pytest.approx(-10)
    assert {"年度收益", "样本内外", "执行回放"} <= set(show("V4 微盘择时"))
    assert number_format("rep_ann%") == "%.2f%%"
    assert page.selectbox[0].value == "V4_C2_PureMicroTiming_NoMonth"
    assert chart_end() == pytest.approx(-20)
    page.segmented_control(key="small_cap_v4_panel_return_range").set_value("近1月").run()
    assert chart_end() == pytest.approx((0.8 / 0.99 - 1) * 100)
    page.segmented_control(key="small_cap_v4_panel_return_range").set_value("全部").run()
    page.selectbox[0].set_value("V3_Base").run()
    assert chart_end() == pytest.approx(-10)
    assert "组合回放" in show("V5 价值增强")
    assert number_format("ann_ret") == "percent"
    assert page.selectbox[0].value == "V5_Blend50_QE(S1+S4)"
    assert chart_end() == pytest.approx(-20)
    show("跨版本对比")
    assert page.dataframe[0].value["策略"].tolist() == ["V3_Base", "V4_Blend50_QE(V3+C2)", "V5_Blend50_QE(S1+S4)"]
    assert chart_end() == pytest.approx(-30)
    (v4 / "comparison_metrics.csv").unlink()
    show("V4 微盘择时")
    assert not page.get("echarts_chart") and "v4-research" in page.code[0].value
    assert "累计净值" in show("V3 全市场")
    assert chart_end() == pytest.approx(-10)


def test_small_cap_highlighted_options_match_each_research_phase():
    assert strategy_pages._small_cap_highlighted_options(
        "v4_panel",
        ["V3_Base", "V3_NoGuard", "V4_B2_MicroBottomUnionPanic", "V4_C2_PureMicroTiming_NoMonth"],
    ) == ["V3_Base", "V4_B2_MicroBottomUnionPanic", "V4_C2_PureMicroTiming_NoMonth"]
    assert strategy_pages._small_cap_highlighted_options(
        "v5_panel",
        ["V3_Base", "V5_Q2_FullQuality", "V5_V1_ValueScore_OnV3", "V5_I1_IndCap15_OnV3", "V4_Blend50_QE(V3+C2)"],
    ) == ["V5_V1_ValueScore_OnV3", "V5_I1_IndCap15_OnV3", "V4_Blend50_QE(V3+C2)"]
    assert strategy_pages._small_cap_highlighted_options(
        "v31_panel",
        ["V3_Base", "V31_VolLow24", "V5_S1_Base", "V5_S1_V31", "V5_S4_Base", "V5_Blend50_QE(S1+S4)"],
    ) == ["V3_Base", "V5_S1_Base", "V5_S4_Base", "V5_Blend50_QE(S1+S4)"]
