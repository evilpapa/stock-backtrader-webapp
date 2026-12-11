"""Small Cap V3 小市值策略数据装配、Backtrader 回测与全市场面板回测入口。"""

from __future__ import annotations

import json
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import backtrader as bt
import numpy as np
import pandas as pd

from src.atomic_file import atomic_file_batch
from src.execution_targets import TargetPortfolio, write_targets
from src.strategy.small_cap import (
    SmallCapParams,
    SmallCapPandasData,
    SmallCapStrategy,
    compute_vol_low_score_panel,
    small_cap_v3_1_params,
    small_cap_v5_c2_params,
    small_cap_v5_v3_params,
)
from src.strategy_evaluation import drawdown_from_nav, evaluate_returns
from src.utils.backtest_common import build_return_metrics, read_result_detail, restore_metric_scores
from src.utils.commission import ChinaStockCommission
from src.utils.schemas import DataSourceParams

from .datahub_universe import DatahubUniverseClient, StockUniverseSnapshot
from .small_cap_panel import (
	DEFAULT_NIKKEI_CODE,
	DEFAULT_RAW_DATA_DIR,
	DEFAULT_SMALL_CAP_DATA_DIR,
	SmallCapV3CostConfig,
	SmallCapV3MarketData,
	SmallCapV3PanelResult,
	compute_market_risk_table,
	compute_micro_timing_signals,
	compute_micro_timing_table,
	load_small_cap_v3_market_data,
	precompute_small_cap_v3_selection,
	run_small_cap_v3_panel_backtest,
)
from src.strategy.micro_cap_timing_plus import MicroCapTimingParams

STRATEGY_NAME = "小市值策略(Small Cap V3)"
LEGACY_STRATEGY_NAMES = (STRATEGY_NAME, "小市值策略(Small3)", "小市值策略(Small2)")
DEFAULT_CODES = ["000001.SZ", "600000.SH", "600036.SH", "600016.SH", "000651.SZ"]
DEFAULT_OUTPUT_DIR = Path("examples") / "small_cap"
DEFAULT_START_DATE = "2026-05-06"
DEFAULT_V3_START_DATE = "2019-06-25"


@dataclass(frozen=True)
class SmallCapFrames:
	"""Small Cap V3 小市值策略页面展示与保存的结果表集合。"""

	metrics: pd.DataFrame
	returns: pd.DataFrame
	cumulative: pd.DataFrame
	drawdown: pd.DataFrame
	universe_snapshot: pd.DataFrame
	rebalance_history: pd.DataFrame


def build_small_cap_snapshots(
    client: DatahubUniverseClient,
    rebalance_dates: list[date | str | pd.Timestamp],
    sector_name: str = "沪深A股",
    codes: list[str] | None = None,
) -> dict[pd.Timestamp, StockUniverseSnapshot]:
    """按调仓日构建并返回股票池快照。

    ``codes`` 可限制为研究样本；传入 ``None`` 时读取完整板块股票池。调用方可将
    快照持久化以复用高成本的 Tushare 全市场元数据请求。
    """
    return {
        pd.Timestamp(day).normalize(): client.snapshot(day, sector_name, codes=codes)
        for day in rebalance_dates
    }


def prepare_small_cap_price_data(
    client: DatahubUniverseClient,
    snapshots: dict[pd.Timestamp, StockUniverseSnapshot],
    start_date: date | str | pd.Timestamp,
    end_date: date | str | pd.Timestamp,
    lookback_days: int = 100,
    index_codes: tuple[str, str] = ("000852.SH", "000300.SH"),
) -> dict[str, pd.DataFrame]:
    """读取所有快照中的候选股票及市场指数日线，保留 ``amount`` 列。"""
    codes = set(index_codes)
    for snapshot in snapshots.values():
        codes.update(snapshot.stocks["code"].dropna().astype(str))
    start = pd.Timestamp(start_date).normalize() - timedelta(days=lookback_days * 2)
    return client.daily_bars(sorted(codes), start, end_date)


def load_small_cap_inputs(
    *,
    start_date: str,
    end_date: str,
    codes: list[str] | None,
    min_cap: float,
    max_cap: float,
    listing_days: int = SmallCapStrategy.params.listing_days,
    sector_name: str = "沪深A股",
    token: str | None = None,
    timeout: float = 30.0,
    price_data: dict[str, pd.DataFrame] | None = None,
) -> tuple[StockUniverseSnapshot, dict[str, pd.DataFrame]]:
    """读取起点股票池，只为合格候选及市场指数准备含预热区间的行情。"""
    with closing(DatahubUniverseClient(token=token, timeout=timeout)) as client:
        snapshot = client.snapshot(start_date, sector_name, codes=codes)
        eligible = snapshot.eligible_codes(listing_days, min_cap, max_cap)
        if not eligible:
            raise RuntimeError("当前快照没有满足 Small Cap V3 基础条件的股票")
        snapshot = StockUniverseSnapshot(
            snapshot.as_of,
            snapshot.stocks[snapshot.stocks["code"].isin(eligible)].reset_index(drop=True),
        )
        if price_data is None:
            price_data = prepare_small_cap_price_data(client, {snapshot.as_of: snapshot}, start_date, end_date)
    return snapshot, price_data


def run_small_cap_backtest(
    price_data: dict[str, pd.DataFrame],
    snapshots: dict[pd.Timestamp, StockUniverseSnapshot],
    initial_cash: float,
    strategy_params: dict[str, Any] | None = None,
    market_factors: pd.DataFrame | None = None,
    backtest_start_date: Any | None = None,
) -> SmallCapStrategy:
    """使用已下载的行情与快照运行 Small Cap V3，返回策略实例供读取调仓记录。

    行情数据可以包含策略指标所需的预热区间；实际调仓从 ``backtest_start_date`` 开始。
    """
    if not snapshots:
        raise ValueError("Small Cap V3 回测至少需要一个股票池快照")
    cerebro = bt.Cerebro()
    for code, frame in price_data.items():
        required = {"date", "open", "high", "low", "close", "volume", "amount"}
        if not required.issubset(frame.columns):
            continue
        data_frame = frame.copy().set_index(pd.to_datetime(frame["date"]))
        cerebro.adddata(SmallCapPandasData(dataname=data_frame), name=code)
    if not cerebro.datas:
        raise ValueError("Small Cap V3 回测没有可用的含 amount 日线数据")
    cerebro.broker.setcash(initial_cash)
    cerebro.broker.addcommissioninfo(ChinaStockCommission())
    params = dict(strategy_params or {})
    params.update({
        "universe_snapshots": snapshots,
        "market_factors": market_factors,
        "backtest_start_date": backtest_start_date,
    })
    cerebro.addstrategy(SmallCapStrategy, **params)
    cerebro.addanalyzer(bt.analyzers.TimeReturn, _name="daily_returns", timeframe=bt.TimeFrame.Days)
    result = cerebro.run()[0]
    returns = pd.Series(result.analyzers.daily_returns.get_analysis(), dtype=float)
    returns.index = pd.to_datetime(returns.index)
    if backtest_start_date is not None and not returns.empty:
        returns = returns.loc[pd.Timestamp(backtest_start_date).normalize():]
    result.daily_returns = returns
    result.evaluation = evaluate_returns(returns)
    return result


def _format_rebalance_records(records: list[dict]) -> pd.DataFrame:
    """将 Small Cap V3 调仓记录格式化为展示表格。"""
    rows = []
    for item in records:
        if not isinstance(item, dict):
            continue
        selected = item.get("selected_names") or []
        row: dict[str, Any] = {
            "调仓日期": str(item.get("date", "")),
            "持仓数量": len(selected),
            "入选标的": ", ".join(str(code) for code in selected),
            "目标仓位": item.get("exposure"),
        }
        if "mode" in item:
            row["仓位模式"] = item.get("mode")
        if "take_profit_exits" in item:
            tp = item.get("take_profit_exits") or []
            row["止盈卖出数"] = len(tp) if isinstance(tp, (list, tuple, set)) else tp
        rows.append(row)
    return pd.DataFrame(rows)


def _load_rebalance_history(path: Path) -> pd.DataFrame:
    if not path.exists():
        return pd.DataFrame()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return pd.DataFrame()
    if not isinstance(raw, list) or not raw:
        return pd.DataFrame()
    return _format_rebalance_records(raw)


def load_small_cap_results(output_dir: Path = DEFAULT_OUTPUT_DIR) -> SmallCapFrames | None:
    """加载已保存的 Small Cap V3 回测结果；兼容仅有快照和调仓历史的目录。"""
    metrics_path = output_dir / "performance_metrics.csv"
    snapshot_path = output_dir / "universe_snapshot.csv"
    rebalance_path = output_dir / "rebalance_history.json"
    if not any(path.exists() for path in (metrics_path, snapshot_path, rebalance_path)):
        return None

    returns_path = output_dir / "daily_returns.csv"
    cumulative_path = output_dir / "cumulative_returns.csv"
    drawdown_path = output_dir / "drawdowns.csv"

    returns = pd.read_csv(returns_path, encoding="utf-8-sig") if returns_path.exists() else pd.DataFrame()
    metrics = pd.read_csv(metrics_path, encoding="utf-8-sig") if metrics_path.exists() else pd.DataFrame()
    if not metrics.empty and "策略" not in metrics.columns:
        metrics.insert(0, "策略", STRATEGY_NAME)
    if not metrics.empty and not returns.empty:
        metrics = restore_metric_scores(metrics, returns)

    cumulative = pd.read_csv(cumulative_path, encoding="utf-8-sig") if cumulative_path.exists() else pd.DataFrame()
    drawdown = pd.read_csv(drawdown_path, encoding="utf-8-sig") if drawdown_path.exists() else pd.DataFrame()
    universe_snapshot = read_result_detail(snapshot_path) if snapshot_path.exists() else pd.DataFrame()
    rebalance_history = _load_rebalance_history(rebalance_path)
    if metrics.empty and returns.empty and cumulative.empty and universe_snapshot.empty and rebalance_history.empty:
        raise ValueError(f"Small Cap V3 结果归档为空: {output_dir}")

    return SmallCapFrames(
        metrics=metrics,
        returns=returns,
        cumulative=cumulative,
        drawdown=drawdown,
        universe_snapshot=universe_snapshot,
        rebalance_history=rebalance_history,
    )


