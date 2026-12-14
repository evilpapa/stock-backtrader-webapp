import json

import pandas as pd
import pytest
from streamlit.testing.v1 import AppTest

from src.frames import strategy_pages
from src.strategy_evaluation import SCORE_COLUMNS
from src.utils import etf_momentum_backtest as etf_m
from src.utils import mysterious_spiral_backtest as ms
from src.utils import research_strategy_backtest as research
from src.utils import rotation_backtest as rot
from src.utils import small_cap_backtest as sc
from src.utils import turtle_backtest as turtle


# ---------------------------------------------------------------------------
# 1. Missing required files -> None ("no result")
# ---------------------------------------------------------------------------


def test_missing_required_archive_files_return_none(tmp_path):
    assert research.load_intraday_all_factor_results(tmp_path / "missing_intraday") is None
    assert research.load_sector_rotation_dual_results(tmp_path / "missing_dual") is None
    assert research.load_free_cash_flow_results(tmp_path / "missing_fcf") is None
    assert research.load_free_cash_flow_account_results(tmp_path / "missing_fcfa") is None
    assert research.load_micro_cap_timing_results(tmp_path / "missing_micro") is None
    assert research.load_turnover_stability_results(tmp_path / "missing_turnover") is None
    assert etf_m.load_etf_momentum_results(tmp_path / "missing_etf") is None
    spec = rot.ROTATION_SPECS["SectorRotation"]
    assert rot.load_rotation_results(rot.RotationSpec(**{**spec.__dict__, "output_dir": tmp_path / "missing_rot"})) is None
    assert turtle.load_turtle_results(tmp_path / "missing_turtle") is None
    assert sc.load_small_cap_results(tmp_path / "missing_sc") is None
    assert ms.load_mysterious_spiral_results(tmp_path / "missing_ms") is None


# ---------------------------------------------------------------------------
# 2. 46-factor intraday empty / damaged nav.csv -> ValueError (never KeyError or fake NaN metrics)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "content, expected_fragment",
    [
        ("", "归档为空"),
        ("date,cash,market_value,equity,nav,benchmark_nav,relative_nav\n", "归档为空"),
        ("Date,nav,benchmark_nav\n", "归档为空"),
        ("foo,bar\n1,2\n", "缺少净值列"),
    ],
)
def test_intraday_empty_or_non_nav_archive_raises_value_error(tmp_path, content, expected_fragment):
    target = tmp_path / "refresh_20261124" / "backtest"
    target.mkdir(parents=True)
    (target / "nav.csv").write_text(content, encoding="utf-8")

    with pytest.raises(ValueError, match=expected_fragment):
        research.load_intraday_all_factor_results(target)


def test_intraday_valid_nav_with_empty_optional_csvs_still_loads(tmp_path):
    target = tmp_path / "refresh_20261124" / "backtest"
    target.mkdir(parents=True)
    pd.DataFrame({"date": ["2026-11-23", "2026-11-24"], "nav": [1.0, 1.05]}).to_csv(
        target / "nav.csv", index=False,
    )
    (target / "trades.csv").write_text("", encoding="utf-8")
    (target / "targets.csv").write_text("signal_date,trade_date,symbol,target_weight\n", encoding="utf-8")
    (target / "directions.csv").write_text("", encoding="utf-8")
    (target / "latest_selection.csv").write_text("symbol,name\n", encoding="utf-8")
    (target / "latest_holdings.csv").write_text("", encoding="utf-8")

    frames = research.load_intraday_all_factor_results(target)
    assert frames is not None
    assert len(frames.metrics) == 1
    assert len(frames.cumulative) == 2
    assert frames.trades.empty
    assert frames.targets.empty
    assert frames.latest_selection.empty


