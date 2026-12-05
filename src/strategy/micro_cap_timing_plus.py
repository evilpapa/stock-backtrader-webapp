"""微盘股择时增强策略（华福证券 2026-08-11《微盘股择时——有效识别顶部风险&底部机遇的增强策略》）。

三层优先级：底部启动确认（持有 20 日）> 顶部风险退出（空仓 10 日）> MA15 趋势锚。
信号以 t 日收盘判断、t+1 日开盘执行，单边成本千一。纯 pandas 向量化实现，不依赖 Backtrader。
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from src.strategy_evaluation import summarize_research_returns


@dataclass(frozen=True)
class MicroCapTimingParams:
    ma_window: int = 15
    # 普通底部
    oversold_lookback: int = 10
    dd60_max: float = -0.10
    ma_distance_max: float = -0.03
    rsi_window: int = 7
    rsi_max: float = 45.0
    flow_breadth_min: float = 0.55
    flow_improvement_min: float = 0.05
    main_net_ratio_min: float = 0.0
    confirm_high_calm: int = 3  # 小盘占优：突破前 3 日高点
    confirm_high_defensive: int = 5  # 大盘占优：突破前 5 日高点
    bottom_hold_days: int = 20
    # 危机底部
    crisis_drop_5d: float = -0.10
    crisis_atr_window: int = 20
    crisis_atr_expand: float = 0.20
    crisis_dd60_max: float = -0.35
    crisis_ma_distance_max: float = -0.20
    crisis_rsi_max: float = 30.0
    crisis_flow_breadth_min: float = 0.40
    crisis_day_return_min: float = 0.05
    # 顶部
    diffusion_high: float = 0.85
    diffusion_drop: float = 0.05
    diffusion_lookback: int = 20
    top_lock_days: int = 10
    cost: float = 0.001
    # 趋势锚滞后缓冲（V04.1 降换手扩展，默认关闭保持原版 MA 行为完全一致）
    trend_exit_buffer: float = 0.0
    trend_exit_confirm_days: int = 1


def _rsi(close: pd.Series, window: int) -> pd.Series:
    delta = close.diff()
    # 研报文字写简单均值，但与其披露的 RSI 数值对账后为 Wilder 平滑（7 日 MAD 0.47 vs SMA 7.8）
    avg_up = delta.clip(lower=0).ewm(alpha=1 / window, adjust=False).mean()
    avg_down = (-delta.clip(upper=0)).ewm(alpha=1 / window, adjust=False).mean()
    return 100 - 100 / (1 + avg_up / avg_down.replace(0, np.nan))


def compute_signals(index: pd.DataFrame, factors: pd.DataFrame, style_gap: pd.Series,
                    params: MicroCapTimingParams = MicroCapTimingParams()) -> pd.DataFrame:
    """输出逐日指标与 ma / bottom / crisis / top 原始触发信号（均为 t 日收盘可得）。

    style_gap: 大盘相对小盘过去 20 日收益差（大盘 - 小盘）。
    """
    p = params
    close, high = index["close"], index["high"]
    frame = pd.DataFrame(index=index.index)
    frame["close"] = close
    frame["ma"] = close.rolling(p.ma_window).mean()
    frame["ma_distance"] = close / frame["ma"] - 1
    frame["dd60"] = close / close.rolling(60, min_periods=20).max() - 1
    frame["rsi"] = _rsi(close, p.rsi_window)
    frame["ret_1d"] = close.pct_change(fill_method=None)
    frame["ret_5d"] = close.pct_change(5, fill_method=None)

    # 资金流：广度 2 日均值、相对前 5 日均值（不含当日）的改善、主力净流入率 2 日均值
    breadth, ratio = factors["flow_breadth"], factors["main_net_ratio"]
    frame["flow_breadth"] = breadth
    frame["breadth_2d"] = breadth.rolling(2).mean()
    frame["flow_improvement"] = breadth - breadth.shift(1).rolling(5).mean()
    frame["main_net_ratio"] = ratio
    frame["main_net_2d"] = ratio.rolling(2).mean()
    frame["main_net_5d_change"] = ratio - ratio.shift(1).rolling(5).mean()
    frame["diffusion"] = factors["diffusion"]
    frame["diffusion_5d_change"] = factors["diffusion"] - factors["diffusion"].shift(1).rolling(5).mean()
    frame["diffusion_max"] = factors["diffusion"].rolling(p.diffusion_lookback).max()
    frame["style_gap"] = style_gap
    frame["style_gap_ma5"] = style_gap.rolling(5).mean()

    # 普通底部：10 日超跌记忆 + 资金 + 价格确认（大盘占优时提高到前 5 日高点）
    oversold = (frame["dd60"] <= p.dd60_max) & (frame["ma_distance"] <= p.ma_distance_max) & (frame["rsi"] <= p.rsi_max)
    memory = oversold.astype(float).rolling(p.oversold_lookback, min_periods=1).max() > 0
    flow_ok = (
        (frame["breadth_2d"] >= p.flow_breadth_min)
        & (frame["flow_improvement"] >= p.flow_improvement_min)
        & (frame["main_net_2d"] > p.main_net_ratio_min)
    )
    prior_high_3 = high.shift(1).rolling(p.confirm_high_calm).max()
    prior_high_5 = high.shift(1).rolling(p.confirm_high_defensive).max()
    defensive = frame["style_gap_ma5"] > 0
    frame["prior_high_3"], frame["prior_high_5"] = prior_high_3, prior_high_5
    price_ok = close > np.where(defensive, prior_high_5, prior_high_3)
    frame["bottom"] = memory & flow_ok & price_ok

    # 危机底部：近 10 日内出现 5 日急跌且 ATR 扩张，叠加极端超跌，首日大涨放行
    prev_close = close.shift(1)
    low_proxy = index["low"]
    tr = pd.concat([high - low_proxy, (high - prev_close).abs(), (low_proxy - prev_close).abs()], axis=1).max(axis=1)
    atr = tr.rolling(p.crisis_atr_window).mean()
    frame["atr_change"] = atr / atr.shift(5) - 1
    stress = ((frame["ret_5d"] <= p.crisis_drop_5d) & (frame["atr_change"] >= p.crisis_atr_expand)).astype(float)
    stress = stress.rolling(p.oversold_lookback, min_periods=1).max() > 0
    deep = (
        (frame["dd60"] <= p.crisis_dd60_max)
        & (frame["ma_distance"] <= p.crisis_ma_distance_max)
        & (frame["rsi"] <= p.crisis_rsi_max)
    ).astype(float).rolling(p.oversold_lookback, min_periods=1).max() > 0
    crisis_flow = (
        (frame["flow_breadth"] >= p.crisis_flow_breadth_min)
        & (frame["flow_improvement"] >= p.flow_improvement_min)
        & (frame["main_net_ratio"] >= 0)
    )
    frame["crisis"] = stress & deep & crisis_flow & (frame["ret_1d"] >= p.crisis_day_return_min)

    # 顶部：扩散曾达高位 + 5 日显著回落 + 资金广度或主力净流入率走弱
    flow_bad = (frame["flow_improvement"] < 0) | (frame["main_net_5d_change"] < 0)
    frame["top"] = (
        (frame["diffusion_max"] >= p.diffusion_high) & (frame["diffusion_5d_change"] <= -p.diffusion_drop) & flow_bad
    )
    return frame


def _compute_trend_state(
    close: np.ndarray,
    ma: np.ndarray,
    *,
    exit_buffer: float = 0.0,
    exit_confirm_days: int = 1,
) -> np.ndarray:
    """因果趋势锚状态机：上穿 MA 进入多头；下破 ``MA × (1 - exit_buffer)`` 连续 ``exit_confirm_days`` 日退出。"""
    if exit_buffer < 0.0:
        raise ValueError("trend_exit_buffer 不能为负")
    if exit_confirm_days < 1:
        raise ValueError("trend_exit_confirm_days 必须 >= 1")
    if exit_buffer == 0.0 and exit_confirm_days == 1:
        return np.asarray(close > ma, dtype=bool)

    n = len(close)
    trend = np.zeros(n, dtype=bool)
    in_trend = False
    below_streak = 0
    exit_mult = 1.0 - exit_buffer
    for i in range(n):
        c = close[i]
        m = ma[i]
        if not (np.isfinite(c) and np.isfinite(m)):
            in_trend = False
            below_streak = 0
            trend[i] = False
            continue
        if not in_trend:
            if c > m:
                in_trend = True
                below_streak = 0
        else:
            below = (c < m * exit_mult) if exit_buffer > 0.0 else (c <= m)
            if below:
                below_streak += 1
                if below_streak >= exit_confirm_days:
                    in_trend = False
                    below_streak = 0
            else:
                below_streak = 0
        trend[i] = in_trend
    return trend


def build_position_states(
    signals: pd.DataFrame,
    params: MicroCapTimingParams = MicroCapTimingParams(),
    *,
    use_bottom: bool = True,
    use_top: bool = True,
) -> pd.DataFrame:
    """状态机：返回 t 日收盘决定、t+1 开盘生效的目标仓位与各状态诊断列。

    底部触发 → 强制持有 bottom_hold_days（期间忽略其他信号）；
    顶部触发 → 强制空仓 top_lock_days（期间忽略后续顶部信号，但底部可覆盖）；否则按 MA 趋势。
    """
    p = params
    n = len(signals)
    bottom = (signals["bottom"] | signals["crisis"]).to_numpy(dtype=bool) & use_bottom
    crisis = signals["crisis"].to_numpy(dtype=bool) & use_bottom
    top = signals["top"].to_numpy(dtype=bool) & use_top
    trend = _compute_trend_state(
        signals["close"].to_numpy(dtype=float),
        signals["ma"].to_numpy(dtype=float),
        exit_buffer=p.trend_exit_buffer,
        exit_confirm_days=p.trend_exit_confirm_days,
    )

    position = np.zeros(n, dtype=float)
    bottom_active = np.zeros(n, dtype=bool)
    bottom_episode = np.zeros(n, dtype=int)
    top_active = np.zeros(n, dtype=bool)
    regimes: list[str] = []

    hold_left = lock_left = 0
    episode_counter = 0
    active_episode = 0
    for i in range(n):
        if hold_left > 0:
            hold_left -= 1
            position[i] = 1.0
            bottom_active[i] = True
            bottom_episode[i] = active_episode
            regimes.append("bottom_hold")
            continue
        if bottom[i]:
            episode_counter += 1
            active_episode = episode_counter
            hold_left = max(p.bottom_hold_days - 1, 0)
            lock_left = 0
            position[i] = 1.0
            bottom_active[i] = True
            bottom_episode[i] = active_episode
            regimes.append("crisis_trigger" if crisis[i] else "bottom_trigger")
        elif lock_left > 0:
            lock_left -= 1
            position[i] = 0.0
            top_active[i] = True
            regimes.append("top_lock")
        elif top[i]:
            lock_left = max(p.top_lock_days - 1, 0)
            position[i] = 0.0
            top_active[i] = True
            regimes.append("top_trigger")
        else:
            active_episode = 0
            position[i] = float(trend[i])
            regimes.append("trend_on" if trend[i] else "trend_off")

    return pd.DataFrame(
        {
            "position": position,
            "trend_on": trend,
            "bottom_trigger": bottom,
            "crisis_trigger": crisis,
            "bottom_active": bottom_active,
            "bottom_episode": bottom_episode,
            "top_trigger": top,
            "top_active": top_active,
            "regime": regimes,
        },
        index=signals.index,
    )


def build_positions(signals: pd.DataFrame, params: MicroCapTimingParams = MicroCapTimingParams(), *,
                    use_bottom: bool = True, use_top: bool = True) -> pd.Series:
    """状态机：返回 t 日收盘决定、t+1 开盘生效的目标仓位（0/1）。"""
    return build_position_states(signals, params, use_bottom=use_bottom, use_top=use_top)["position"].rename("position")


def backtest(index: pd.DataFrame, position: pd.Series, cost: float = 0.001) -> pd.Series:
    """t 日仓位于 t+1 开盘执行：隔夜段按旧仓位，日内段按新仓位，换仓扣单边成本。"""
    pos_new = position.shift(1).fillna(0.0)  # t 日持有的仓位（t-1 收盘决定）
    pos_old = pos_new.shift(1).fillna(0.0)
    prev_close = index["close"].shift(1)
    overnight = index["open"] / prev_close - 1
    intraday = index["close"] / index["open"] - 1
    turnover = (pos_new - pos_old).abs()
    ret = pos_old * overnight + pos_new * intraday - turnover * cost
    return ret.iloc[1:].rename("strategy_return")


def performance(returns: pd.Series, periods: int = 252) -> dict:
    metrics = summarize_research_returns(returns, periods)
    metrics.pop("累计收益")
    return metrics


def summarize_timing_variants(
    index: pd.DataFrame, signals: pd.DataFrame, params: MicroCapTimingParams, start: str, end: str,
) -> tuple[pd.DataFrame, pd.DataFrame, dict[str, pd.Series]]:
    """对照同一指数上的持有、趋势和底部/顶部增强策略。"""
    variants = {
        "买入持有": pd.Series(1.0, index=signals.index),
        "MA15": build_positions(signals, params, use_bottom=False, use_top=False),
        "MA15+底部": build_positions(signals, params, use_bottom=True, use_top=False),
        "MA15+顶部": build_positions(signals, params, use_bottom=False, use_top=True),
        "MA15+底部+顶部": build_positions(signals, params),
    }
    returns, rows = {}, {}
    for name, position in variants.items():
        ret = backtest(index, position, params.cost).loc[start:end]
        returns[name] = ret
        rows[name] = performance(ret) | {"持仓天数占比": position.loc[start:end].mean()}
    return pd.DataFrame(rows).T, pd.DataFrame(returns), variants
