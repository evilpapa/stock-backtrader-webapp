"""Attack Husky R22 低回撤均衡版 (K5_ens20_pos345) 模拟实盘服务层。

核心原则：
1. 严格复用 K5_ens20_pos345 冻结规则与 17 个已训练 2026 LightGBM 模型：
   - 买入侧：双快照（09:24:54/57）量价模型 + 漂移预测限价 + 97 特征路径模型 + 122 特征深低开独立模型，
     前 5 逆波动配权（单票上限 34%），深低开确认替补第五名配 ind20（+2.0%）限价，
     主池第 3–5 名收紧至 pred_price * 1.010（pos_tight=3）。
   - 卖出侧：T+1 10:00 扩张 LightGBM 卖出模型（sell10_2026.txt）+ ml_sell_t2late 因果涨停锁仓/炸板即卖，
     T+1/T+2 封板延持、T+3 起按容量继续卖出。
2. 零框架硬依赖：lightgbm 仅在模型加载时延迟导入，Streamlit 盈亏读取路径不依赖 lightgbm。
3. 严格因果与失败关闭：仅读 T-1 收盘数据与当日实时竞价/分钟行情，经 DataHub 与共享 PortfolioLedger 执行。
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable
from contextlib import closing
from dataclasses import dataclass, field
from datetime import date, datetime
from datetime import time as dt_time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.atomic_file import atomic_file, atomic_file_batch
from src.datahub.auction_tick_repository import AuctionTickRepository
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import (
	file_sha256,
	frame_exists,
	frame_paths,
	read_frame,
	write_frame,
)
from src.datahub.models import DataKind, DataRequest
from src.datahub.ticker import TickerMapper
from src.execution_targets import iso_day
from src.trading.execution import ExecutionEngine
from src.trading.market import stock_lot
from src.trading.models import Quote
from src.trading.nav import daily_profit
from src.trading.portfolio import PortfolioLedger
from src.utils.datahub_client import DataHubClient
from src.utils.small_cap_live import (
	DEFAULT_LEDGER_PATH,
	DEFAULT_RAW_DATA_DIR,
	DEFAULT_SIM_ACCOUNT_ID,
	DEFAULT_SIM_CAPITAL,
	DEFAULT_TRADING_CONFIG,
	SHANGHAI,
	cleanup_v5_unfilled_orders,
	create_v5_trading_context,
	export_v5_run_snapshot,
	resolve_exchange_trade_dates,
	sync_v5_daily_data,
)

STRATEGY_ID = "attack_husky_k5_ens20_pos345"
HUSKY_MARKETS = ("SH", "SZ")
HUSKY_SUFFIXES = tuple(f".{market}" for market in HUSKY_MARKETS)
VARIANT_NAME = "K5_ens20_pos345"
DEFAULT_STATE_DIR = Path("data") / "trading" / STRATEGY_ID
PAPER_VERSION = "milestone-1"
MILESTONE_1_STRATEGY_ID = "attack_husky_milestone_1"
MILESTONE_2_STRATEGY_ID = "attack_husky_milestone_2"
MILESTONE_2_STATE_DIR = DEFAULT_STATE_DIR.parent / MILESTONE_2_STRATEGY_ID
PAPER_STATE_DIR = DEFAULT_STATE_DIR.parent / MILESTONE_1_STRATEGY_ID
SHADOW_V2_VOL50_VERSION = "v2_vol50_shadow"
SHADOW_V2_VOL50_STRATEGY_ID = "attack_husky_v2_vol50_shadow"
SHADOW_V2_VOL50_STATE_DIR = DEFAULT_STATE_DIR.parent / SHADOW_V2_VOL50_STRATEGY_ID
SHADOW_V2_VOL50_TILT = 0.50
HIT_MODEL_SPEC = "hit/models/{year}/hit.txt"
DEFAULT_CACHE_DIR = Path("data") / "attack_husky"
DEFAULT_MODEL_YEAR = 2026
DEFAULT_MAX_BUY_DATE = "2026-12-31"
DEEP_THRESHOLD = -0.03000001
MINUTES = 229
AM_END = 119

# ---------------------------------------------------------------------------
# 与 17 个冻结 2026 LightGBM 模型严格对齐的特征列表
# ---------------------------------------------------------------------------

VOLUME_FEATURES: tuple[str, ...] = (
	"r1", "r3", "r5", "r10", "r20", "r60", "excess", "dd", "volatility", "peak",
	"body", "upper", "lower", "range", "turn", "turn20", "activity", "relative_volume",
	"cap", "price", "amplitude", "gap_yesterday", "market", "breadth", "board20",
	"gap", "slope", "ratio", "intensity", "growth", "gap_relative", "age", "gap_vol",
	"imbalance", "pressure", "buy_depth", "sell_depth", "net_flow", "large_flow", "flow5",
	"shrink", "surge", "vol_yday", "amount20", "free_cap", "pe", "turn_f", "turn_rank",
	"preceding_peak", "prev_gap", "limit_count", "matched", "increase", "base_gap",
	"free_intensity", "typical_intensity", "gap_floor", "demand", "buy_recovery",
	"hits", "rotation", "u1", "u2", "u3", "gap_rank", "strength_rank", "imbalance_rank",
)

FLOW_BOARD_COLS: tuple[str, ...] = (
	"gap", "slope", "matched", "pressure", "imbalance", "intensity", "growth", "ratio",
)

RETENTION_FEATURES: tuple[str, ...] = VOLUME_FEATURES + (
	"change", "inflow", "delta_bid", "delta_imbalance", "recovered", "impulse",
) + tuple(f"{c}_board" for c in FLOW_BOARD_COLS)

PATH_EXTRA_FEATURES: tuple[str, ...] = (
	"ticks", "first_gap", "worst_gap", "underwater", "bid_share",
	"pressure_mean", "pressure_end", "recovery51", "late_flow", "late_move",
	"tail_move", "tail_volume", "tail_pressure", "from_low", "market_deep", "market_gap",
)

PATH_FEATURES: tuple[str, ...] = RETENTION_FEATURES + PATH_EXTRA_FEATURES

DEEP_RANK_COLS: tuple[str, ...] = (
	"free_intensity", "typical_intensity", "ratio", "slope", "imbalance",
	"limit_count", "r10", "r1", "gap", "worst_gap", "recovery51", "late_flow",
	"tail_volume", "pressure_end", "ticks", "turn_f",
)

DEEP_EXTRA_FEATURES: tuple[str, ...] = tuple(f"dp_{c}_r" for c in DEEP_RANK_COLS) + (
	"dp_was_floor", "dp_lift_floor", "dp_slope_imb", "dp_ratio_imb",
	"dp_flow_pres", "dp_hype_drop", "dp_free_imb", "dp_rec_uw", "dp_count",
)

DEEP_FEATURES: tuple[str, ...] = PATH_FEATURES + DEEP_EXTRA_FEATURES

SELL10_FEATURES: tuple[str, ...] = (
	"gap", "return30", "board20", "price", "amount", "momentum", "relative",
	"spread", "pullback", "rebound", "path_vol", "rises",
	"last1", "share1", "last5", "share5", "last10", "share10",
	"last15", "share15", "last25", "share25",
	"ret15", "rel15", "pb15", "rb15", "spread15", "mom15_30", "amt_ratio_15_30",
	"near_lu30", "hit_lu30", "sealed30",
	"mkt_gap_mean", "mkt_r30_mean", "mkt_pos30_share", "gap_vs_mkt", "r30_vs_mkt",
	"t0_day_ret", "t0_drift", "t0_gap", "t0_vol", "t0_payoff", "t0_loss", "t0_log_matched",
)

MODEL_SPECS: dict[str, str] = {
	"volume": "volume/models/{year}/q1.txt",
	"drift": "retention/models/{year}/drift.txt",
	"liquidity": "retention/models/{year}/liquidity.txt",
	"day": "retention/models/{year}/day.txt",
	"night": "retention/models/{year}/night.txt",
	"downside": "retention/models/{year}/downside.txt",
	"payoff": "path/models/{year}/payoff.txt",
	"loss": "path/models/{year}/loss.txt",
	"jump80": "path/models/{year}/jump80.txt",
	"deep_ret": "deep/models/{year}/deep_ret.txt",
	"deep_ret_abs": "deep/models/{year}/deep_ret_abs.txt",
	"deep_sweet_ret": "deep/models/{year}/deep_sweet_ret.txt",
	"deep_jump2": "deep/models/{year}/deep_jump2.txt",
	"deep_jump3": "deep/models/{year}/deep_jump3.txt",
	"deep_drift": "deep/models/{year}/deep_drift.txt",
	"deep_q80": "deep/models/{year}/deep_q80.txt",
	"sell10": "r22/sell10_{year}.txt",
}


# ---------------------------------------------------------------------------
# 1. 模型校验与延迟加载
# ---------------------------------------------------------------------------


def verify_frozen_models(
	cache_dir: Path = DEFAULT_CACHE_DIR,
	year: int = DEFAULT_MODEL_YEAR,
) -> dict[str, str]:
	"""校验 17 个冻结模型文件存在，并核对 volume/q1.txt 的 frozen.json 摘要。"""
	cache_dir = Path(cache_dir)
	resolved: dict[str, Path] = {}
	missing: list[str] = []
	for key, template in MODEL_SPECS.items():
		path = cache_dir / template.format(year=year)
		if not path.is_file():
			missing.append(str(path))
		else:
			resolved[key] = path
	if missing:
		raise FileNotFoundError(f"缺少 Attack Husky 冻结模型文件: {missing[:5]}")

	frozen_path = cache_dir / "volume" / "frozen.json"
	if frozen_path.is_file():
		frozen = json.loads(frozen_path.read_text(encoding="utf-8"))
		rel = f"models/{year}/q1.txt"
		expected_sha = frozen.get("models", {}).get(rel)
		if expected_sha:
			actual_sha = file_sha256(resolved["volume"])
			if actual_sha != expected_sha:
				raise ValueError(f"冻结模型哈希不匹配 ({rel}): actual={actual_sha} != expected={expected_sha}")
	return {k: str(v) for k, v in resolved.items()}


def load_frozen_models(
	cache_dir: Path = DEFAULT_CACHE_DIR,
	year: int = DEFAULT_MODEL_YEAR,
	*,
	keys: tuple[str, ...] | None = None,
) -> dict[str, Any]:
	"""延迟导入 lightgbm 并加载所需冻结模型。"""
	paths = verify_frozen_models(cache_dir=cache_dir, year=year)
	import lightgbm as lgb

	selected = keys or tuple(MODEL_SPECS)
	return {k: lgb.Booster(model_file=paths[k]) for k in selected}


# ---------------------------------------------------------------------------
# 2. 盘前 T-1 候选池与 20 日竞价中位数准备
# ---------------------------------------------------------------------------


def _load_trailing_daily_frames(
	raw_data_dir: Path,
	signal_date: str,
	*,
	lookback_days: int = 120,
) -> tuple[pd.DataFrame, pd.Series]:
	"""从本地 DuckDB 日频分区读取截至 signal_date（含）的近 lookback_days 个交易日行情与中证 500。"""
	raw_root = Path(raw_data_dir) / "raw"
	sig_tag = iso_day(signal_date).replace("-", "")
	daily_tags = sorted(p.stem for p in frame_paths(raw_root / "daily") if p.stem.isdigit() and p.stem <= sig_tag)
	if not daily_tags or daily_tags[-1] != sig_tag:
		raise RuntimeError(f"日频缓存未覆盖 signal_date={signal_date}（最新={daily_tags[-1] if daily_tags else None}）")
	tags = daily_tags[-lookback_days:]
	if len(tags) < 90:
		raise RuntimeError(f"日频缓存不足 90 个交易日（当前仅 {len(tags)} 日），无法构造 Attack Husky 特征")

	parts: list[pd.DataFrame] = []
	for tag in tags:
		d_df = read_frame(raw_root / "daily" / f"{tag}.duckdb").set_index("ts_code", verify_integrity=True)
		b_df = read_frame(raw_root / "daily_basic" / f"{tag}.duckdb").set_index("ts_code", verify_integrity=True)
		m_df = read_frame(raw_root / "moneyflow" / f"{tag}.duckdb").set_index("ts_code", verify_integrity=True)
		st_path = raw_root / "stock_st" / f"{tag}.duckdb"
		st_codes = set(read_frame(st_path)["ts_code"]) if frame_exists(st_path) else set()
		frame = d_df[["open", "high", "low", "close", "pre_close", "vol", "amount"]].copy()
		frame["st"] = frame.index.isin(st_codes)
		for col in ("turnover_rate", "circ_mv", "free_share", "turnover_rate_f", "pe_ttm"):
			frame[col] = b_df[col].reindex(frame.index) if col in b_df else np.nan
		if {"buy_lg_amount", "buy_elg_amount", "sell_lg_amount", "sell_elg_amount"} <= set(m_df):
			large = (m_df["buy_lg_amount"] + m_df["buy_elg_amount"] - m_df["sell_lg_amount"] - m_df["sell_elg_amount"]) * 10.0
			frame["large"] = large.reindex(frame.index)
		else:
			frame["large"] = np.nan
		frame["net"] = (m_df["net_mf_amount"] * 10.0).reindex(frame.index) if "net_mf_amount" in m_df else np.nan
		frame["date"] = pd.Timestamp(tag)
		parts.append(frame.reset_index())

	daily = pd.concat(parts, ignore_index=True)
	daily = daily[daily["ts_code"].astype(str).str.startswith(("00", "30", "60", "688"))].copy()
	daily = daily.set_index(["date", "ts_code"], verify_integrity=True).sort_index()

	idx_path = Path(raw_data_dir) / "reference" / "index_000905.SH.duckdb"
	if not frame_exists(idx_path):
		raise FileNotFoundError(f"缺少中证 500 指数缓存: {idx_path}")
	idx_df = read_frame(idx_path)
	idx_df["trade_date"] = pd.to_datetime(idx_df["trade_date"]).dt.normalize()
	index_close = idx_df.set_index("trade_date")["close"].sort_index()
	index_close = index_close.loc[index_close.index <= pd.Timestamp(sig_tag)].tail(lookback_days)
	if index_close.empty or index_close.index[-1] != pd.Timestamp(sig_tag):
		raise RuntimeError(f"中证 500 指数缓存未覆盖 signal_date={signal_date}")
	return daily, index_close


def _trading_dates(series: pd.Series) -> pd.Series:
	if pd.api.types.is_integer_dtype(series):
		series = series.astype(str)
	dates = pd.to_datetime(series, errors="coerce")
	if dates.dt.tz is not None:
		dates = dates.dt.tz_convert(SHANGHAI).dt.tz_localize(None)
	return dates.dt.normalize()


def _load_prior_auction_medians(
	trade_date: str,
	*,
	cache_dir: Path = DEFAULT_CACHE_DIR,
	state_dir: Path = DEFAULT_STATE_DIR,
	window: int = 20,
	calendar: pd.DatetimeIndex | None = None,
	symbols: tuple[str, ...] = (),
) -> pd.DataFrame:
	"""Compute prior medians on complete windows, deduplicating each cutoff separately."""
	today = pd.Timestamp(iso_day(trade_date))
	if window < 1:
		raise ValueError("window must be positive")
	full_paths = [cache_dir / f"auction{today.year}.duckdb", cache_dir / "volume/auction_dec.duckdb"]
	if today.month <= 2:
		full_paths.insert(0, cache_dir / f"auction{today.year - 1}.duckdb")
	r22_hist_dir = cache_dir / "r22/auction_history"
	r22_paths = (
		[
			path for path in sorted(frame_paths(r22_hist_dir))
			if len(path.stem) == 8 and path.stem.isdigit() and path.stem < today.strftime("%Y%m%d")
		]
		if r22_hist_dir.is_dir()
		else []
	)
	state_hist_dir = state_dir / "auction_history"
	state_paths = (
		[
			path for path in sorted(frame_paths(state_hist_dir))
			if len(path.stem) == 8 and path.stem.isdigit() and path.stem < today.strftime("%Y%m%d")
		]
		if state_hist_dir.is_dir()
		else []
	)
	fields = ["prior_matched_54", "prior_matched_57"]

	def matched(df):
		part = df[["date", "ts_code"]].copy()
		part["date"] = _trading_dates(part.date)
		for cutoff, column in zip((54, 57), fields, strict=True):
			price, size = f"last{cutoff}", f"bid_size1{cutoff}"
			part[column] = np.nan
			if {price, size}.issubset(df):
				value = pd.to_numeric(df[price], errors="coerce") * pd.to_numeric(df[size], errors="coerce") * 100
				part[column] = value.where(value.gt(0) & np.isfinite(value))
		return part.loc[part.date.lt(today)].dropna(subset=fields, how="all")

	frames = []
	archive_dates: set[pd.Timestamp] = set()
	for is_archive, group in ((False, state_paths), (False, r22_paths), (True, full_paths)):
		for path in group:
			if frame_exists(path):
				df = read_frame(path)
				if {"date", "ts_code"}.issubset(df):
					part = matched(df)
					frames.append(part)
					if is_archive and not part.empty:
						archive_dates.update(part.date.unique())
	combined = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=["date", "ts_code", *fields])
	if calendar is None:
		calendar = pd.DatetimeIndex(combined.date.unique()).sort_values()
	days = calendar[calendar < today][-window:]
	recent = combined.loc[combined.date.isin(days)]
	missing_days = set(days.difference(recent.date))

	def _csv_cache_needs_rebuild(day_ts: pd.Timestamp, csv_file: Path) -> bool:
		if day_ts in archive_dates:
			return False
		tag_str = day_ts.strftime("%Y%m%d")
		cache_file = r22_hist_dir / f"{tag_str}.duckdb"
		meta_file = r22_hist_dir / f"{tag_str}.meta.json"
		if not frame_exists(cache_file):
			return True
		if not meta_file.is_file():
			return True
		try:
			meta = json.loads(meta_file.read_text(encoding="utf-8"))
		except Exception:
			return True
		return not meta.get("complete") or meta.get("csv_sha256") != file_sha256(csv_file)

	candidate_days = sorted(set(days)) if symbols else sorted(missing_days)
	for day in candidate_days:
		tag = day.strftime("%Y%m%d")
		mandatory = day in missing_days
		with closing(AuctionTickRepository()) as repo:
			csv_file = repo.csv_path(tag)
			has_csv = bool(symbols and csv_file.is_file())
			if not has_csv:
				if mandatory:
					raise ValueError(f"缺失竞价交易日 {tag}")
				continue
			if not mandatory and not _csv_cache_needs_rebuild(day, csv_file):
				continue
			csv_sha = file_sha256(csv_file)
			# 始终优先解析完整全市场 CSV 分区（symbols=()），避免按子集查询后污染日期级缓存；
			# 若外部历史 CSV 含北交所同秒冲突报价，则退化为仅按沪深标的集合读取。
			request = DataRequest(symbols=(), start=tag, end=tag, frequency="tick", adjust="none")
			complete_cache = True
			try:
				raw = repo.query(DataKind.TICK, request).data.rename(columns={"security_id": "ts_code"})
			except ValueError as exc:
				if "同一证券时间戳存在不同报价" not in str(exc) or not symbols:
					raise
				sh_sz = tuple(sorted({str(code) for code in symbols if str(code).endswith((".SH", ".SZ"))}))
				if not sh_sz:
					raise
				fallback_req = DataRequest(symbols=sh_sz, start=tag, end=tag, frequency="tick", adjust="none")
				raw = repo.query(DataKind.TICK, fallback_req).data.rename(columns={"security_id": "ts_code"})
				complete_cache = len(sh_sz) >= 1000
		collector = AuctionCollector(tag)
		collector.ingest(raw)
		frozen, _ = collector.build_snapshots()
		part = matched(frozen) if not frozen.empty else pd.DataFrame(columns=["date", "ts_code", *fields])
		if part.empty:
			if mandatory:
				raise ValueError(f"无有效历史竞价 {tag}")
			continue
		r22_hist_dir.mkdir(parents=True, exist_ok=True)
		write_frame(r22_hist_dir / f"{tag}.duckdb", frozen)
		with atomic_file(r22_hist_dir / f"{tag}.meta.json") as staged:
			staged.write_text(
				json.dumps({"complete": complete_cache, "csv_sha256": csv_sha, "symbols": int(part["ts_code"].nunique())}, indent=2) + "\n",
				encoding="utf-8",
			)
		keep = recent.loc[recent.date.ne(day)]
		recent = part.reset_index(drop=True) if keep.empty else pd.concat([keep, part], ignore_index=True)
	if recent.empty:
		return pd.DataFrame(columns=["ts_code", *fields])
	unique = recent.groupby(["date", "ts_code"], sort=False)[fields].last()
	groups = unique.groupby(level="ts_code")
	return groups.median().where(groups.count().eq(window)).reset_index()


def build_premarket_candidates(
	daily: pd.DataFrame,
	index_close: pd.Series,
	*,
	trade_date: str,
	prior_medians: pd.DataFrame | None = None,
) -> pd.DataFrame:
	"""基于截至 T-1 收盘的日线面板计算 T 日盘前候选池及全部日频特征（与 attack_husky_panel 完全同口径）。"""
	trade_ts = pd.Timestamp(iso_day(trade_date)).normalize()
	dates = index_close.index

	def wide(name: str) -> pd.DataFrame:
		return daily[name].unstack().reindex(dates)

	def row_rank(frame: pd.DataFrame) -> pd.DataFrame:
		return frame.rank(axis=1, pct=True)

	close = wide("close")
	pre_close = wide("pre_close")
	amount = wide("amount")
	turnover = wide("turnover_rate")
	opening = wide("open")
	high, low = wide("high"), wide("low")
	price_return = close / pre_close - 1.0
	adjusted = (1.0 + price_return).cumprod()
	spread = (high - low).replace(0, np.nan)
	cap = row_rank(wide("circ_mv"))
	avg = amount.rolling(20).mean()
	turn20 = turnover.rolling(20).mean()
	vol = price_return.rolling(20).std()
	peak = price_return.rolling(20).max()
	ret3 = adjusted / adjusted.shift(3) - 1.0
	ret5 = adjusted / adjusted.shift(5) - 1.0
	ret10 = adjusted / adjusted.shift(10) - 1.0
	ret20 = adjusted / adjusted.shift(20) - 1.0
	ret60 = adjusted / adjusted.shift(60) - 1.0
	excess = ret5.sub(index_close.pct_change(5), axis=0)
	drawdown = adjusted / adjusted.rolling(10).max() - 1.0
	upper = (high - np.maximum(opening, close)) / spread
	activity = row_rank(amount).rolling(20).max()
	observations = close.rolling(90).count()
	enough = observations.ge(80) & close.rolling(20).count().eq(20)
	eligible = enough & (cap > 0.10) & wide("st").eq(False) & turnover.notna() & (amount > 0)
	active = (peak > 0.05) & (activity > 0.8)
	u1 = active & (drawdown >= -0.12) & (drawdown <= -0.04) & (ret3 < 0)
	disagreement = (amount > 1.3 * avg) & ((close / opening < 0.97) | (upper > 0.5))
	u2 = (price_return.rolling(10).max() >= 0.08) & (drawdown > -0.15) & disagreement.rolling(3).max().eq(1)
	u3 = (excess < -0.04) & (row_rank(avg) > 0.7) & (row_rank(turn20) > 0.6) & (row_rank(vol) > 0.6) & (ret60 > -0.20)
	rotation = (row_rank(turn20) > 0.7) & (row_rank(avg) > 0.5) & (drawdown < -0.02)
	universe = eligible & (active | u2 | u3 | rotation)

	last_row = len(dates) - 1
	cols = np.flatnonzero(universe.iloc[last_row].to_numpy())
	if len(cols) == 0:
		return pd.DataFrame(columns=["date", "ts_code"])

	codes = close.columns[cols]
	signals = pd.DataFrame({"date": trade_ts, "ts_code": codes})

	def take(matrix: pd.DataFrame) -> np.ndarray:
		return matrix.to_numpy()[last_row, cols]

	volume = wide("vol")
	typical = volume.rolling(20).median()
	code_series = pd.Series(codes.astype(str))
	growth_arr = code_series.str.startswith(("688", "30")).to_numpy()
	# 历史涨停近似阈值与 scripts/attack_husky/r02_volume_data.py 的 build 一致
	upper_est = np.floor(pre_close.to_numpy() * np.where(close.columns.str.startswith(("688", "30")), 120, 110) + 0.500001) / 100.0
	limit_hit = pd.DataFrame((close.to_numpy() >= upper_est - 0.0001).astype(float), index=dates, columns=close.columns)

	for name, matrix in {
		"active": active, "u1": u1, "u2": u2, "u3": u3, "rotation": rotation,
		"r1": price_return, "r3": ret3, "r5": ret5, "r10": ret10, "r20": ret20, "r60": ret60,
		"excess": excess, "dd": drawdown, "volatility": vol, "peak": peak,
		"upper": upper, "turn": turnover, "turn20": turn20, "activity": activity,
		"cap": cap, "price": close, "amount": amount,
		"body": close / opening - 1.0,
		"lower": (np.minimum(close, opening) - low) / spread,
		"range": (high - low) / close,
		"relative_volume": amount / avg,
		"amplitude": ((high - low) / close).rolling(20).mean(),
		"gap_yesterday": opening / pre_close - 1.0,
		"large_flow": wide("large") / amount,
		"net_flow": wide("net") / amount,
		"flow5": (wide("large") / amount).rolling(5).mean(),
		"observations": observations,
		"shrink": volume.rolling(3).mean() / typical,
		"surge": volume.rolling(20).max() / typical,
		"vol_yday": volume / typical,
		"amount20": avg,
		"free_cap": wide("free_share") * close,
		"pe": wide("pe_ttm"),
		"turn_f": wide("turnover_rate_f"),
		"turn_rank": row_rank(turnover),
		"preceding_peak": price_return.rolling(5).max(),
		"prev_gap": (opening / pre_close - 1.0).rolling(5).mean(),
		"limit_count": limit_hit.rolling(30, min_periods=20).sum(),
	}.items():
		signals[name] = take(matrix)

	signals["market"] = float(index_close.pct_change(5).iloc[last_row])
	row_rets = price_return.iloc[last_row]
	signals["breadth"] = float(row_rets.gt(0).sum() / max(int(row_rets.count()), 1))
	signals["board20"] = growth_arr
	signals["star"] = code_series.str.startswith("688").to_numpy()
	signals["hits"] = signals[["u1", "u2", "u3"]].astype(int).sum(axis=1)
	signals["old_pool"] = signals["hits"].gt(0) & signals["observations"].eq(90)
	signals["pool"] = signals["hits"].gt(0) | signals["rotation"].astype(bool)

	if prior_medians is not None and not prior_medians.empty:
		signals = signals.merge(prior_medians, on="ts_code", how="left")
	else:
		signals["prior_matched_54"] = np.nan
		signals["prior_matched_57"] = np.nan
	return signals.replace([np.inf, -np.inf], np.nan).reset_index(drop=True)


def prepare_attack_husky_daily_pipeline(
	*,
	trade_date: str | date | pd.Timestamp | None = None,
	state_dir: Path = DEFAULT_STATE_DIR,
	raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
	cache_dir: Path = DEFAULT_CACHE_DIR,
	skip_sync: bool = False,
	model_year: int = DEFAULT_MODEL_YEAR,
	verify_models: bool = True,
) -> dict[str, Any]:
	"""盘前准备：校验交易所日历 → 增量同步日频 → 校验冻结模型 → 生成并原子保存当日候选池。"""
	target_day = iso_day(trade_date) if trade_date is not None else datetime.now(SHANGHAI).date().isoformat()
	token = resolve_tushare_token(dotenv_path=Path(".env"))
	if not token:
		raise ValueError("缺少 TUSHARE_TOKEN，无法校验日历与同步数据")
	with closing(DataHubClient(token=token)) as client:
		is_open, signal_day, trade_day = resolve_exchange_trade_dates(client, target_day)
		if not is_open or signal_day is None:
			return {"status": "non_trading_day", "trade_date": trade_day}
		sync_info = None
		if not skip_sync:
			sync_info = sync_v5_daily_data(signal_day, raw_data_dir=raw_data_dir, client=client)

	model_paths = verify_frozen_models(cache_dir=cache_dir, year=model_year) if verify_models else {}
	daily, index_close = _load_trailing_daily_frames(raw_data_dir, signal_day)
	prior_medians = _load_prior_auction_medians(
		trade_day, cache_dir=cache_dir, state_dir=state_dir, calendar=index_close.index,
		symbols=tuple(daily.index.get_level_values("ts_code").unique()),
	)
	candidates = build_premarket_candidates(daily, index_close, trade_date=trade_day, prior_medians=prior_medians)

	day_tag = trade_day.replace("-", "")
	state_dir = Path(state_dir)
	state_dir.mkdir(parents=True, exist_ok=True)
	premarket_path = state_dir / f"premarket_{day_tag}.duckdb"
	write_frame(premarket_path, candidates)
	meta = {
		"strategy_id": STRATEGY_ID,
		"variant": VARIANT_NAME,
		"trade_date": trade_day,
		"signal_date": signal_day,
		"candidate_count": len(candidates),
		"snapshot_version": 22,
		"old_pool_count": int(candidates["old_pool"].sum()) if "old_pool" in candidates else 0,
		"prior_57_coverage": int(candidates["prior_matched_57"].notna().sum()) if "prior_matched_57" in candidates else 0,
		"models_verified": len(model_paths),
		"premarket_path": str(premarket_path),
		"prepared_at": datetime.now(SHANGHAI).isoformat(),
	}
	with atomic_file(state_dir / f"premarket_{day_tag}.json") as staged:
		staged.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
	return {"status": "ready", "sync": sync_info, **meta}


# ---------------------------------------------------------------------------
# 3. 实时集合竞价（09:20–09:24:57）采集器与 K5_ens20_pos345 实时打分
# ---------------------------------------------------------------------------


def _md_time_int(ts: datetime) -> int:
	local = ts.astimezone(SHANGHAI)
	return local.hour * 10_000_000 + local.minute * 100_000 + local.second * 1_000 + local.microsecond // 1_000


def parse_realtime_auction_ticks(
	ticks_df: pd.DataFrame,
	limits: dict[str, tuple[float, float]] | None = None,
) -> pd.DataFrame:
	"""将 DataHub service.get_realtime() 的返回解析为标准集合竞价 L1/L2 快照表。"""
	columns = [
		"ts_code", "trade_date", "md_time", "last", "bid1", "ask1", "bid_size1", "ask_size1",
		"bid_size2", "ask_size2", "pre_close", "min", "max",
	]
	if ticks_df is None or ticks_df.empty:
		return pd.DataFrame(columns=columns)
	exec_state = ticks_df.attrs.get("execution_state", {})
	rows: list[dict[str, Any]] = []
	for row in ticks_df.itertuples(index=False):
		code = TickerMapper.normalize(str(row.symbol))
		st_info = exec_state.get(code, {})
		bids = list(st_info.get("bid_prices") or [])
		asks = list(st_info.get("ask_prices") or [])
		bvols = list(st_info.get("bid_vols") or [])
		avols = list(st_info.get("ask_vols") or [])
		bid1 = float(bids[0]) if len(bids) >= 1 and bids[0] is not None else np.nan
		ask1 = float(asks[0]) if len(asks) >= 1 and asks[0] is not None else np.nan
		bid_size1 = float(bvols[0]) if len(bvols) >= 1 and bvols[0] is not None else np.nan
		ask_size1 = float(avols[0]) if len(avols) >= 1 and avols[0] is not None else np.nan
		bid_size2 = float(bvols[1]) if len(bvols) >= 2 and bvols[1] is not None else 0.0
		ask_size2 = float(avols[1]) if len(avols) >= 2 and avols[1] is not None else 0.0
		raw_last = st_info.get("last_price")
		if raw_last is None or pd.isna(raw_last) or float(raw_last) <= 0:
			raw_last = row.close if (row.close is not None and pd.notna(row.close) and float(row.close) > 0) else bid1
		last_px = float(raw_last) if raw_last is not None and pd.notna(raw_last) else np.nan
		raw_pc = st_info.get("last_close")
		pre_close = float(raw_pc) if raw_pc is not None and pd.notna(raw_pc) and float(raw_pc) > 0 else float(row.pre_close) if pd.notna(row.pre_close) else np.nan
		if limits and code in limits:
			lo, hi = limits[code]
		elif np.isfinite(pre_close) and pre_close > 0:
			mult = 0.20 if code.startswith(("688", "30")) else 0.10
			hi = math.floor(pre_close * (1.0 + mult) * 100 + 0.500001) / 100.0
			lo = math.floor(pre_close * (1.0 - mult) * 100 + 0.500001) / 100.0
		else:
			lo, hi = np.nan, np.nan
		stamp = pd.to_datetime(getattr(row, "datetime", None), errors="coerce")
		if pd.isna(stamp):
			tick_trade_date: str | None = None
			md_time_val: int | float = np.nan
		else:
			local_stamp = stamp.tz_localize(SHANGHAI) if stamp.tzinfo is None else stamp.tz_convert(SHANGHAI)
			tick_trade_date = local_stamp.date().isoformat()
			md_time_val = _md_time_int(local_stamp.to_pydatetime())
		rows.append({
			"ts_code": code,
			"trade_date": tick_trade_date,
			"md_time": md_time_val,
			"last": last_px,
			"bid1": bid1,
			"ask1": ask1,
			"bid_size1": bid_size1,
			"ask_size1": ask_size1,
			"bid_size2": bid_size2,
			"ask_size2": ask_size2,
			"pre_close": pre_close,
			"min": lo,
			"max": hi,
		})
	return pd.DataFrame(rows, columns=columns)


class AuctionCollector:
	"""采集 09:20:00–09:24:57 竞价快照，生成与离线研究完全一致的路径表与 54s/57s 冻结快照。"""

	def __init__(self, trade_date: str) -> None:
		self.trade_date = iso_day(trade_date)
		self.trade_ts = pd.Timestamp(self.trade_date).normalize()
		self._records: list[pd.DataFrame] = []

	def ingest(self, ticks: pd.DataFrame) -> int:
		if ticks is None or ticks.empty:
			return 0
		date_mask = pd.Series(True, index=ticks.index)
		for col in ("trade_date", "date", "datetime", "md_date"):
			if col in ticks:
				date_mask &= _trading_dates(ticks[col]).eq(self.trade_ts)

		valid = ticks.loc[
			date_mask
			& ticks["md_time"].between(92000000, 92457000)
			& ticks["last"].gt(0)
			& ticks["pre_close"].gt(0)
			& ticks["bid1"].eq(ticks["ask1"])
			& ticks["bid1"].eq(ticks["last"])
			& ticks["bid_size1"].eq(ticks["ask_size1"])
			& ticks["bid_size1"].gt(0)
			& ticks["bid_size2"].ge(0)
			& ticks["ask_size2"].ge(0)
			& ticks["min"].gt(0)
			& ticks["last"].between(ticks["min"], ticks["max"])
		].copy()
		if not valid.empty:
			self._records.append(valid)
		return len(valid)

	def matched_symbols(self) -> set[str]:
		"""有过有效匹配的证券，供诊断跨时点沿用的影响。"""
		return {symbol for part in self._records for symbol in part.ts_code.unique()}

	def build_snapshots(self) -> tuple[pd.DataFrame, pd.DataFrame]:
		"""返回 (frozen_ticks_row_per_stock, path_features_df)。"""
		if not self._records:
			return pd.DataFrame(columns=["ts_code"]), pd.DataFrame(columns=["ts_code"])
		all_ticks = pd.concat(self._records, ignore_index=True).sort_values("md_time", kind="stable")
		all_ticks = all_ticks.drop_duplicates(["ts_code", "md_time"], keep="last")

		# 1. base (09:23:30..09:24:00), 54s (09:24:39..09:24:54), 57s (09:24:42..09:24:57)
		out: pd.DataFrame | None = None
		for suffix, cutoff, earliest in (
			("base", 92400000, 92330000),
			("54", 92454000, 92439000),
			("57", 92457000, 92442000),
		):
			latest = (
				all_ticks.loc[all_ticks["md_time"].between(earliest, cutoff)]
				.drop_duplicates("ts_code", keep="last")
				.set_index("ts_code")
			)
			cols = ["last", "bid_size1"] if suffix == "base" else [
				"last", "bid_size1", "bid_size2", "ask_size2", "pre_close", "min", "max", "md_time",
			]
			part = latest[cols].add_suffix(suffix)
			out = part if out is None else out.join(part, how="outer")
		frozen = out.rename_axis("ts_code").reset_index() if out is not None else pd.DataFrame(columns=["ts_code"])
		frozen["date"] = self.trade_ts

		# 2. 09:20:00..09:24:51 路径特征（与 scripts/attack_husky/r12_path.py 的 snapshot_path 同口径）
		live = all_ticks.loc[all_ticks["md_time"].between(92000000, 92451000)].copy()
		if live.empty:
			return frozen, pd.DataFrame(columns=["ts_code"])
		live["jump"] = live["last"] / live["pre_close"] - 1.0
		live["deep"] = live["jump"].lt(DEEP_THRESHOLD)
		live["pressure"] = (live["bid_size2"] - live["ask_size2"]) / (live["bid_size1"] + live["bid_size2"] + live["ask_size2"])
		live["bid"] = live["pressure"].gt(0)
		by_stock = live.groupby("ts_code")
		path = by_stock.agg(
			ticks=("jump", "size"),
			first_gap=("jump", "first"),
			worst_gap=("jump", "min"),
			underwater=("deep", "mean"),
			bid_share=("bid", "mean"),
			pressure_mean=("pressure", "mean"),
		)
		last_obs = by_stock.tail(1).set_index("ts_code")
		prev_obs = live.loc[live["md_time"].le(92430000)].drop_duplicates("ts_code", keep="last").set_index("ts_code")
		path["pressure_end"] = last_obs["pressure"]
		path["recovery51"] = last_obs["jump"] - path["worst_gap"]
		path["late_flow"] = last_obs["bid_size1"] / prev_obs["bid_size1"].reindex(path.index) - 1.0
		path["late_move"] = last_obs["last"] / prev_obs["last"].reindex(path.index) - 1.0
		path["price51"] = last_obs["last"]
		path["amount51"] = last_obs["last"] * last_obs["bid_size1"] * 100.0
		path_df = path.rename_axis("ts_code").reset_index()
		path_df["date"] = self.trade_ts
		return frozen, path_df


def _build_cutoff_panel(premarket: pd.DataFrame, frozen: pd.DataFrame, cutoff: int) -> pd.DataFrame:
	"""将盘前 T-1 候选表与单时点（54 或 57）竞价快照拼装为模型输入表。"""
	suffix = str(cutoff)
	req = [f"last{suffix}", f"bid_size1{suffix}", f"bid_size2{suffix}", f"ask_size2{suffix}",
	       f"pre_close{suffix}", f"min{suffix}", f"max{suffix}", f"md_time{suffix}"]
	if frozen.empty or not set(req) <= set(frozen):
		return pd.DataFrame()
	base_cols = [c for c in ("lastbase", "bid_size1base") if c in frozen]
	merged = premarket.merge(frozen[["ts_code", *req, *base_cols]], on="ts_code", how="inner")
	if merged.empty:
		return merged
	price = pd.to_numeric(merged[f"last{suffix}"], errors="coerce")
	volume = pd.to_numeric(merged[f"bid_size1{suffix}"], errors="coerce")
	buy2 = pd.to_numeric(merged[f"bid_size2{suffix}"], errors="coerce").fillna(0.0)
	sell2 = pd.to_numeric(merged[f"ask_size2{suffix}"], errors="coerce").fillna(0.0)
	ref = pd.to_numeric(merged[f"pre_close{suffix}"], errors="coerce")
	ceiling = pd.to_numeric(merged[f"max{suffix}"], errors="coerce")
	floor_px = pd.to_numeric(merged[f"min{suffix}"], errors="coerce")
	md_time = pd.to_numeric(merged[f"md_time{suffix}"], errors="coerce")
	lastbase = pd.to_numeric(merged["lastbase"], errors="coerce") if "lastbase" in merged else pd.Series(np.nan, index=merged.index)
	volbase = pd.to_numeric(merged["bid_size1base"], errors="coerce") if "bid_size1base" in merged else pd.Series(np.nan, index=merged.index)

	matched = price * volume * 100.0
	prior = pd.to_numeric(merged.get(f"prior_matched_{cutoff}", np.nan), errors="coerce")

	out = merged.copy()
	out["reference"] = ref
	out["ceiling"] = ceiling
	out["floor"] = floor_px
	out["indicative"] = price
	out["matched"] = matched
	out["gap"] = price / ref - 1.0
	out["slope"] = price / lastbase - 1.0
	out["ratio"] = matched / prior
	out["intensity"] = price * volume / (10.0 * out["amount"])
	out["growth"] = volume / volbase - 1.0
	out["gap_relative"] = out["gap"] - out["gap"].median()
	out["age"] = (92400000.0 + 1000.0 * cutoff - md_time) / 1000.0
	out["gap_vol"] = out["gap"] / out["volatility"]
	out["imbalance"] = (buy2 - sell2) / (volume + buy2 + sell2)
	out["pressure"] = (buy2 - sell2) / volume
	out["buy_depth"] = buy2 / volume
	out["sell_depth"] = sell2 / volume
	out["increase"] = matched - lastbase * volbase * 100.0
	out["base_gap"] = lastbase / ref - 1.0
	out["free_intensity"] = matched / (out["free_cap"] * 10000.0)
	out["typical_intensity"] = matched / (out["amount20"] * 1000.0)
	out["gap_floor"] = price / floor_px - 1.0
	out["demand"] = matched * out["pressure"]
	out["buy_recovery"] = out["slope"] * out["intensity"]
	out["wide_limit"] = np.minimum(ceiling, np.floor(ref * 103.0 + 1e-7) / 100.0)
	out["limit"] = out["wide_limit"]
	out["valid"] = out["ratio"].notna() & out["slope"].notna() & out["gap"].le(0.03000001)
	out = out.loc[out["valid"] & out["pool"].astype(bool)].copy().reset_index(drop=True)
	if out.empty:
		return out
	out[["gap_rank", "strength_rank", "imbalance_rank"]] = out[["gap", "typical_intensity", "imbalance"]].rank(pct=True)
	return out.replace([np.inf, -np.inf], np.nan)


def _volume_rule_scores(frame: pd.DataFrame) -> pd.DataFrame:
	data = frame.copy()
	fields = ["surge", "shrink", "turn20", "ratio", "intensity", "increase", "slope", "gap", "imbalance"]
	r = data[fields].rank(pct=True).fillna(0.5)
	data["history"] = (r["surge"] + (1.0 - r["shrink"]) + r["turn20"]) / 3.0
	data["auction_score"] = (r["ratio"] + r["intensity"] + r["increase"]) / 3.0
	data["mix"] = 0.3 * data["history"] + 0.5 * data["auction_score"] + 0.1 * r["slope"] + 0.1 * (1.0 - r["gap"])
	return data


def _add_trajectory_features(late: pd.DataFrame, early: pd.DataFrame) -> pd.DataFrame:
	out = late.copy()
	e = early.set_index("ts_code").reindex(out["ts_code"]).reset_index(drop=True)
	out["change"] = out["indicative"] / e["indicative"] - 1.0
	out["inflow"] = out["matched"] / e["matched"] - 1.0
	out["delta_bid"] = out["demand"] - e["demand"]
	out["delta_imbalance"] = out["imbalance"] - e["imbalance"]
	out["recovered"] = out["slope"] / out["base_gap"].abs().clip(lower=0.005)
	out["impulse"] = out["inflow"] * out["change"]
	for col in FLOW_BOARD_COLS:
		out[f"{col}_board"] = out.groupby("board20")[col].rank(pct=True)
	return out.replace([np.inf, -np.inf], np.nan)


def _add_path_features(pool: pd.DataFrame, path_df: pd.DataFrame) -> pd.DataFrame:
	if path_df.empty:
		frame = pool.copy()
		for col in (*PATH_EXTRA_FEATURES, "price51", "amount51"):
			frame[col] = np.nan
	else:
		path_cols = [c for c in path_df.columns if c != "date"]
		frame = pool.merge(path_df[path_cols], on="ts_code", how="left", validate="one_to_one")
	frame["tail_move"] = frame["indicative"] / frame["price51"] - 1.0
	frame["tail_volume"] = frame["matched"] / frame["amount51"] - 1.0
	frame["tail_pressure"] = frame["imbalance"] - frame["pressure_end"]
	frame["from_low"] = frame["gap"] - frame["worst_gap"]
	frame["market_gap"] = float(frame["gap"].median())
	frame["market_deep"] = float(frame["gap"].lt(DEEP_THRESHOLD).mean())
	return frame.replace([np.inf, -np.inf], np.nan)


def _add_deep_features(deep_df: pd.DataFrame) -> pd.DataFrame:
	df = deep_df.copy()
	for col in DEEP_RANK_COLS:
		df[f"dp_{col}_r"] = df[col].rank(pct=True) if col in df else np.nan
	board20 = df["board20"].astype(bool)
	floor_gap = np.where(board20, -0.195, -0.095)
	df["dp_was_floor"] = (df["worst_gap"] <= floor_gap).astype(float)
	df["dp_lift_floor"] = df["gap"] - np.where(board20, -0.20, -0.10)
	df["dp_slope_imb"] = df["slope"] * df["imbalance"]
	df["dp_ratio_imb"] = np.log1p(df["ratio"].clip(lower=0)) * df["imbalance"]
	df["dp_flow_pres"] = df["late_flow"] * df["pressure_end"]
	df["dp_hype_drop"] = df["limit_count"] * (-df["r1"].clip(upper=0))
	df["dp_free_imb"] = np.log1p(df["free_intensity"].clip(lower=0)) * df["imbalance"]
	df["dp_rec_uw"] = df["recovery51"] * df["underwater"]
	df["dp_count"] = float(len(df))
	return df.replace([np.inf, -np.inf], np.nan)


def _predict_booster(model: Any, frame: pd.DataFrame, features: tuple[str, ...]) -> np.ndarray:
	cols = list(model.feature_name()) if hasattr(model, "feature_name") else list(features)
	matrix = frame[cols] if hasattr(model, "feature_name") else frame.reindex(columns=cols)
	arr = matrix.to_numpy(dtype=np.float64, copy=False) if isinstance(matrix, pd.DataFrame) else matrix
	try:
		return np.asarray(model.predict(arr, num_threads=4, validate_features=False), dtype=float)
	except TypeError:
		try:
			return np.asarray(model.predict(matrix, num_threads=4), dtype=float)
		except TypeError:
			return np.asarray(model.predict(matrix), dtype=float)


def prepare_early_cutoff_panel(
	premarket: pd.DataFrame,
	frozen: pd.DataFrame,
	models: dict[str, Any],
) -> pd.DataFrame:
	"""在 09:24:54.5 预计算 54s 截面特征与 volume 打分，减轻 09:24:57 关键路径耗时。"""
	early = _build_cutoff_panel(premarket, frozen, 54)
	if early.empty:
		return early
	early["score"] = _predict_booster(models["volume"], early, VOLUME_FEATURES)
	return early


def score_auction_shortlist(
	premarket,
	frozen,
	path_df,
	models,
	*,
	precomputed_early: pd.DataFrame | None = None,
) -> pd.DataFrame:
	"""共用竞价打分，保留独立深低开和确认池的重复席位。"""
	early = precomputed_early.copy() if precomputed_early is not None else _build_cutoff_panel(premarket, frozen, 54)
	late = _build_cutoff_panel(premarket, frozen, 57)
	if early.empty or late.empty:
		return pd.DataFrame()

	if "score" not in early.columns:
		early["score"] = _predict_booster(models["volume"], early, VOLUME_FEATURES)
	late["score"] = _predict_booster(models["volume"], late, VOLUME_FEATURES)
	joint = late[["ts_code", "score"]].merge(
		early[["ts_code", "score"]], on="ts_code", how="inner", suffixes=("", "_early"),
	)
	joint["score"] = (joint["score"] + joint["score_early"]) / 2.0
	score_map = joint.set_index("ts_code")["score"]

	pool = _add_trajectory_features(late, early)
	pool["shared"] = pool["ts_code"].isin(score_map.index)
	pool["score"] = pool["ts_code"].map(score_map)

	for target in ("drift", "liquidity", "day", "night", "downside"):
		pool[f"pred_{target}"] = _predict_booster(models[target], pool, RETENTION_FEATURES)
	pool["pred_price"] = (pool["indicative"] * (1.0 + pool["pred_drift"])).clip(lower=pool["floor"], upper=pool["ceiling"]).round(2)
	pool["pred_amount"] = pool["matched"] * np.exp(pool["pred_liquidity"])
	pool["adjusted"] = pool["pred_day"] - pool["pred_drift"]

	frame = _add_path_features(pool, path_df)
	for target in ("payoff", "loss", "jump80"):
		frame[target] = _predict_booster(models[target], frame, PATH_FEATURES)

	eligible = frame.loc[frame["shared"] & (frame["price"] >= 2.0)].copy()
	if eligible.empty:
		return pd.DataFrame()

	# 1. 主池 Top-20
	core_src = eligible.loc[eligible["gap"].ge(DEEP_THRESHOLD) & eligible["old_pool"].astype(bool)].copy()
	if core_src.empty:
		return pd.DataFrame()
	core = _volume_rule_scores(core_src)
	ranks = core[["score", "mix", "adjusted"]].rank(pct=True)
	core["priority"] = 0.75 * ranks[["score", "mix"]].mean(axis=1) + 0.25 * ranks["adjusted"]
	top_core = core.sort_values(["priority", "ts_code"], ascending=[False, True]).head(20).copy()
	top_core["slot"] = np.arange(1, len(top_core) + 1)
	if "hit" in models:
		top_core["hit_prob"] = _predict_booster(models["hit"], top_core, PATH_FEATURES)

	# 2. 深低开独立模型 Top-5 及确认池 Top-3 (imbalance > 0 & slope > 0)
	deep_src = eligible.loc[eligible["gap"].lt(DEEP_THRESHOLD)].copy().reset_index(drop=True)
	top_deep = pd.DataFrame()
	top_conf = pd.DataFrame()
	if not deep_src.empty:
		deep = _add_deep_features(deep_src)
		for target in ("deep_ret", "deep_ret_abs", "deep_sweet_ret", "deep_jump2", "deep_jump3", "deep_drift", "deep_q80"):
			deep[target] = _predict_booster(models[target], deep, DEEP_FEATURES)
		dranks = deep[["deep_ret", "deep_sweet_ret", "deep_jump3", "deep_drift"]].rank(pct=True)
		deep["deep_score"] = 0.65 * dranks["deep_ret"] + 0.20 * dranks["deep_sweet_ret"] + 0.15 * (1.0 - dranks["deep_jump3"])
		top_deep = deep.sort_values(["deep_score", "ts_code"], ascending=[False, True]).head(5).copy()
		top_deep["slot"] = -np.arange(1, len(top_deep) + 1)
		confirmed = deep.loc[deep["imbalance"].gt(0) & deep["slope"].gt(0)].copy()
		if not confirmed.empty:
			top_conf = confirmed.sort_values(["deep_score", "ts_code"], ascending=[False, True]).head(3).copy()
			top_conf["slot"] = -(np.arange(1, len(top_conf) + 1) + 10)

	shortlist = pd.concat([df for df in (top_core, top_deep, top_conf) if not df.empty], ignore_index=True)
	return shortlist


def score_k5_ens20_pos345_candidates(
	premarket: pd.DataFrame,
	frozen: pd.DataFrame,
	path_df: pd.DataFrame,
	models: dict[str, Any],
	*,
	k: int = 5,
	core_padding: float = 0.015,
	pos_tight: int = 3,
	tight_padding: float = 0.010,
	deep_margin: float = 0.005,
	deep_padding: float = 0.020,
	precomputed_early: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
	"""执行严格 K5_ens20_pos345 实时打分、深低开确认替补、分层限价与逆波动配权。

	返回 ``(picks_df, shortlist_df)``：
	- ``picks_df``：最多 5 只最终买入标的（含 ``position``, ``limit``, ``budget_fraction``, ``t0_*``）。
	- ``shortlist_df``：主池 Top-20 + 深低开 Top-5，供次日 T+1 10:00 卖出广度计算。
	"""
	shortlist = score_auction_shortlist(premarket, frozen, path_df, models, precomputed_early=precomputed_early)
	if shortlist.empty:
		return pd.DataFrame(), shortlist
	top_core = shortlist.loc[shortlist.slot.gt(0)]
	top_conf = shortlist.loc[shortlist.slot.between(-13, -11)]
	# 3. K5_ens20_pos345 组合构建：前 k 名主池 + 确认深低开按 ens_ret > slot_k.payoff + 0.005 替补第 k 名
	chosen = top_core.head(k).copy()
	chosen["position"] = np.arange(1, len(chosen) + 1)
	if not top_conf.empty and len(chosen) >= k:
		dpool = top_conf.copy()
		dpool["ens_ret"] = 0.50 * dpool["deep_ret"] + 0.50 * dpool["payoff"]
		best_deep = dpool.sort_values(["ens_ret", "ts_code"], ascending=[False, True]).iloc[[0]].copy()
		ref_payoff = float(chosen.loc[chosen["position"].eq(k), "payoff"].iloc[0])
		if float(best_deep["ens_ret"].iloc[0]) > ref_payoff + deep_margin:
			best_deep["position"] = k
			chosen = pd.concat([chosen.loc[chosen["position"].lt(k)], best_deep], ignore_index=True)
			chosen = chosen.sort_values("position").reset_index(drop=True)

	# 4. 分层限价：核心 1-2 位 pred_price * 1.015；核心 3-5 位收紧至 pred_price * 1.010；深低开 ind20 (indicative * 1.020)
	core_lim = np.floor(chosen["pred_price"] * (1.0 + core_padding) * 100.0 + 1e-7) / 100.0
	chosen["limit"] = np.minimum(chosen["wide_limit"], core_lim)
	is_deep = chosen["slot"].lt(0)
	if is_deep.any():
		ind_lim = np.floor(chosen["indicative"] * (1.0 + deep_padding) * 100.0 + 1e-7) / 100.0
		chosen.loc[is_deep, "limit"] = np.minimum(chosen.loc[is_deep, "wide_limit"], ind_lim[is_deep])
	if pos_tight is not None:
		tight = chosen["slot"].gt(0) & chosen["position"].ge(pos_tight)
		lim_tight = np.floor(chosen["pred_price"] * (1.0 + tight_padding) * 100.0 + 1e-7) / 100.0
		chosen.loc[tight, "limit"] = np.minimum(chosen.loc[tight, "limit"], lim_tight[tight])
	chosen["limit"] = chosen["limit"].clip(lower=chosen["floor"], upper=chosen["ceiling"]).round(2)

	# 5. 逆波动配权（波动率裁剪 1.5%–10%，单票上限 34%，超额留现金）
	inv_vol = 1.0 / chosen["volatility"].clip(0.015, 0.10).fillna(0.05)
	chosen["budget_fraction"] = (inv_vol / inv_vol.sum()).clip(upper=0.34)
	chosen["is_deep"] = is_deep.to_numpy()
	chosen["t0_log_matched"] = np.log1p(chosen["matched"].clip(lower=0.0))

	return chosen.reset_index(drop=True), shortlist.reset_index(drop=True)


def husky_universe(premarket: pd.DataFrame) -> pd.DataFrame:
	"""只允许沪深新开仓。兼容旧盘前快照，持仓与退出路径独立处理。"""
	if premarket.empty:
		return premarket
	keep = premarket.ts_code.str.endswith(HUSKY_SUFFIXES, na=False)
	return premarket if keep.all() else premarket.loc[keep].copy()


# Older Windows shadow workers import this name.
m1_universe = husky_universe


def score_milestone_1_candidates(
	premarket: pd.DataFrame,
	frozen: pd.DataFrame,
	path_df: pd.DataFrame,
	models: dict[str, Any],
	*,
	k: int = 5,
	core_padding: float = 0.015,
	deep_margin: float = 0.005,
	deep_padding: float = 0.020,
	precomputed_early: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
	"""执行 milestone-1（pay20）实时打分：确认深低开按 payoff 替补、全主池 +1.5% 限价、逆波动配权。"""
	premarket = husky_universe(premarket)
	# 旧的 54 秒面板可能已包含北交所对横截面排名的影响，需重新计算。
	if precomputed_early is not None and not precomputed_early.empty:
		if not precomputed_early.ts_code.isin(premarket.ts_code).all():
			precomputed_early = None
	shortlist = score_auction_shortlist(premarket, frozen, path_df, models, precomputed_early=precomputed_early)
	if shortlist.empty:
		return pd.DataFrame(), shortlist
	top_core = shortlist.loc[shortlist.slot.gt(0)]
	top_conf = shortlist.loc[shortlist.slot.between(-13, -11)]

	chosen = top_core.head(k).copy()
	chosen["position"] = np.arange(1, len(chosen) + 1)
	if not top_conf.empty and len(chosen) >= k:
		best_deep = top_conf.sort_values(["payoff", "ts_code"], ascending=[False, True]).iloc[[0]].copy()
		ref_payoff = float(chosen.loc[chosen["position"].eq(k), "payoff"].iloc[0])
		if float(best_deep["payoff"].iloc[0]) > ref_payoff + deep_margin:
			best_deep["position"] = k
			chosen = pd.concat([chosen.loc[chosen["position"].lt(k)], best_deep], ignore_index=True)
			chosen = chosen.sort_values("position").reset_index(drop=True)

	core_lim = np.floor(chosen["pred_price"] * (1.0 + core_padding) * 100.0 + 1e-7) / 100.0
	chosen["limit"] = np.minimum(chosen["wide_limit"], core_lim)
	is_deep = chosen["slot"].lt(0)
	if is_deep.any():
		ind_lim = np.floor(chosen["indicative"] * (1.0 + deep_padding) * 100.0 + 1e-7) / 100.0
		chosen.loc[is_deep, "limit"] = np.minimum(chosen.loc[is_deep, "wide_limit"], ind_lim[is_deep])
	chosen["limit"] = chosen["limit"].clip(lower=chosen["floor"], upper=chosen["ceiling"]).round(2)

	inv_vol = 1.0 / chosen["volatility"].clip(0.015, 0.10).fillna(0.05)
	chosen["budget_fraction"] = (inv_vol / inv_vol.sum()).clip(upper=0.34)
	chosen["is_deep"] = is_deep.to_numpy()
	chosen["t0_log_matched"] = np.log1p(chosen["matched"].clip(lower=0.0))
	return chosen.reset_index(drop=True), shortlist.reset_index(drop=True)


def apply_v2_vol50_weights(
	picks: pd.DataFrame,
	shortlist: pd.DataFrame,
	*,
	tilt: float = SHADOW_V2_VOL50_TILT,
) -> pd.DataFrame:
	"""保留 milestone-1 名单与限价，用主池涨停概率相对排名对逆波动权重做 ±tilt 倾斜。

	严格失败关闭：主池缺失 hit_prob、存在重复键或概率越界 [0, 1] 时抛 ValueError，不回退等权或 V1。
	"""
	if picks.empty:
		return picks.copy()
	if not (0.0 <= float(tilt) <= 1.0):
		raise ValueError(f"非法倾斜系数 tilt={tilt}，须在 [0, 1] 内")
	if "hit_prob" not in shortlist.columns:
		raise ValueError("主池缺少 hit_prob 列，无法计算 V2_vol50 权重")

	has_date = "date" in picks.columns and "date" in shortlist.columns
	key_cols = ["date", "ts_code", "slot"] if has_date else ["ts_code", "slot"]
	dup_code_cols = ["date", "ts_code"] if has_date else ["ts_code"]
	dup_slot_cols = ["date", "slot"] if has_date else ["slot"]

	top = shortlist.loc[shortlist["slot"].gt(0), key_cols + ["hit_prob"]].copy()
	if top.empty:
		raise ValueError("主池为空，无法计算 V2_vol50 概率排名")
	if top.duplicated(dup_code_cols).any() or top.duplicated(dup_slot_cols).any():
		raise ValueError("主池代码或名次重复")
	probs = pd.to_numeric(top["hit_prob"], errors="coerce")
	if probs.isna().any() or not np.isfinite(probs).all() or not probs.between(0.0, 1.0).all():
		raise ValueError("主池涨停概率缺失、非有限或越界 [0, 1]")
	top["hit_prob"] = probs.to_numpy(dtype=float)

	if has_date:
		grouped = top.groupby("date")["hit_prob"]
		rank = grouped.rank(ascending=True, method="average")
		size = grouped.transform("size")
	else:
		rank = top["hit_prob"].rank(ascending=True, method="average")
		size = float(len(top))
	top["hit_signal"] = (2.0 * rank - 1.0) / size - 1.0

	drop_existing = [col for col in ("hit_prob", "hit_signal") if col in picks.columns]
	merged = picks.drop(columns=drop_existing).merge(
		top[key_cols + ["hit_prob", "hit_signal"]],
		on=key_cols,
		how="left",
		validate="one_to_one",
	)
	if not merged["hit_signal"].isna().equals(merged["slot"].lt(0)):
		raise ValueError("入选股票涨停概率评分异常")

	inv_vol = 1.0 / merged["volatility"].clip(0.015, 0.10).fillna(0.05)
	tilt_factor = (1.0 + float(tilt) * merged["hit_signal"]).where(merged["slot"].gt(0), 1.0)
	raw = inv_vol * tilt_factor
	if has_date:
		denom = raw.groupby(merged["date"]).transform("sum")
	else:
		denom = float(raw.sum())
	merged["budget_fraction"] = (raw / denom).clip(upper=0.34)
	return merged.drop(columns=["hit_signal"]).reset_index(drop=True)


def score_v2_vol50_candidates(
	premarket: pd.DataFrame,
	frozen: pd.DataFrame,
	path_df: pd.DataFrame,
	models: dict[str, Any],
	*,
	tilt: float = SHADOW_V2_VOL50_TILT,
	k: int = 5,
	core_padding: float = 0.015,
	deep_margin: float = 0.005,
	deep_padding: float = 0.020,
	precomputed_early: pd.DataFrame | None = None,
) -> tuple[pd.DataFrame, pd.DataFrame]:
	"""执行 V2_vol50 影子打分：复用 milestone-1 名单与限价，用主池涨停概率排名倾斜逆波动权重。"""
	if "hit" not in models:
		raise KeyError("缺少 V2_vol50 涨停概率模型: hit")
	picks, shortlist = score_milestone_1_candidates(
		premarket,
		frozen,
		path_df,
		models,
		k=k,
		core_padding=core_padding,
		deep_margin=deep_margin,
		deep_padding=deep_padding,
		precomputed_early=precomputed_early,
	)
	if picks.empty:
		return picks, shortlist
	return apply_v2_vol50_weights(picks, shortlist, tilt=tilt), shortlist


def release_fee_batched_target(
	target_path: np.ndarray,
	qty: int,
	*,
	open_price: float,
	pre_close: float,
	board20: bool,
	closes: np.ndarray,
	hold_day: int,
	commission_rate: float = 0.0000854,
	min_commission: float = 5.0,
) -> np.ndarray:
	"""按 milestone-1 最低佣金门槛（5 元 / 万 0.854 ≈ 58,548 元）合并累计卖出目标，严格因果。"""
	target = np.asarray(target_path, dtype=np.int64)
	if len(target) == 0 or qty <= 0:
		return target.copy()
	reference = open_price if open_price > 0 else pre_close
	if reference <= 0:
		return target.copy()
	step = max(100, int(math.ceil((min_commission / commission_rate) / (100.0 * reference))) * 100)
	due = (target // step) * step
	clock = np.arange(len(target))
	flush = ((clock >= 109) & (clock < AM_END)) | (clock >= 203)
	due[flush] = target[flush]
	if hold_day <= 2 and len(closes) >= len(target) and pre_close > 0:
		threshold = pre_close * (1.195 if board20 else 1.095)
		sealed = np.asarray(closes[: len(target) - 1], dtype=float) >= threshold
		due[1:] = np.where(sealed, 0, due[1:])
	due[target == qty] = qty
	return np.maximum.accumulate(due)


# ---------------------------------------------------------------------------
# 4. 竞价买单定仓与执行（09:24:57 下单，09:25 后确认并撤未成残单）
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedBuyOrder:
	client_id: str
	symbol: str
	position: int
	is_deep: bool
	quantity: int
	limit_price: float
	budget_fraction: float
	allocated_cash: float
	t0_meta: dict[str, Any]


def auction_buy_client_id(trade_date: str, position: int, symbol: str, *, prefix: str = "ah") -> str:
	day_tag = iso_day(trade_date).replace("-", "")
	code6 = TickerMapper.normalize(symbol).split(".")[0]
	return f"{prefix}{day_tag}b{position}{code6}"


def sell_slice_client_id(trade_date: str, slice_idx: int, symbol: str, *, prefix: str = "ah") -> str:
	day_tag = iso_day(trade_date).replace("-", "")
	code6 = TickerMapper.normalize(symbol).split(".")[0]
	return f"{prefix}{day_tag}s{slice_idx:02d}{code6}"


def plan_auction_buy_orders(
	picks: pd.DataFrame,
	*,
	trade_date: str,
	prev_nav: float,
	available_cash: float,
	fee_fn: Callable[[float], float],
	prefix: str = "ah",
) -> list[PlannedBuyOrder]:
	"""按半仓上限 min(prev_nav / 2, available_cash) 与逆波动比例计算每票整手买单。"""
	if picks.empty or prev_nav <= 0 or available_cash <= 0:
		return []
	daily_budget = min(float(prev_nav) / 2.0, float(available_cash))
	remaining_budget = daily_budget
	planned: list[PlannedBuyOrder] = []

	for row in picks.sort_values("position").itertuples(index=False):
		symbol = TickerMapper.normalize(str(row.ts_code))
		limit_price = round(float(row.limit), 2)
		if not math.isfinite(limit_price) or limit_price <= 0:
			continue
		frac = float(row.budget_fraction)
		alloc = min(daily_budget * frac, remaining_budget)
		if alloc <= 0:
			continue
		min_lot, _ = stock_lot(symbol)
		# 与回测保持一致：按百股对齐，科创板最低 200 股
		step = 100
		qty = int(max(0, alloc - 5) // (limit_price * (1 + 0.0000854 + 0.00002) * step)) * step
		while qty >= min_lot and qty * limit_price + fee_fn(qty * limit_price) > alloc + 1e-7:
			qty -= step
		if qty < min_lot:
			continue
		spend = qty * limit_price + fee_fn(qty * limit_price)
		remaining_budget -= spend
		t0_meta = {
			"entry_date": iso_day(trade_date),
			"ts_code": symbol,
			"position": int(row.position),
			"is_deep": bool(getattr(row, "is_deep", False)),
			"indicative": float(getattr(row, "indicative", np.nan)),
			"limit_price": limit_price,
			"t0_gap": float(getattr(row, "gap", np.nan)),
			"t0_vol": float(getattr(row, "volatility", np.nan)),
			"t0_payoff": float(getattr(row, "sell_payoff", getattr(row, "payoff", np.nan))),
			"t0_loss": float(getattr(row, "sell_loss", getattr(row, "loss", np.nan))),
			"t0_log_matched": float(getattr(row, "t0_log_matched", np.nan)),
		}
		planned.append(
			PlannedBuyOrder(
				client_id=auction_buy_client_id(trade_date, int(row.position), symbol, prefix=prefix),
				symbol=symbol,
				position=int(row.position),
				is_deep=bool(getattr(row, "is_deep", False)),
				quantity=qty,
				limit_price=limit_price,
				budget_fraction=frac,
				allocated_cash=round(spend, 2),
				t0_meta=t0_meta,
			)
		)
	return planned


# ---------------------------------------------------------------------------
# 5. 次日 T+1/T+2/T+3 因果卖出模型（ml_sell_t2late）
# ---------------------------------------------------------------------------


def _split_morning_qty(qty: int, weight: float, star: bool) -> int:
	"""与 attack_husky_execution.split 同口径的上下午整手拆分。"""
	if qty <= 0:
		return 0
	minimum = 200 if star else 100
	morning = int(qty * weight // 100) * 100
	return qty if morning < minimum or qty - morning < minimum else morning


def build_sell10_features(
	bars_30m: dict[str, pd.DataFrame],
	daily_ref: dict[str, tuple[float, float]],
	t0_meta_by_symbol: dict[str, dict[str, Any]],
	*,
	target_symbols: list[str],
	breadth_symbols: list[str] | None = None,
) -> pd.DataFrame:
	"""在 T+1 10:00 构造 sell10_2026.txt 所需的 44 项严格因果特征。

	- ``bars_30m``: ``{symbol: DataFrame[close, vol, amount]}``，长度 30（09:31..10:00）。
	- ``daily_ref``: ``{symbol: (open_price, pre_close)}``。
	- ``t0_meta_by_symbol``: T0 入场时保存的元数据字典（含 ``t0_day_ret``, ``t0_drift``, ``t0_gap`` 等）。
	"""
	universe = sorted(set(bars_30m) & set(daily_ref))
	if not universe:
		return pd.DataFrame(columns=list(SELL10_FEATURES))

	rows: list[dict[str, Any]] = []
	valid_syms: list[str] = []
	for sym in universe:
		df = bars_30m[sym]
		if len(df) < 30:
			continue
		open_px, pre_close = daily_ref[sym]
		if not (open_px > 0 and pre_close > 0):
			continue
		prices = pd.to_numeric(df["close"].iloc[:30], errors="coerce").to_numpy(dtype=float)
		vols = pd.to_numeric(df["vol"].iloc[:30], errors="coerce").fillna(0.0).to_numpy(dtype=float)
		amts = pd.to_numeric(df["amount"].iloc[:30], errors="coerce").fillna(0.0).to_numpy(dtype=float)
		if np.isnan(prices).any() or prices[-1] <= 0:
			continue

		board20 = sym.startswith(("688", "30"))
		last = prices[29]
		vol30 = vols.sum()
		amt30 = amts.sum()
		avg30 = amt30 / vol30 if vol30 > 0 else np.nan
		high30, low30 = prices.max(), prices.min()
		p15 = prices[14]
		h15, l15 = prices[:15].max(), prices[:15].min()
		v15, a15 = vols[:15].sum(), amts[:15].sum()
		avg15 = a15 / v15 if v15 > 0 else np.nan
		lim_up = pre_close * (1.195 if board20 else 1.095)

		rec: dict[str, Any] = {
			"symbol": sym,
			"gap": open_px / pre_close - 1.0,
			"return30": last / open_px - 1.0,
			"board20": bool(board20),
			"price": last,
			"amount": amt30,
			"momentum": last / pre_close - 1.0,
			"relative": last / avg30 - 1.0 if np.isfinite(avg30) and avg30 > 0 else np.nan,
			"spread": (high30 - low30) / pre_close,
			"pullback": last / high30 - 1.0 if high30 > 0 else np.nan,
			"rebound": last / low30 - 1.0 if low30 > 0 else np.nan,
			"path_vol": float(np.std(prices) / pre_close),
			"rises": float((np.diff(prices) > 0).mean()),
			"ret15": p15 / open_px - 1.0,
			"rel15": p15 / avg15 - 1.0 if np.isfinite(avg15) and avg15 > 0 else np.nan,
			"pb15": p15 / h15 - 1.0 if h15 > 0 else np.nan,
			"rb15": p15 / l15 - 1.0 if l15 > 0 else np.nan,
			"spread15": (h15 - l15) / pre_close,
			"mom15_30": last / p15 - 1.0 if p15 > 0 else np.nan,
			"amt_ratio_15_30": a15 / max(amt30, 1.0),
			"near_lu30": last / lim_up - 1.0,
			"hit_lu30": float(high30 >= lim_up),
			"sealed30": float(last >= lim_up),
		}
		for n in (1, 5, 10, 15, 25):
			rec[f"last{n}"] = last / prices[29 - n] - 1.0 if prices[29 - n] > 0 else np.nan
			rec[f"share{n}"] = amts[30 - n : 30].sum() / max(amt30, 1.0)
		meta = t0_meta_by_symbol.get(sym, {})
		for col in ("t0_day_ret", "t0_drift", "t0_gap", "t0_vol", "t0_payoff", "t0_loss", "t0_log_matched"):
			rec[col] = meta.get(col, np.nan)
		rows.append(rec)
		valid_syms.append(sym)

	if not rows:
		return pd.DataFrame(columns=list(SELL10_FEATURES))
	frame = pd.DataFrame(rows).set_index("symbol")
	breadth = frame if breadth_symbols is None else frame.loc[frame.index.isin(breadth_symbols)]
	frame["mkt_gap_mean"] = float(breadth["gap"].mean())
	frame["mkt_r30_mean"] = float(breadth["return30"].mean())
	frame["mkt_pos30_share"] = float(breadth["return30"].gt(0).mean())
	frame["gap_vs_mkt"] = frame["gap"] - frame["mkt_gap_mean"]
	frame["r30_vs_mkt"] = frame["return30"] - frame["mkt_r30_mean"]
	keep = [s for s in target_symbols if s in frame.index]
	return frame.loc[keep, list(SELL10_FEATURES)].replace([np.inf, -np.inf], np.nan)


def ml_sell_t2late_base_target(
	qty: int,
	*,
	symbol: str,
	hold_day: int,
	open_price: float,
	pre_close: float,
	price_1000: float,
	vwap30: float,
	forecast: float | None = None,
) -> np.ndarray:
	"""生成 ml_sell_t2late 的 229 分钟基准累计卖出目标数组（与 scripts/attack_husky/r17_exit.py 的 causal_schedule 同口径）。"""
	star = symbol.startswith("688")
	if hold_day >= 2:
		start, finish = 31, AM_END  # T+2/T+3: 10:02–11:29
		base = np.zeros(MINUTES, dtype=np.int64)
		base[start:finish] = np.arange(1, finish - start + 1) * (qty // 100) // (finish - start) * 100
		base[finish:] = qty
		return base

	start, finish, duration = 59, AM_END, 95  # T+1: AM 10:30–11:29, PM 13:01–14:35
	gap = open_price / pre_close - 1.0 if pre_close > 0 else 0.0
	if forecast is not None and np.isfinite(forecast):
		z = float(np.clip(-forecast / 0.005, -4.0, 4.0))
		weight = 0.15 + 0.75 / (1.0 + math.exp(-z))
		acc = forecast < -0.004
	else:
		acc = (gap >= 0.015 and price_1000 >= open_price) or (price_1000 >= vwap30 and price_1000 >= open_price)
		weight = 0.65 if price_1000 >= vwap30 else 0.25

	morning = qty if acc else _split_morning_qty(qty, weight, star)
	target = np.zeros(MINUTES, dtype=np.int64)
	if finish > start:
		target[start:finish] = np.arange(1, finish - start + 1) * (morning // 100) // (finish - start) * 100
	target[finish:AM_END] = morning
	target[AM_END:] = morning + np.minimum(np.arange(1, 111), duration) * ((qty - morning) // 100) // duration * 100
	# 确保末段（含零股）全部清仓
	target[AM_END + duration - 1 :] = qty
	return target


@dataclass
class CausalLockStateMachine:
	"""ml_sell_t2late 在线逐分钟涨停锁仓 / 炸板即卖状态机。"""

	symbol: str
	qty: int
	hold_day: int
	pre_close: float
	base_target: np.ndarray
	board20: bool = field(init=False)
	lim_up: float = field(init=False)
	take_thr: float = field(init=False)
	touched_lu: bool = False
	broken: bool = False
	break_min: int = MINUTES
	current_target: int = 0

	def __post_init__(self) -> None:
		self.board20 = self.symbol.startswith(("688", "30"))
		self.lim_up = self.pre_close * (1.195 if self.board20 else 1.095)
		self.take_thr = self.pre_close * (1.18 if self.board20 else 1.09)

	def step(self, minute_idx: int, price: float, *, next_bar: bool = False) -> int:
		"""推进到第 minute_idx 根分钟（0=09:31 .. 228=14:50），返回当前累计应卖股数。"""
		t = max(0, min(MINUTES - 1, int(minute_idx)))
		target_idx = min(MINUTES - 1, t + int(next_bar))
		if self.hold_day >= 3:
			self.current_target = max(self.current_target, int(self.base_target[target_idx]))
			return self.current_target
		if price >= self.lim_up:
			self.touched_lu = True
		if self.touched_lu and price < self.take_thr and not self.broken:
			self.broken = True
			self.break_min = t + 2
		if target_idx >= self.break_min:
			self.current_target = self.qty
		elif price >= self.lim_up:
			pass  # 封板锁仓，不新增卖出目标
		else:
			self.current_target = max(self.current_target, int(self.base_target[target_idx]))
		return self.current_target


def minute_index_from_clock(now: datetime) -> int | None:
	"""将北京时间映射到 09:31..11:29 (0..118) 与 13:01..14:50 (119..228) 下标。"""
	local = now.astimezone(SHANGHAI)
	hm = local.hour * 60 + local.minute
	if 9 * 60 + 31 <= hm <= 11 * 60 + 29:
		return hm - (9 * 60 + 31)
	if 13 * 60 + 1 <= hm <= 14 * 60 + 50:
		return AM_END + (hm - (13 * 60 + 1))
	return None


class MinuteBarCollector:
	"""将连续竞价 09:31–10:00 逐分钟实时快照聚合为 sell10 所需的 30 根分钟 bar。"""

	def __init__(self) -> None:
		self._prev_cum: dict[str, tuple[float, float]] = {}
		self._bars: dict[str, dict[int, tuple[float, float, float]]] = {}
		self.daily_ref: dict[str, tuple[float, float]] = {}

	def ingest_realtime(self, minute_idx: int, ticks_df: pd.DataFrame, *, now: datetime | None = None) -> int:
		if ticks_df is None or ticks_df.empty or not (0 <= minute_idx < MINUTES):
			return 0
		count = 0
		for row in ticks_df.itertuples(index=False):
			if now is not None:
				stamp = pd.Timestamp(getattr(row, "datetime", pd.NaT))
				if pd.isna(stamp):
					continue
				stamp = stamp.tz_localize(SHANGHAI) if stamp.tzinfo is None else stamp.tz_convert(SHANGHAI)
				if not -2 <= (now - stamp).total_seconds() <= 30:
					continue
			sym = TickerMapper.normalize(str(row.symbol))
			close_px = float(row.close) if pd.notna(row.close) and float(row.close) > 0 else np.nan
			if not np.isfinite(close_px):
				continue
			open_px = float(row.open) if pd.notna(row.open) and float(row.open) > 0 else close_px
			pre_close = float(row.pre_close) if pd.notna(row.pre_close) and float(row.pre_close) > 0 else np.nan
			if np.isfinite(pre_close):
				self.daily_ref[sym] = (open_px, pre_close)
			cum_vol = float(row.volume) if pd.notna(row.volume) else 0.0
			cum_amt = float(row.amount) if pd.notna(row.amount) else 0.0
			prev_v, prev_a = self._prev_cum.get(sym, (0.0, 0.0))
			history = self.history(sym)
			if minute_idx in history:
				continue
			dv = max(0.0, cum_vol - prev_v)
			da = max(0.0, cum_amt - prev_a)
			# QMT 实时累计量通常以手（100 股）计，若单价均值远大于现价则统一换算为股
			if dv > 0 and da > 0 and (da / dv) > close_px * 20.0:
				dv *= 100.0
			if minute_idx and minute_idx - 1 not in history:
				dv, da = 0.0, 0.0
			self._prev_cum[sym] = (cum_vol, cum_amt)
			self._bars.setdefault(sym, {})[minute_idx] = (close_px, dv, da)
			count += 1
		return count

	def save(self, path: Path) -> None:
		with atomic_file(path) as staged:
			staged.write_text(json.dumps([self._prev_cum, self.daily_ref, self._bars]))

	def restore(self, path: Path) -> None:
		if path.exists():
			self._prev_cum, self.daily_ref, bars = json.loads(path.read_text())
			self._bars = {sym: {int(i): row for i, row in history.items()} for sym, history in bars.items()}

	def history(self, symbol: str) -> dict:
		return self._bars.get(symbol, {})

	def build_30m_frames(self) -> dict[str, pd.DataFrame]:
		"""对每个标的补齐 0..29 根分钟 bar（缺分钟沿用前一分钟收盘且零量）。"""
		out: dict[str, pd.DataFrame] = {}
		for sym, by_min in self._bars.items():
			if not by_min:
				continue
			first_px = by_min[min(by_min)][0]
			last_px = first_px
			rows: list[tuple[float, float, float]] = []
			for m in range(30):
				if m in by_min:
					px, dv, da = by_min[m]
					last_px = px
					rows.append((px, dv, da))
				else:
					rows.append((last_px, 0.0, 0.0))
			out[sym] = pd.DataFrame(rows, columns=["close", "vol", "amount"])
		return out


def plan_sell_slice_quantity(
	target_cum_qty: int,
	already_committed_qty: int,
	remaining_sellable: int,
	*, symbol: str = "", last_volume: float | None = None,
) -> int:
	"""计算本分钟应新增提交的合规卖单股数（整百股，清仓末笔允许零股）。"""
	if remaining_sellable <= 0:
		return 0
	delta = int(target_cum_qty) - int(already_committed_qty)
	if delta <= 0:
		return 0
	delta = min(delta, int(remaining_sellable))
	if last_volume is not None:
		delta = min(delta, int(last_volume // 10000) * 100)
	if symbol.startswith("688") and delta < remaining_sellable:
		if delta < 200:
			return 0
		if remaining_sellable - delta < 200:
			delta = (remaining_sellable - 200) // 100 * 100
			if delta < 200:
				return 0
	if delta >= remaining_sellable:
		return int(remaining_sellable)
	aligned = (delta // 100) * 100
	return max(0, aligned)


def compute_sell_limit_price(quote: Quote, *, bid1: float | None = None) -> float:
	"""计算主动可成交卖单限价：优先买一价，否则现价下浮 0.01，严格钳位在涨跌停内。"""
	if bid1 is not None and math.isfinite(bid1) and bid1 > 0:
		raw = round(float(bid1), 2)
	else:
		raw = round(float(quote.price) - float(quote.price_tick), 2)
	lo = float(quote.lower_limit) if quote.lower_limit is not None else float(quote.price_tick)
	hi = float(quote.upper_limit) if quote.upper_limit is not None else raw
	return round(min(max(raw, lo), hi), 2)


def enrich_lots_for_sell_day(
	lots: list[dict[str, Any]],
	*,
	trade_date: str,
	signal_date: str,
	ledger_positions: dict[str, dict[str, Any]],
	raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
) -> list[dict[str, Any]]:
	"""更新持仓批次的持有交易日数 hold_day 与 T0 收盘收益 t0_day_ret，并剔除已清仓批次。"""
	trade_iso = iso_day(trade_date)
	sig_iso = iso_day(signal_date)
	raw_daily_dir = Path(raw_data_dir) / "raw" / "daily"
	daily_tags = (
		sorted(p.stem for p in frame_paths(raw_daily_dir) if p.stem.isdigit())
		if raw_daily_dir.is_dir()
		else []
	)
	tag_idx = {tag: i for i, tag in enumerate(daily_tags)}
	sig_tag = sig_iso.replace("-", "")
	sig_pos = tag_idx.get(sig_tag)

	close_cache: dict[str, pd.Series] = {}

	def _daily_close(day_iso: str, symbol: str) -> float | None:
		tag = day_iso.replace("-", "")
		if tag not in close_cache:
			p = raw_daily_dir / f"{tag}.duckdb"
			if frame_exists(p):
				df = read_frame(p)
				close_cache[tag] = df.set_index("ts_code")["close"]
			else:
				close_cache[tag] = pd.Series(dtype=float)
		ser = close_cache[tag]
		if symbol in ser.index and pd.notna(ser.loc[symbol]):
			return float(ser.loc[symbol])
		return None

	active: list[dict[str, Any]] = []
	# FIFO sales leave the newest shares in the portfolio, including today's frozen buys.
	unassigned = {sym: int(pos["quantity"]) for sym, pos in ledger_positions.items()}
	for lot in sorted(lots, key=lambda item: item.get("entry_date", ""), reverse=True):
		sym = TickerMapper.normalize(str(lot.get("ts_code") or lot.get("symbol") or ""))
		qty = min(int(lot.get("qty", 0)), unassigned.get(sym, 0))
		if qty <= 0:
			continue
		updated = dict(lot, qty=qty)
		unassigned[sym] -= qty
		entry_iso = iso_day(str(lot.get("entry_date", sig_iso)))
		entry_tag = entry_iso.replace("-", "")
		if entry_iso >= trade_iso:
			hold_day = 0
		elif sig_pos is not None and entry_tag in tag_idx:
			hold_day = max(1, (sig_pos - tag_idx[entry_tag]) + 1)
		else:
			hold_day = max(1, int(lot.get("hold_days", 0)) + 1)
		updated["hold_days"] = hold_day

		t0_day_ret = updated.get("t0_day_ret")
		if t0_day_ret is None or (isinstance(t0_day_ret, float) and not math.isfinite(t0_day_ret)):
			entry_px = float(updated.get("entry_price", 0.0) or 0.0)
			close_px = _daily_close(entry_iso, sym)
			if entry_px > 0 and close_px is not None and close_px > 0:
				updated["t0_day_ret"] = round(close_px / entry_px - 1.0, 6)
		active.append(updated)
	return active


def load_premarket_candidates(state_dir: Path, trade_date: str) -> pd.DataFrame:
	day_tag = iso_day(trade_date).replace("-", "")
	path = Path(state_dir) / f"premarket_{day_tag}.duckdb"
	if not frame_exists(path):
		raise FileNotFoundError(f"缺少盘前候选文件: {path}（请先运行 prepare）")
	return read_frame(path)


def save_auction_outputs(
	state_dir: Path,
	trade_date: str,
	*,
	frozen: pd.DataFrame,
	path_df: pd.DataFrame,
	picks: pd.DataFrame,
	shortlist: pd.DataFrame,
	write_history: bool = True,
) -> dict[str, str]:
	"""原子保存当日竞价历史快照、最终买入名单与 Top-20+深低开备选。"""
	trade_ts = pd.Timestamp(iso_day(trade_date)).normalize()
	day_tag = trade_ts.strftime("%Y%m%d")
	state_dir = Path(state_dir)
	hist_dir = state_dir / "auction_history"
	hist_path = hist_dir / f"{day_tag}.duckdb"
	path_out = hist_dir / f"path_{day_tag}.duckdb"

	if write_history:
		hist_dir.mkdir(parents=True, exist_ok=True)
		for destination, frame in ((hist_path, frozen), (path_out, path_df)):
			if frame.empty or "ts_code" not in frame:
				continue
			incoming = frame.dropna(subset=["ts_code"]).copy()
			if "date" in incoming and not _trading_dates(incoming.date).eq(trade_ts).all():
				raise ValueError("竞价归档日期错误")
			incoming["date"] = trade_ts
			if destination == hist_path:
				for suffix in ("base", "54", "57"):
					price, size = "last" + suffix, "bid_size1" + suffix
					cols = [c for c in incoming if c.endswith(suffix)]
					if {price, size}.issubset(incoming):
						invalid = ~(incoming[price].gt(0) & incoming[size].gt(0))
						incoming.loc[invalid, cols] = np.nan
					else:
						incoming = incoming.drop(columns=cols)
				incoming = incoming.dropna(subset=[c for c in ("last54", "last57") if c in incoming], how="all")
			elif "ticks" in incoming:
				incoming = incoming[incoming.ticks.gt(0)]
			if incoming.empty:
				continue
			incoming = incoming.set_index("ts_code", verify_integrity=True)
			if frame_exists(destination):
				previous = read_frame(destination).set_index("ts_code", verify_integrity=True)
				# Retries may recover a missing symbol or snapshot, never erase a complete one.
				incoming = previous.combine_first(incoming)
			write_frame(destination, incoming.reset_index())

	default_picks_cols = ["ts_code", "position", "is_deep", "indicative", "limit", "budget_fraction"]
	default_shortlist_cols = ["ts_code", "slot", "gap", "indicative"]
	picks_out = (
		pd.DataFrame(columns=default_picks_cols)
		if picks is None or picks.columns.empty
		else picks
	)
	shortlist_out = (
		pd.DataFrame(columns=default_shortlist_cols)
		if shortlist is None or shortlist.columns.empty
		else shortlist
	)

	picks_name = f"picks_{day_tag}.csv"
	shortlist_name = f"shortlist_{day_tag}.csv"
	picks_path = state_dir / picks_name
	shortlist_path = state_dir / shortlist_name
	with atomic_file_batch(state_dir) as batch:
		picks_out.to_csv(batch.path("picks.csv"), index=False, encoding="utf-8-sig")
		shortlist_out.to_csv(batch.path("shortlist.csv"), index=False, encoding="utf-8-sig")
		picks_out.to_csv(batch.path(picks_name), index=False, encoding="utf-8-sig")
		shortlist_out.to_csv(batch.path(shortlist_name), index=False, encoding="utf-8-sig")
	return {
		"auction_history": str(hist_path) if write_history else "",
		"picks": str(picks_path),
		"shortlist": str(shortlist_path),
	}


def load_t0_shortlist_symbols(state_dir: Path, signal_date: str) -> list[str]:
	"""读取 T0 保存的备选列表代码，用于 T+1 10:00 计算市场宽度特征。"""
	tag = iso_day(signal_date).replace("-", "")
	candidate = Path(state_dir) / f"shortlist_{tag}.csv"
	if not candidate.is_file() or not candidate.stat().st_size:
		return []
	df = pd.read_csv(candidate, dtype={"ts_code": str})
	return sorted({TickerMapper.normalize(c) for c in df["ts_code"].dropna()})


def load_prev_nav(
	state_dir: Path, default_capital: float = DEFAULT_SIM_CAPITAL, *,
	account: str = DEFAULT_SIM_ACCOUNT_ID, strategy: str = STRATEGY_ID,
	signal_day: str | None = None, require_history: bool = False,
) -> float:
	"""Only the last reconciled close for this portfolio can fund the next auction."""
	log_path = Path(state_dir) / "daily_nav_log.csv"
	if not log_path.is_file() or not log_path.stat().st_size:
		if require_history:
			raise ValueError("已有交易记录但缺少盘后净资产归档")
		return float(default_capital)
	df = pd.read_csv(log_path, dtype={"account_id": str})
	rows = df.loc[df.account_id.eq(account) & df.strategy_id.eq(strategy)]
	if rows.empty:
		if not require_history:
			return float(default_capital)
		raise ValueError("净资产归档与账户或策略不匹配")
	row = rows.sort_values("trade_date", kind="stable").iloc[-1]
	if signal_day and row.trade_date != signal_day:
		raise ValueError(f"净资产归档日期与上一交易日 {signal_day} 不一致")
	value = float(row.equity)
	if (str(row.reconciliation_ok).lower() != "true" or row.unresolved_count != 0
			or not math.isfinite(value) or value <= 0):
		raise ValueError("上一交易日对账异常、委托未决或权益无效")
	return value


# ---------------------------------------------------------------------------
# 6. 持仓批次元数据与模拟盘盈亏读取（供 CLI 与 Streamlit 共享）
# ---------------------------------------------------------------------------


def load_lots_state(state_dir: Path = DEFAULT_STATE_DIR) -> list[dict[str, Any]]:
	path = Path(state_dir) / "lots.json"
	if not path.is_file():
		return []
	data = json.loads(path.read_text(encoding="utf-8"))
	return list(data) if isinstance(data, list) else []


def save_lots_state(lots: list[dict[str, Any]], state_dir: Path = DEFAULT_STATE_DIR) -> Path:
	path = Path(state_dir) / "lots.json"
	path.parent.mkdir(parents=True, exist_ok=True)
	with atomic_file(path) as staged:
		staged.write_text(json.dumps(lots, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
	return path


def load_attack_husky_daily_profit(
	state_dir: Path = DEFAULT_STATE_DIR,
	*,
	paper: bool = False,
	account_id: str | None = None,
	strategy_id: str | None = None,
) -> pd.DataFrame:
	"""读取指定版本的模拟盘盘后归档，扣除净划入计算每日与累计盈亏。"""
	path = Path(state_dir) / "daily_nav_log.csv"
	if not path.is_file() or not path.stat().st_size:
		return pd.DataFrame()
	rows = pd.read_csv(path, dtype={"account_id": str})
	target_account = account_id if account_id is not None else ("paper" if paper else DEFAULT_SIM_ACCOUNT_ID)
	target_strategy = strategy_id if strategy_id is not None else (PAPER_VERSION if paper else STRATEGY_ID)
	rows = rows.loc[
		rows["account_id"].eq(target_account)
		& rows["strategy_id"].eq(target_strategy)
	].copy()
	if rows.empty:
		return rows
	rows = daily_profit(rows, DEFAULT_SIM_CAPITAL)
	rows["status"] = "已对账"
	rows.loc[rows["unresolved_count"].ne(0), "status"] = "委托未决"
	rows.loc[~rows["reconciliation_ok"].eq(True), "status"] = "对账异常"
	if (paper or target_strategy == MILESTONE_2_STRATEGY_ID) and "missed_auction" in rows:
		rows.loc[rows["missed_auction"].eq(True), "status"] = "未冻结竞价"
	history = rows[["trade_date", "period", "profit", "return_pct", "total_profit", "equity", "nav", "status"]]
	if "updated_at" in rows:
		updated_at = pd.to_datetime(rows["updated_at"].iloc[-1], errors="coerce")
		if pd.notna(updated_at):
			history.attrs["archive_updated_at"] = (
				updated_at.tz_convert(SHANGHAI) if updated_at.tzinfo else updated_at.tz_localize(SHANGHAI)
			)
	return history


def load_attack_husky_shadow_comparison(
	shadow_state_dir: Path = SHADOW_V2_VOL50_STATE_DIR,
) -> tuple[pd.DataFrame, dict[str, Any]]:
	"""读取 V2_vol50 2027 影子双轨配对对照归档（只读，不依赖 lightgbm）。"""
	root = Path(shadow_state_dir)
	paired_path = root / "paired_nav_log.csv"
	summary_path = root / "paired_summary.json"
	paired = pd.read_csv(paired_path) if paired_path.is_file() and paired_path.stat().st_size else pd.DataFrame()
	if not paired.empty and "trade_date" in paired:
		paired["trade_date"] = pd.to_datetime(paired["trade_date"])
		paired = paired.sort_values("trade_date").reset_index(drop=True)
	summary: dict[str, Any] = {}
	if summary_path.is_file() and summary_path.stat().st_size:
		summary = json.loads(summary_path.read_text(encoding="utf-8"))
	return paired, summary


def create_attack_husky_trading_context(
	*,
	account_id: str = DEFAULT_SIM_ACCOUNT_ID,
	strategy_id: str = STRATEGY_ID,
	ledger_path: Path = DEFAULT_LEDGER_PATH,
	datahub_config: Path = DEFAULT_TRADING_CONFIG,
	enable_orders: bool = False,
) -> tuple[PortfolioLedger, Any, Any, ExecutionEngine]:
	"""复用共享交易上下文组装模拟盘账本、QMT 交易 Adapter、行情服务与执行引擎。"""
	return create_v5_trading_context(
		account_id=account_id,
		strategy_id=strategy_id,
		ledger_path=ledger_path,
		datahub_config=datahub_config,
		enable_orders=enable_orders,
	)


def fetch_batched_realtime_ticks(
	service: Any,
	symbols: list[str],
	*,
	batch_size: int = 400,
	limits: dict[str, tuple[float, float]] | None = None,
) -> pd.DataFrame:
	"""分批经 DataHub service.get_realtime() 抓取实时快照并解析为竞价表。"""
	if not symbols:
		return parse_realtime_auction_ticks(pd.DataFrame(), limits=limits)
	parts: list[pd.DataFrame] = []
	for start in range(0, len(symbols), max(1, int(batch_size))):
		chunk = tuple(symbols[start : start + batch_size])
		ticks = service.get_realtime(DataRequest(symbols=chunk, frequency="tick", adjust="none"), use_cache=False)
		parsed = parse_realtime_auction_ticks(ticks, limits=limits)
		if not parsed.empty:
			parts.append(parsed)
	return pd.concat(parts, ignore_index=True) if parts else parse_realtime_auction_ticks(pd.DataFrame(), limits=limits)


def execute_auction_buy_orders(
	engine: ExecutionEngine,
	planned: list[PlannedBuyOrder],
	quotes: dict[str, Quote],
	*,
	now: datetime,
	allow_call_auction: bool = True,
	wait_settlement: bool = False,
) -> list[dict[str, Any]]:
	"""Submit serially with a fresh clock and an absolute auction-only deadline."""
	deadline = now.astimezone(SHANGHAI).replace(hour=9, minute=25, second=0, microsecond=0)
	if isinstance(engine, ExecutionEngine):
		current = datetime.now(SHANGHAI)
		if current >= deadline or current.date() != deadline.date() or current.time() < dt_time(9, 24, 57):
			return [{"client_id": item.client_id, "symbol": item.symbol, "status": "skipped_deadline"} for item in planned]
		batch = [
			{
				"client_id": item.client_id,
				"symbol": item.symbol,
				"side": "buy",
				"quantity": item.quantity,
				"limit_price": item.limit_price,
			}
			for item in planned
		]
		return engine.submit_order_batch(
			batch,
			quotes,
			now=current,
			allow_call_auction=allow_call_auction,
			allow_concurrent_same_day=True,
			deadline=deadline,
			wait_settlement=wait_settlement,
		)
	results: list[dict[str, Any]] = []
	for item in planned:
		current = datetime.now(SHANGHAI)
		if current >= deadline or current.date() != deadline.date() or current.time() < dt_time(9, 24, 57):
			results.append({"client_id": item.client_id, "symbol": item.symbol, "status": "skipped_deadline"})
			continue
		quote = quotes.get(item.symbol)
		if quote is None:
			results.append({"client_id": item.client_id, "symbol": item.symbol, "status": "skipped_missing_quote"})
			continue
		try:
			order = engine.submit_order(
				client_id=item.client_id,
				symbol=item.symbol,
				side="buy",
				quantity=item.quantity,
				limit_price=item.limit_price,
				quote=quote,
				now=current,
				deadline=deadline,
				allow_call_auction=allow_call_auction,
				allow_concurrent_same_day=True,
			)
			results.append(order)
		except Exception as exc:  # noqa: BLE001 - expose each failed submission for reconciliation
			results.append({"client_id": item.client_id, "symbol": item.symbol, "status": "error", "detail": str(exc)})
	return results


def sync_filled_lots(
	engine: ExecutionEngine,
	planned: list[PlannedBuyOrder],
	*,
	trade_date: str,
	state_dir: Path = DEFAULT_STATE_DIR,
) -> list[dict[str, Any]]:
	"""同步竞价成交并将当日实际成交批次持久化到 lots.json（供次日 ml_sell_t2late 使用）。"""
	engine.sync()
	existing = load_lots_state(state_dir)
	existing_ids = {item.get("client_id"): i for i, item in enumerate(existing)}
	for item in planned:
		row = engine.ledger.order(item.client_id)
		if not row or int(row.get("filled", 0)) <= 0:
			continue
		filled_qty = int(row["filled"])
		avg_px = float(row["notional"]) / filled_qty if filled_qty > 0 and float(row.get("notional", 0)) > 0 else item.limit_price
		ind = item.t0_meta.get("indicative")
		t0_drift = (avg_px / ind - 1.0) if (ind is not None and np.isfinite(ind) and ind > 0) else np.nan
		updated = {
			**item.t0_meta,
			"client_id": item.client_id,
			"entry_date": iso_day(trade_date),
			"qty": filled_qty,
			"entry_price": round(avg_px, 4),
			"t0_drift": t0_drift,
			"hold_days": 0,
		}
		if item.client_id in existing_ids:
			existing[existing_ids[item.client_id]] = updated
		else:
			existing.append(updated)
	save_lots_state(existing, state_dir=state_dir)
	return existing


__all__ = [
	"DEEP_FEATURES",
	"DEFAULT_CACHE_DIR",
	"DEFAULT_LEDGER_PATH",
	"DEFAULT_MAX_BUY_DATE",
	"DEFAULT_MODEL_YEAR",
	"DEFAULT_RAW_DATA_DIR",
	"DEFAULT_SIM_ACCOUNT_ID",
	"DEFAULT_SIM_CAPITAL",
	"DEFAULT_STATE_DIR",
	"DEFAULT_TRADING_CONFIG",
	"HUSKY_MARKETS",
	"HUSKY_SUFFIXES",
	"MODEL_SPECS",
	"PATH_FEATURES",
	"RETENTION_FEATURES",
	"SELL10_FEATURES",
	"SHANGHAI",
	"STRATEGY_ID",
	"VARIANT_NAME",
	"VOLUME_FEATURES",
	"AuctionCollector",
	"CausalLockStateMachine",
	"MinuteBarCollector",
	"PlannedBuyOrder",
	"auction_buy_client_id",
	"build_premarket_candidates",
	"build_sell10_features",
	"cleanup_v5_unfilled_orders",
	"compute_sell_limit_price",
	"create_attack_husky_trading_context",
	"enrich_lots_for_sell_day",
	"execute_auction_buy_orders",
	"export_v5_run_snapshot",
	"fetch_batched_realtime_ticks",
	"husky_universe",
	"load_attack_husky_daily_profit",
	"load_frozen_models",
	"load_lots_state",
	"load_premarket_candidates",
	"load_prev_nav",
	"load_t0_shortlist_symbols",
	"m1_universe",
	"minute_index_from_clock",
	"ml_sell_t2late_base_target",
	"parse_realtime_auction_ticks",
	"plan_auction_buy_orders",
	"plan_sell_slice_quantity",
	"prepare_attack_husky_daily_pipeline",
	"prepare_early_cutoff_panel",
	"save_auction_outputs",
	"save_lots_state",
	"score_k5_ens20_pos345_candidates",
	"score_milestone_1_candidates",
	"score_v2_vol50_candidates",
	"apply_v2_vol50_weights",
	"score_auction_shortlist",
	"release_fee_batched_target",
	"MILESTONE_1_STRATEGY_ID",
	"MILESTONE_2_STRATEGY_ID",
	"MILESTONE_2_STATE_DIR",
	"PAPER_STATE_DIR",
	"PAPER_VERSION",
	"SHADOW_V2_VOL50_VERSION",
	"SHADOW_V2_VOL50_STRATEGY_ID",
	"SHADOW_V2_VOL50_STATE_DIR",
	"SHADOW_V2_VOL50_TILT",
	"HIT_MODEL_SPEC",
	"load_attack_husky_shadow_comparison",
	"sell_slice_client_id",
	"sync_filled_lots",
	"verify_frozen_models",
]