def run_small_cap_page_backtest(
    *,
    start_date: str = DEFAULT_START_DATE,
    end_date: str | None = None,
    initial_cash: float = 1_000_000.0,
    codes: list[str] | None = None,
    full_universe: bool = False,
    sector_name: str = "沪深A股",
    stock_num: int = 3,
    pool_num: int = 100,
    rebalance_days: int = 1,
    tranche_count: int = 5,
    min_cap: float = 5.0,
    max_cap: float = 5_000.0,
    listing_days: int = SmallCapStrategy.params.listing_days,
    avoid_months: tuple[int, ...] = (),
    panic_enabled: bool = True,
    take_profit_enabled: bool = True,
    output_dir: Path = DEFAULT_OUTPUT_DIR,
    data_source_params: DataSourceParams | None = None,
    price_data: dict[str, pd.DataFrame] | None = None,
    snapshots: dict[pd.Timestamp, StockUniverseSnapshot] | None = None,
) -> SmallCapFrames:
    """运行 Small Cap V3 小市值回测并输出可供 Streamlit 展示与复用的完整结果表。"""
    end_str = end_date or pd.Timestamp.today().strftime("%Y-%m-%d")
    if snapshots is None:
        token = (data_source_params.tushare_token if data_source_params else "").strip() or None
        timeout = float(data_source_params.tushare_timeout) if data_source_params else 30.0
        snapshot_codes = None if full_universe else (codes or list(DEFAULT_CODES))
        snapshot, price_data = load_small_cap_inputs(
            start_date=start_date,
            end_date=end_str,
            sector_name=sector_name,
            codes=snapshot_codes,
            min_cap=min_cap,
            max_cap=max_cap,
            listing_days=listing_days,
            token=token,
            timeout=timeout,
            price_data=price_data,
        )
        eligible = snapshot.stocks["code"].tolist()
        snapshots = {snapshot.as_of: snapshot}
    else:
        snapshot = next(iter(snapshots.values()))
        eligible = snapshot.eligible_codes(listing_days, min_cap, max_cap)
        if not eligible:
            eligible = snapshot.stocks["code"].dropna().astype(str).tolist()
        if price_data is None:
            raise ValueError("提供 snapshots 时需同时提供 price_data")

    strategy = run_small_cap_backtest(
        price_data,
        snapshots,
        initial_cash,
        strategy_params={
            "tranche_count": int(tranche_count),
            "stock_num": min(int(stock_num), max(len(eligible), 1)),
            "pool_num": int(pool_num),
            "min_cap": float(min_cap),
            "max_cap": float(max_cap),
            "listing_days": int(listing_days),
            "rebalance_days": int(rebalance_days),
            "market_guard": False,
            "turnover_guard": False,
            "drawdown_guard": False,
            "nikkei_guard": False,
            "panic_enabled": bool(panic_enabled),
            "take_profit_enabled": bool(take_profit_enabled),
            "avoid_months": avoid_months,
        },
        backtest_start_date=start_date,
    )

    daily_returns = strategy.daily_returns.dropna()
    nav = (1.0 + daily_returns).cumprod()
    drawdown = drawdown_from_nav(nav)

    metrics = pd.DataFrame(
        [
            {"策略": STRATEGY_NAME}
            | build_return_metrics(daily_returns)
            | {
                "合格标的数": len(eligible),
                "调仓次数": len(strategy.rebalance_history),
                "期末资产": float(strategy.broker.getvalue()),
            }
        ]
    )
    date_labels = daily_returns.index.strftime("%Y-%m-%d")
    returns_df = pd.DataFrame({"Date": date_labels, STRATEGY_NAME: daily_returns.values})
    cumulative_df = pd.DataFrame({"Date": date_labels, STRATEGY_NAME: nav.values})
    drawdown_df = pd.DataFrame({"Date": date_labels, STRATEGY_NAME: drawdown.values})
    rebalance_df = _format_rebalance_records(strategy.rebalance_history)

    with atomic_file_batch(output_dir) as batch:
        snapshot.stocks.to_csv(batch.path("universe_snapshot.csv"), index=False, encoding="utf-8-sig")
        pd.DataFrame(strategy.rebalance_history).to_json(
            batch.path("rebalance_history.json"),
            orient="records",
            force_ascii=False,
            indent=2,
        )
        drawdown_df.to_csv(batch.path("drawdowns.csv"), index=False, encoding="utf-8-sig")
        returns_df.to_csv(batch.path("daily_returns.csv"), index=False, encoding="utf-8-sig")
        cumulative_df.to_csv(batch.path("cumulative_returns.csv"), index=False, encoding="utf-8-sig")
        metrics.to_csv(batch.path("performance_metrics.csv"), index=False, encoding="utf-8-sig")

    return SmallCapFrames(
        metrics=metrics,
        returns=returns_df,
        cumulative=cumulative_df,
        drawdown=drawdown_df,
        universe_snapshot=snapshot.stocks,
        rebalance_history=rebalance_df,
    )


def _panel_metrics_row(name: str, result: SmallCapV3PanelResult) -> dict[str, Any]:
    return (
        {"策略": name}
        | build_return_metrics(result.daily_returns)
        | {
            "期末资产": result.final_equity,
            "日均双边换手": result.avg_daily_turnover,
            "恐慌触发次数": len(result.panic_trigger_dates),
            "恐慌生效交易日": result.panic_active_days,
            "止盈卖出次": result.take_profit_count,
            "累计佣金": result.total_commission,
            "累计印花税": result.total_stamp_duty,
            "累计滑点": result.total_slippage,
        }
    )


def run_small_cap_v3_full_market_backtest(
    *,
    start_date: str = DEFAULT_V3_START_DATE,
    end_date: str | None = None,
    initial_cash: float = 1_000_000.0,
    params: SmallCapParams | None = None,
    cost_config: SmallCapV3CostConfig | None = None,
    raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
    small_cap_data_dir: Path = DEFAULT_SMALL_CAP_DATA_DIR,
    nikkei_code: str = DEFAULT_NIKKEI_CODE,
    fetch_nikkei: bool = True,
    refresh_nikkei: bool = False,
    output_dir: Path | None = None,
    market_data: SmallCapV3MarketData | None = None,
    include_ablation: bool = False,
) -> tuple[SmallCapV3PanelResult, pd.DataFrame]:
    """在本地全市场面板上运行 Small Cap V3 回测，可选同时运行消融对照并原子发布产物。"""
    p = params or SmallCapParams()
    costs = cost_config or SmallCapV3CostConfig()
    data = market_data or load_small_cap_v3_market_data(
        raw_data_dir=raw_data_dir,
        small_cap_data_dir=small_cap_data_dir,
        nikkei_code=nikkei_code,
        fetch_nikkei=fetch_nikkei,
        refresh_nikkei=refresh_nikkei,
    )
    risk_table = compute_market_risk_table(data, p)
    selection_map = precompute_small_cap_v3_selection(data, p, start_date=start_date, end_date=end_date)
    main_result = run_small_cap_v3_panel_backtest(
        data,
        start_date=start_date,
        end_date=end_date,
        initial_cash=initial_cash,
        params=p,
        cost_config=costs,
        precomputed_risk=risk_table,
        precomputed_selection=selection_map,
    )

    ablation_rows = [_panel_metrics_row("V3现役(恐慌满仓)", main_result)]
    if include_ablation:
        variants = [
            ("去掉恐慌层", replace(p, panic_enabled=False)),
            ("恐慌层半仓", replace(p, panic_enabled=True, panic_pos=0.50)),
            ("去掉逐只止盈", replace(p, take_profit_enabled=False)),
            ("去掉日经闸门", replace(p, nikkei_guard=False)),
            ("去掉成交额风控", replace(p, turnover_guard=False)),
            ("去掉小盘回撤风控", replace(p, drawdown_guard=False)),
            ("去掉市场风控", replace(p, market_guard=False)),
            ("去掉月份回避", replace(p, avoid_months=())),
            ("单份日调(无五份错峰)", replace(p, tranche_count=1, max_daily_add=0.0)),
            ("无风控纯选股基线", replace(
                p,
                market_guard=False,
                turnover_guard=False,
                drawdown_guard=False,
                nikkei_guard=False,
                avoid_months=(),
                panic_enabled=False,
                take_profit_enabled=False,
            )),
        ]
        for label, variant_params in variants:
            var_res = run_small_cap_v3_panel_backtest(
                data,
                start_date=start_date,
                end_date=end_date,
                initial_cash=initial_cash,
                params=variant_params,
                cost_config=costs,
                precomputed_risk=risk_table,
                precomputed_selection=selection_map,
            )
            ablation_rows.append(_panel_metrics_row(label, var_res))

    ablation_df = pd.DataFrame(ablation_rows)

    if output_dir is not None:
        date_labels = main_result.daily_returns.index.strftime("%Y-%m-%d")
        metrics_df = pd.DataFrame([_panel_metrics_row(STRATEGY_NAME, main_result)])
        returns_df = pd.DataFrame({"Date": date_labels, STRATEGY_NAME: main_result.daily_returns.values})
        cumulative_df = pd.DataFrame({"Date": date_labels, STRATEGY_NAME: main_result.nav.values})
        drawdown_df = pd.DataFrame({"Date": date_labels, STRATEGY_NAME: main_result.drawdown.values})
        manifest = {
            "start_date": str(date_labels[0]),
            "end_date": str(date_labels[-1]),
            "trading_days": len(date_labels),
            "initial_cash": initial_cash,
            "data_sources": data.data_sources,
            "panic_trigger_dates": main_result.panic_trigger_dates,
            "panic_active_days": main_result.panic_active_days,
            "take_profit_count": main_result.take_profit_count,
            "cost_config": {
                "commission_rate": costs.commission_rate,
                "min_commission": costs.min_commission,
                "stamp_duty_rate": costs.stamp_duty_rate,
                "slippage_rate": costs.slippage_rate,
                "idle_cash_annual_rate": costs.idle_cash_annual_rate,
                "enforce_tradability": costs.enforce_tradability,
            },
        }
        with atomic_file_batch(output_dir) as batch:
            main_result.risk_log.to_csv(batch.path("risk_log.csv"), index=False, encoding="utf-8-sig")
            ablation_df.to_csv(batch.path("ablation_metrics.csv"), index=False, encoding="utf-8-sig")
            batch.path("manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            pd.DataFrame(main_result.rebalance_history).to_json(
                batch.path("rebalance_history.json"),
                orient="records",
                force_ascii=False,
                indent=2,
            )
            drawdown_df.to_csv(batch.path("drawdowns.csv"), index=False, encoding="utf-8-sig")
            returns_df.to_csv(batch.path("daily_returns.csv"), index=False, encoding="utf-8-sig")
            cumulative_df.to_csv(batch.path("cumulative_returns.csv"), index=False, encoding="utf-8-sig")
            metrics_df.to_csv(batch.path("performance_metrics.csv"), index=False, encoding="utf-8-sig")

    return main_result, ablation_df