# ---------------------------------------------------------------------------
# 3. Other research & backtest loaders: empty core archives raise ValueError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("header_only", [False, True])
def test_research_loaders_reject_all_empty_core_archives(tmp_path, header_only):
    # SectorRotationDual
    dual = tmp_path / "dual"
    dual.mkdir()
    (dual / "summary.csv").write_text(",年化收益\n" if header_only else "", encoding="utf-8")
    (dual / "nav.csv").write_text("Date,双轮配置\n" if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError, match="双轮行业 ETF"):
        research.load_sector_rotation_dual_results(dual)

    # FreeCashFlow
    fcf = tmp_path / "fcf"
    fcf.mkdir()
    (fcf / "performance_metrics.csv").write_text(",年化收益\n" if header_only else "", encoding="utf-8")
    (fcf / "cumulative_returns.csv").write_text("trade_date,增强-FCF加权\n" if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError, match="自由现金流"):
        research.load_free_cash_flow_results(fcf)

    # FreeCashFlowAccount
    fcfa = tmp_path / "fcfa"
    fcfa.mkdir()
    (fcfa / "metrics.csv").write_text("scenario,annual_return\n" if header_only else "", encoding="utf-8")
    (fcfa / "daily.csv").write_text("date,scenario,nav\n" if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError, match="约束账户"):
        research.load_free_cash_flow_account_results(fcfa)

    # MicroCapTimingPlus (both core files empty -> error)
    micro = tmp_path / "micro"
    micro.mkdir()
    (micro / "performance_metrics.csv").write_text(",年化收益\n" if header_only else "", encoding="utf-8")
    (micro / "cumulative_returns.csv").write_text("trade_date,MA15\n" if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError, match="微盘股择时"):
        research.load_micro_cap_timing_results(micro)

    # TurnoverStability
    turn = tmp_path / "turn"
    turn.mkdir()
    (turn / "performance_metrics.csv").write_text("组合,区间,年化收益\n" if header_only else "", encoding="utf-8")
    (turn / "cumulative_returns.csv").write_text("trade_date,全A_SCR_Top50\n" if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError, match="量稳换手率"):
        research.load_turnover_stability_results(turn)


@pytest.mark.parametrize("header_only", [False, True])
def test_classic_backtest_loaders_reject_all_empty_core_archives(tmp_path, header_only):
    # Turtle
    t_dir = tmp_path / "turtle"
    t_dir.mkdir()
    (t_dir / "equity_curve.csv").write_text(
        "date,value,close,position,returns,cummax,drawdown\n" if header_only else "", encoding="utf-8",
    )
    (t_dir / "trade_log.csv").write_text("date,action\n" if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError):
        turtle.load_turtle_results(t_dir)

    # ETF Momentum
    e_dir = tmp_path / "etf"
    e_dir.mkdir()
    etf_headers = {
        "performance_metrics.csv": "策略,年化收益率\n",
        "daily_returns.csv": "Date,动量策略\n",
        "cumulative_returns.csv": "Date,动量策略\n",
        "drawdowns.csv": "Date,动量策略\n",
        "daily_weights.csv": "Date,A\n",
    }
    for name, hdr in etf_headers.items():
        (e_dir / name).write_text(hdr if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError):
        etf_m.load_etf_momentum_results(e_dir)

    # Rotation
    r_dir = tmp_path / "rot"
    r_dir.mkdir()
    spec = rot.ROTATION_SPECS["SectorRotation"]
    spec_dir = rot.RotationSpec(**{**spec.__dict__, "output_dir": r_dir})
    for name, hdr in etf_headers.items():
        (r_dir / name).write_text(hdr if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError):
        rot.load_rotation_results(spec_dir)

    # SmallCap
    s_dir = tmp_path / "sc"
    s_dir.mkdir()
    (s_dir / "performance_metrics.csv").write_text("策略,年化收益率\n" if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError):
        sc.load_small_cap_results(s_dir)

    # MysteriousSpiral
    m_dir = tmp_path / "ms"
    m_dir.mkdir()
    (m_dir / "performance_metrics.csv").write_text("策略,年化收益率\n" if header_only else "", encoding="utf-8")
    with pytest.raises(ValueError):
        ms.load_mysterious_spiral_results(m_dir)


# ---------------------------------------------------------------------------
# 4. Valid partial archives & optional empty files MUST stay accepted
# ---------------------------------------------------------------------------


