import numpy as np
import pandas as pd
import pytest

from src.strategy import PerformanceCalculator
from src.strategy_evaluation import SCORE_VERSION, evaluate_returns, supplementary_return_metrics
from src.utils.backtest_common import build_drawdown_frame, build_metrics, build_return_metrics, restore_metric_scores
from src.utils.research_strategy_backtest import _drawdown_frame_from_nav


def test_strategy_score_counts_first_period_loss_and_weights_each_metric():
    evaluation = evaluate_returns([-0.20, 0.375], periods_per_year=2)

    assert evaluation.metrics["annual_return"] == pytest.approx(0.10)
    assert evaluation.metrics["max_drawdown"] == pytest.approx(-0.20)
    assert evaluation.metrics["sharpe"] == pytest.approx(0.175 / 0.575)
    assert evaluation.scoring == {
        "score": 47.48,
        "score_grade": "D",
        "return_points": 21.0,
        "drawdown_points": 21.0,
        "sharpe_points": 5.48,
        "score_version": SCORE_VERSION,
        "score_note": "",
    }


def test_flat_and_unusable_samples_have_distinct_score_results():
    flat = evaluate_returns([0.0, 0.0])
    assert flat.metrics["sharpe"] is None
    assert flat.scoring["score"] == 35.0
    assert flat.scoring["sharpe_points"] == 0.0
    assert flat.scoring["score_note"] == "样本不足一年，零波动，夏普项计 0 分"

    for returns in ([], [0.1], [0.1, np.inf], [0.1, np.nan]):
        evaluation = evaluate_returns(returns)
        assert evaluation.scoring["score"] is None
        assert evaluation.scoring["score_grade"] is None
        assert evaluation.scoring["score_note"]


def test_legacy_metrics_are_scored_from_original_returns():
    legacy = pd.DataFrame([{"策略": "模拟策略", "年化收益率": 0.5}])
    returns = pd.DataFrame({"模拟策略": [-0.02, 0.03]})
    expected = {"策略": "模拟策略"} | build_return_metrics(returns["模拟策略"])

    restored = restore_metric_scores(legacy, returns)

    assert restored.iloc[0].to_dict() == expected
    pd.testing.assert_frame_equal(restore_metric_scores(restored, returns), restored)


def test_result_curves_preserve_their_peak_origins_and_missing_values():
    dates = pd.date_range("2024-01-01", periods=4)
    returns = pd.Series([-0.20, np.nan, 0.0, 0.50], index=dates)
    nav = (1.0 + returns).cumprod()

    example_curve = build_drawdown_frame(returns, returns, returns, "策略", "基准", "等权")
    restored_curve = _drawdown_frame_from_nav(pd.DataFrame({"Date": dates, "策略": nav.to_numpy()}))

    pd.testing.assert_series_equal(example_curve["策略"], pd.Series([-0.20, np.nan, -0.20, 0.0], name="策略"))
    pd.testing.assert_series_equal(restored_curve["策略"], pd.Series([0.0, np.nan, 0.0, 0.0], name="策略"))
    pd.testing.assert_series_equal(example_curve["Date"], restored_curve["Date"])


def test_evaluation_handles_a_total_loss_and_preserves_invalid_overflow_drawdown():
    assert evaluate_returns([-1.0, 0.50]).metrics["max_drawdown"] == -1.0
    assert evaluate_returns([1e200, 1e200]).metrics["max_drawdown"] is None


def test_supplementary_metrics_keep_historical_missing_and_threshold_rules():
    returns = pd.Series([0.04, -0.02, np.nan, 0.0])
    expected_sortino = ((0.04 - 0.02) / 3 * 252) / np.sqrt(0.02**2 / 3 * 252)
    expected_threshold_sortino = ((0.03 - 0.03 - 0.01) / 3 * 252) / np.sqrt((0.03**2 + 0.01**2) / 3 * 252)

    assert supplementary_return_metrics(returns) == {
        "索提诺比率": pytest.approx(expected_sortino),
        "胜率": 0.25,
    }
    assert PerformanceCalculator.sortino_ratio(returns, required_return=0.01) == pytest.approx(expected_threshold_sortino)
    assert PerformanceCalculator.win_rate(returns) == 0.25
    assert evaluate_returns(returns).scoring["score"] is None

    empty = pd.Series(dtype=float)
    assert np.isnan(supplementary_return_metrics(empty)["索提诺比率"])
    assert supplementary_return_metrics(empty)["胜率"] is None
    table = build_metrics(returns, empty, pd.Series([0.01, 0.02]), "策略", "基准", "等权")
    assert table["总交易天数"].tolist() == [4, 0, 2]
    assert table["正收益天数"].tolist() == [1, 0, 2]
    assert table.loc[0, "索提诺比率"] == pytest.approx(expected_sortino)
    assert np.isnan(table.loc[1, "胜率"])
    assert np.isposinf(table.loc[2, "索提诺比率"])