@dataclass(frozen=True)
class SmallCapV4ArmSpec:
    """V4 微盘择时增强研究单个预登记实验臂定义。"""

    arm_id: str
    group: str
    description: str
    params: SmallCapParams
    use_bottom: bool = True
    use_top: bool = False


def build_v4_experiment_arms(base_params: SmallCapParams | None = None) -> list[SmallCapV4ArmSpec]:
    """返回预登记的 Small Cap V4 全部对照与融合实验臂（零事后调参）。"""
    p = base_params or SmallCapParams()
    return [
        SmallCapV4ArmSpec("V3_Base", "基准", "V3 现役基线（五道风控+恐慌满仓+逐只止盈）", p, use_bottom=True, use_top=False),
        SmallCapV4ArmSpec(
            "V3_NoGuard",
            "纯选股",
            "无风控无止盈纯五份选股基线",
            replace(
                p,
                market_guard=False,
                turnover_guard=False,
                drawdown_guard=False,
                nikkei_guard=False,
                avoid_months=(),
                panic_enabled=False,
                take_profit_enabled=False,
            ),
            use_bottom=True,
            use_top=False,
        ),
        # Group A: 叠加门控（V3 + micro_cap_timing_plus）
        SmallCapV4ArmSpec(
            "V4_A1_HardGate_MA15Bottom",
            "A_叠加门控",
            "V3 + 微盘择时(MA15+底部)硬门控(0%)",
            replace(p, micro_timing_enabled=True, micro_timing_off_pos=0.0),
            use_bottom=True,
            use_top=False,
        ),
        SmallCapV4ArmSpec(
            "V4_A2_HardGate_FullPlus",
            "A_叠加门控",
            "V3 + 微盘择时(MA15+底部+顶部)硬门控(0%)",
            replace(p, micro_timing_enabled=True, micro_timing_off_pos=0.0),
            use_bottom=True,
            use_top=True,
        ),
        SmallCapV4ArmSpec(
            "V4_A3_SoftGate50_MA15Bottom",
            "A_叠加门控",
            "V3 + 微盘择时(MA15+底部)软缩放(50%)",
            replace(p, micro_timing_enabled=True, micro_timing_off_pos=0.50),
            use_bottom=True,
            use_top=False,
        ),
        SmallCapV4ArmSpec(
            "V4_A4_SoftGate50_BottomBoost",
            "A_叠加门控",
            "V3 + 微盘择时软缩放(50%) + 底部联合接管/免爬坡",
            replace(
                p,
                micro_timing_enabled=True,
                micro_timing_off_pos=0.50,
                micro_bottom_panic_mode="union",
                micro_bottom_bypass_ramp=True,
            ),
            use_bottom=True,
            use_top=False,
        ),
        # Group B: 恐慌/底部抄底升级（保留 V3 五道常规风控）
        SmallCapV4ArmSpec(
            "V4_B1_MicroBottomReplacePanic",
            "B_底部替换恐慌",
            "保留 V3 五道风控，以微盘底部/危机通道替换 V3 恐慌层",
            replace(
                p,
                micro_timing_enabled=False,
                micro_bottom_panic_mode="replace",
                micro_bottom_bypass_ramp=True,
            ),
            use_bottom=True,
            use_top=False,
        ),
        SmallCapV4ArmSpec(
            "V4_B2_MicroBottomUnionPanic",
            "B_底部替换恐慌",
            "保留 V3 五道风控，微盘底部与 V3 恐慌层联合接管+免爬坡",
            replace(
                p,
                micro_timing_enabled=False,
                micro_bottom_panic_mode="union",
                micro_bottom_bypass_ramp=True,
            ),
            use_bottom=True,
            use_top=False,
        ),
        # Group C: 简化/替代 V3 风控
        SmallCapV4ArmSpec(
            "V4_C1_ReplaceGuards_KeepMonth",
            "C_替代简化",
            "保留1/4月回避+止盈，微盘(MA15+底部)替代其余四道风控与恐慌层",
            replace(
                p,
                market_guard=False,
                turnover_guard=False,
                drawdown_guard=False,
                nikkei_guard=False,
                panic_enabled=False,
                micro_timing_enabled=True,
                micro_timing_off_pos=0.0,
                micro_bottom_bypass_ramp=True,
            ),
            use_bottom=True,
            use_top=False,
        ),
        SmallCapV4ArmSpec(
            "V4_C2_PureMicroTiming_NoMonth",
            "C_替代简化",
            "移除全部五道风控(含1/4月)与恐慌层，纯微盘(MA15+底部)择时",
            replace(
                p,
                market_guard=False,
                turnover_guard=False,
                drawdown_guard=False,
                nikkei_guard=False,
                avoid_months=(),
                panic_enabled=False,
                micro_timing_enabled=True,
                micro_timing_off_pos=0.0,
                micro_bottom_bypass_ramp=True,
            ),
            use_bottom=True,
            use_top=False,
        ),
        SmallCapV4ArmSpec(
            "V4_C3_ReplaceLagGuards_Soft50",
            "C_替代简化",
            "保留月度/日经/成交额风控，以微盘软缩放(50%)+底部替代市场与滞后回撤风控",
            replace(
                p,
                market_guard=False,
                drawdown_guard=False,
                micro_timing_enabled=True,
                micro_timing_off_pos=0.50,
                micro_bottom_panic_mode="union",
                micro_bottom_bypass_ramp=True,
            ),
            use_bottom=True,
            use_top=False,
        ),
    ]


@dataclass(frozen=True)
class SmallCapV4ResearchBundle:
    """V4 预登记全市场研究输出集合。"""

    comparison: pd.DataFrame
    split_metrics: pd.DataFrame
    yearly_returns: pd.DataFrame
    daily_returns: pd.DataFrame
    cumulative_returns: pd.DataFrame
    results: dict[str, SmallCapV3PanelResult]
    micro_signals: pd.DataFrame


def _summarize_slice_row(arm_id: str, segment: str, returns: pd.Series) -> dict[str, Any]:
    clean = returns.dropna()
    metrics = build_return_metrics(clean)
    return {"实验臂": arm_id, "区间": segment, "交易日数": len(clean)} | metrics


