"""Small Cap V51 集合竞价与 09:30 连续竞价的同目标执行回测。"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import time
from pathlib import Path
from typing import Any

import duckdb
import numpy as np
import pandas as pd

from src.atomic_file import atomic_file_batch
from src.datahub.auction_tick_repository import AuctionTickRepository
from src.datahub.models import DataKind, DataRequest
from src.execution_targets import validate_targets
from src.trading.replay import run_replay
from src.utils.backtest_common import build_return_metrics
from src.utils.small_cap_backtest import blend_sleeve_returns

DEFAULT_MINUTE_DIR = Path("data") / "tick_1m_parquet"
DEFAULT_AUCTION_DIR = Path("data") / "tick_auction_parquet"
AUCTION_EXECUTION = "opening_auction"
CONTINUOUS_0930_EXECUTION = "continuous_0930_first_minute_vwap"


@dataclass(frozen=True)
class SmallCapV5ExecutionTimingBundle:
	"""V5 竞价与 09:30 执行对照的统一结果。"""

	comparison: pd.DataFrame
	execution_delta: pd.DataFrame
	daily_returns: pd.DataFrame
	cumulative_returns: pd.DataFrame
	execution_price_audit: pd.DataFrame
	replay_metrics: dict[str, dict[str, dict[str, Any]]]


def _load_targets(path: str | Path, start_date: str, end_date: str) -> pd.DataFrame:
	targets = validate_targets(pd.read_csv(path, dtype={"symbol": str}))
	targets["trade_date"] = pd.to_datetime(targets["trade_date"], errors="raise").dt.strftime("%Y-%m-%d")
	selected = targets.loc[targets["trade_date"].between(start_date, end_date)].copy()
	if selected.empty:
		raise ValueError(f"执行区间 [{start_date}, {end_date}] 内没有目标: {path}")
	return selected


def _execution_price_table(frame: pd.DataFrame) -> pd.DataFrame:
	required = {"trade_date", "symbol", "price"}
	if not required.issubset(frame.columns):
		raise ValueError(f"执行价格缺少字段: {sorted(required.difference(frame.columns))}")
	result = frame.loc[:, ["trade_date", "symbol", "price"]].copy()
	result["trade_date"] = pd.to_datetime(result["trade_date"], errors="raise").dt.strftime("%Y-%m-%d")
	result["symbol"] = result["symbol"].astype(str)
	result["price"] = pd.to_numeric(result["price"], errors="raise")
	result = result.loc[
		result["symbol"].ne("")
		& result["price"].map(lambda value: np.isfinite(value) and value > 0)
	].drop_duplicates(["trade_date", "symbol"], keep="last")
	return result.sort_values(["trade_date", "symbol"]).reset_index(drop=True)


def load_auction_execution_prices(
	targets: pd.DataFrame,
	*,
	auction_dir: str | Path = DEFAULT_AUCTION_DIR,
	storage: str = "parquet",
) -> tuple[pd.DataFrame, pd.DataFrame]:
	"""读取 09:25 最终集合竞价撮合价。

	只接受竞价快照中已生成 ``open`` 的记录，并以每只股票当日最后一个
	有限撮合价作为成交价。原始数据缺失或未完成撮合时不会回填日线开盘价。
	"""

	repository = AuctionTickRepository(auction_dir, storage=storage)
	prices: list[dict[str, Any]] = []
	audit: list[dict[str, Any]] = []
	for trade_date, group in targets.groupby("trade_date", sort=True):
		symbols = tuple(sorted(group.loc[group["symbol"].ne(""), "symbol"].astype(str).unique()))
		if not symbols:
			audit.append(
				{
					"trade_date": trade_date,
					"requested_symbols": 0,
					"matched_symbols": 0,
					"coverage": 1.0,
					"source": "no_targets",
					"data_version": "",
				}
			)
			continue
		result = repository.query(
			DataKind.TICK,
			DataRequest(
				symbols=symbols,
				start=trade_date,
				end=trade_date,
				frequency="tick",
				adjust="none",
			),
		)
		matched = (
			result.data.loc[result.data["open"].gt(0), ["security_id", "md_time", "open"]]
			.sort_values(["security_id", "md_time"])
			.drop_duplicates("security_id", keep="last")
			if result is not None and not result.data.empty
			else pd.DataFrame(columns=["security_id", "md_time", "open"])
		)
		for row in matched.itertuples(index=False):
			prices.append({"trade_date": trade_date, "symbol": row.security_id, "price": float(row.open)})
		audit.append(
			{
				"trade_date": trade_date,
				"requested_symbols": len(symbols),
				"matched_symbols": len(matched),
				"coverage": len(matched) / len(symbols) if symbols else 1.0,
				"source": result.source if result is not None else "missing",
				"data_version": result.metadata.get("data_version") if result is not None else "",
			}
		)
	return _execution_price_table(pd.DataFrame(prices)), pd.DataFrame(audit)


def _first_minute_files(minute_dir: Path, year: int) -> list[Path]:
	annual = minute_dir / f"year={year}" / f"{year}.parquet"
	if annual.is_file():
		return [annual]
	return sorted((minute_dir / f"year={year}").glob("month=*/day=*/*.parquet"))


def load_0930_execution_prices(
	targets: pd.DataFrame,
	*,
	minute_dir: str | Path = DEFAULT_MINUTE_DIR,
) -> tuple[pd.DataFrame, pd.DataFrame]:
	"""读取 09:30–09:31 第一根分钟线成交均价。

	成交均价按 ``amount / vol`` 计算并按 A 股最小价格变动四舍五入到分。该值用于
	模拟 09:30 开盘后才开始提交的可成交委托，不把当日开盘价当作连续竞价成交价。
	"""

	root = Path(minute_dir)
	symbols = sorted(targets.loc[targets["symbol"].ne(""), "symbol"].astype(str).unique())
	selected_dates = pd.to_datetime(targets["trade_date"]).dt.normalize()
	requested_pairs = targets.loc[targets["symbol"].ne(""), ["trade_date", "symbol"]].drop_duplicates()
	requested_by_date = requested_pairs.groupby("trade_date")["symbol"].nunique()
	rows: list[pd.DataFrame] = []
	audit: list[dict[str, Any]] = []
	with duckdb.connect() as connection:
		for year in sorted(selected_dates.dt.year.unique()):
			year_dates = selected_dates.loc[selected_dates.dt.year.eq(year)]
			files = _first_minute_files(root, int(year))
			if not files:
				for trade_date in year_dates.dt.strftime("%Y-%m-%d").unique():
					requested = int(requested_by_date.get(trade_date, 0))
					audit.append(
						{
							"trade_date": trade_date,
							"requested_symbols": requested,
							"matched_symbols": 0,
							"coverage": 0.0 if requested else 1.0,
							"source": "missing",
							"data_version": "",
						}
					)
				continue
			start = f"{year_dates.min().strftime('%Y-%m-%d')} 09:30:00"
			end = f"{year_dates.max().strftime('%Y-%m-%d')} 09:31:00"
			frame = connection.execute(
				"""
				SELECT
					ts_code AS symbol,
					substr(trade_time, 1, 10) AS trade_date,
					CASE
						WHEN vol > 0 AND amount > 0 THEN amount / vol
						ELSE coalesce(NULLIF(close, 0), NULLIF(open, 0))
					END AS raw_price
				FROM read_parquet(?)
				WHERE trade_time >= ?
				  AND trade_time < ?
				  AND substr(trade_time, 12, 8) = '09:30:00'
				  AND ts_code IN (SELECT unnest(?))
				""",
				[list(map(str, files)), start, end, symbols],
			).df()
			if not frame.empty:
				frame = frame.merge(requested_pairs, on=["trade_date", "symbol"], how="inner")
				frame["price"] = np.floor(
					pd.to_numeric(frame.pop("raw_price"), errors="coerce") * 100.0 + 0.5
				) / 100.0
				rows.append(frame)
			counts = frame.groupby("trade_date")["symbol"].nunique() if not frame.empty else pd.Series(dtype=int)
			for trade_date in year_dates.dt.strftime("%Y-%m-%d").unique():
				matched = int(counts.get(trade_date, 0))
				requested = int(requested_by_date.get(trade_date, 0))
				audit.append(
					{
						"trade_date": trade_date,
						"requested_symbols": requested,
						"matched_symbols": matched,
						"coverage": matched / requested if requested else 1.0,
						"source": "local_1m_parquet",
						"data_version": ",".join(path.name for path in files[:3]),
					}
				)
	return _execution_price_table(pd.concat(rows, ignore_index=True) if rows else pd.DataFrame()), pd.DataFrame(audit)


def _replay_returns(output_dir: Path, initial_cash: float) -> tuple[pd.Series, pd.Series]:
	nav = pd.read_csv(output_dir / "nav.csv", parse_dates=["date"]).set_index("date")
	if nav.empty:
		raise ValueError(f"执行回放未产生净值: {output_dir}")
	equity = pd.to_numeric(nav["equity"], errors="raise").astype(float)
	nav_series = equity / initial_cash
	returns = nav_series.pct_change(fill_method=None)
	returns.iloc[0] = nav_series.iloc[0] - 1.0
	return returns.rename(output_dir.parent.name), nav_series.rename(output_dir.parent.name)


def run_small_cap_v5_execution_timing_research(
	*,
	targets_by_sleeve: dict[str, str | Path],
	reference_dir: str | Path,
	output_dir: str | Path,
	start_date: str,
	end_date: str,
	initial_cash: float = 1_000_000.0,
	minute_dir: str | Path = DEFAULT_MINUTE_DIR,
	auction_dir: str | Path = DEFAULT_AUCTION_DIR,
	auction_storage: str = "parquet",
) -> SmallCapV5ExecutionTimingBundle:
	"""对同一组 V5 目标比较集合竞价与 09:30 后第一分钟成交。

	两个情景共用 ``PortfolioLedger``、``ExecutionEngine``、100 股整手、
	T+1、最低佣金和涨跌停约束。输出同时覆盖各子账本及 50/50 季调组合。
	"""

	if set(targets_by_sleeve) != {"V5_S1", "V5_S4"}:
		raise ValueError("targets_by_sleeve 必须且只能包含 V5_S1、V5_S4")
	if initial_cash <= 0:
		raise ValueError("initial_cash 必须为正数")
	start = pd.Timestamp(start_date).strftime("%Y-%m-%d")
	end = pd.Timestamp(end_date).strftime("%Y-%m-%d")
	if start > end:
		raise ValueError("start_date 不能晚于 end_date")

	target_frames = {
		sleeve: _load_targets(path, start, end)
		for sleeve, path in targets_by_sleeve.items()
	}
	combined_targets = pd.concat(target_frames.values(), ignore_index=True)
	auction_prices, auction_audit = load_auction_execution_prices(
		combined_targets,
		auction_dir=auction_dir,
		storage=auction_storage,
	)
	continuous_prices, continuous_audit = load_0930_execution_prices(
		combined_targets,
		minute_dir=minute_dir,
	)
	auction_audit["execution"] = AUCTION_EXECUTION
	continuous_audit["execution"] = CONTINUOUS_0930_EXECUTION

	root = Path(output_dir)
	replay_metrics: dict[str, dict[str, dict[str, Any]]] = {}
	returns_by_name: dict[str, pd.Series] = {}
	nav_by_name: dict[str, pd.Series] = {}
	comparison_rows: list[dict[str, Any]] = []
	scenarios = (
		(AUCTION_EXECUTION, auction_prices, time(9, 25)),
		(CONTINUOUS_0930_EXECUTION, continuous_prices, time(9, 30)),
	)
	for execution, prices, execution_time in scenarios:
		replay_metrics[execution] = {}
		for sleeve, target_path in targets_by_sleeve.items():
			replay_dir = root / execution / sleeve
			metrics = run_replay(
				target_path,
				reference_dir,
				replay_dir,
				initial_cash=initial_cash,
				strategy_id="small_cap",
				start=start,
				end=end,
				execution_prices=prices,
				execution_price_source=execution,
				execution_time=execution_time,
			)
			replay_metrics[execution][sleeve] = metrics
			returns, nav = _replay_returns(replay_dir, initial_cash)
			return_name = f"{sleeve}__{execution}"
			returns_by_name[return_name] = returns.rename(return_name)
			nav_by_name[return_name] = nav.rename(return_name)
			comparison_rows.append(
				{
					"策略": sleeve,
					"执行口径": execution,
					"交易日数": len(returns),
				}
				| build_return_metrics(returns)
				| {
					"订单数": metrics["orders"],
					"成交数": metrics["fills"],
					"拒单数": metrics.get("rejected", 0),
					"期末资产": metrics["final_equity"],
					"累计佣金占初始资金_bps": (
						metrics["total_commission"] / initial_cash * 10_000.0
					),
				}
			)

	returns_s1 = {
		execution: returns_by_name[f"V5_S1__{execution}"]
		for execution, _, _ in scenarios
	}
	returns_s4 = {
		execution: returns_by_name[f"V5_S4__{execution}"]
		for execution, _, _ in scenarios
	}
	for execution, _, _ in scenarios:
		blended_returns, blended_nav, _ = blend_sleeve_returns(
			returns_s1[execution],
			returns_s4[execution],
			weight_a=0.50,
			rebalance_freq="QE",
			rebalance_cost_rate=0.0015,
		)
		return_name = f"V5_Blend50_QE__{execution}"
		blended_returns = blended_returns.rename(return_name)
		blended_nav = blended_nav.rename(return_name)
		returns_by_name[return_name] = blended_returns
		nav_by_name[return_name] = blended_nav
		comparison_rows.append(
			{
				"策略": "V5_Blend50_QE",
				"执行口径": execution,
				"交易日数": len(blended_returns),
			}
			| build_return_metrics(blended_returns)
			| {
				"订单数": sum(replay_metrics[execution][sleeve]["orders"] for sleeve in targets_by_sleeve),
				"成交数": sum(replay_metrics[execution][sleeve]["fills"] for sleeve in targets_by_sleeve),
				"拒单数": sum(replay_metrics[execution][sleeve].get("rejected", 0) for sleeve in targets_by_sleeve),
				"期末资产": float(initial_cash * blended_nav.iloc[-1]),
				"累计佣金占初始资金_bps": (
					sum(replay_metrics[execution][sleeve]["total_commission"] for sleeve in targets_by_sleeve)
					/ initial_cash
					* 10_000.0
				),
			}
		)

	comparison = pd.DataFrame(comparison_rows)
	metric_columns = ["累计收益率", "年化收益率", "夏普比率", "最大回撤", "卡尔马比率", "期末资产"]
	baseline = comparison.loc[comparison["执行口径"].eq(AUCTION_EXECUTION)].set_index("策略")
	continuous = comparison.loc[comparison["执行口径"].eq(CONTINUOUS_0930_EXECUTION)].set_index("策略")
	execution_delta = pd.DataFrame(
		{
			f"9:30减竞价_{column}": continuous[column] - baseline[column]
			for column in metric_columns
		}
	).reset_index()
	annual_difference = execution_delta["9:30减竞价_年化收益率"]
	execution_delta["年化收益判断"] = np.select(
		[annual_difference.gt(1e-12), annual_difference.lt(-1e-12)],
		["9:30更好", "集合竞价更好"],
		default="相同",
	)

	daily_returns = pd.concat(returns_by_name.values(), axis=1).sort_index()
	cumulative_returns = pd.concat(nav_by_name.values(), axis=1).sort_index()
	execution_price_audit = pd.concat([auction_audit, continuous_audit], ignore_index=True)
	manifest = {
		"version": "V5_EXECUTION_TIMING_V1",
		"start_date": start,
		"end_date": end,
		"initial_cash": initial_cash,
		"targets": {sleeve: str(path) for sleeve, path in targets_by_sleeve.items()},
		"reference_dir": str(reference_dir),
		"minute_dir": str(minute_dir),
		"auction_dir": str(auction_dir),
		"price_semantics": {
			AUCTION_EXECUTION: "每只股票当日最后一个有效集合竞价 open 撮合价",
			CONTINUOUS_0930_EXECUTION: "09:30–09:31 分钟线 amount/vol，按分位四舍五入",
		},
		"shared_execution_constraints": [
			"PortfolioLedger + ExecutionEngine",
			"100 股整手",
			"T+1 可卖数量",
			"ChinaStockCommission",
			"涨跌停与停牌保护",
		],
	}

	with atomic_file_batch(root) as batch:
		comparison.to_csv(batch.path("comparison_metrics.csv"), index=False, encoding="utf-8-sig")
		execution_delta.to_csv(batch.path("execution_delta.csv"), index=False, encoding="utf-8-sig")
		daily_returns.to_csv(batch.path("daily_returns.csv"), encoding="utf-8-sig")
		cumulative_returns.to_csv(batch.path("cumulative_returns.csv"), encoding="utf-8-sig")
		execution_price_audit.to_csv(
			batch.path("execution_price_audit.csv"),
			index=False,
			encoding="utf-8-sig",
		)
		batch.path("manifest.json").write_text(
			json.dumps(manifest, ensure_ascii=False, indent=2),
			encoding="utf-8",
		)
		batch.path("replay_metrics.json").write_text(
			json.dumps(replay_metrics, ensure_ascii=False, indent=2),
			encoding="utf-8",
		)

	return SmallCapV5ExecutionTimingBundle(
		comparison=comparison,
		execution_delta=execution_delta,
		daily_returns=daily_returns,
		cumulative_returns=cumulative_returns,
		execution_price_audit=execution_price_audit,
		replay_metrics=replay_metrics,
	)