def test_valid_partial_archives_remain_accepted(tmp_path):
    # MicroCap: valid metrics + header-only cumulative_returns (empty requested period)
    micro = tmp_path / "micro_partial"
    micro.mkdir()
    pd.DataFrame({"Unnamed: 0": ["MA15"], "年化收益": [None], "score_note": ["没有收益样本"]}).to_csv(
        micro / "performance_metrics.csv", index=False,
    )
    (micro / "cumulative_returns.csv").write_text("trade_date,MA15\n", encoding="utf-8-sig")
    micro_frames = research.load_micro_cap_timing_results(micro)
    assert micro_frames is not None
    assert len(micro_frames.metrics) == 1
    assert micro_frames.cumulative.empty

    # SmallCap: snapshot-only archive without metrics
    sc_dir = tmp_path / "sc_partial"
    sc_dir.mkdir()
    pd.DataFrame({"code": ["000001.SZ"], "name": ["平安银行"]}).to_csv(sc_dir / "universe_snapshot.csv", index=False)
    sc_frames = sc.load_small_cap_results(sc_dir)
    assert sc_frames is not None
    assert len(sc_frames.universe_snapshot) == 1

    # ETF Momentum: valid core files + 0-byte optional risk_events.csv / risk_summary.csv
    e_dir = tmp_path / "etf_empty_risk"
    e_dir.mkdir()
    pd.DataFrame({"策略": ["动量策略"], "年化收益率": [0.1], "最大回撤": [-0.05], "夏普比率": [1.0]}).to_csv(
        e_dir / "performance_metrics.csv", index=False,
    )
    pd.DataFrame({"Date": ["2025-01-02", "2025-01-03"], "动量策略": [0.0, 0.01]}).to_csv(
        e_dir / "daily_returns.csv", index=False,
    )
    pd.DataFrame({"Date": ["2025-01-02", "2025-01-03"], "动量策略": [1.0, 1.01]}).to_csv(
        e_dir / "cumulative_returns.csv", index=False,
    )
    pd.DataFrame({"Date": ["2025-01-02", "2025-01-03"], "动量策略": [0.0, 0.0]}).to_csv(
        e_dir / "drawdowns.csv", index=False,
    )
    (e_dir / "daily_weights.csv").write_text("", encoding="utf-8")
    (e_dir / "risk_events.csv").write_text("", encoding="utf-8")
    (e_dir / "risk_summary.csv").write_text("", encoding="utf-8")
    etf_frames = etf_m.load_etf_momentum_results(e_dir)
    assert etf_frames is not None
    assert etf_frames.risk_events is not None and etf_frames.risk_events.empty
    assert etf_frames.risk_summary is not None and etf_frames.risk_summary.empty

    # Turtle: valid equity_curve.csv + 0-byte trade_log.csv + header-only performance_metrics.csv with SCORE_COLUMNS
    t_dir = tmp_path / "turtle_empty_trades"
    t_dir.mkdir()
    pd.DataFrame({
        "date": ["2025-01-02", "2025-01-03"],
        "value": [100000.0, 101000.0],
        "close": [10.0, 10.1],
        "position": [0, 0],
        "returns": [0.0, 0.01],
        "cummax": [100000.0, 101000.0],
        "drawdown": [0.0, 0.0],
    }).to_csv(t_dir / "equity_curve.csv", index=False)
    (t_dir / "trade_log.csv").write_text("", encoding="utf-8")
    (t_dir / "performance_metrics.csv").write_text(",".join(["策略", *SCORE_COLUMNS]) + "\n", encoding="utf-8")
    turtle_frames = turtle.load_turtle_results(t_dir)
    assert turtle_frames is not None
    assert len(turtle_frames.equity) == 2
    assert turtle_frames.trades.empty
    assert len(turtle_frames.metrics) == 1

    # Rotation: valid core files + header-only daily_returns.csv keeps metrics + 0-byte optional risk CSVs
    r_dir = tmp_path / "rot_partial_risk"
    r_dir.mkdir()
    spec = rot.ROTATION_SPECS["SectorRotation"]
    spec_dir = rot.RotationSpec(**{**spec.__dict__, "output_dir": r_dir})
    pd.DataFrame({"策略": ["行业轮动"], "年化收益率": [0.12], "最大回撤": [-0.04], "夏普比率": [1.2]}).to_csv(
        r_dir / "performance_metrics.csv", index=False,
    )
    (r_dir / "daily_returns.csv").write_text("Date,行业轮动\n", encoding="utf-8")
    pd.DataFrame({"Date": ["2025-01-02", "2025-01-03"], "行业轮动": [1.0, 1.02]}).to_csv(
        r_dir / "cumulative_returns.csv", index=False,
    )
    pd.DataFrame({"Date": ["2025-01-02", "2025-01-03"], "行业轮动": [0.0, 0.0]}).to_csv(
        r_dir / "drawdowns.csv", index=False,
    )
    (r_dir / "daily_weights.csv").write_text("", encoding="utf-8")
    (r_dir / "risk_events.csv").write_text("", encoding="utf-8")
    (r_dir / "risk_summary.csv").write_text("", encoding="utf-8")
    rot_frames = rot.load_rotation_results(spec_dir)
    assert rot_frames is not None
    assert rot_frames.metrics.iloc[0]["年化收益率"] == pytest.approx(0.12)
    assert rot_frames.risk_events is not None and rot_frames.risk_events.empty
    assert rot_frames.risk_summary is not None and rot_frames.risk_summary.empty


