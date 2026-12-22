"""Small Cap V5 双引擎组合 V5_Blend50_QE(S1+S4) 的每日增量同步、因果信号生成与模拟/实盘执行服务。

核心架构原则：
1. 单一权威实现（Single Source of Truth）：直接复用 ``small_cap_v5_v3_params()``、
   ``small_cap_v5_c2_params()``、``compute_market_risk_table()``、``compute_micro_timing_table()``、
   ``precompute_small_cap_v3_selection()``、``run_small_cap_v3_panel_backtest()`` 与 ``blend_sleeve_returns()``，
   不重写第二套选股或风控公式。
2. 合并单钱包执行：因 ``V5_S1`` 与 ``V5_S4`` 共用完全相同的每日 30 只选股，仅暴露度与择时机制不同，
   在 100 万元模拟起点下将双引擎按季调虚拟净值权重 ``(w_s1, w_s4)`` 合并为单一目标权重向量
   ``W_blend = w_s1 * W_s1 + w_s4 * W_s4``，进入公共 ``PortfolioLedger`` 单个策略钱包
   ``small_cap_v5_blend50``，避免双账本对敲与 50 万元级最低 5 元佣金放大。
3. 严格因果与失败关闭（Fail-Closed）：仅使用交易所真实日历，T 日执行目标严格基于 ``T-1`` 收盘数据；
   任意核心数据源未覆盖 ``signal_date`` 时立即抛出异常，绝不用过期数据生成交易信号。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from dataclasses import dataclass
from datetime import date, datetime
import json
import logging
from pathlib import Path
import sqlite3
import time as time_mod
from typing import Any, Callable
from zoneinfo import ZoneInfo

import pandas as pd

from src.atomic_file import atomic_file, atomic_file_batch
from src.datahub.bootstrap import create_service
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import frame_exists, frame_paths, promote_frame, read_frame, write_frame
from src.datahub.resource_lifecycle import close_resources
from src.datahub.retry import retry_provider_query
from src.execution_targets import TargetPortfolio, iso_day, write_targets
from src.strategy.micro_cap_timing_plus import MicroCapTimingParams
from src.strategy.small_cap import (
	SmallCapParams,
	SmallCapRiskInputs,
	small_cap_v5_c2_params,
	small_cap_v5_v3_params,
)
from src.trading.execution import AccountReconciliationBlocked, ExecutionEngine
from src.trading.market import live_quotes
from src.trading.portfolio import PortfolioLedger
from src.utils.datahub_client import DataHubClient
from src.utils.small_cap_backtest import blend_sleeve_returns
from src.utils.small_cap_fundamentals import DEFAULT_FCF_DATA_DIR
from src.utils.small_cap_panel import (
	DEFAULT_NIKKEI_CODE,
	DEFAULT_RAW_DATA_DIR,
	DEFAULT_SMALL_CAP_DATA_DIR,
	SmallCapV3CostConfig,
	SmallCapV3MarketData,
	compute_market_risk_table,
	compute_micro_timing_signals,
	compute_micro_timing_table,
	load_or_fetch_nikkei_close,
	load_small_cap_v3_market_data,
	precompute_small_cap_v3_selection,
	run_small_cap_v3_panel_backtest,
)

SHANGHAI = ZoneInfo("Asia/Shanghai")
STRATEGY_ID = "small_cap_v5_blend50"
# 历史命名（Small5 / V05 时期）遗留的策略 ID，仅用于一次性身份迁移与失败关闭检查。
LEGACY_STRATEGY_IDS = ("small_cap_v05_blend50",)
# 含 ``strategy`` 列的公共账本表；迁移时统一改写为新策略 ID。
LEDGER_STRATEGY_TABLES = ("wallets", "positions", "batches", "orders", "adjustments")
DEFAULT_SIM_ACCOUNT_ID = "99021736"
DEFAULT_SIM_CAPITAL = 1_000_000.0
DEFAULT_LEDGER_PATH = Path("data") / "trading" / "portfolios.sqlite"
DEFAULT_STATE_DIR = Path("data") / "trading" / STRATEGY_ID
DEFAULT_TRADING_CONFIG = Path("src") / "datahub" / "config" / "trading.yaml"

DAILY_APIS = ("daily", "daily_basic", "moneyflow", "stock_st")
REQUIRED_NONEMPTY_APIS = ("daily", "daily_basic", "moneyflow")
REFERENCE_INDEX_CODES = ("000300.SH", "000852.SH", "932000.CSI", "399303.SZ", "000985.CSI", "000905.SH")
RETRY_DELAYS = (2, 5, 8, 11, 14)


@dataclass(frozen=True)
class V5DailySignalResult:
	"""单日 V5_Blend50_QE(S1+S4) 因果交易信号与完整诊断。"""

	strategy_id: str
	signal_date: str
	trade_date: str
	launch_date: str
	sleeve_weight_s1: float
	sleeve_weight_s4: float
	quarter_rebalanced: bool
	exposure_s1: float
	exposure_s4: float
	blended_exposure: float
	mode_s1: str
	mode_s4: str
	guards_s1: dict[str, float]
	guards_s4: dict[str, float]
	micro_regime: str
	selected_top30: list[str]
	weights_s1: dict[str, float]
	weights_s4: dict[str, float]
	target_weights: dict[str, float]
	data_freshness: dict[str, str]

	def to_target_portfolio(self) -> TargetPortfolio:
		return TargetPortfolio(
			strategy_id=self.strategy_id,
			signal_date=self.signal_date,
			trade_date=self.trade_date,
			weights=dict(self.target_weights),
		)

	def to_diagnostic_dict(self) -> dict[str, Any]:
		return {
			"strategy_id": self.strategy_id,
			"signal_date": self.signal_date,
			"trade_date": self.trade_date,
			"launch_date": self.launch_date,
			"sleeve_weight_s1": round(self.sleeve_weight_s1, 6),
			"sleeve_weight_s4": round(self.sleeve_weight_s4, 6),
			"quarter_rebalanced": self.quarter_rebalanced,
			"exposure_s1": round(self.exposure_s1, 6),
			"exposure_s4": round(self.exposure_s4, 6),
			"blended_exposure": round(self.blended_exposure, 6),
			"mode_s1": self.mode_s1,
			"mode_s4": self.mode_s4,
			"guards_s1": self.guards_s1,
			"guards_s4": self.guards_s4,
			"micro_regime": self.micro_regime,
			"selected_top30_count": len(self.selected_top30),
			"target_position_count": len(self.target_weights),
			"selected_top30": list(self.selected_top30),
			"target_weights": {k: round(v, 8) for k, v in sorted(self.target_weights.items())},
			"data_freshness": self.data_freshness,
		}


def _to_iso_day(value: str | date | pd.Timestamp) -> str:
	if isinstance(value, pd.Timestamp):
		return value.normalize().strftime("%Y-%m-%d")
	return iso_day(value)


def resolve_exchange_trade_dates(
	client: DataHubClient,
	target_date: str | date | pd.Timestamp,
) -> tuple[bool, str | None, str]:
	"""按交易所真实日历判断 ``target_date`` 是否开市，并返回 ``(is_open, signal_date, trade_date)``。"""
	target_iso = _to_iso_day(target_date)
	target_ts = pd.Timestamp(target_iso).normalize()
	start_str = (target_ts - pd.Timedelta(days=35)).strftime("%Y%m%d")
	end_str = (target_ts + pd.Timedelta(days=15)).strftime("%Y%m%d")
	cal = retry_provider_query(
		lambda: client.query("trade_cal", exchange="SSE", start_date=start_str, end_date=end_str),
		RETRY_DELAYS,
	)
	if cal is None or cal.empty:
		raise RuntimeError(f"无法获取交易所日历: [{start_str}, {end_str}]")
	frame = cal.copy()
	frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.normalize()
	open_dates = sorted(frame.loc[pd.to_numeric(frame["is_open"], errors="coerce").eq(1), "trade_date"].dropna().unique())
	if target_ts not in open_dates:
		return False, None, target_iso
	pos = open_dates.index(target_ts)
	if pos == 0:
		raise RuntimeError(f"交易所日历缺少 {target_iso} 的前一交易日")
	signal_iso = pd.Timestamp(open_dates[pos - 1]).strftime("%Y-%m-%d")
	return True, signal_iso, target_iso


def _latest_partition_tag(directory: Path) -> str | None:
	tags = [p.stem for p in frame_paths(directory) if p.stem.isdigit() and len(p.stem) == 8]
	return max(tags) if tags else None


def sync_v5_daily_data(
	signal_date: str | date | pd.Timestamp,
	*,
	raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
	small_cap_data_dir: Path = DEFAULT_SMALL_CAP_DATA_DIR,
	nikkei_code: str = DEFAULT_NIKKEI_CODE,
	token: str | None = None,
	workers: int = 4,
	backfill_lookback_days: int = 120,
	client: DataHubClient | None = None,
) -> dict[str, Any]:
	"""增量同步 V5 所需全市场日频、参考指数与日经 ETF 数据至 ``signal_date``，并做完整性强校验。"""
	sig_iso = _to_iso_day(signal_date)
	sig_ts = pd.Timestamp(sig_iso).normalize()
	sig_tag = sig_ts.strftime("%Y%m%d")

	raw_root = Path(raw_data_dir) / "raw"
	ref_root = Path(raw_data_dir) / "reference"
	ref_root.mkdir(parents=True, exist_ok=True)

	owned_client = client is None
	if client is None:
		resolved_token = resolve_tushare_token(token, dotenv_path=Path(".env"))
		if not resolved_token:
			raise ValueError("缺少 TUSHARE_TOKEN，无法执行增量日频数据同步")
		client = DataHubClient(token=resolved_token)

	fetched_counts: dict[str, int] = {api: 0 for api in DAILY_APIS}
	failed_items: list[tuple[str, str]] = []
	try:
		# 确定需要补齐的起始日期（取 4 个日频目录中最早的末日，确保断档全部补齐）
		latest_tags = [_latest_partition_tag(raw_root / api) for api in DAILY_APIS]
		valid_tags = [t for t in latest_tags if t is not None]
		if valid_tags:
			min_latest = min(valid_tags)
			sync_start_ts = min(pd.Timestamp(min_latest), sig_ts) - pd.Timedelta(days=5)
		else:
			sync_start_ts = sig_ts - pd.Timedelta(days=backfill_lookback_days)
		sync_start_str = sync_start_ts.strftime("%Y%m%d")

		cal = retry_provider_query(
			lambda: client.query("trade_cal", exchange="SSE", start_date="20151001", end_date=sig_tag, is_open="1"),
			RETRY_DELAYS,
		)
		cal_dates = sorted(
			pd.to_datetime(cal.loc[pd.to_numeric(cal["is_open"], errors="coerce").eq(1), "trade_date"])
			.dropna()
			.dt.strftime("%Y%m%d")
			.unique()
		)
		if sig_tag not in cal_dates:
			raise ValueError(f"signal_date={sig_iso} 不在交易所开市日历内")
		with atomic_file(Path(raw_data_dir) / "trade_cal.csv") as staged:
			staged.write_text("\n".join(cal_dates), encoding="utf-8")

		target_tags = [d for d in cal_dates if sync_start_str <= d <= sig_tag]
		jobs: list[tuple[str, str]] = []
		for api in DAILY_APIS:
			for tag in target_tags:
				path = raw_root / api / f"{tag}.duckdb"
				if frame_exists(path):
					promote_frame(path)
					# 如果末日存在但为空表（历史上残留空文件），强制重拉
					if tag == sig_tag and api in REQUIRED_NONEMPTY_APIS:
						existing = read_frame(path)
						if existing.empty:
							jobs.append((api, tag))
					continue
				jobs.append((api, tag))

		def _fetch_job(job: tuple[str, str]) -> tuple[str, str, int, str | None]:
			api, tag = job
			path = raw_root / api / f"{tag}.duckdb"
			try:
				frame = retry_provider_query(lambda: client.query(api, trade_date=tag), RETRY_DELAYS)
				if frame is None or (api in REQUIRED_NONEMPTY_APIS and frame.empty):
					return api, tag, 0, "empty_frame"
				path.parent.mkdir(parents=True, exist_ok=True)
				write_frame(path, frame)
				return api, tag, int(len(frame)), None
			except Exception as exc:
				return api, tag, 0, str(exc)

		if jobs:
			with ThreadPoolExecutor(max_workers=max(1, int(workers))) as pool:
				for api, tag, nrows, err in pool.map(_fetch_job, jobs):
					if err is not None:
						failed_items.append((api, f"{tag}:{err}"))
					else:
						fetched_counts[api] += 1

		if failed_items:
			raise RuntimeError(f"日频增量同步存在失败项: {failed_items[:10]}")

		# 强校验 signal_date 四个日频分区均已就绪且核心表非空
		for api in DAILY_APIS:
			sig_path = raw_root / api / f"{sig_tag}.duckdb"
			if not frame_exists(sig_path):
				raise RuntimeError(f"缺少 {sig_iso} 的 {api} 日频分区: {sig_path}")
			if api in REQUIRED_NONEMPTY_APIS and read_frame(sig_path).empty:
				raise RuntimeError(f"{sig_iso} 的 {api} 日频分区为空表，拒绝继续")

		# 刷新股票基础信息与核心参考指数（从 2015-10-01 至 signal_date）
		basics = [
			retry_provider_query(
				lambda st=s: client.query(
					"stock_basic", list_status=st, fields="ts_code,name,list_date,delist_date,market,exchange"
				),
				RETRY_DELAYS,
			)
			for s in "LDP"
		]
		stock_basic_df = pd.concat(basics, ignore_index=True)
		if "ts_code" not in stock_basic_df.columns and "symbol" in stock_basic_df.columns:
			stock_basic_df["ts_code"] = stock_basic_df["symbol"].astype(str)
		for dcol in ("list_date", "delist_date"):
			if dcol in stock_basic_df.columns:
				parsed = pd.to_datetime(stock_basic_df[dcol], errors="coerce")
				if getattr(parsed.dt, "tz", None) is not None:
					parsed = parsed.dt.tz_convert(SHANGHAI).dt.tz_localize(None)
				stock_basic_df[dcol] = parsed.dt.strftime("%Y%m%d")
		write_frame(ref_root / "stock_basic.duckdb", stock_basic_df)

		index_latest: dict[str, str] = {}
		for code in REFERENCE_INDEX_CODES:
			idx_frame = retry_provider_query(
				lambda c=code: client.query("index_daily", ts_code=c, start_date="20151001", end_date=sig_tag),
				RETRY_DELAYS,
			)
			if idx_frame is None or idx_frame.empty:
				raise RuntimeError(f"指数 {code} 同步为空")
			write_frame(ref_root / f"index_{code}.duckdb", idx_frame)
			max_d = pd.to_datetime(idx_frame["trade_date"]).max().strftime("%Y-%m-%d")
			index_latest[code] = max_d
			if code in ("000300.SH", "000852.SH", "932000.CSI") and max_d < sig_iso:
				raise RuntimeError(f"核心指数 {code} 最新日期 {max_d} 落后于 signal_date={sig_iso}")
	finally:
		if owned_client:
			client.close()

	# 刷新日经 225 ETF（通过 DataHub 原子缓存）
	nikkei_series, nikkei_meta = load_or_fetch_nikkei_close(
		code=nikkei_code,
		start="2019-06-01",
		end=sig_iso,
		cache_dir=Path(small_cap_data_dir) / "reference",
		refresh=True,
	)
	nikkei_max = nikkei_series.index.max().strftime("%Y-%m-%d") if not nikkei_series.empty else ""
	if nikkei_max < sig_iso:
		raise RuntimeError(f"日经 ETF ({nikkei_code}) 最新日期 {nikkei_max} 落后于 signal_date={sig_iso}")

	return {
		"signal_date": sig_iso,
		"fetched_partitions": fetched_counts,
		"index_latest": index_latest,
		"nikkei_latest": nikkei_max,
		"nikkei_meta": nikkei_meta,
	}


def _validate_signal_freshness(data: SmallCapV3MarketData, signal_ts: pd.Timestamp) -> dict[str, str]:
	"""严格失败关闭校验：所有 V5 所需输入面板必须覆盖到 ``signal_ts``。"""
	checks: dict[str, pd.Timestamp | None] = {
		"daily_close": data.close.index.max() if not data.close.empty else None,
		"total_mv": data.total_mv_yi.dropna(how="all").index.max() if not data.total_mv_yi.empty else None,
		"zz1000": data.zz1000.dropna().index.max() if not data.zz1000.empty else None,
		"hs300": data.hs300.dropna().index.max() if not data.hs300.empty else None,
		"zz2000": data.zz2000.dropna().index.max() if data.zz2000 is not None and not data.zz2000.empty else None,
		"main_net": data.main_net.dropna(how="all").index.max() if data.main_net is not None and not data.main_net.empty else None,
		"nikkei": data.nikkei.dropna().index.max() if data.nikkei is not None and not data.nikkei.empty else None,
	}
	if data.fundamentals is None:
		raise ValueError("V5 信号生成缺少 fundamentals 面板（请启用 include_fundamentals=True）")
	checks["pe_ttm"] = data.fundamentals.pe_ttm.dropna(how="all").index.max()
	checks["dv_ttm"] = data.fundamentals.dv_ttm.dropna(how="all").index.max()
	checks["fcf_ttm"] = data.fundamentals.fcf_ttm.dropna(how="all").index.max()

	freshness: dict[str, str] = {}
	stale: list[str] = []
	for name, max_ts in checks.items():
		if max_ts is None or pd.isna(max_ts):
			stale.append(f"{name}=MISSING")
			freshness[name] = "MISSING"
			continue
		norm = pd.Timestamp(max_ts).normalize()
		freshness[name] = norm.strftime("%Y-%m-%d")
		if norm < signal_ts:
			stale.append(f"{name}={freshness[name]}<{signal_ts.strftime('%Y-%m-%d')}")
	if stale:
		raise ValueError(f"V5 面板数据未覆盖 signal_date={signal_ts.strftime('%Y-%m-%d')}: {', '.join(stale)}")
	if signal_ts not in data.close.index:
		raise ValueError(f"行情面板中不存在 signal_date={signal_ts.strftime('%Y-%m-%d')}")
	return freshness


def _compute_qe_sleeve_weights(
	ret_s1: pd.Series,
	ret_s4: pd.Series,
	*,
	launch_ts: pd.Timestamp,
	signal_ts: pd.Timestamp,
	trade_ts: pd.Timestamp,
	base_weight_s1: float = 0.50,
	rebalance_cost_rate: float = 0.0015,
) -> tuple[float, float, bool]:
	"""计算进入 ``trade_ts`` 当日有效的 50/50 季度再平衡虚拟子账本权重 ``(w_s1, w_s4, quarter_rebalanced)``。"""
	if signal_ts < launch_ts:
		return float(base_weight_s1), float(1.0 - base_weight_s1), False
	if signal_ts.to_period("Q") != trade_ts.to_period("Q"):
		return float(base_weight_s1), float(1.0 - base_weight_s1), True
	ra = ret_s1.loc[(ret_s1.index >= launch_ts) & (ret_s1.index <= signal_ts)]
	rb = ret_s4.loc[(ret_s4.index >= launch_ts) & (ret_s4.index <= signal_ts)]
	if ra.empty or rb.empty:
		return float(base_weight_s1), float(1.0 - base_weight_s1), False
	_, _, log = blend_sleeve_returns(
		ra, rb, weight_a=base_weight_s1, rebalance_freq="QE", rebalance_cost_rate=rebalance_cost_rate
	)
	return float(log["weight_a"].iloc[-1]), float(log["weight_b"].iloc[-1]), False


def generate_v5_blend50_daily_signal(
	data: SmallCapV3MarketData,
	*,
	signal_date: str | date | pd.Timestamp,
	trade_date: str | date | pd.Timestamp,
	launch_date: str | date | pd.Timestamp | None = None,
	warmup_start: str | date | pd.Timestamp | None = None,
	params_s1: SmallCapParams | None = None,
	params_s4: SmallCapParams | None = None,
	timing_params: MicroCapTimingParams | None = None,
	cost_config: SmallCapV3CostConfig | None = None,
	weight_s1: float = 0.50,
	micro_size: int = 400,
	micro_min_listed_days: int = 60,
	strategy_id: str = STRATEGY_ID,
) -> V5DailySignalResult:
	"""基于严格 ``signal_date (T-1)`` 收盘数据生成 ``trade_date (T)`` 盘前可执行的 V5_Blend50_QE 目标权重。"""
	sig_iso = _to_iso_day(signal_date)
	trd_iso = _to_iso_day(trade_date)
	sig_ts = pd.Timestamp(sig_iso).normalize()
	trd_ts = pd.Timestamp(trd_iso).normalize()
	if sig_ts >= trd_ts:
		raise ValueError(f"signal_date ({sig_iso}) 必须严格早于 trade_date ({trd_iso})")
	launch_ts = pd.Timestamp(_to_iso_day(launch_date)).normalize() if launch_date is not None else trd_ts

	freshness = _validate_signal_freshness(data, sig_ts)

	# 严格截断面板至 <= signal_ts，从物理上阻断任何来自 > signal_ts 的未来数据泄漏
	cut_dates = data.close.index[data.close.index <= sig_ts]
	if len(cut_dates) < 30:
		raise ValueError(f"历史面板交易日不足（仅 {len(cut_dates)} 日）")
	fund = data.fundamentals
	assert fund is not None
	cut_fund = type(fund)(
		profit_ttm=fund.profit_ttm.loc[fund.profit_ttm.index <= sig_ts],
		fcf_ttm=fund.fcf_ttm.loc[fund.fcf_ttm.index <= sig_ts],
		roe_ttm=fund.roe_ttm.loc[fund.roe_ttm.index <= sig_ts],
		roe_12q_mean=fund.roe_12q_mean.loc[fund.roe_12q_mean.index <= sig_ts],
		roe_12q_std=fund.roe_12q_std.loc[fund.roe_12q_std.index <= sig_ts],
		earnings_quality=fund.earnings_quality.loc[fund.earnings_quality.index <= sig_ts],
		pe_ttm=fund.pe_ttm.loc[fund.pe_ttm.index <= sig_ts],
		dv_ttm=fund.dv_ttm.loc[fund.dv_ttm.index <= sig_ts],
		industry=fund.industry.loc[fund.industry.index <= sig_ts],
		dividend_index=fund.dividend_index.loc[fund.dividend_index.index <= sig_ts] if fund.dividend_index is not None else None,
		metadata=dict(fund.metadata),
	)
	cut_data = SmallCapV3MarketData(
		close=data.close.loc[cut_dates],
		high=data.high.loc[cut_dates],
		low=data.low.loc[cut_dates],
		pre_close=data.pre_close.loc[cut_dates],
		pct_chg=data.pct_chg.loc[cut_dates],
		vol=data.vol.loc[cut_dates],
		amount=data.amount.loc[cut_dates],
		total_mv_yi=data.total_mv_yi.loc[cut_dates],
		is_st=data.is_st.loc[cut_dates],
		list_dates=data.list_dates,
		zz1000=data.zz1000.loc[data.zz1000.index <= sig_ts],
		hs300=data.hs300.loc[data.hs300.index <= sig_ts],
		nikkei=data.nikkei.loc[data.nikkei.index <= sig_ts] if data.nikkei is not None else None,
		data_sources=dict(data.data_sources),
		open_price=data.open_price.loc[cut_dates] if data.open_price is not None else None,
		main_net=data.main_net.loc[cut_dates] if data.main_net is not None else None,
		zz2000=data.zz2000.loc[data.zz2000.index <= sig_ts] if data.zz2000 is not None else None,
		fundamentals=cut_fund,
	)

	p_s1 = params_s1 or small_cap_v5_v3_params()
	p_s4 = params_s4 or small_cap_v5_c2_params()
	tp = timing_params or MicroCapTimingParams()
	costs = cost_config or SmallCapV3CostConfig()

	if warmup_start is not None:
		warm_ts = pd.Timestamp(_to_iso_day(warmup_start)).normalize()
	else:
		# 预热至少 1 年（或从 launch_date 往前），确保 250 日恐慌、5 份错峰与回撤峰值完全就绪
		default_warm = sig_ts - pd.Timedelta(days=380)
		warm_ts = min(default_warm, launch_ts)
		min_avail = cut_dates[min(25, len(cut_dates) - 1)]
		if warm_ts < min_avail:
			warm_ts = min_avail

	risk_table = compute_market_risk_table(cut_data, p_s1)
	_, micro_signals = compute_micro_timing_signals(
		cut_data, timing_params=tp, size=micro_size, min_listed_days=micro_min_listed_days
	)
	micro_table = compute_micro_timing_table(
		cut_data,
		timing_params=tp,
		size=micro_size,
		min_listed_days=micro_min_listed_days,
		use_bottom=True,
		use_top=False,
		precomputed_signals=micro_signals,
	)

	# 预计算选股并额外产出 next_pos = signal_idx + 1（严格读取 prev_i = signal_idx，即 T-1 收盘）
	selection_map = precompute_small_cap_v3_selection(
		cut_data,
		p_s1,
		start_date=warm_ts,
		end_date=sig_ts,
		include_next_day=True,
	)
	res_s1 = run_small_cap_v3_panel_backtest(
		cut_data,
		start_date=warm_ts,
		end_date=sig_ts,
		initial_cash=DEFAULT_SIM_CAPITAL,
		params=p_s1,
		cost_config=costs,
		precomputed_risk=risk_table,
		precomputed_micro_timing=micro_table,
		precomputed_selection=selection_map,
	)
	res_s4 = run_small_cap_v3_panel_backtest(
		cut_data,
		start_date=warm_ts,
		end_date=sig_ts,
		initial_cash=DEFAULT_SIM_CAPITAL,
		params=p_s4,
		cost_config=costs,
		precomputed_risk=risk_table,
		precomputed_micro_timing=micro_table,
		precomputed_selection=selection_map,
	)
	assert res_s1.final_state is not None and res_s4.final_state is not None

	signal_idx = int(cut_dates.get_loc(sig_ts))
	selected_next, _, pool_ret_next = selection_map.get(signal_idx + 1, ([], {}, None))
	sig_risk = risk_table.iloc[signal_idx]
	sig_micro = micro_table.iloc[signal_idx]

	micro_pos = float(sig_micro["micro_timing_pos"]) if pd.notna(sig_micro.get("micro_timing_pos")) else None
	micro_bottom = bool(sig_micro["micro_bottom_active"]) if pd.notna(sig_micro.get("micro_bottom_active")) else False
	micro_episode = int(sig_micro["micro_bottom_episode"]) if pd.notna(sig_micro.get("micro_bottom_episode")) else 0
	micro_top = bool(sig_micro["micro_top_active"]) if pd.notna(sig_micro.get("micro_top_active")) else False
	micro_regime = str(sig_micro["micro_regime"]) if pd.notna(sig_micro.get("micro_regime")) else ""

	def _build_inputs(state_dd: float) -> SmallCapRiskInputs:
		return SmallCapRiskInputs(
			month=int(trd_ts.month),
			nhnl_ma=float(sig_risk["nhnl_ma8"]) if pd.notna(sig_risk["nhnl_ma8"]) else None,
			zz1000_rel_hs300=float(sig_risk["zz1000_rel_hs300"]) if pd.notna(sig_risk["zz1000_rel_hs300"]) else None,
			limit_up_count=float(sig_risk["limit_up_count"]) if pd.notna(sig_risk["limit_up_count"]) else None,
			turnover_top_ret=float(sig_risk["turnover_top_ret"]) if pd.notna(sig_risk["turnover_top_ret"]) else None,
			turnover_bottom_ret=float(sig_risk["turnover_bottom_ret"]) if pd.notna(sig_risk["turnover_bottom_ret"]) else None,
			account_drawdown=state_dd,
			pool_ret=pool_ret_next,
			nikkei_ret_ma=float(sig_risk["nikkei_ret_ma"]) if pd.notna(sig_risk["nikkei_ret_ma"]) else None,
			zz1000_dd250=float(sig_risk["zz1000_dd250"]) if pd.notna(sig_risk["zz1000_dd250"]) else None,
			zz1000_ret1=float(sig_risk["zz1000_ret1"]) if pd.notna(sig_risk["zz1000_ret1"]) else None,
			micro_timing_pos=micro_pos,
			micro_bottom_active=micro_bottom,
			micro_bottom_episode=micro_episode,
			micro_top_active=micro_top,
		)

	dec_s1 = res_s1.final_state.step_exposure(_build_inputs(res_s1.final_state.account_drawdown()))
	w_map_s1 = res_s1.final_state.update_tranches(selected_next, dec_s1.target_exposure)

	dec_s4 = res_s4.final_state.step_exposure(_build_inputs(res_s4.final_state.account_drawdown()))
	w_map_s4 = res_s4.final_state.update_tranches(selected_next, dec_s4.target_exposure)

	w_s1, w_s4, q_rebal = _compute_qe_sleeve_weights(
		res_s1.daily_returns,
		res_s4.daily_returns,
		launch_ts=launch_ts,
		signal_ts=sig_ts,
		trade_ts=trd_ts,
		base_weight_s1=weight_s1,
	)

	merged: dict[str, float] = {}
	for code in sorted(set(w_map_s1) | set(w_map_s4)):
		w = w_s1 * float(w_map_s1.get(code, 0.0)) + w_s4 * float(w_map_s4.get(code, 0.0))
		if w > 1e-10:
			merged[code] = w

	# 浮点保护：确保总权重不因舍入误差超过 1.0
	total_w = sum(merged.values())
	if total_w > 1.0:
		scale = 1.0 / total_w
		merged = {k: v * scale for k, v in merged.items()}
		total_w = sum(merged.values())

	return V5DailySignalResult(
		strategy_id=strategy_id,
		signal_date=sig_iso,
		trade_date=trd_iso,
		launch_date=launch_ts.strftime("%Y-%m-%d"),
		sleeve_weight_s1=w_s1,
		sleeve_weight_s4=w_s4,
		quarter_rebalanced=q_rebal,
		exposure_s1=float(dec_s1.target_exposure),
		exposure_s4=float(dec_s4.target_exposure),
		blended_exposure=float(total_w),
		mode_s1=dec_s1.mode,
		mode_s4=dec_s4.mode,
		guards_s1=dict(dec_s1.guards),
		guards_s4=dict(dec_s4.guards),
		micro_regime=micro_regime,
		selected_top30=list(selected_next),
		weights_s1=dict(w_map_s1),
		weights_s4=dict(w_map_s4),
		target_weights=merged,
		data_freshness=freshness,
	)


def write_v5_signal_artifacts(result: V5DailySignalResult, state_dir: Path = DEFAULT_STATE_DIR) -> dict[str, str]:
	"""原子写出当日目标文件、最新目标指针、诊断 JSON 与持久化启动配置。"""
	state_dir = Path(state_dir)
	state_dir.mkdir(parents=True, exist_ok=True)
	day_tag = result.trade_date.replace("-", "")
	portfolio = result.to_target_portfolio()

	state_payload = {
		"strategy_id": result.strategy_id,
		"launch_date": result.launch_date,
		"last_signal_date": result.signal_date,
		"last_trade_date": result.trade_date,
		"sleeve_weight_s1": round(result.sleeve_weight_s1, 6),
		"sleeve_weight_s4": round(result.sleeve_weight_s4, 6),
		"blended_exposure": round(result.blended_exposure, 6),
		"updated_at": datetime.now(SHANGHAI).isoformat(),
	}
	diag_text = json.dumps(result.to_diagnostic_dict(), ensure_ascii=False, indent=2) + "\n"
	state_text = json.dumps(state_payload, ensure_ascii=False, indent=2) + "\n"

	with atomic_file_batch(state_dir) as batch:
		write_targets([portfolio], batch.path(f"targets_{day_tag}.csv"))
		write_targets([portfolio], batch.path("targets_latest.csv"))
		batch.path(f"signal_{day_tag}.json").write_text(diag_text, encoding="utf-8")
		batch.path("state.json").write_text(state_text, encoding="utf-8")

	return {
		"targets_day": str(state_dir / f"targets_{day_tag}.csv"),
		"targets_latest": str(state_dir / "targets_latest.csv"),
		"diagnostics": str(state_dir / f"signal_{day_tag}.json"),
		"state": str(state_dir / "state.json"),
	}


def pending_legacy_strategy_ids(
	*,
	account_id: str = DEFAULT_SIM_ACCOUNT_ID,
	strategy_id: str = STRATEGY_ID,
	ledger_path: Path = DEFAULT_LEDGER_PATH,
) -> list[str]:
	"""返回账本中仍以历史命名存在的策略 ID（新 ID 已存在时不算待迁移）。"""
	ledger_path = Path(ledger_path)
	if not ledger_path.is_file():
		return []
	with closing(sqlite3.connect(f"{ledger_path.resolve().as_uri()}?mode=ro", uri=True)) as connection:
		tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
		if "wallets" not in tables:
			return []
		existing = {row[0] for row in connection.execute("SELECT strategy FROM wallets WHERE account = ?", (account_id,))}
	if strategy_id in existing:
		return []
	return [legacy for legacy in LEGACY_STRATEGY_IDS if legacy in existing]


def migrate_legacy_strategy_identity(
	*,
	account_id: str = DEFAULT_SIM_ACCOUNT_ID,
	strategy_id: str = STRATEGY_ID,
	ledger_path: Path = DEFAULT_LEDGER_PATH,
	state_dir: Path = DEFAULT_STATE_DIR,
) -> dict[str, Any]:
	"""把历史 ``small_cap_v05_blend50`` 命名幂等地对齐到 ``small_cap_v5_blend50``。

	同时改写公共账本（钱包/持仓/批次/委托/调整）与 ``state.json`` 中的策略 ID，
	避免统一命名后旧账本被当成空仓重建。幂等：重复调用不产生任何变化。
	"""
	ledger_path = Path(ledger_path)
	state_dir = Path(state_dir)
	report: dict[str, Any] = {"strategy_id": strategy_id, "account_id": account_id, "ledger_rows": {}, "state_json": "absent"}

	if ledger_path.is_file():
		with closing(sqlite3.connect(ledger_path)) as connection, connection:
			tables = {row[0] for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")}
			existing = (
				{row[0] for row in connection.execute("SELECT strategy FROM wallets WHERE account = ?", (account_id,))}
				if "wallets" in tables else set()
			)
			for legacy in LEGACY_STRATEGY_IDS:
				if legacy not in existing:
					continue
				if strategy_id in existing:
					raise RuntimeError(f"账本中同时存在 {legacy!r} 与 {strategy_id!r}，请人工确认后再迁移")
				for table in LEDGER_STRATEGY_TABLES:
					if table not in tables:
						continue
					cursor = connection.execute(
						f"UPDATE {table} SET strategy = ? WHERE strategy = ? AND account = ?",
						(strategy_id, legacy, account_id),
					)
					report["ledger_rows"][table] = cursor.rowcount
				existing = (existing - {legacy}) | {strategy_id}

	state_path = state_dir / "state.json"
	if state_path.is_file():
		state = json.loads(state_path.read_text(encoding="utf-8"))
		if state.get("strategy_id") in LEGACY_STRATEGY_IDS:
			state["strategy_id"] = strategy_id
			with atomic_file(state_path) as staged:
				staged.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
			report["state_json"] = "migrated"
		else:
			report["state_json"] = "already_current"

	return report


def load_v5_daily_profit(state_dir: Path = DEFAULT_STATE_DIR) -> pd.DataFrame:
	"""读取模拟钱包的盘后归档，按收盘权益差计算含浮盈亏的收益。"""
	path = state_dir / "daily_nav_log.csv"
	if not path.is_file() or not path.stat().st_size:
		return pd.DataFrame()
	rows = pd.read_csv(path, dtype={"account_id": str})
	rows = rows.loc[
		rows["account_id"].eq(DEFAULT_SIM_ACCOUNT_ID)
		& rows["strategy_id"].isin((STRATEGY_ID, *LEGACY_STRATEGY_IDS))
	].copy()
	if rows.empty:
		return rows
	rows["trade_date"] = pd.to_datetime(rows["trade_date"], format="%Y-%m-%d")
	rows = rows.drop_duplicates("trade_date", keep="last").sort_values("trade_date").reset_index(drop=True)
	equity = pd.to_numeric(rows["equity"])
	if rows["trade_date"].isna().any() or not equity.between(0, float("inf"), inclusive="left").all():
		raise ValueError("归档日期或账户权益无效")
	if not (equity / DEFAULT_SIM_CAPITAL - pd.to_numeric(rows["nav"])).abs().le(0.000001).all():
		raise ValueError("净值与模拟盘初始资金不匹配")
	previous = equity.shift(fill_value=DEFAULT_SIM_CAPITAL)
	rows["profit"] = (equity - previous).round(2)
	rows["return_pct"] = rows["profit"] / previous.where(previous > 0) * 100
	rows["total_profit"] = (equity - DEFAULT_SIM_CAPITAL).round(2)
	rows["period"] = "单日"
	rows.loc[0, "period"] = "自启动"
	rows["missing_close"] = ""
	for index, day in rows["trade_date"].iloc[1:].items():
		prior = rows.at[index - 1, "trade_date"]
		if prior + pd.offsets.BDay() == day:
			continue
		signal_path = state_dir / f"signal_{day:%Y%m%d}.json"
		if signal_path.is_file():
			signal = json.loads(signal_path.read_text(encoding="utf-8"))
			previous_day = pd.Timestamp(signal["signal_date"])
			if previous_day == prior:
				continue
			if prior < previous_day < day:
				rows.at[index, "missing_close"] = previous_day.date().isoformat()
		rows.at[index, "period"] = f"自 {prior:%Y-%m-%d} 收盘"
	rows["status"] = "已对账"
	rows.loc[rows["unresolved_count"].ne(0), "status"] = "委托未决"
	rows.loc[~rows["reconciliation_ok"].eq(True), "status"] = "对账异常"
	history = rows[["trade_date", "period", "profit", "return_pct", "total_profit", "equity", "nav", "status", "missing_close"]]
	if "updated_at" in rows:
		updated_at = pd.to_datetime(rows["updated_at"].iloc[-1], errors="coerce")
		if pd.notna(updated_at):
			history.attrs["archive_updated_at"] = (
				updated_at.tz_convert(SHANGHAI) if updated_at.tzinfo else updated_at.tz_localize(SHANGHAI)
			)
	return history


def load_or_init_launch_date(state_dir: Path, fallback_trade_date: str) -> str:
	"""读取已记录的模拟盘起点日期；首次启动时使用 ``fallback_trade_date``。"""
	state_path = Path(state_dir) / "state.json"
	if state_path.exists():
		data = json.loads(state_path.read_text(encoding="utf-8"))
		if data.get("launch_date"):
			return iso_day(data["launch_date"])
	return iso_day(fallback_trade_date)


def execute_v5_rebalance_session(
	engine: ExecutionEngine,
	quote_fetcher: Callable[[set[str], datetime], dict[str, Any]],
	*,
	weights: dict[str, float],
	signal_date: str,
	trade_date: str,
	seconds: float = 600.0,
	interval: float = 5.0,
	now_fn: Callable[[], datetime] = lambda: datetime.now(SHANGHAI),
	sleep_fn: Callable[[float], None] = time_mod.sleep,
) -> tuple[dict[str, Any], dict[str, Any]]:
	"""持续推进卖单→买单调仓。报价过期或账实暂时不同步时，在窗口内刷新后重试。"""
	deadline = time_mod.monotonic() + max(0.0, float(seconds))
	stale_refreshes = 0
	reconciliation_retries = 0
	last_quotes: dict[str, Any] = {}
	result: dict[str, Any] = {"status": "pending"}
	terminal_statuses = {"completed", "completed_with_deviation", "incomplete", "unknown", "rejected"}

	while True:
		now = now_fn()
		positions = engine.ledger.positions(engine.account_id, engine.strategy_id)
		symbols = set(weights) | set(positions)
		if symbols:
			last_quotes = quote_fetcher(symbols, now)
		else:
			last_quotes = {}
		try:
			result = engine.rebalance(weights, last_quotes, signal_date=signal_date, trade_date=trade_date, now=now)
		except AccountReconciliationBlocked as exc:
			# The account snapshot can reflect a fill before the trade query or
			# callback does. The next pass polls and rechecks before any dispatch.
			remaining = deadline - time_mod.monotonic()
			if remaining <= 0:
				result = {"status": "blocked_reconciliation", "reconciliation": exc.reconciliation}
				break
			reconciliation_retries += 1
			sleep_fn(min(float(interval), remaining))
			continue
		except ValueError as exc:
			if "stale/unverified live quote" in str(exc) and time_mod.monotonic() < deadline:
				stale_refreshes += 1
				sleep_fn(min(1.0, max(0.0, deadline - time_mod.monotonic())))
				continue
			raise
		if result.get("status") in terminal_statuses or time_mod.monotonic() >= deadline:
			break
		sleep_fn(min(float(interval), max(0.0, deadline - time_mod.monotonic())))

	result["stale_quote_refreshes"] = stale_refreshes
	result["reconciliation_retries"] = reconciliation_retries
	return result, last_quotes


def cleanup_v5_unfilled_orders(
	engine: ExecutionEngine,
	*,
	cancel_unfilled: bool = False,
	seconds: float = 180.0,
	interval: float = 5.0,
	sleep_fn: Callable[[float], None] = time_mod.sleep,
) -> dict[str, Any]:
	"""盘尾同步并按需撤销当日未成交挂单，确保所有订单在收盘前进入终态，不阻塞次日 ``advance_day``。"""
	engine.sync()
	unresolved = engine.ledger.unresolved(engine.account_id, engine.strategy_id)
	canceled_ids: list[str] = []
	cancel_errors: dict[str, str] = {}
	attempted: set[str] = set()

	def _cancel_ready(rows: list[dict[str, Any]]) -> None:
		if not cancel_unfilled:
			return
		for row in rows:
			cid = row["client_id"]
			if cid in attempted:
				continue
			# 若账本已有持久化撤单声明（acknowledged / unknown），则不重复发撤单写操作
			if engine.ledger.cancellation(cid) is not None:
				attempted.add(cid)
				continue
			if row["status"] in {"submitted", "partial"} and row.get("broker_id"):
				try:
					engine.cancel(cid)
					attempted.add(cid)
					cancel_errors.pop(cid, None)
					if cid not in canceled_ids:
						canceled_ids.append(cid)
				except Exception as exc:
					# 若是在 claim_cancel 之前因瞬时读/sync 失败，保留在重试队列中；
					# 若已经落盘撤单声明（broker.cancel 写操作结果未知），则标记 attempted 防止重复发撤单。
					if engine.ledger.cancellation(cid) is not None:
						attempted.add(cid)
					cancel_errors[cid] = str(exc)

	_cancel_ready(unresolved)
	deadline = time_mod.monotonic() + max(0.0, float(seconds))
	while engine.ledger.unresolved(engine.account_id, engine.strategy_id) and time_mod.monotonic() < deadline:
		sleep_fn(min(float(interval), max(0.0, deadline - time_mod.monotonic())))
		engine.sync()
		_cancel_ready(engine.ledger.unresolved(engine.account_id, engine.strategy_id))

	remaining = engine.ledger.unresolved(engine.account_id, engine.strategy_id)
	return {
		"initial_unresolved": len(unresolved),
		"canceled_client_ids": canceled_ids,
		"cancel_errors": cancel_errors,
		"remaining_unresolved": len(remaining),
		"remaining_orders": remaining,
	}


def export_v5_run_snapshot(
	output_dir: Path,
	engine: ExecutionEngine,
	quotes: dict[str, Any],
	extra_report: dict[str, Any] | None = None,
) -> dict[str, Any]:
	"""原子导出当前持仓、委托、钱包净值与对账报告。"""
	output_dir = Path(output_dir)
	output_dir.mkdir(parents=True, exist_ok=True)
	positions = engine.ledger.positions(engine.account_id, engine.strategy_id)
	if set(positions) <= set(quotes):
		state = engine.snapshot(quotes)
	else:
		wallet = engine.ledger.wallet(engine.account_id, engine.strategy_id)
		state = {
			"cash": wallet["cash"],
			"available_cash": engine.ledger.available_cash(engine.account_id, engine.strategy_id),
			"equity": wallet["cash"] + sum(p["quantity"] * p["cost"] for p in positions.values()),
			"valuation_basis": "cost_fallback_missing_quotes",
			"positions": [
				{
					**p,
					"price": p["cost"],
					"market_value": p["quantity"] * p["cost"],
					"weight": 0.0,
					"available": engine.ledger.available_shares(engine.account_id, engine.strategy_id, s),
				}
				for s, p in sorted(positions.items())
			],
		}
	reconciliation = engine.ledger.reconciliation(engine.account_id, engine.broker.snapshot())
	orders = engine.ledger.orders(engine.account_id, engine.strategy_id)
	summary = {
		**{k: v for k, v in state.items() if k != "positions"},
		"positions_count": len(state["positions"]),
		"unresolved_count": len(engine.ledger.unresolved(engine.account_id, engine.strategy_id)),
		"reconciliation_ok": bool(reconciliation["ok"]),
		"reconciliation": reconciliation,
		"timestamp": datetime.now(SHANGHAI).isoformat(),
	}
	if extra_report:
		summary["report"] = extra_report

	with atomic_file_batch(output_dir) as batch:
		pd.DataFrame(state["positions"]).to_csv(batch.path("holdings.csv"), index=False)
		pd.DataFrame(orders).to_csv(batch.path("orders.csv"), index=False)
		batch.path("account.json").write_text(
			json.dumps(summary, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8"
		)
	return summary


def prepare_v5_daily_pipeline(
	*,
	trade_date: str | date | pd.Timestamp | None = None,
	state_dir: Path = DEFAULT_STATE_DIR,
	raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
	small_cap_data_dir: Path = DEFAULT_SMALL_CAP_DATA_DIR,
	fcf_data_dir: Path = DEFAULT_FCF_DATA_DIR,
	nikkei_code: str = DEFAULT_NIKKEI_CODE,
	skip_sync: bool = False,
	launch_date: str | None = None,
	strategy_id: str = STRATEGY_ID,
) -> dict[str, Any]:
	"""盘前一键流水线：校验交易所日历 → 增量同步数据 → 生成并原子落盘当日 V5_Blend50_QE 目标。"""
	target_day = _to_iso_day(trade_date) if trade_date is not None else datetime.now(SHANGHAI).date().isoformat()
	token = resolve_tushare_token(dotenv_path=Path(".env"))
	if not token:
		raise ValueError("请设置 TUSHARE_TOKEN 环境变量或在 .env 中配置 TUSHARE_TOKEN")
	with closing(DataHubClient(token=token)) as client:
		is_open, signal_day, trade_day = resolve_exchange_trade_dates(client, target_day)
		if not is_open or signal_day is None:
			return {"status": "non_trading_day", "trade_date": trade_day}
		sync_info: dict[str, Any] | None = None
		if not skip_sync:
			sync_info = sync_v5_daily_data(
				signal_day,
				raw_data_dir=raw_data_dir,
				small_cap_data_dir=small_cap_data_dir,
				nikkei_code=nikkei_code,
				client=client,
			)

	effective_launch = launch_date or load_or_init_launch_date(state_dir, trade_day)
	sig_ts = pd.Timestamp(signal_day).normalize()
	load_start_ts = min(sig_ts - pd.Timedelta(days=560), pd.Timestamp(effective_launch) - pd.Timedelta(days=400))
	load_start = max(load_start_ts, pd.Timestamp("2018-01-01")).strftime("%Y-%m-%d")

	market_data = load_small_cap_v3_market_data(
		raw_data_dir=raw_data_dir,
		small_cap_data_dir=small_cap_data_dir,
		fcf_data_dir=fcf_data_dir,
		load_start=load_start,
		nikkei_code=nikkei_code,
		fetch_nikkei=True,
		refresh_nikkei=False,
		include_micro_timing=True,
		include_fundamentals=True,
	)
	result = generate_v5_blend50_daily_signal(
		market_data,
		signal_date=signal_day,
		trade_date=trade_day,
		launch_date=effective_launch,
		strategy_id=strategy_id,
	)
	paths = write_v5_signal_artifacts(result, state_dir=state_dir)
	return {
		"status": "ready",
		"trade_date": trade_day,
		"signal_date": signal_day,
		"sync": sync_info,
		"signal": result.to_diagnostic_dict(),
		"artifacts": paths,
	}


def run_v5_live_quotes(service: Any, symbols: set[str], now: datetime) -> dict[str, Any]:
	"""经 DataHub (trading.yaml) 获取实时执行报价。"""
	if not symbols:
		return {}
	return live_quotes(service, symbols, now)


def open_daily_trading_context(
	factory: Callable,
	*,
	command: str,
	logger: logging.Logger,
	enable_orders: bool,
	**kwargs,
) -> tuple[PortfolioLedger, Any, Any, ExecutionEngine]:
	"""仅在未启用委托的盘后对账建连超时时重试，绝不重放同步或归档。"""
	delays = (10, 20) if command == "reconcile" and not enable_orders else ()
	for delay in delays:
		try:
			return factory(enable_orders=enable_orders, **kwargs)
		except TimeoutError as exc:
			logger.warning("对账连接超时，%d 秒后重试 | %s", delay, exc)
			time_mod.sleep(delay)
	return factory(enable_orders=enable_orders, **kwargs)


def create_v5_trading_context(
	*,
	account_id: str,
	strategy_id: str,
	ledger_path: Path,
	datahub_config: Path,
	enable_orders: bool,
) -> tuple[PortfolioLedger, Any, Any, ExecutionEngine]:
	"""统一创建共享账本、QMT 交易 Adapter、执行行情服务与执行引擎（失败安全关闭）。"""
	from src.datahub.providers.qmt_trading import QmtTradingProvider

	ledger = None
	broker = None
	service = None
	engine = None
	try:
		broker = QmtTradingProvider(account_id, enable_orders=enable_orders)
		ledger = PortfolioLedger(ledger_path)
		service = create_service(config_path=datahub_config)
		engine = ExecutionEngine(ledger, broker, strategy_id)
		return ledger, broker, service, engine
	except Exception:
		close_resources([r for r in (engine or broker, ledger, service) if r is not None])
		raise
