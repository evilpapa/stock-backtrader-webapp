"""读取 examples/small_cap 下的全市场研究归档，不触发回测或数据同步。"""

from dataclasses import dataclass
import json
from pathlib import Path
import re

import pandas as pd

from src.strategy_evaluation import drawdown_from_nav
from src.utils.backtest_common import read_result_detail
from src.utils.small_cap_backtest import LEGACY_STRATEGY_NAMES, STRATEGY_NAME, load_small_cap_results


@dataclass(frozen=True)
class SmallCapPanelFrames:
    metrics: pd.DataFrame
    returns: pd.DataFrame
    cumulative: pd.DataFrame
    drawdown: pd.DataFrame
    manifest: dict
    details: dict[str, pd.DataFrame]


def _current_name(name: str) -> str:
    """旧归档在实验臂、组合名与曲线列中都可能带有前导零。"""
    if name in LEGACY_STRATEGY_NAMES:
        return STRATEGY_NAME
    return re.sub(r"V0([345])(?!\d)", r"V\1", name)


def _normalize_names(frame: pd.DataFrame) -> pd.DataFrame:
    frame = frame.rename(columns=_current_name)
    for column in ("策略", "实验臂", "说明", "scenario", "名单来源"):
        if column in frame:
            frame[column] = frame[column].map(_current_name, na_action="ignore")
    return frame


def _optional_csv(path: Path) -> pd.DataFrame:
    return _normalize_names(read_result_detail(path)) if path.is_file() else pd.DataFrame()


def load_small_cap_panel_results(directory: Path) -> SmallCapPanelFrames | None:
    """每次只读取一个面板的绩效、净值和明细，执行回放只作独立对照。"""
    details = {}
    if directory.name == "v3_panel":
        saved = load_small_cap_results(directory)
        if saved is None:
            return None
        metrics = _normalize_names(saved.metrics)
        daily = _normalize_names(saved.returns)
        nav = _normalize_names(saved.cumulative)
        drawdown = _normalize_names(saved.drawdown)
        details["ablation"] = _optional_csv(directory / "ablation_metrics.csv")
        details["risk"] = _optional_csv(directory / "risk_log.csv")
        details["rebalances"] = saved.rebalance_history.rename(columns={"持仓数量": "入选数量"})
    else:
        if not (directory / "comparison_metrics.csv").is_file():
            return None
        metrics = _optional_csv(directory / "comparison_metrics.csv").rename(columns={"实验臂": "策略"})
        daily = _optional_csv(directory / "daily_returns.csv")
        nav = _optional_csv(directory / "cumulative_returns.csv")
        drawdown = _optional_csv(directory / "drawdowns.csv")
        details["split"] = _optional_csv(directory / "split_metrics.csv")
        details["yearly"] = _optional_csv(directory / "yearly_returns.csv")
        if directory.name == "v31_panel":
            details["frozen"] = _optional_csv(directory / "frozen_list_diagnostics.csv")
        if directory.name == "v4_panel":
            details["replay"] = _optional_csv(directory.parent / "v4_followup/replay_audit/replay_audit_summary.csv")
        if directory.name == "v5_panel":
            details["replay"] = _optional_csv(directory / "replay_audit/replay_summary.csv")
            details["blend_replay"] = _optional_csv(directory / "replay_audit/replay_blend_summary.csv")

    if metrics.empty or "策略" not in metrics or metrics["策略"].isna().any():
        raise ValueError(f"{directory} 绩效表为空或缺少策略名称")
    if metrics["策略"].duplicated().any():
        raise ValueError(f"{directory} 存在重名的策略")
    for frame in (daily, nav, drawdown):
        if not frame.empty and ("Date" not in frame or frame.columns.has_duplicates):
            raise ValueError(f"{directory} 时间序列缺少 Date 或存在重名列")
    if nav.empty and not daily.empty:
        nav = (1 + daily.set_index("Date")).cumprod().reset_index()
    if drawdown.empty and not nav.empty:
        drawdown = nav.set_index("Date").apply(drawdown_from_nav, initial_peak=1.0).reset_index()
    manifest_path = directory / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig")) if manifest_path.is_file() else {}
    if not isinstance(manifest, dict):
        raise ValueError(f"{manifest_path} 应为 JSON 对象")
    return SmallCapPanelFrames(metrics, daily, nav, drawdown, manifest, details)