# ---------------------------------------------------------------------------
# 5. Page consumers: empty archive shows clear error, preserves owned snapshot, recovers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("content", ["", "date,nav,benchmark_nav\n", "Date,nav,benchmark_nav\n"])
def test_intraday_page_empty_nav_shows_error_and_preserves_owned_snapshot_on_reload(tmp_path, monkeypatch, content):
    root = tmp_path / "intraday"
    bt = root / "refresh_20261124" / "backtest"
    bt.mkdir(parents=True)
    pd.DataFrame({"date": ["2026-11-23", "2026-11-24"], "nav": [1.0, 1.2], "benchmark_nav": [1.0, 1.02]}).to_csv(
        bt / "nav.csv", index=False,
    )
    (bt / "metrics.json").write_text(json.dumps({"rebalance_count": 5}), encoding="utf-8")

    owned = research.load_intraday_all_factor_results(bt)
    assert owned is not None

    monkeypatch.setattr(strategy_pages, "DEFAULT_INTRADAY_ROOT", root)
    monkeypatch.setattr(strategy_pages, "DEFAULT_INTRADAY_BACKTEST_DIR", bt)
    monkeypatch.setattr(strategy_pages, "run_intraday_all_factor_backtest", lambda **kwargs: owned)

    page = AppTest.from_string(
        "from src.frames.strategy_pages import render_intraday_all_factor_page\n"
        "render_intraday_all_factor_page()\n",
    ).run()
    assert not page.exception
    page.sidebar.button[0].click().run()
    assert not page.exception
    assert any("当前会话最后成功回测" in c.value for c in page.caption)

    # Corrupt/truncate nav.csv on disk and click explicit reload -> snapshot preserved + clear error
    (bt / "nav.csv").write_text(content, encoding="utf-8")
    reload_btn = next(b for b in page.button if b.label == "重新读取已保存结果")
    reload_btn.click().run()

    assert not page.exception
    assert any("读取已保存回测结果失败" in e.value and "归档为空" in e.value for e in page.error)
    assert any("当前会话最后成功回测" in c.value for c in page.caption)
    assert page.session_state["intraday_result"] is owned


def test_fcf_account_page_handles_empty_archive_without_crashing(tmp_path, monkeypatch):
    fcf_root = tmp_path / "fcf"
    acc = fcf_root / "account_empty"
    acc.mkdir(parents=True)
    (acc / "metrics.csv").write_text("scenario,annual_return\n", encoding="utf-8")
    (acc / "daily.csv").write_text("date,scenario,nav\n", encoding="utf-8")

    monkeypatch.setattr(strategy_pages, "DEFAULT_FREE_CASH_FLOW_DIR", fcf_root)
    page = AppTest.from_string(
        "from src.frames.strategy_pages import render_free_cash_flow_page\n"
        "render_free_cash_flow_page()\n",
    ).run()
    page.radio[0].set_value("约束账户模拟").run()

    assert not page.exception
    assert any("读取约束账户结果失败" in e.value and "归档为空" in e.value for e in page.error)