def run_small_cap_v4_timing_research(
    *,
    start_date: str = DEFAULT_V3_START_DATE,
    end_date: str | None = None,
    split_date: str = "2024-01-01",
    initial_cash: float = 1_000_000.0,
    base_params: SmallCapParams | None = None,
    timing_params: MicroCapTimingParams | None = None,
    cost_config: SmallCapV3CostConfig | None = None,
    arms: list[SmallCapV4ArmSpec] | None = None,
    raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
    small_cap_data_dir: Path = DEFAULT_SMALL_CAP_DATA_DIR,
    nikkei_code: str = DEFAULT_NIKKEI_CODE,
    fetch_nikkei: bool = True,
    refresh_nikkei: bool = False,
    load_start: str = "2018-01-01",
    micro_size: int = 400,
    micro_min_listed_days: int = 60,
    output_dir: Path | None = None,
    market_data: SmallCapV3MarketData | None = None,
) -> SmallCapV4ResearchBundle:
    """运行 Small Cap V4 预登记实验矩阵（含全区间、Dev/OOS 切分与逐年收益）并原子落盘。"""
    p = base_params or SmallCapParams()
    tp = timing_params or MicroCapTimingParams()
    costs = cost_config or SmallCapV3CostConfig()
    spec_list = arms or build_v4_experiment_arms(p)

    data = market_data or load_small_cap_v3_market_data(
        raw_data_dir=raw_data_dir,
        small_cap_data_dir=small_cap_data_dir,
        load_start=load_start,
        nikkei_code=nikkei_code,
        fetch_nikkei=fetch_nikkei,
        refresh_nikkei=refresh_nikkei,
        include_micro_timing=True,
    )
    risk_table = compute_market_risk_table(data, p)
    selection_map = precompute_small_cap_v3_selection(data, p, start_date=start_date, end_date=end_date)
    _, micro_signals = compute_micro_timing_signals(
        data, timing_params=tp, size=micro_size, min_listed_days=micro_min_listed_days
    )
    micro_tables: dict[tuple[bool, bool], pd.DataFrame] = {}
    for spec in spec_list:
        key = (spec.use_bottom, spec.use_top)
        if key not in micro_tables:
            micro_tables[key] = compute_micro_timing_table(
                data,
                timing_params=tp,
                size=micro_size,
                min_listed_days=micro_min_listed_days,
                use_bottom=spec.use_bottom,
                use_top=spec.use_top,
                precomputed_signals=micro_signals,
            )

    split_ts = pd.Timestamp(split_date).normalize()
    results: dict[str, SmallCapV3PanelResult] = {}
    comp_rows: list[dict[str, Any]] = []
    split_rows: list[dict[str, Any]] = []
    ret_map: dict[str, pd.Series] = {}
    nav_map: dict[str, pd.Series] = {}

    for spec in spec_list:
        micro_table = micro_tables[(spec.use_bottom, spec.use_top)]
        res = run_small_cap_v3_panel_backtest(
            data,
            start_date=start_date,
            end_date=end_date,
            initial_cash=initial_cash,
            params=spec.params,
            cost_config=costs,
            precomputed_risk=risk_table,
            precomputed_micro_timing=micro_table,
            precomputed_selection=selection_map,
        )
        results[spec.arm_id] = res
        ret_map[spec.arm_id] = res.daily_returns
        nav_map[spec.arm_id] = res.nav
        avg_exp = float(res.risk_log["actual_exposure"].mean()) if not res.risk_log.empty else 0.0
        empty_days = int((res.risk_log["target_exposure"] <= 0.0).sum()) if not res.risk_log.empty else 0
        micro_boost_days = int((res.risk_log["mode"] == "micro_bottom_boost").sum()) if not res.risk_log.empty else 0
        comp_rows.append(
            {
                "实验臂": spec.arm_id,
                "分组": spec.group,
                "说明": spec.description,
            }
            | build_return_metrics(res.daily_returns)
            | {
                "期末资产": res.final_equity,
                "平均实际仓位": avg_exp,
                "空仓天数": empty_days,
                "日均双边换手": res.avg_daily_turnover,
                "抄底接管次数": len(res.panic_trigger_dates),
                "抄底接管日数": res.panic_active_days,
                "底部免爬坡日数": micro_boost_days,
                "止盈次数": res.take_profit_count,
                "总摩擦成本": res.total_commission + res.total_stamp_duty + res.total_slippage,
            }
        )
        dev_ret = res.daily_returns.loc[res.daily_returns.index < split_ts]
        oos_ret = res.daily_returns.loc[res.daily_returns.index >= split_ts]
        if len(dev_ret) >= 2:
            split_rows.append(_summarize_slice_row(spec.arm_id, f"Dev(<{split_ts.strftime('%Y-%m-%d')})", dev_ret))
        if len(oos_ret) >= 2:
            split_rows.append(_summarize_slice_row(spec.arm_id, f"OOS(>={split_ts.strftime('%Y-%m-%d')})", oos_ret))

    comparison = pd.DataFrame(comp_rows)
    split_metrics = pd.DataFrame(split_rows)
    daily_returns = pd.DataFrame(ret_map)
    cumulative_returns = pd.DataFrame(nav_map)
    yearly_returns = (
        daily_returns.groupby(daily_returns.index.year)
        .apply(lambda frame: (1.0 + frame).prod() - 1.0)
        .rename_axis("年份")
        .reset_index()
    )

    if output_dir is not None:
        date_labels = daily_returns.index.strftime("%Y-%m-%d")
        ret_export = daily_returns.copy()
        ret_export.insert(0, "Date", date_labels)
        nav_export = cumulative_returns.copy()
        nav_export.insert(0, "Date", date_labels)

        sig_window = micro_signals.loc[daily_returns.index.min() : daily_returns.index.max()]
        manifest = {
            "version": "V4",
            "start_date": str(date_labels[0]),
            "end_date": str(date_labels[-1]),
            "split_date": split_ts.strftime("%Y-%m-%d"),
            "trading_days": len(date_labels),
            "initial_cash": initial_cash,
            "micro_index_config": {"size": micro_size, "min_listed_days": micro_min_listed_days},
            "micro_signal_counts": {
                "bottom_days": int(sig_window["bottom"].sum()),
                "crisis_days": int(sig_window["crisis"].sum()),
                "top_days": int(sig_window["top"].sum()),
                "ma_on_ratio": float((sig_window["close"] > sig_window["ma"]).mean()),
                "bottom_dates": sig_window.index[sig_window["bottom"]].strftime("%Y-%m-%d").tolist(),
                "crisis_dates": sig_window.index[sig_window["crisis"]].strftime("%Y-%m-%d").tolist(),
            },
            "data_sources": data.data_sources,
            "cost_config": {
                "commission_rate": costs.commission_rate,
                "min_commission": costs.min_commission,
                "stamp_duty_rate": costs.stamp_duty_rate,
                "slippage_rate": costs.slippage_rate,
                "idle_cash_annual_rate": costs.idle_cash_annual_rate,
                "enforce_tradability": costs.enforce_tradability,
            },
            "arm_triggers": {
                arm_id: {
                    "panic_trigger_dates": res.panic_trigger_dates,
                    "panic_active_days": res.panic_active_days,
                }
                for arm_id, res in results.items()
            },
        }
        with atomic_file_batch(output_dir) as batch:
            split_metrics.to_csv(batch.path("split_metrics.csv"), index=False, encoding="utf-8-sig")
            yearly_returns.to_csv(batch.path("yearly_returns.csv"), index=False, encoding="utf-8-sig")
            ret_export.to_csv(batch.path("daily_returns.csv"), index=False, encoding="utf-8-sig")
            nav_export.to_csv(batch.path("cumulative_returns.csv"), index=False, encoding="utf-8-sig")
            batch.path("manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            comparison.to_csv(batch.path("comparison_metrics.csv"), index=False, encoding="utf-8-sig")
        execution_targets = {
            "V5_S1_ValInd_OnV3": output_dir / "replay_audit" / "targets_v5_s1.csv",
            "V5_S4_ValInd_OnC2": output_dir / "replay_audit" / "targets_v5_s4.csv",
        }
        for arm_id, target_path in execution_targets.items():
            if arm_id in results:
                export_small_cap_panel_targets(
                    results[arm_id],
                    target_path,
                    strategy_id="small_cap",
                )

    return SmallCapV4ResearchBundle(
        comparison=comparison,
        split_metrics=split_metrics,
        yearly_returns=yearly_returns,
        daily_returns=daily_returns,
        cumulative_returns=cumulative_returns,
        results=results,
        micro_signals=micro_signals,
    )


def export_small_cap_panel_targets(
    result: SmallCapV3PanelResult,
    output_path: str | Path,
    *,
    strategy_id: str = "small_cap",
    use_pre_open_weights: bool = True,
    start_date: str | None = None,
    end_date: str | None = None,
) -> pd.DataFrame:
    """将全市场面板回测的 T-1 决策目标权重导出为公共执行引擎可回放的 ``targets.csv``。

    默认导出 ``pre_open_target_weights_by_name``（剔除 T 日 14:54 盘中止盈前的严格 T-1 盘前目标），
    以满足公共交易契约 ``signal_date < trade_date`` 且零日内前视。
    """
    portfolios: list[TargetPortfolio] = []
    start_ts = pd.Timestamp(start_date).normalize() if start_date else None
    end_ts = pd.Timestamp(end_date).normalize() if end_date else None
    for item in result.rebalance_history:
        trade_day = str(item["date"])
        trade_ts = pd.Timestamp(trade_day).normalize()
        if start_ts is not None and trade_ts < start_ts:
            continue
        if end_ts is not None and trade_ts > end_ts:
            continue
        signal_day = str(item.get("signal_date", ""))
        if not signal_day:
            raise ValueError(f"调仓记录缺少 signal_date: {trade_day}")
        raw_weights = (
            item.get("pre_open_target_weights_by_name")
            if use_pre_open_weights and "pre_open_target_weights_by_name" in item
            else item.get("target_weights_by_name", {})
        )
        cleaned = {str(code): float(w) for code, w in (raw_weights or {}).items() if float(w) > 0.0}
        portfolios.append(TargetPortfolio(strategy_id, signal_day, trade_day, cleaned))
    return write_targets(portfolios, output_path)


def blend_sleeve_returns(
    returns_a: pd.Series,
    returns_b: pd.Series,
    *,
    weight_a: float = 0.50,
    rebalance_freq: str | None = None,
    rebalance_cost_rate: float = 0.0015,
) -> tuple[pd.Series, pd.Series, pd.DataFrame]:
    """在独立子账本或定期再平衡口径下合成双策略资金组合日收益与净值。

    - ``rebalance_freq=None``：完全独立子账本（初始按 ``weight_a`` / ``1-weight_a`` 分配，无跨账本划转成本）。
    - ``rebalance_freq="QE"`` 或 ``"YE"``：每季末/年末收盘后将双账本再平衡回目标比例，按双边划转金额计提
      ``rebalance_cost_rate``（模拟跨账本调仓摩擦）。
    """
    if not (0.0 <= weight_a <= 1.0):
        raise ValueError("weight_a 必须在 [0, 1] 内")
    if rebalance_freq not in (None, "ME", "QE", "YE"):
        raise ValueError(f"不支持的 rebalance_freq: {rebalance_freq}")
    aligned = pd.concat([returns_a.rename("a"), returns_b.rename("b")], axis=1).dropna()
    if aligned.empty:
        raise ValueError("双策略共同日期为空")

    dates = aligned.index
    ra = aligned["a"].to_numpy(dtype=float)
    rb = aligned["b"].to_numpy(dtype=float)

    rebal_flags = np.zeros(len(dates), dtype=bool)
    if rebalance_freq is not None:
        if rebalance_freq == "ME":
            keys = dates.to_period("M")
        elif rebalance_freq == "QE":
            keys = dates.to_period("Q")
        else:
            keys = dates.to_period("Y")
        for idx in range(len(dates) - 1):
            if keys[idx] != keys[idx + 1]:
                rebal_flags[idx] = True

    eq_a = float(weight_a)
    eq_b = 1.0 - float(weight_a)
    nav_vals = np.empty(len(dates), dtype=float)
    w_a_hist = np.empty(len(dates), dtype=float)
    w_b_hist = np.empty(len(dates), dtype=float)
    transfer_hist = np.zeros(len(dates), dtype=float)

    for idx in range(len(dates)):
        eq_a *= 1.0 + ra[idx]
        eq_b *= 1.0 + rb[idx]
        total = eq_a + eq_b
        if rebal_flags[idx] and total > 0.0:
            tgt_a = total * weight_a
            transfer = abs(tgt_a - eq_a)
            cost = 2.0 * transfer * rebalance_cost_rate
            total_after = max(0.0, total - cost)
            eq_a = total_after * weight_a
            eq_b = total_after * (1.0 - weight_a)
            total = eq_a + eq_b
            transfer_hist[idx] = transfer / (total + cost) if (total + cost) > 0.0 else 0.0
        nav_vals[idx] = total
        w_a_hist[idx] = eq_a / total if total > 0.0 else 0.0
        w_b_hist[idx] = eq_b / total if total > 0.0 else 0.0

    nav = pd.Series(nav_vals, index=dates, name="nav")
    daily_returns = nav.pct_change().fillna(nav.iloc[0] - 1.0).rename("blended_return")
    log = pd.DataFrame(
        {"weight_a": w_a_hist, "weight_b": w_b_hist, "rebalance_transfer_pct": transfer_hist},
        index=dates,
    )
    return daily_returns, nav, log


def build_v5_experiment_arms(base_params: SmallCapParams | None = None) -> list[SmallCapV4ArmSpec]:
    """返回预登记的 Small Cap V5 申万宏源质量/价值/行业上限/红利防御增强实验臂（零事后调参）。"""
    p = base_params or SmallCapParams()
    c2_base = replace(
        p,
        market_guard=False,
        turnover_guard=False,
        drawdown_guard=False,
        nikkei_guard=False,
        avoid_months=(),
        panic_enabled=False,
        micro_timing_enabled=True,
        micro_timing_off_pos=0.0,
        micro_bottom_bypass_ramp=True,
    )
    return [
        SmallCapV4ArmSpec("V3_Base", "基准", "V3 现役基线（五道风控+恐慌满仓+逐只止盈）", p, use_bottom=True, use_top=False),
        SmallCapV4ArmSpec("V4_C2_Raw", "基准", "V4 纯微盘择时基线（MA15+底部，零V3经验风控）", c2_base, use_bottom=True, use_top=False),
        # Group Q: 申万宏源质量两层反向剔除
        SmallCapV4ArmSpec(
            "V5_Q1_ProfitOnly",
            "Q_质量过滤",
            "V3 + 质量一层（严格PIT TTM归母净利润 > 0）",
            replace(p, quality_profit_filter=True),
        ),
        SmallCapV4ArmSpec(
            "V5_Q2_FullQuality",
            "Q_质量过滤",
            "V3 + 申万两层质量（净利润>0 + 剔12季ROE均值后20%/波动前20%/盈利质量后20%）",
            replace(p, quality_profit_filter=True, quality_shenwan_filter=True),
        ),
        SmallCapV4ArmSpec(
            "V5_Q3_FullQuality_NoAvoid",
            "Q_质量过滤",
            "申万两层质量并放开 1/4 月回避（验证质量剔除能否替代财报季日历规避）",
            replace(p, quality_profit_filter=True, quality_shenwan_filter=True, avoid_months=()),
        ),
        # Group V: 申万宏源价值三因子（EP + DV + 非金融地产 FCF_Yield）
        SmallCapV4ArmSpec(
            "V5_V1_ValueScore_OnV3",
            "V_价值增强",
            "V3 + 申万价值三因子百分位打分（value_w=+0.25）",
            replace(p, value_w=0.25),
        ),
        SmallCapV4ArmSpec(
            "V5_V2_Quality_ValueScore",
            "V_价值增强",
            "V3 + 申万两层质量 + 价值三因子打分（value_w=+0.25）",
            replace(p, quality_profit_filter=True, quality_shenwan_filter=True, value_w=0.25),
        ),
        SmallCapV4ArmSpec(
            "V5_V3_Quality_ValueTop50",
            "V_价值增强",
            "申万原漏斗：两层质量 -> 价值前50%过滤 -> Small Cap V3四因子选前30",
            replace(p, quality_profit_filter=True, quality_shenwan_filter=True, value_top_pct=0.50),
        ),
        # Group I: 中信一级行业 15% 上限 + 全套选股融合
        SmallCapV4ArmSpec(
            "V5_I1_IndCap15_OnV3",
            "I_行业分散",
            "V3 + 中信一级行业单份上限 15%（每份单行业 <= 4只）",
            replace(p, industry_max_pct=0.15),
        ),
        SmallCapV4ArmSpec(
            "V5_QV_IndCap15_OnV3",
            "I_行业分散",
            "V3 + 申万两层质量 + 价值打分(+0.25) + 行业15%上限",
            replace(p, quality_profit_filter=True, quality_shenwan_filter=True, value_w=0.25, industry_max_pct=0.15),
        ),
        SmallCapV4ArmSpec(
            "V5_QV_IndCap15_OnC2",
            "I_行业分散",
            "V4_C2 纯微盘择时 + 申万两层质量 + 价值打分(+0.25) + 行业15%上限",
            replace(
                c2_base,
                quality_profit_filter=True,
                quality_shenwan_filter=True,
                value_w=0.25,
                industry_max_pct=0.15,
            ),
        ),
        # Group D: 中证红利全收益 (H00922.CSI) 闲置资金动态轮动防御
        SmallCapV4ArmSpec(
            "V5_D1_V3_IdleDivAlways",
            "D_红利防御",
            "V3 + 空仓/降仓闲置资金全额切换中证红利全收益",
            replace(p, dividend_idle_mode="always"),
        ),
        SmallCapV4ArmSpec(
            "V5_D2_V3_IdleDivMA20",
            "D_红利防御",
            "V3 + 闲置资金仅在中证红利站上MA20时切换红利防御",
            replace(p, dividend_idle_mode="ma20"),
        ),
        SmallCapV4ArmSpec(
            "V5_D3_C2_IdleDivMA20",
            "D_红利防御",
            "V4_C2 + 闲置资金在中证红利站上MA20时切换红利防御",
            replace(c2_base, dividend_idle_mode="ma20"),
        ),
        SmallCapV4ArmSpec(
            "V5_D4_QV_IdleDivMA20",
            "D_红利防御",
            "V3 + 申万质量/价值/行业上限 + 红利MA20闲置资金防御",
            replace(
                p,
                quality_profit_filter=True,
                quality_shenwan_filter=True,
                value_w=0.25,
                industry_max_pct=0.15,
                dividend_idle_mode="ma20",
            ),
        ),
        # Group S: V5 最终定型方案（仅保留实证正向的申万价值打分 + 中信一级行业15%上限，剔除破坏微盘弹性的硬质量剔除）
        SmallCapV4ArmSpec(
            "V5_S1_ValInd_OnV3",
            "S_定型方案",
            "V5 旗舰单账本（V3风控 + 申万三因子价值打分+0.25 + 中信一级行业15%上限）",
            small_cap_v5_v3_params(p),
        ),
        SmallCapV4ArmSpec(
            "V5_S4_ValInd_OnC2",
            "S_定型方案",
            "V5 微盘择时子账本（V4_C2择时 + 申万三因子价值打分+0.25 + 中信一级行业15%上限）",
            small_cap_v5_c2_params(p),
        ),
    ]


def run_small_cap_v5_shenwan_research(
    *,
    start_date: str = DEFAULT_V3_START_DATE,
    end_date: str | None = None,
    split_date: str = "2024-01-01",
    initial_cash: float = 1_000_000.0,
    base_params: SmallCapParams | None = None,
    timing_params: MicroCapTimingParams | None = None,
    cost_config: SmallCapV3CostConfig | None = None,
    arms: list[SmallCapV4ArmSpec] | None = None,
    raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
    small_cap_data_dir: Path = DEFAULT_SMALL_CAP_DATA_DIR,
    nikkei_code: str = DEFAULT_NIKKEI_CODE,
    fetch_nikkei: bool = True,
    refresh_nikkei: bool = False,
    load_start: str = "2018-01-01",
    micro_size: int = 400,
    micro_min_listed_days: int = 60,
    output_dir: Path | None = None,
    market_data: SmallCapV3MarketData | None = None,
) -> SmallCapV4ResearchBundle:
    """运行 Small Cap V5 申万宏源质量/价值/行业上限/红利防御增强预登记实验矩阵并原子落盘。"""
    p = base_params or SmallCapParams()
    tp = timing_params or MicroCapTimingParams()
    costs = cost_config or SmallCapV3CostConfig()
    spec_list = arms or build_v5_experiment_arms(p)

    data = market_data or load_small_cap_v3_market_data(
        raw_data_dir=raw_data_dir,
        small_cap_data_dir=small_cap_data_dir,
        load_start=load_start,
        nikkei_code=nikkei_code,
        fetch_nikkei=fetch_nikkei,
        refresh_nikkei=refresh_nikkei,
        include_micro_timing=True,
        include_fundamentals=True,
    )
    risk_table = compute_market_risk_table(data, p)
    _, micro_signals = compute_micro_timing_signals(
        data, timing_params=tp, size=micro_size, min_listed_days=micro_min_listed_days
    )
    micro_table = compute_micro_timing_table(
        data,
        timing_params=tp,
        size=micro_size,
        min_listed_days=micro_min_listed_days,
        use_bottom=True,
        use_top=False,
        precomputed_signals=micro_signals,
    )

    # 按选股配置键缓存预计算选股结果，避免重复 RSRS 与财报筛选计算
    sel_cache: dict[tuple, dict[int, tuple[list[str], dict[str, float], float | None]]] = {}

    def _sel_key(sp: SmallCapParams) -> tuple:
        return (
            sp.pool_num,
            sp.stock_num,
            sp.quality_profit_filter,
            sp.quality_shenwan_filter,
            sp.quality_drop_pct,
            sp.value_w,
            sp.value_top_pct,
            sp.industry_max_pct,
            sp.vol_low_filter_enabled,
            sp.vol_low_keep_ratio,
            sp.vol_low_keep_num,
            sp.vol_low_vol_days,
            sp.vol_low_keep_highest,
        )

    split_ts = pd.Timestamp(split_date).normalize()
    results: dict[str, SmallCapV3PanelResult] = {}
    comp_rows: list[dict[str, Any]] = []
    split_rows: list[dict[str, Any]] = []
    ret_map: dict[str, pd.Series] = {}
    nav_map: dict[str, pd.Series] = {}

    for spec in spec_list:
        sk = _sel_key(spec.params)
        if sk not in sel_cache:
            sel_cache[sk] = precompute_small_cap_v3_selection(
                data, spec.params, start_date=start_date, end_date=end_date
            )
        res = run_small_cap_v3_panel_backtest(
            data,
            start_date=start_date,
            end_date=end_date,
            initial_cash=initial_cash,
            params=spec.params,
            cost_config=costs,
            precomputed_risk=risk_table,
            precomputed_micro_timing=micro_table,
            precomputed_selection=sel_cache[sk],
        )
        results[spec.arm_id] = res
        ret_map[spec.arm_id] = res.daily_returns
        nav_map[spec.arm_id] = res.nav
        avg_exp = float(res.risk_log["actual_exposure"].mean()) if not res.risk_log.empty else 0.0
        div_exp = float(res.risk_log["dividend_exposure"].mean()) if "dividend_exposure" in res.risk_log else 0.0
        empty_days = int((res.risk_log["target_exposure"] <= 0.0).sum()) if not res.risk_log.empty else 0
        comp_rows.append(
            {
                "实验臂": spec.arm_id,
                "分组": spec.group,
                "说明": spec.description,
            }
            | build_return_metrics(res.daily_returns)
            | {
                "期末资产": res.final_equity,
                "小市值均仓": avg_exp,
                "红利均仓": div_exp,
                "空仓天数": empty_days,
                "日均双边换手": res.avg_daily_turnover,
                "止盈次数": res.take_profit_count,
                "总摩擦成本": res.total_commission + res.total_stamp_duty + res.total_slippage,
            }
        )
        dev_ret = res.daily_returns.loc[res.daily_returns.index < split_ts]
        oos_ret = res.daily_returns.loc[res.daily_returns.index >= split_ts]
        if len(dev_ret) >= 2:
            split_rows.append(_summarize_slice_row(spec.arm_id, f"Dev(<{split_ts.strftime('%Y-%m-%d')})", dev_ret))
        if len(oos_ret) >= 2:
            split_rows.append(_summarize_slice_row(spec.arm_id, f"OOS(>={split_ts.strftime('%Y-%m-%d')})", oos_ret))

    # 附加静态季度再平衡杠铃与双账本组合对照（与申万第三节及 V4 双账本同口径对比）
    if "V3_Base" in ret_map and "V4_C2_Raw" in ret_map:
        div_close = data.fundamentals.dividend_index.reindex(ret_map["V3_Base"].index).ffill()
        div_ret = div_close.pct_change().fillna(0.0)
        barbell_specs = [
            ("V4_Blend50_QE(V3+C2)", ret_map["V3_Base"], ret_map["V4_C2_Raw"], 0.50),
            ("V5_Barbell75_25_QE(V3+Div)", ret_map["V3_Base"], div_ret, 0.75),
        ]
        if "V5_S1_ValInd_OnV3" in ret_map and "V5_S4_ValInd_OnC2" in ret_map:
            barbell_specs.append(
                ("V5_Blend50_QE(S1+S4)", ret_map["V5_S1_ValInd_OnV3"], ret_map["V5_S4_ValInd_OnC2"], 0.50)
            )
            barbell_specs.append(
                ("V5_Barbell75_25_QE(S1+Div)", ret_map["V5_S1_ValInd_OnV3"], div_ret, 0.75)
            )
        if "V5_D2_V3_IdleDivMA20" in ret_map and "V5_D3_C2_IdleDivMA20" in ret_map:
            barbell_specs.append(
                ("V5_Blend50_QE(D2+D3)", ret_map["V5_D2_V3_IdleDivMA20"], ret_map["V5_D3_C2_IdleDivMA20"], 0.50)
            )
        if "V5_QV_IndCap15_OnV3" in ret_map and "V5_QV_IndCap15_OnC2" in ret_map:
            barbell_specs.append(
                ("V5_Barbell75_25_QE(QV+Div)", ret_map["V5_QV_IndCap15_OnV3"], div_ret, 0.75)
            )
            barbell_specs.append(
                ("V5_Blend50_QE(QV_V3+QV_C2)", ret_map["V5_QV_IndCap15_OnV3"], ret_map["V5_QV_IndCap15_OnC2"], 0.50)
            )
        for blabel, ra, rb, wa in barbell_specs:
            bret, bnav, _ = blend_sleeve_returns(ra, rb, weight_a=wa, rebalance_freq="QE", rebalance_cost_rate=0.0015)
            ret_map[blabel] = bret
            nav_map[blabel] = bnav
            comp_rows.append(
                {"实验臂": blabel, "分组": "P_杠铃组合", "说明": f"季调组合({int(wa*100)}/{int((1-wa)*100)})"}
                | build_return_metrics(bret)
                | {
                    "期末资产": float(initial_cash * bnav.iloc[-1]),
                    "小市值均仓": float("nan"),
                    "红利均仓": float("nan"),
                    "空仓天数": 0,
                    "日均双边换手": float("nan"),
                    "止盈次数": 0,
                    "总摩擦成本": float("nan"),
                }
            )
            dev_b = bret.loc[bret.index < split_ts]
            oos_b = bret.loc[bret.index >= split_ts]
            if len(dev_b) >= 2:
                split_rows.append(_summarize_slice_row(blabel, f"Dev(<{split_ts.strftime('%Y-%m-%d')})", dev_b))
            if len(oos_b) >= 2:
                split_rows.append(_summarize_slice_row(blabel, f"OOS(>={split_ts.strftime('%Y-%m-%d')})", oos_b))

    comparison = pd.DataFrame(comp_rows)
    split_metrics = pd.DataFrame(split_rows)
    daily_returns = pd.DataFrame(ret_map)
    cumulative_returns = pd.DataFrame(nav_map)
    yearly_returns = (
        daily_returns.groupby(daily_returns.index.year)
        .apply(lambda frame: (1.0 + frame).prod() - 1.0)
        .rename_axis("年份")
        .reset_index()
    )

    if output_dir is not None:
        date_labels = daily_returns.index.strftime("%Y-%m-%d")
        ret_export = daily_returns.copy()
        ret_export.insert(0, "Date", date_labels)
        nav_export = cumulative_returns.copy()
        nav_export.insert(0, "Date", date_labels)
        manifest = {
            "version": "V5",
            "report_ref": "docs/strategies/small_cap/20261202-申万宏源-如何降低微盘股组合的波动与回撤.pdf",
            "start_date": str(date_labels[0]),
            "end_date": str(date_labels[-1]),
            "split_date": split_ts.strftime("%Y-%m-%d"),
            "trading_days": len(date_labels),
            "initial_cash": initial_cash,
            "data_sources": data.data_sources,
            "cost_config": {
                "commission_rate": costs.commission_rate,
                "min_commission": costs.min_commission,
                "stamp_duty_rate": costs.stamp_duty_rate,
                "slippage_rate": costs.slippage_rate,
                "idle_cash_annual_rate": costs.idle_cash_annual_rate,
                "enforce_tradability": costs.enforce_tradability,
            },
        }
        with atomic_file_batch(output_dir) as batch:
            split_metrics.to_csv(batch.path("split_metrics.csv"), index=False, encoding="utf-8-sig")
            yearly_returns.to_csv(batch.path("yearly_returns.csv"), index=False, encoding="utf-8-sig")
            ret_export.to_csv(batch.path("daily_returns.csv"), index=False, encoding="utf-8-sig")
            nav_export.to_csv(batch.path("cumulative_returns.csv"), index=False, encoding="utf-8-sig")
            batch.path("manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            comparison.to_csv(batch.path("comparison_metrics.csv"), index=False, encoding="utf-8-sig")

    return SmallCapV4ResearchBundle(
        comparison=comparison,
        split_metrics=split_metrics,
        yearly_returns=yearly_returns,
        daily_returns=daily_returns,
        cumulative_returns=cumulative_returns,
        results=results,
        micro_signals=micro_signals,
    )


def build_v31_comparison_arms(base_params: SmallCapParams | None = None) -> list[SmallCapV4ArmSpec]:
    """返回 V3.1 放量低位二阶段筛选（30->24）横跨 V3 / V4 / V5 的预登记对照实验臂。"""
    p = base_params or SmallCapParams()
    p_v31 = small_cap_v3_1_params(p)
    p_noguard = replace(
        p,
        market_guard=False,
        turnover_guard=False,
        drawdown_guard=False,
        nikkei_guard=False,
        avoid_months=(),
        panic_enabled=False,
        take_profit_enabled=False,
    )
    v4_c2 = replace(
        p,
        market_guard=False,
        turnover_guard=False,
        drawdown_guard=False,
        nikkei_guard=False,
        avoid_months=(),
        panic_enabled=False,
        micro_timing_enabled=True,
        micro_timing_off_pos=0.0,
        micro_bottom_bypass_ramp=True,
    )
    v4_b2 = replace(
        p,
        micro_timing_enabled=False,
        micro_bottom_panic_mode="union",
        micro_bottom_bypass_ramp=True,
    )
    v5_s1 = small_cap_v5_v3_params(p)
    v5_s4 = small_cap_v5_c2_params(p)

    return [
        # Group 1: V3 基线 vs V3.1 及集中度/方向证伪对照
        SmallCapV4ArmSpec("V3_Base", "V3对照", "V3 现役基线（30只/份）", p),
        SmallCapV4ArmSpec("V31_VolLow24", "V3对照", "V3.1 放量低位二筛（30只留分数最高24只）", p_v31),
        SmallCapV4ArmSpec(
            "V3_Top24_NoVolLow",
            "V3对照",
            "纯集中度对照（直接按原四因子取前24只，无放量低位筛）",
            replace(p, stock_num=24),
        ),
        SmallCapV4ArmSpec(
            "V31_Reverse24_Falsify",
            "V3对照",
            "反向证伪对照（30只留放量低位分数最低24只，剔最高6只）",
            replace(p_v31, vol_low_keep_highest=False),
        ),
        SmallCapV4ArmSpec("V3_NoGuard", "纯选股对照", "V3 无风控无止盈纯五份选股（30只）", p_noguard),
        SmallCapV4ArmSpec(
            "V31_NoGuard",
            "纯选股对照",
            "V3.1 无风控无止盈纯五份选股（30->24 放量低位）",
            small_cap_v3_1_params(p_noguard),
        ),
        # Group 2: V4 微盘择时接入 V3.1
        SmallCapV4ArmSpec("V4_C2_Base", "V4对照", "V4_C2 纯微盘择时（MA15+底部，30只）", v4_c2),
        SmallCapV4ArmSpec("V4_C2_V31", "V4对照", "V4_C2 接入 V3.1 放量低位二筛（24只）", small_cap_v3_1_params(v4_c2)),
        SmallCapV4ArmSpec("V4_B2_Base", "V4对照", "V4_B2 底部联合恐慌（30只）", v4_b2),
        SmallCapV4ArmSpec("V4_B2_V31", "V4对照", "V4_B2 接入 V3.1 放量低位二筛（24只）", small_cap_v3_1_params(v4_b2)),
        # Group 3: V5 申万价值+行业15%上限 接入 V3.1
        SmallCapV4ArmSpec("V5_S1_Base", "V5对照", "V5_S1 旗舰单账本（价值+0.25+行业15%，30只）", v5_s1),
        SmallCapV4ArmSpec("V5_S1_V31", "V5对照", "V5_S1 接入 V3.1 放量低位二筛（30->24只）", small_cap_v3_1_params(v5_s1)),
        SmallCapV4ArmSpec(
            "V5_S1_Top24_NoVolLow",
            "V5对照",
            "V5_S1 纯集中度对照（直接取前24只，无放量低位筛）",
            replace(v5_s1, stock_num=24),
        ),
        SmallCapV4ArmSpec("V5_S4_Base", "V5对照", "V5_S4 微盘择时子账本（30只）", v5_s4),
        SmallCapV4ArmSpec("V5_S4_V31", "V5对照", "V5_S4 接入 V3.1 放量低位二筛（30->24只）", small_cap_v3_1_params(v5_s4)),
    ]


def analyze_vol_low_frozen_list(
    data: SmallCapV3MarketData,
    selection_30: dict[int, tuple[list[str], dict[str, float], float | None]],
    *,
    label: str,
    keep_n: int = 24,
    vol_days: int = 20,
    split_date: str = "2024-01-01",
) -> pd.DataFrame:
    """在冻结的一阶段 30 只名单上验证放量低位分组（保留前24 vs 剔除后6）的次日与5日收益差。"""
    dates = data.close.index
    col_to_idx = {str(code): idx for idx, code in enumerate(data.close.columns)}
    vol_low_arr = compute_vol_low_score_panel(
        data.amount,
        data.high,
        data.low,
        data.close,
        pre_close=data.pre_close,
        pct_chg=data.pct_chg,
        vol_days=vol_days,
    ).to_numpy(dtype=float)
    ret1_arr = (data.pct_chg / 100.0).to_numpy(dtype=float)
    # 5日连续复权累计收益（t .. t+4），对应五份错峰单份5日持仓期
    adj_close = (1.0 + data.pct_chg.fillna(0.0) / 100.0).cumprod().where(data.close.notna())
    ret5_arr = (adj_close.shift(-4).div(adj_close.shift(1)) - 1.0).to_numpy(dtype=float)

    rows: list[dict[str, Any]] = []
    for pos_i in sorted(selection_30.keys()):
        if pos_i <= 0 or pos_i >= len(dates):
            continue
        prev_i = pos_i - 1
        selected, _, _ = selection_30[pos_i]
        if len(selected) <= keep_n:
            continue
        scored_items: list[tuple[float, int, int]] = []
        for rank_idx, code in enumerate(selected):
            s_idx = col_to_idx.get(code)
            if s_idx is None:
                continue
            val = float(vol_low_arr[prev_i, s_idx])
            sort_val = val if np.isfinite(val) else -1e18
            scored_items.append((sort_val, -rank_idx, s_idx))
        if len(scored_items) <= keep_n:
            continue
        scored_items.sort(key=lambda item: (item[0], item[1]), reverse=True)
        kept_idx = [item[2] for item in scored_items[:keep_n]]
        drop_idx = [item[2] for item in scored_items[keep_n:]]

        r1_kept = ret1_arr[pos_i, kept_idx]
        r1_drop = ret1_arr[pos_i, drop_idx]
        r1_k = float(np.nanmean(r1_kept)) if np.isfinite(r1_kept).any() else float("nan")
        r1_d = float(np.nanmean(r1_drop)) if np.isfinite(r1_drop).any() else float("nan")

        r5_kept = ret5_arr[pos_i, kept_idx]
        r5_drop = ret5_arr[pos_i, drop_idx]
        r5_k = float(np.nanmean(r5_kept)) if np.isfinite(r5_kept).any() else float("nan")
        r5_d = float(np.nanmean(r5_drop)) if np.isfinite(r5_drop).any() else float("nan")

        if np.isfinite(r1_k) and np.isfinite(r1_d):
            rows.append(
                {
                    "date": dates[pos_i],
                    "spread_1d_bps": (r1_k - r1_d) * 1e4,
                    "spread_5d_bps": (r5_k - r5_d) * 1e4 if np.isfinite(r5_k) and np.isfinite(r5_d) else float("nan"),
                    "kept_1d_bps": r1_k * 1e4,
                    "drop_1d_bps": r1_d * 1e4,
                }
            )
    if not rows:
        return pd.DataFrame()
    df = pd.DataFrame(rows).set_index("date")
    split_ts = pd.Timestamp(split_date).normalize()
    slices = [
        ("Full", df),
        (f"Dev(<{split_ts.strftime('%Y-%m-%d')})", df.loc[df.index < split_ts]),
        (f"OOS(>={split_ts.strftime('%Y-%m-%d')})", df.loc[df.index >= split_ts]),
    ]
    out_rows: list[dict[str, Any]] = []
    for seg_name, sub in slices:
        if sub.empty:
            continue
        s1 = sub["spread_1d_bps"].dropna()
        s5 = sub["spread_5d_bps"].dropna()
        t1 = float(s1.mean() / (s1.std(ddof=1) / np.sqrt(len(s1)))) if len(s1) > 1 and s1.std(ddof=1) > 0 else float("nan")
        t5 = float(s5.mean() / (s5.std(ddof=1) / np.sqrt(len(s5)))) if len(s5) > 1 and s5.std(ddof=1) > 0 else float("nan")
        out_rows.append(
            {
                "名单来源": label,
                "区间": seg_name,
                "有效日数": len(s1),
                "次日收益差_bps": float(s1.mean()),
                "次日胜率": float((s1 > 0.0).mean()),
                "次日t统计": t1,
                "5日收益差_bps": float(s5.mean()) if not s5.empty else float("nan"),
                "5日胜率": float((s5 > 0.0).mean()) if not s5.empty else float("nan"),
                "5日t统计": t5,
            }
        )
    return pd.DataFrame(out_rows)


def run_small_cap_v3_1_vol_low_research(
    *,
    start_date: str = DEFAULT_V3_START_DATE,
    end_date: str | None = None,
    split_date: str = "2024-01-01",
    initial_cash: float = 1_000_000.0,
    base_params: SmallCapParams | None = None,
    timing_params: MicroCapTimingParams | None = None,
    cost_config: SmallCapV3CostConfig | None = None,
    arms: list[SmallCapV4ArmSpec] | None = None,
    raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
    small_cap_data_dir: Path = DEFAULT_SMALL_CAP_DATA_DIR,
    nikkei_code: str = DEFAULT_NIKKEI_CODE,
    fetch_nikkei: bool = True,
    refresh_nikkei: bool = False,
    load_start: str = "2018-01-01",
    micro_size: int = 400,
    micro_min_listed_days: int = 60,
    output_dir: Path | None = None,
    market_data: SmallCapV3MarketData | None = None,
) -> tuple[SmallCapV4ResearchBundle, pd.DataFrame]:
    """运行 V3.1 放量低位二筛横跨 V3 / V4 / V5 的全市场对比研究与冻结名单验证。"""
    p = base_params or SmallCapParams()
    tp = timing_params or MicroCapTimingParams()
    costs = cost_config or SmallCapV3CostConfig()
    spec_list = arms or build_v31_comparison_arms(p)

    data = market_data or load_small_cap_v3_market_data(
        raw_data_dir=raw_data_dir,
        small_cap_data_dir=small_cap_data_dir,
        load_start=load_start,
        nikkei_code=nikkei_code,
        fetch_nikkei=fetch_nikkei,
        refresh_nikkei=refresh_nikkei,
        include_micro_timing=True,
        include_fundamentals=True,
    )
    risk_table = compute_market_risk_table(data, p)
    _, micro_signals = compute_micro_timing_signals(
        data, timing_params=tp, size=micro_size, min_listed_days=micro_min_listed_days
    )
    micro_table = compute_micro_timing_table(
        data,
        timing_params=tp,
        size=micro_size,
        min_listed_days=micro_min_listed_days,
        use_bottom=True,
        use_top=False,
        precomputed_signals=micro_signals,
    )

    sel_cache: dict[tuple, dict[int, tuple[list[str], dict[str, float], float | None]]] = {}

    def _sel_key(sp: SmallCapParams) -> tuple:
        return (
            sp.pool_num,
            sp.stock_num,
            sp.quality_profit_filter,
            sp.quality_shenwan_filter,
            sp.quality_drop_pct,
            sp.value_w,
            sp.value_top_pct,
            sp.industry_max_pct,
            sp.vol_low_filter_enabled,
            sp.vol_low_keep_ratio,
            sp.vol_low_keep_num,
            sp.vol_low_vol_days,
            sp.vol_low_keep_highest,
        )

    split_ts = pd.Timestamp(split_date).normalize()
    results: dict[str, SmallCapV3PanelResult] = {}
    comp_rows: list[dict[str, Any]] = []
    split_rows: list[dict[str, Any]] = []
    ret_map: dict[str, pd.Series] = {}
    nav_map: dict[str, pd.Series] = {}

    for spec in spec_list:
        sk = _sel_key(spec.params)
        if sk not in sel_cache:
            sel_cache[sk] = precompute_small_cap_v3_selection(
                data, spec.params, start_date=start_date, end_date=end_date
            )
        res = run_small_cap_v3_panel_backtest(
            data,
            start_date=start_date,
            end_date=end_date,
            initial_cash=initial_cash,
            params=spec.params,
            cost_config=costs,
            precomputed_risk=risk_table,
            precomputed_micro_timing=micro_table,
            precomputed_selection=sel_cache[sk],
        )
        results[spec.arm_id] = res
        ret_map[spec.arm_id] = res.daily_returns
        nav_map[spec.arm_id] = res.nav
        avg_exp = float(res.risk_log["actual_exposure"].mean()) if not res.risk_log.empty else 0.0
        avg_hold = float(res.risk_log["holdings"].mean()) if not res.risk_log.empty else 0.0
        comp_rows.append(
            {
                "实验臂": spec.arm_id,
                "分组": spec.group,
                "说明": spec.description,
            }
            | build_return_metrics(res.daily_returns)
            | {
                "期末资产": res.final_equity,
                "日均持股数": avg_hold,
                "平均实际仓位": avg_exp,
                "日均双边换手": res.avg_daily_turnover,
                "止盈次数": res.take_profit_count,
                "总摩擦成本": res.total_commission + res.total_stamp_duty + res.total_slippage,
            }
        )
        dev_ret = res.daily_returns.loc[res.daily_returns.index < split_ts]
        oos_ret = res.daily_returns.loc[res.daily_returns.index >= split_ts]
        if len(dev_ret) >= 2:
            split_rows.append(_summarize_slice_row(spec.arm_id, f"Dev(<{split_ts.strftime('%Y-%m-%d')})", dev_ret))
        if len(oos_ret) >= 2:
            split_rows.append(_summarize_slice_row(spec.arm_id, f"OOS(>={split_ts.strftime('%Y-%m-%d')})", oos_ret))

    # 附加双账本季调组合对照：V4_Blend50 vs V4_Blend50_V31、V5_Blend50 vs V5_Blend50_V31
    blend_pairs = [
        ("V4_Blend50_QE(V3+C2)", "V3_Base", "V4_C2_Base"),
        ("V4_Blend50_QE_V31(V31+C2_V31)", "V31_VolLow24", "V4_C2_V31"),
        ("V5_Blend50_QE(S1+S4)", "V5_S1_Base", "V5_S4_Base"),
        ("V5_Blend50_QE_V31(S1_V31+S4_V31)", "V5_S1_V31", "V5_S4_V31"),
    ]
    for blabel, key_a, key_b in blend_pairs:
        if key_a not in ret_map or key_b not in ret_map:
            continue
        bret, bnav, _ = blend_sleeve_returns(
            ret_map[key_a], ret_map[key_b], weight_a=0.50, rebalance_freq="QE", rebalance_cost_rate=0.0015
        )
        ret_map[blabel] = bret
        nav_map[blabel] = bnav
        comp_rows.append(
            {"实验臂": blabel, "分组": "双账本组合", "说明": f"50/50 季调组合({key_a}+{key_b})"}
            | build_return_metrics(bret)
            | {
                "期末资产": float(initial_cash * bnav.iloc[-1]),
                "日均持股数": float("nan"),
                "平均实际仓位": float("nan"),
                "日均双边换手": float("nan"),
                "止盈次数": 0,
                "总摩擦成本": float("nan"),
            }
        )
        dev_b = bret.loc[bret.index < split_ts]
        oos_b = bret.loc[bret.index >= split_ts]
        if len(dev_b) >= 2:
            split_rows.append(_summarize_slice_row(blabel, f"Dev(<{split_ts.strftime('%Y-%m-%d')})", dev_b))
        if len(oos_b) >= 2:
            split_rows.append(_summarize_slice_row(blabel, f"OOS(>={split_ts.strftime('%Y-%m-%d')})", oos_b))

    # 冻结名单直接验证（V3 30只名单 & V5 30只名单）
    diag_frames: list[pd.DataFrame] = []
    v3_key = _sel_key(p)
    if v3_key in sel_cache:
        diag_frames.append(
            analyze_vol_low_frozen_list(data, sel_cache[v3_key], label="V3_Frozen30", split_date=split_date)
        )
    v5_key = _sel_key(small_cap_v5_v3_params(p))
    if v5_key in sel_cache:
        diag_frames.append(
            analyze_vol_low_frozen_list(data, sel_cache[v5_key], label="V5_Frozen30", split_date=split_date)
        )
    frozen_diag = pd.concat(diag_frames, ignore_index=True) if diag_frames else pd.DataFrame()

    comparison = pd.DataFrame(comp_rows)
    split_metrics = pd.DataFrame(split_rows)
    daily_returns = pd.DataFrame(ret_map)
    cumulative_returns = pd.DataFrame(nav_map)
    yearly_returns = (
        daily_returns.groupby(daily_returns.index.year)
        .apply(lambda frame: (1.0 + frame).prod() - 1.0)
        .rename_axis("年份")
        .reset_index()
    )

    if output_dir is not None:
        date_labels = daily_returns.index.strftime("%Y-%m-%d")
        ret_export = daily_returns.copy()
        ret_export.insert(0, "Date", date_labels)
        nav_export = cumulative_returns.copy()
        nav_export.insert(0, "Date", date_labels)
        manifest = {
            "version": "V3.1",
            "start_date": str(date_labels[0]),
            "end_date": str(date_labels[-1]),
            "split_date": split_ts.strftime("%Y-%m-%d"),
            "trading_days": len(date_labels),
            "initial_cash": initial_cash,
            "data_sources": data.data_sources,
            "cost_config": {
                "commission_rate": costs.commission_rate,
                "min_commission": costs.min_commission,
                "stamp_duty_rate": costs.stamp_duty_rate,
                "slippage_rate": costs.slippage_rate,
                "idle_cash_annual_rate": costs.idle_cash_annual_rate,
                "enforce_tradability": costs.enforce_tradability,
            },
        }
        with atomic_file_batch(output_dir) as batch:
            split_metrics.to_csv(batch.path("split_metrics.csv"), index=False, encoding="utf-8-sig")
            yearly_returns.to_csv(batch.path("yearly_returns.csv"), index=False, encoding="utf-8-sig")
            frozen_diag.to_csv(batch.path("frozen_list_diagnostics.csv"), index=False, encoding="utf-8-sig")
            ret_export.to_csv(batch.path("daily_returns.csv"), index=False, encoding="utf-8-sig")
            nav_export.to_csv(batch.path("cumulative_returns.csv"), index=False, encoding="utf-8-sig")
            batch.path("manifest.json").write_text(
                json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8"
            )
            comparison.to_csv(batch.path("comparison_metrics.csv"), index=False, encoding="utf-8-sig")

    bundle = SmallCapV4ResearchBundle(
        comparison=comparison,
        split_metrics=split_metrics,
        yearly_returns=yearly_returns,
        daily_returns=daily_returns,
        cumulative_returns=cumulative_returns,
        results=results,
        micro_signals=micro_signals,
    )
    return bundle, frozen_diag