def test_malformed_json_and_all_nan_archive_edge_cases(tmp_path):
    # 1. Intraday metrics.json with non-dict JSON ([1] or null) degrades to empty raw_metrics
    for payload in ("[1, 2]", "null", '"text"'):
        d = tmp_path / f"intraday_nondict_{abs(hash(payload))}"
        d.mkdir()
        pd.DataFrame({"date": ["2026-11-23", "2026-11-24"], "nav": [1.0, 1.05]}).to_csv(d / "nav.csv", index=False)
        (d / "metrics.json").write_text(payload, encoding="utf-8")
        frames = research.load_intraday_all_factor_results(d)
        assert frames is not None
        assert frames.raw_metrics == {}

    # 2. FCF account daily.csv with all-NaN nav does not raise IndexError
    acc = tmp_path / "fcf_acc_nan"
    acc.mkdir()
    pd.DataFrame({"scenario": ["A"], "年化收益": [0.1]}).to_csv(acc / "metrics.csv", index=False)
    pd.DataFrame({"date": ["2025-01-02"], "scenario": ["A"], "nav": [float("nan")]}).to_csv(acc / "daily.csv", index=False)
    acc_frames = research.load_free_cash_flow_account_results(acc)
    assert acc_frames is not None
    assert acc_frames.cumulative.empty
    assert acc_frames.drawdown.empty

    # 3. SmallCap & MysteriousSpiral rebalance_history.json with non-dict elements does not raise AttributeError
    sc_dir = tmp_path / "sc_bad_json"
    sc_dir.mkdir()
    pd.DataFrame({"code": ["000001.SZ"]}).to_csv(sc_dir / "universe_snapshot.csv", index=False)
    (sc_dir / "rebalance_history.json").write_text('[1, "bad", null]', encoding="utf-8")
    sc_frames = sc.load_small_cap_results(sc_dir)
    assert sc_frames is not None
    assert sc_frames.rebalance_history.empty

    ms_dir = tmp_path / "ms_bad_json"
    ms_dir.mkdir()
    pd.DataFrame({"策略": ["神秘螺旋策略"], "年化收益率": [0.1]}).to_csv(ms_dir / "performance_metrics.csv", index=False)
    (ms_dir / "rebalance_history.json").write_text('[1, "bad", null]', encoding="utf-8")
    ms_frames = ms.load_mysterious_spiral_results(ms_dir)
    assert ms_frames is not None
    assert ms_frames.rebalance_history.empty

    # 4. IndexTiming non-dict summary.json raises explicit ValueError
    idx_dir = tmp_path / "idx_nondict"
    idx_dir.mkdir()
    (idx_dir / "summary.json").write_text("[1, 2]", encoding="utf-8")
    from src.datahub.duckdb_frames import write_frame
    write_frame(idx_dir / "daily.duckdb", pd.DataFrame({"period": ["p1"], "date": ["2025-01-02"], "nav_MA": [1.0]}))
    with pytest.raises(ValueError, match="summary.json"):
        research.load_index_timing_results(idx_dir)


def test_index_timing_page_handles_corrupt_archive_without_crashing(tmp_path, monkeypatch):
    idx_dir = tmp_path / "idx_corrupt"
    idx_dir.mkdir()
    (idx_dir / "summary.json").write_text("{broken json", encoding="utf-8")
    from src.datahub.duckdb_frames import write_frame
    write_frame(idx_dir / "daily.duckdb", pd.DataFrame({"period": ["p1"], "date": ["2025-01-02"], "nav_MA": [1.0]}))

    monkeypatch.setattr(strategy_pages, "DEFAULT_INDEX_TIMING_DIR", idx_dir)
    page = AppTest.from_string(
        "from src.frames.strategy_pages import render_index_timing_page\n"
        "render_index_timing_page()\n",
    ).run()

    assert not page.exception
    assert any("读取指数择时归档失败" in e.value for e in page.error)


def test_strategy_result_frames_skips_charts_when_date_column_missing():
    page = AppTest.from_string(
        "import pandas as pd\n"
        "import app\n"
        "from src.utils.etf_momentum_backtest import EtfMomentumFrames\n"
        "frames = EtfMomentumFrames(\n"
        "    metrics=pd.DataFrame({'策略': ['动量策略'], '年化收益率': [0.1]}),\n"
        "    returns=pd.DataFrame(),\n"
        "    cumulative=pd.DataFrame({'bad_col': []}),\n"
        "    drawdown=pd.DataFrame({'bad_col': []}),\n"
        "    weights=pd.DataFrame({'bad_col': [1.0]}),\n"
        ")\n"
        "app.render_strategy_result_frames(frames)\n",
    ).run()

    assert not page.exception
    assert not page.get("echarts_chart")
