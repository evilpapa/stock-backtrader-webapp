"""Small Cap V3 全市场面板数据装配、T-1 风控因子计算与日频回测引擎。

复用仓库已有本地全市场日频面板（``data/micro_cap_timing_plus/raw/`` 与 ``reference/``），
并通过 DataHub 获取并缓存日经 225 ETF（默认 ``513520.SH``）。
全部选股与风控决策均调用 ``src/strategy/small_cap.py`` 中的单一权威实现。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.datahub import DataRequest, create_service
from src.datahub.duckdb_frames import frame_paths, read_frame, write_frame
from src.strategy.micro_cap_timing_plus import (
	MicroCapTimingParams,
	build_position_states,
	compute_signals,
)
from src.strategy.small_cap import (
	SmallCapParams,
	SmallCapRiskInputs,
	SmallCapState,
	apply_shenwan_quality_filter,
	check_stock_take_profit,
	compute_rsrs_slope,
	compute_shenwan_value_score,
	compute_vol_low_score_panel,
	score_small_cap_v3_pool,
)
from src.strategy_evaluation import BacktestEvaluation, drawdown_from_nav, evaluate_returns
from src.utils.commission import ChinaStockCommission
from src.utils.free_cash_flow_data import DATA_DIR as DEFAULT_FCF_DATA_DIR
from src.utils.micro_cap_data import build_factors, build_micro_index, select_constituents
from src.utils.small_cap_fundamentals import SmallCapV5FundamentalData, load_small_cap_v5_fundamental_data

DEFAULT_RAW_DATA_DIR = Path("data") / "micro_cap_timing_plus"
DEFAULT_SMALL_CAP_DATA_DIR = Path("data") / "small_cap"
DEFAULT_NIKKEI_CODE = "513520.SH"
_CHINEXT_20PCT_START = pd.Timestamp("2020-08-24")


@dataclass(frozen=True, slots=True)
class SmallCapV3CostConfig:
	"""回测成交成本、滑点与交易约束配置。"""

	commission_rate: float = float(ChinaStockCommission.params.commission)
	min_commission: float = float(ChinaStockCommission.params.min_comm)
	stamp_duty_rate: float = 0.0005  # 卖方印花税（2023-08-28 起为万分之五，研究可配置）
	slippage_rate: float = 0.0010  # 单边冲击滑点（默认千一，可按情景调整）
	idle_cash_annual_rate: float = 0.0  # 15:01 逆回购年化收益率（默认 0 保守口径）
	enforce_tradability: bool = True  # 是否执行当日停牌/涨跌停不可买/不可卖约束
	min_trade_value_pct: float = 0.001  # 最小调仓金额占总资产比例


@dataclass(frozen=True)
class SmallCapV3MarketData:
	"""全市场 Small Cap V3 面板输入容器（所有矩阵按交易日升序对齐）。"""

	close: pd.DataFrame
	high: pd.DataFrame
	low: pd.DataFrame
	pre_close: pd.DataFrame
	pct_chg: pd.DataFrame
	vol: pd.DataFrame
	amount: pd.DataFrame
	total_mv_yi: pd.DataFrame
	is_st: pd.DataFrame
	list_dates: pd.Series
	zz1000: pd.Series
	hs300: pd.Series
	nikkei: pd.Series | None
	data_sources: dict[str, Any]
	open_price: pd.DataFrame | None = None
	main_net: pd.DataFrame | None = None
	zz2000: pd.Series | None = None
	fundamentals: SmallCapV5FundamentalData | None = None


@dataclass(frozen=True)
class SmallCapV3PanelResult:
	"""全市场 Small Cap V3 面板回测产物。"""

	daily_returns: pd.Series
	nav: pd.Series
	drawdown: pd.Series
	evaluation: BacktestEvaluation
	risk_log: pd.DataFrame
	rebalance_history: list[dict[str, Any]]
	final_equity: float
	total_commission: float
	total_stamp_duty: float
	total_slippage: float
	avg_daily_turnover: float
	panic_trigger_dates: list[str]
	panic_active_days: int
	take_profit_count: int
	final_state: SmallCapState | None = None


def _load_daily_api(api: str, columns: list[str], raw_dir: Path, start_tag: str | None = None) -> pd.DataFrame:
	files = frame_paths(raw_dir / api)
	if start_tag is not None:
		files = [path for path in files if path.stem >= start_tag]
	frames = [read_frame(path, columns=columns) for path in files]
	frames = [frame for frame in frames if not frame.empty]
	if not frames:
		raise FileNotFoundError(f"缺少本地日频面板文件: {raw_dir / api}")
	return pd.concat(frames, ignore_index=True)


def load_or_fetch_nikkei_close(
	*,
	code: str = DEFAULT_NIKKEI_CODE,
	start: str = "2019-06-01",
	end: str = "2026-11-30",
	cache_dir: Path = DEFAULT_SMALL_CAP_DATA_DIR / "reference",
	refresh: bool = False,
) -> tuple[pd.Series, dict[str, Any]]:
	"""读取本地缓存的日经 ETF 前复权收盘价；缺失时通过 DataHub 获取并原子缓存。"""
	cache_path = cache_dir / f"etf_{code}.duckdb"
	if cache_path.exists() and not refresh:
		frame = read_frame(cache_path)
		frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.normalize()
		series = frame.set_index("trade_date")["close"].astype(float).sort_index()
		meta = {"source": "local_cache", "path": str(cache_path), "rows": len(series)}
		return series, meta

	service = create_service()
	try:
		bars = service.get_daily(
			DataRequest(symbols=(code,), start=start, end=end, frequency="1d", adjust="qfq")
		)
	finally:
		service.close()
	if bars.empty:
		raise RuntimeError(f"DataHub 未返回日经 ETF {code} 的历史日线")
	dt = pd.to_datetime(bars["datetime"])
	if getattr(dt.dt, "tz", None) is not None:
		dt = dt.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
	saved = pd.DataFrame(
		{
			"ts_code": code,
			"trade_date": dt.dt.normalize(),
			"close": pd.to_numeric(bars["close"], errors="coerce"),
		}
	).dropna(subset=["trade_date", "close"]).drop_duplicates(subset=["trade_date"], keep="last").sort_values("trade_date")
	meta = {
		"source": bars.attrs.get("source", "datahub"),
		"adjust": bars.attrs.get("adjust", "qfq"),
		"data_version": bars.attrs.get("data_version", ""),
		"path": str(cache_path),
		"rows": len(saved),
	}
	write_frame(cache_path, saved, metadata=meta)
	series = saved.set_index("trade_date")["close"].astype(float).sort_index()
	return series, meta


def load_small_cap_v3_market_data(
	*,
	raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
	small_cap_data_dir: Path = DEFAULT_SMALL_CAP_DATA_DIR,
	fcf_data_dir: Path = DEFAULT_FCF_DATA_DIR,
	load_start: str = "2018-01-01",
	nikkei_code: str = DEFAULT_NIKKEI_CODE,
	fetch_nikkei: bool = True,
	refresh_nikkei: bool = False,
	include_micro_timing: bool = False,
	include_fundamentals: bool = False,
) -> SmallCapV3MarketData:
	"""装配全市场 Small Cap V3 / V4 / V5 面板（默认从 2018-01-01 起加载以覆盖 250 日预热）。"""
	raw = raw_data_dir / "raw"
	ref = raw_data_dir / "reference"
	start_tag = pd.Timestamp(load_start).strftime("%Y%m%d")

	daily_cols = ["ts_code", "trade_date", "high", "low", "close", "pre_close", "pct_chg", "vol", "amount"]
	if include_micro_timing:
		daily_cols.insert(2, "open")
	daily = _load_daily_api("daily", daily_cols, raw, start_tag=start_tag)
	basic_cols = ["ts_code", "trade_date", "total_mv"]
	if include_fundamentals:
		basic_cols.extend(["pe_ttm", "dv_ttm", "dv_ratio"])
	basic = _load_daily_api("daily_basic", basic_cols, raw, start_tag=start_tag)
	st = _load_daily_api("stock_st", ["ts_code", "trade_date"], raw, start_tag=start_tag)

	for frame in (daily, basic, st):
		frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.normalize()
	st["is_st"] = True

	def _pivot(frame: pd.DataFrame, column: str) -> pd.DataFrame:
		return frame.pivot(index="trade_date", columns="ts_code", values=column).sort_index()

	close = _pivot(daily, "close")
	dates = close.index
	cols = close.columns

	open_price = _pivot(daily, "open").reindex(index=dates, columns=cols) if include_micro_timing else None
	high = _pivot(daily, "high").reindex(index=dates, columns=cols)
	low = _pivot(daily, "low").reindex(index=dates, columns=cols)
	pre_close = _pivot(daily, "pre_close").reindex(index=dates, columns=cols)
	pct_chg = _pivot(daily, "pct_chg").reindex(index=dates, columns=cols)
	vol = _pivot(daily, "vol").reindex(index=dates, columns=cols)
	amount = _pivot(daily, "amount").reindex(index=dates, columns=cols)
	total_mv_yi = (_pivot(basic, "total_mv") / 1e4).reindex(index=dates, columns=cols)
	is_st = _pivot(st, "is_st").reindex(index=dates, columns=cols).eq(True)

	stock_basic = read_frame(ref / "stock_basic.duckdb")
	code_col = "ts_code" if "ts_code" in stock_basic.columns else "symbol"
	stock_basic = stock_basic.drop_duplicates(code_col)
	parsed_list = pd.to_datetime(stock_basic.set_index(code_col)["list_date"], errors="coerce")
	if getattr(parsed_list.dt, "tz", None) is not None:
		parsed_list = parsed_list.dt.tz_convert("Asia/Shanghai").dt.tz_localize(None)
	list_dates = parsed_list.dt.normalize().reindex(cols)

	def _load_index(code: str) -> pd.Series:
		frame = read_frame(ref / f"index_{code}.duckdb")
		frame["trade_date"] = pd.to_datetime(frame["trade_date"]).dt.normalize()
		return frame.set_index("trade_date")["close"].astype(float).sort_index()

	zz1000 = _load_index("000852.SH")
	hs300 = _load_index("000300.SH")

	main_net: pd.DataFrame | None = None
	zz2000: pd.Series | None = None
	micro_meta: dict[str, Any] = {}
	if include_micro_timing:
		flow = _load_daily_api("moneyflow", ["ts_code", "trade_date", "net_mf_amount"], raw, start_tag=start_tag)
		flow["trade_date"] = pd.to_datetime(flow["trade_date"]).dt.normalize()
		main_net = _pivot(flow, "net_mf_amount").reindex(index=dates, columns=cols)
		zz2000 = _load_index("932000.CSI")
		micro_meta = {
			"moneyflow_range": (flow["trade_date"].min().strftime("%Y-%m-%d"), flow["trade_date"].max().strftime("%Y-%m-%d")),
			"zz2000_range": (zz2000.index.min().strftime("%Y-%m-%d"), zz2000.index.max().strftime("%Y-%m-%d")),
		}

	nikkei: pd.Series | None = None
	nikkei_meta: dict[str, Any] = {"source": "disabled"}
	if fetch_nikkei:
		nikkei, nikkei_meta = load_or_fetch_nikkei_close(
			code=nikkei_code,
			start="2019-06-01",
			end=dates.max().strftime("%Y-%m-%d"),
			cache_dir=small_cap_data_dir / "reference",
			refresh=refresh_nikkei,
		)

	fundamentals: SmallCapV5FundamentalData | None = None
	fund_meta: dict[str, Any] = {}
	if include_fundamentals:
		basic["dv_eff"] = pd.to_numeric(basic["dv_ttm"], errors="coerce").combine_first(
			pd.to_numeric(basic["dv_ratio"], errors="coerce")
		)
		pe_ttm_df = _pivot(basic, "pe_ttm").reindex(index=dates, columns=cols)
		dv_ttm_df = _pivot(basic, "dv_eff").reindex(index=dates, columns=cols)
		fundamentals = load_small_cap_v5_fundamental_data(
			dates,
			cols,
			raw_data_dir=raw_data_dir,
			fcf_data_dir=fcf_data_dir,
			load_start=load_start,
			pe_ttm=pe_ttm_df,
			dv_ttm=dv_ttm_df,
		)
		fund_meta = {"fundamentals": fundamentals.metadata}

	return SmallCapV3MarketData(
		close=close,
		high=high,
		low=low,
		pre_close=pre_close,
		pct_chg=pct_chg,
		vol=vol,
		amount=amount,
		total_mv_yi=total_mv_yi,
		is_st=is_st,
		list_dates=list_dates,
		zz1000=zz1000,
		hs300=hs300,
		nikkei=nikkei,
		open_price=open_price,
		main_net=main_net,
		zz2000=zz2000,
		fundamentals=fundamentals,
		data_sources={
			"raw_data_dir": str(raw_data_dir),
			"daily_range": (dates.min().strftime("%Y-%m-%d"), dates.max().strftime("%Y-%m-%d")),
			"stocks": len(cols),
			"zz1000_range": (zz1000.index.min().strftime("%Y-%m-%d"), zz1000.index.max().strftime("%Y-%m-%d")),
			"nikkei": nikkei_meta,
			**micro_meta,
			**fund_meta,
		},
	)


def _vectorized_limit_masks(
	close: pd.DataFrame,
	pre_close: pd.DataFrame,
	is_st: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame]:
	"""向量化计算全市场逐日精确涨停/跌停掩码（按 A 股板块涨跌幅规则四舍五入至分）。"""
	cols = pd.Index(close.columns.astype(str))
	dates = close.index
	n_dates, n_cols = close.shape

	is_bj = np.asarray(cols.str.endswith(".BJ") | cols.str.startswith(("4", "8", "9")), dtype=bool)
	is_star = np.asarray(cols.str.startswith("688"), dtype=bool)
	is_chinext = np.asarray(cols.str.startswith("30"), dtype=bool)
	chinext_20 = np.asarray(dates >= _CHINEXT_20PCT_START, dtype=bool)[:, None]

	rates = np.full((n_dates, n_cols), 0.10, dtype=float)
	rates = np.where(is_st.to_numpy(dtype=bool), 0.05, rates)
	rates = np.where(is_chinext[None, :] & chinext_20, 0.20, rates)
	rates = np.where(is_star[None, :], 0.20, rates)
	rates = np.where(is_bj[None, :], 0.30, rates)

	pre_vals = pre_close.to_numpy(dtype=float)
	close_vals = close.to_numpy(dtype=float)
	valid = np.isfinite(pre_vals) & np.isfinite(close_vals) & (pre_vals > 0) & (close_vals > 0)

	# 银行家舍入与四舍五入在半厘位有微小差异，加 1e-12 保持与 ROUND_HALF_UP 一致
	up_limit = np.floor(pre_vals * (1.0 + rates) * 100.0 + 0.5 + 1e-9) / 100.0
	down_limit = np.floor(pre_vals * (1.0 - rates) * 100.0 + 0.5 + 1e-9) / 100.0

	is_up = valid & (close_vals >= up_limit - 1e-9)
	is_down = valid & (close_vals <= down_limit + 1e-9)
	return (
		pd.DataFrame(is_up, index=dates, columns=close.columns),
		pd.DataFrame(is_down, index=dates, columns=close.columns),
	)


def _compute_adjusted_ohlc(
	close: pd.DataFrame,
	high: pd.DataFrame,
	low: pd.DataFrame,
	pct_chg: pd.DataFrame,
) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
	"""由 ``pct_chg`` 构造连续复权价链，并同日等比缩放 high/low 消除除权断层。"""
	ret = pct_chg.fillna(0.0) / 100.0
	adj_close = (1.0 + ret).cumprod().where(close.notna())
	scale = adj_close.div(close.replace(0.0, np.nan))
	adj_high = high.mul(scale)
	adj_low = low.mul(scale)
	return adj_close, adj_high, adj_low


def compute_market_risk_table(
	data: SmallCapV3MarketData,
	params: SmallCapParams,
	*,
	adj_close: pd.DataFrame | None = None,
	is_limit_up: pd.DataFrame | None = None,
) -> pd.DataFrame:
	"""预计算每日收盘可得的全市场风控与恐慌层指标（第 ``d`` 行仅含截至 ``d`` 日收盘信息）。"""
	if adj_close is None:
		adj_close, _, _ = _compute_adjusted_ohlc(data.close, data.high, data.low, data.pct_chg)
	if is_limit_up is None:
		is_limit_up, _ = _vectorized_limit_masks(data.close, data.pre_close, data.is_st)

	dates = data.close.index
	active = data.close.notna() & data.vol.gt(0)
	active_ex_st = active & ~data.is_st

	# 1. 全市场 20 日 NHNL 及其 8 日均值
	roll_max_20 = adj_close.rolling(20, min_periods=20).max()
	roll_min_20 = adj_close.rolling(20, min_periods=20).min()
	nh = (active_ex_st & adj_close.ge(roll_max_20 - 1e-12)).sum(axis=1)
	nl = (active_ex_st & adj_close.le(roll_min_20 + 1e-12)).sum(axis=1)
	nhnl = (nh - nl).astype(float)
	nhnl_ma8 = nhnl.rolling(params.guard_nhnl_ma_days, min_periods=params.guard_nhnl_ma_days).mean()

	# 2. 全市场昨日涨停家数
	limit_up_count = (is_limit_up & active).sum(axis=1).astype(float)

	# 3. 中证 1000 相对沪深 300 的 20 日超额收益 & 中证 1000 恐慌指标
	zz = data.zz1000.reindex(dates)
	hs = data.hs300.reindex(dates)
	zz_rel_hs = zz.pct_change(params.guard_rel_days, fill_method=None) - hs.pct_change(
		params.guard_rel_days, fill_method=None
	)
	zz_dd250 = zz / zz.rolling(params.panic_dd_days, min_periods=params.panic_dd_days).max() - 1.0
	zz_ret1 = zz.pct_change(1, fill_method=None)

	# 4. 成交额最大/最小 N 只股票的 10 日平均收益
	ret_n = adj_close.pct_change(params.turnover_ret_days, fill_method=None)
	amt_vals = data.amount.where(active_ex_st & data.amount.gt(0) & ret_n.notna()).to_numpy(dtype=float)
	ret_vals = ret_n.to_numpy(dtype=float)
	top_n = int(params.turnover_top_n)
	top_ret = np.full(len(dates), np.nan, dtype=float)
	bottom_ret = np.full(len(dates), np.nan, dtype=float)
	for idx in range(len(dates)):
		row_amt = amt_vals[idx]
		valid_idx = np.flatnonzero(np.isfinite(row_amt))
		if valid_idx.size < top_n:
			continue
		order = valid_idx[np.argsort(row_amt[valid_idx])]
		bottom_ret[idx] = float(np.nanmean(ret_vals[idx, order[:top_n]]))
		top_ret[idx] = float(np.nanmean(ret_vals[idx, order[-top_n:]]))

	# 5. 日经 ETF 10 日收益再取 10 日均线
	if data.nikkei is not None and not data.nikkei.empty:
		nk = data.nikkei.reindex(dates).ffill()
		nk_ret = nk.pct_change(params.nikkei_ret_days, fill_method=None)
		nikkei_ret_ma = nk_ret.rolling(params.nikkei_ma_days, min_periods=params.nikkei_ma_days).mean()
	else:
		nikkei_ret_ma = pd.Series(np.nan, index=dates, dtype=float)

	return pd.DataFrame(
		{
			"nhnl": nhnl,
			"nhnl_ma8": nhnl_ma8,
			"limit_up_count": limit_up_count,
			"zz1000_rel_hs300": zz_rel_hs,
			"turnover_top_ret": top_ret,
			"turnover_bottom_ret": bottom_ret,
			"nikkei_ret_ma": nikkei_ret_ma,
			"zz1000_dd250": zz_dd250,
			"zz1000_ret1": zz_ret1,
		},
		index=dates,
	)


def compute_micro_timing_signals(
	data: SmallCapV3MarketData,
	*,
	timing_params: MicroCapTimingParams | None = None,
	size: int = 400,
	min_listed_days: int = 60,
) -> tuple[pd.DataFrame, pd.DataFrame]:
	"""复用 ``micro_cap_data`` 与 ``micro_cap_timing_plus`` 计算逐日微盘指数与 T 日收盘可得择时信号。"""
	if data.main_net is None:
		raise ValueError("计算微盘择时信号需要包含资金流面板 (main_net)；请使用 include_micro_timing=True 加载")
	tp = timing_params or MicroCapTimingParams()
	panels = {
		"open": data.open_price if data.open_price is not None else data.close,
		"high": data.high,
		"low": data.low,
		"close": data.close,
		"pre_close": data.pre_close,
		"pct_chg": data.pct_chg,
		"vol": data.vol,
		"amount": data.amount,
		"total_mv": data.total_mv_yi,
		"main_net": data.main_net,
		"is_st": data.is_st,
	}
	members = select_constituents(
		panels,
		size=size,
		min_listed_days=min_listed_days,
		list_dates=data.list_dates,
	)
	index, active = build_micro_index(panels, members)
	factors = build_factors(panels, active, ma_window=tp.ma_window).reindex(index.index)
	large = data.hs300.reindex(index.index)
	small = data.zz2000.reindex(index.index) if data.zz2000 is not None else index["close"]
	style_gap = large.pct_change(20, fill_method=None) - small.pct_change(20, fill_method=None)
	signals = compute_signals(index, factors, style_gap, tp)
	return index, signals


def compute_micro_timing_table(
	data: SmallCapV3MarketData,
	*,
	timing_params: MicroCapTimingParams | None = None,
	size: int = 400,
	min_listed_days: int = 60,
	use_bottom: bool = True,
	use_top: bool = False,
	precomputed_signals: pd.DataFrame | None = None,
) -> pd.DataFrame:
	"""输出对齐到全市场日期的微盘择时状态表（第 ``d`` 行仅含截至 ``d`` 日收盘信息）。"""
	tp = timing_params or MicroCapTimingParams()
	if precomputed_signals is None:
		_, signals = compute_micro_timing_signals(
			data, timing_params=tp, size=size, min_listed_days=min_listed_days
		)
	else:
		signals = precomputed_signals
	states = build_position_states(signals, tp, use_bottom=use_bottom, use_top=use_top)
	table = pd.DataFrame(
		{
			"micro_timing_pos": states["position"],
			"micro_trend_on": states["trend_on"],
			"micro_bottom_trigger": states["bottom_trigger"],
			"micro_crisis_trigger": states["crisis_trigger"],
			"micro_bottom_active": states["bottom_active"],
			"micro_bottom_episode": states["bottom_episode"],
			"micro_top_trigger": states["top_trigger"],
			"micro_top_active": states["top_active"],
			"micro_regime": states["regime"],
		},
		index=states.index,
	)
	return table.reindex(data.close.index)


def _main_board_mask(columns: pd.Index) -> np.ndarray:
	codes = pd.Index(columns.astype(str))
	return np.asarray(
		~codes.str.startswith(("688", "30", "4", "8", "9"))
		& ~codes.str.endswith(".BJ"),
		dtype=bool,
	)


def precompute_small_cap_v3_selection(
	data: SmallCapV3MarketData,
	params: SmallCapParams,
	*,
	start_date: str | pd.Timestamp = "2019-06-25",
	end_date: str | pd.Timestamp | None = None,
	adj_ohlc: tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame] | None = None,
	limit_masks: tuple[pd.DataFrame, pd.DataFrame] | None = None,
	include_next_day: bool = False,
) -> dict[int, tuple[list[str], dict[str, float], float | None]]:
	"""按 T-1 收盘预计算回测区间每日选股结果与池内收益，供多组择时/风控臂零偏差复用。"""
	dates = data.close.index
	cols = data.close.columns
	if adj_ohlc is None:
		adj_close, adj_high, adj_low = _compute_adjusted_ohlc(data.close, data.high, data.low, data.pct_chg)
	else:
		adj_close, adj_high, adj_low = adj_ohlc
	if limit_masks is None:
		is_limit_up, is_limit_down = _vectorized_limit_masks(data.close, data.pre_close, data.is_st)
	else:
		is_limit_up, is_limit_down = limit_masks
	is_limit_move = is_limit_up | is_limit_down

	ret_mom = adj_close.pct_change(params.mom_days, fill_method=None).to_numpy(dtype=float)
	vol_arr = (data.pct_chg / 100.0).rolling(params.vol_days, min_periods=params.vol_days).std().to_numpy(dtype=float)
	ret_pool = adj_close.pct_change(params.pool_ret_days, fill_method=None).to_numpy(dtype=float)

	close_arr = data.close.to_numpy(dtype=float)
	vol_shares_arr = data.vol.to_numpy(dtype=float)
	mv_arr = data.total_mv_yi.to_numpy(dtype=float)
	st_arr = data.is_st.to_numpy(dtype=bool)
	limit_move_arr = is_limit_move.to_numpy(dtype=bool)
	adj_high_arr = adj_high.to_numpy(dtype=float)
	adj_low_arr = adj_low.to_numpy(dtype=float)

	main_board = _main_board_mask(cols) if params.main_board_only else np.ones(len(cols), dtype=bool)
	list_ns = data.list_dates.to_numpy(dtype="datetime64[D]")
	date_ns = dates.to_numpy(dtype="datetime64[D]")

	start_ts = pd.Timestamp(start_date).normalize()
	end_ts = pd.Timestamp(end_date).normalize() if end_date is not None else dates.max()
	sim_indices = np.flatnonzero((dates >= start_ts) & (dates <= end_ts))
	if include_next_day and sim_indices.size > 0:
		sim_indices = np.append(sim_indices, int(sim_indices[-1]) + 1)
	rsrs_w = int(params.rsrs_days)

	use_quality = params.quality_profit_filter or params.quality_shenwan_filter
	use_value = (params.value_w != 0.0) or (params.value_top_pct < 1.0)
	use_ind_cap = params.industry_max_pct < 1.0
	use_fund = use_quality or use_value or use_ind_cap
	use_vol_low = bool(params.vol_low_filter_enabled)
	if use_vol_low:
		vol_low_arr = compute_vol_low_score_panel(
			data.amount,
			data.high,
			data.low,
			data.close,
			pre_close=data.pre_close,
			pct_chg=data.pct_chg,
			vol_days=params.vol_low_vol_days,
		).to_numpy(dtype=float)
	else:
		vol_low_arr = None
	if use_fund:
		if data.fundamentals is None:
			raise ValueError("启用 V5 质量/价值/行业约束需要包含 fundamentals 面板；请使用 include_fundamentals=True 加载")
		fund = data.fundamentals
		profit_arr = fund.profit_ttm.reindex(index=dates, columns=cols).to_numpy(dtype=float)
		fcf_arr = fund.fcf_ttm.reindex(index=dates, columns=cols).to_numpy(dtype=float)
		roe_mean_arr = fund.roe_12q_mean.reindex(index=dates, columns=cols).to_numpy(dtype=float)
		roe_std_arr = fund.roe_12q_std.reindex(index=dates, columns=cols).to_numpy(dtype=float)
		eq_arr = fund.earnings_quality.reindex(index=dates, columns=cols).to_numpy(dtype=float)
		pe_arr = fund.pe_ttm.reindex(index=dates, columns=cols).to_numpy(dtype=float)
		dv_arr = fund.dv_ttm.reindex(index=dates, columns=cols).to_numpy(dtype=float)
		ind_arr = fund.industry.reindex(index=dates, columns=cols).to_numpy(dtype=object)
	else:
		profit_arr = fcf_arr = roe_mean_arr = roe_std_arr = eq_arr = pe_arr = dv_arr = ind_arr = None

	selection_by_pos: dict[int, tuple[list[str], dict[str, float], float | None]] = {}
	for pos_i in sim_indices:
		prev_i = int(pos_i) - 1
		if prev_i < 0:
			continue
		age_days = (date_ns[prev_i] - list_ns).astype("timedelta64[D]").astype(float)
		eligible_mask = (
			main_board
			& ~st_arr[prev_i]
			& np.isfinite(close_arr[prev_i])
			& (close_arr[prev_i] > params.min_price)
			& np.isfinite(vol_shares_arr[prev_i])
			& (vol_shares_arr[prev_i] > 0)
			& np.isfinite(mv_arr[prev_i])
			& (mv_arr[prev_i] >= params.min_cap)
			& (mv_arr[prev_i] <= params.max_cap)
			& np.isfinite(age_days)
			& (age_days >= params.listing_days)
		)
		elig_idx = np.flatnonzero(eligible_mask)
		val_scores_by_idx: dict[int, float] = {}
		if elig_idx.size > 0 and use_fund:
			if use_quality:
				q_df = pd.DataFrame(
					{
						"profit_ttm": profit_arr[prev_i, elig_idx],
						"roe_12q_mean": roe_mean_arr[prev_i, elig_idx],
						"roe_12q_std": roe_std_arr[prev_i, elig_idx],
						"earnings_quality": eq_arr[prev_i, elig_idx],
					},
					index=elig_idx,
				)
				q_mask = apply_shenwan_quality_filter(
					q_df,
					require_profit=params.quality_profit_filter or params.quality_shenwan_filter,
					apply_union_drop=params.quality_shenwan_filter,
					drop_pct=params.quality_drop_pct,
				)
				elig_idx = elig_idx[q_mask.to_numpy(dtype=bool)]

			if elig_idx.size > 0 and use_value:
				pe_v = pe_arr[prev_i, elig_idx]
				ep_s = pd.Series(np.where(np.isfinite(pe_v) & (pe_v > 0.0), 1.0 / pe_v, np.nan), index=elig_idx)
				dv_v = dv_arr[prev_i, elig_idx]
				dv_s = pd.Series(np.where(np.isfinite(dv_v) & (dv_v >= 0.0), dv_v, 0.0), index=elig_idx)
				mv_yuan = mv_arr[prev_i, elig_idx] * 1e8
				fcf_v = fcf_arr[prev_i, elig_idx]
				fcf_y_s = pd.Series(
					np.where(np.isfinite(fcf_v) & np.isfinite(mv_yuan) & (mv_yuan > 0.0), fcf_v / mv_yuan, np.nan),
					index=elig_idx,
				)
				ind_s = pd.Series(ind_arr[prev_i, elig_idx], index=elig_idx)
				val_s = compute_shenwan_value_score(ep_s, dv_s, fcf_y_s, ind_s)
				val_scores_by_idx = {int(k): float(v) for k, v in val_s.dropna().items()}
				if params.value_top_pct < 1.0:
					valid_val = val_s.dropna()
					if valid_val.size >= 5:
						cut = float(valid_val.quantile(1.0 - params.value_top_pct))
						elig_idx = valid_val.index[valid_val >= cut].to_numpy(dtype=int)
					else:
						elig_idx = valid_val.index.to_numpy(dtype=int)

		if elig_idx.size > 0:
			pool_order = elig_idx[np.argsort(mv_arr[prev_i, elig_idx])][: params.pool_num]
			pool_ret_vals = ret_pool[prev_i, pool_order]
			pool_ret_vals = pool_ret_vals[np.isfinite(pool_ret_vals)]
			pool_ret = float(pool_ret_vals.mean()) if pool_ret_vals.size > 0 else None
		else:
			pool_order = np.array([], dtype=int)
			pool_ret = None

		rows = []
		if pool_order.size > 0 and prev_i + 1 >= rsrs_w:
			low_win = adj_low_arr[prev_i - rsrs_w + 1 : prev_i + 1]
			high_win = adj_high_arr[prev_i - rsrs_w + 1 : prev_i + 1]
			for s_idx in pool_order:
				if params.exclude_prev_limit and limit_move_arr[prev_i, s_idx]:
					continue
				mom = ret_mom[prev_i, s_idx]
				vol = vol_arr[prev_i, s_idx]
				if not (np.isfinite(mom) and np.isfinite(vol)):
					continue
				rsrs = compute_rsrs_slope(low_win[:, s_idx], high_win[:, s_idx], r2_weighted=params.rsrs_r2_weighted)
				if not np.isfinite(rsrs):
					continue
				row_item: dict[str, Any] = {
					"code": str(cols[s_idx]),
					"cap": float(mv_arr[prev_i, s_idx]),
					"mom": float(mom),
					"vol": float(vol),
					"rsrs": float(rsrs),
				}
				if use_value:
					row_item["value"] = val_scores_by_idx.get(int(s_idx), float("nan"))
				if use_ind_cap:
					row_item["industry"] = ind_arr[prev_i, s_idx]
				if use_vol_low and vol_low_arr is not None:
					row_item["vol_low_score"] = float(vol_low_arr[prev_i, s_idx])
				rows.append(row_item)
		if rows:
			scored = score_small_cap_v3_pool(pd.DataFrame(rows), params)
			selection_by_pos[int(pos_i)] = (scored.index.tolist(), scored["score"].to_dict(), pool_ret)
		else:
			selection_by_pos[int(pos_i)] = ([], {}, pool_ret)
	return selection_by_pos


def run_small_cap_v3_panel_backtest(
	data: SmallCapV3MarketData,
	*,
	start_date: str | pd.Timestamp = "2019-06-25",
	end_date: str | pd.Timestamp | None = None,
	initial_cash: float = 1_000_000.0,
	params: SmallCapParams | None = None,
	cost_config: SmallCapV3CostConfig | None = None,
	precomputed_risk: pd.DataFrame | None = None,
	precomputed_micro_timing: pd.DataFrame | None = None,
	precomputed_selection: dict[int, tuple[list[str], dict[str, float], float | None]] | None = None,
) -> SmallCapV3PanelResult:
	"""在全市场日频面板上运行严格无前视的 Small Cap V3 回测。

	因果时序约定：
	- 第 ``t`` 日的选股池、四因子打分、五道常规风控与恐慌层仅读取 ``t-1`` 及更早的收盘数据。
	- 第 ``t`` 日 14:54 止盈读取第 ``t`` 日持仓的 ``pct_chg``、``high``、``close``（日频收盘近似），
	  止盈标的当日不再买回。
	- 第 ``t`` 日 14:55 调仓以第 ``t`` 日收盘价撮合，受停牌/涨跌停交易约束与佣金/印花税/滑点扣减。
	- 第 ``t`` 日 15:01 按收盘净资产更新账户峰值，供 ``t+1`` 日小盘回撤风控使用。
	"""
	p = params or SmallCapParams()
	costs = cost_config or SmallCapV3CostConfig()

	dates = data.close.index
	cols = data.close.columns
	col_to_idx = {code: idx for idx, code in enumerate(cols)}

	adj_close, adj_high, adj_low = _compute_adjusted_ohlc(data.close, data.high, data.low, data.pct_chg)
	is_limit_up, is_limit_down = _vectorized_limit_masks(data.close, data.pre_close, data.is_st)
	risk_table = (
		precomputed_risk.reindex(dates)
		if precomputed_risk is not None
		else compute_market_risk_table(data, p, adj_close=adj_close, is_limit_up=is_limit_up)
	)
	needs_micro = p.micro_timing_enabled or p.micro_bottom_panic_mode != "off" or p.micro_bottom_bypass_ramp
	if precomputed_micro_timing is not None:
		micro_table: pd.DataFrame | None = precomputed_micro_timing.reindex(dates)
	elif needs_micro:
		micro_table = compute_micro_timing_table(data)
	else:
		micro_table = None

	selection_map = (
		precomputed_selection
		if precomputed_selection is not None
		else precompute_small_cap_v3_selection(
			data,
			p,
			start_date=start_date,
			end_date=end_date,
			adj_ohlc=(adj_close, adj_high, adj_low),
			limit_masks=(is_limit_up, is_limit_down),
		)
	)

	close_arr = data.close.to_numpy(dtype=float)
	high_arr = data.high.to_numpy(dtype=float)
	pct_arr = (data.pct_chg / 100.0).to_numpy(dtype=float)
	vol_shares_arr = data.vol.to_numpy(dtype=float)
	limit_up_arr = is_limit_up.to_numpy(dtype=bool)
	limit_down_arr = is_limit_down.to_numpy(dtype=bool)

	start_ts = pd.Timestamp(start_date).normalize()
	end_ts = pd.Timestamp(end_date).normalize() if end_date is not None else dates.max()
	sim_indices = np.flatnonzero((dates >= start_ts) & (dates <= end_ts))
	if sim_indices.size == 0:
		raise ValueError(f"回测区间 [{start_ts.date()}, {end_ts.date()}] 内无交易日")

	state = SmallCapState(p)
	cash = float(initial_cash)
	dividend_val = 0.0
	# positions: stock_idx -> current market value (yuan)
	positions: dict[int, float] = {}
	state.update_eod_peak(cash)

	use_div_idle = p.dividend_idle_mode != "off"
	if use_div_idle:
		if data.fundamentals is None or data.fundamentals.dividend_index is None:
			raise ValueError("启用 V5 红利防御轮动需要加载 fundamentals.dividend_index (H00922.CSI)")
		div_close_s = data.fundamentals.dividend_index.reindex(dates).ffill()
		div_close_arr = div_close_s.to_numpy(dtype=float)
		div_ret_arr = div_close_s.pct_change().fillna(0.0).to_numpy(dtype=float)
		div_ma20_arr = div_close_s.rolling(20, min_periods=20).mean().to_numpy(dtype=float)
	else:
		div_close_arr = div_ret_arr = div_ma20_arr = None

	def _etf_fee(notional: float) -> tuple[float, float]:
		if notional <= 0.0:
			return 0.0, 0.0
		comm = max(notional * costs.commission_rate, costs.min_commission) if costs.commission_rate > 0 else 0.0
		slip = notional * (costs.slippage_rate * 0.5)
		return comm, slip

	nav_records: list[tuple[pd.Timestamp, float]] = []
	risk_rows: list[dict[str, Any]] = []
	rebalance_history: list[dict[str, Any]] = []
	total_commission = 0.0
	total_stamp_duty = 0.0
	total_slippage = 0.0
	daily_turnovers: list[float] = []
	panic_trigger_dates: list[str] = []
	panic_active_days = 0
	take_profit_count = 0

	def _trade_fee(notional: float, is_sell: bool) -> tuple[float, float, float]:
		if notional <= 0.0:
			return 0.0, 0.0, 0.0
		comm = max(notional * costs.commission_rate, costs.min_commission) if costs.commission_rate > 0 else 0.0
		stamp = notional * costs.stamp_duty_rate if is_sell else 0.0
		slip = notional * costs.slippage_rate
		return comm, stamp, slip

	for pos_i in sim_indices:
		day = dates[pos_i]
		prev_i = pos_i - 1
		if prev_i < 0:
			nav_records.append((day, cash))
			continue

		# 1. 按第 t 日市场收益估值昨收持仓，并计算闲置资金逆回购利息与红利防御端损益
		if costs.idle_cash_annual_rate > 0 and cash > 0:
			cash *= 1.0 + costs.idle_cash_annual_rate / 252.0
		if use_div_idle and dividend_val > 0.0:
			dr = div_ret_arr[pos_i]
			if np.isfinite(dr):
				dividend_val *= 1.0 + dr
				if dividend_val <= 0.0:
					dividend_val = 0.0
		for s_idx in list(positions.keys()):
			r = pct_arr[pos_i, s_idx]
			c_today = close_arr[pos_i, s_idx]
			v_today = vol_shares_arr[pos_i, s_idx]
			if np.isfinite(r) and np.isfinite(c_today) and c_today > 0 and np.isfinite(v_today) and v_today > 0:
				positions[s_idx] *= 1.0 + r
				if positions[s_idx] <= 0.0:
					positions.pop(s_idx, None)

		day_trade_notional = 0.0
		# 2. 14:54 逐只止盈检查（仅针对昨收结转的可卖持仓）
		tp_exits: set[str] = set()
		if p.take_profit_enabled and day.month not in p.avoid_months:
			for s_idx in list(positions.keys()):
				c_today = close_arr[pos_i, s_idx]
				h_today = high_arr[pos_i, s_idx]
				r_today = pct_arr[pos_i, s_idx]
				v_today = vol_shares_arr[pos_i, s_idx]
				tradable = np.isfinite(c_today) and c_today > 0 and np.isfinite(v_today) and v_today > 0
				if costs.enforce_tradability and (not tradable or limit_down_arr[pos_i, s_idx]):
					continue
				if check_stock_take_profit(r_today, h_today, c_today, month=day.month, params=p):
					sell_val = positions.pop(s_idx)
					comm, stamp, slip = _trade_fee(sell_val, is_sell=True)
					total_commission += comm
					total_stamp_duty += stamp
					total_slippage += slip
					cash += max(0.0, sell_val - comm - stamp - slip)
					day_trade_notional += sell_val
					tp_exits.add(str(cols[s_idx]))
					take_profit_count += 1

		# 3. 严格基于 T-1 收盘数据读取选股硬过滤 + 四因子打分结果
		selected, scores, pool_ret = selection_map.get(int(pos_i), ([], {}, None))

		# 4. 严格基于 T-1 收盘数据评估五道常规风控 + V4 微盘择时 + 恐慌层 + 加仓限速
		prev_risk = risk_table.iloc[prev_i]
		micro_pos_prev: float | None = None
		micro_bottom_active_prev = False
		micro_bottom_episode_prev = 0
		micro_top_active_prev = False
		micro_regime_prev = ""
		if micro_table is not None:
			prev_micro = micro_table.iloc[prev_i]
			if pd.notna(prev_micro.get("micro_timing_pos")):
				micro_pos_prev = float(prev_micro["micro_timing_pos"])
			if pd.notna(prev_micro.get("micro_bottom_active")):
				micro_bottom_active_prev = bool(prev_micro["micro_bottom_active"])
			if pd.notna(prev_micro.get("micro_bottom_episode")):
				micro_bottom_episode_prev = int(prev_micro["micro_bottom_episode"])
			if pd.notna(prev_micro.get("micro_top_active")):
				micro_top_active_prev = bool(prev_micro["micro_top_active"])
			if pd.notna(prev_micro.get("micro_regime")):
				micro_regime_prev = str(prev_micro["micro_regime"])
		risk_inputs = SmallCapRiskInputs(
			month=int(day.month),
			nhnl_ma=float(prev_risk["nhnl_ma8"]) if pd.notna(prev_risk["nhnl_ma8"]) else None,
			zz1000_rel_hs300=float(prev_risk["zz1000_rel_hs300"]) if pd.notna(prev_risk["zz1000_rel_hs300"]) else None,
			limit_up_count=float(prev_risk["limit_up_count"]) if pd.notna(prev_risk["limit_up_count"]) else None,
			turnover_top_ret=float(prev_risk["turnover_top_ret"]) if pd.notna(prev_risk["turnover_top_ret"]) else None,
			turnover_bottom_ret=float(prev_risk["turnover_bottom_ret"]) if pd.notna(prev_risk["turnover_bottom_ret"]) else None,
			account_drawdown=state.account_drawdown(),
			pool_ret=pool_ret,
			nikkei_ret_ma=float(prev_risk["nikkei_ret_ma"]) if pd.notna(prev_risk["nikkei_ret_ma"]) else None,
			zz1000_dd250=float(prev_risk["zz1000_dd250"]) if pd.notna(prev_risk["zz1000_dd250"]) else None,
			zz1000_ret1=float(prev_risk["zz1000_ret1"]) if pd.notna(prev_risk["zz1000_ret1"]) else None,
			micro_timing_pos=micro_pos_prev,
			micro_bottom_active=micro_bottom_active_prev,
			micro_bottom_episode=micro_bottom_episode_prev,
			micro_top_active=micro_top_active_prev,
		)
		decision = state.step_exposure(risk_inputs)
		if decision.mode in ("panic_trigger", "micro_bottom_trigger"):
			panic_trigger_dates.append(day.strftime("%Y-%m-%d"))
		if decision.panic_active:
			panic_active_days += 1

		pre_open_target_weights = state.update_tranches(selected, decision.target_exposure)
		target_weights = dict(pre_open_target_weights)
		for code in tp_exits:
			target_weights.pop(code, None)

		# 5. 14:55 调仓执行（先卖后买，尊重当日停牌/涨跌停约束）
		equity_mid = cash + dividend_val + sum(positions.values())
		threshold = equity_mid * costs.min_trade_value_pct
		target_idx_weights = {col_to_idx[code]: w for code, w in target_weights.items() if code in col_to_idx}

		target_div_weight = 0.0
		if use_div_idle:
			idle_slot = max(0.0, min(1.0 - decision.target_exposure, float(p.dividend_idle_cap)))
			if p.dividend_idle_mode == "always":
				target_div_weight = idle_slot
			elif p.dividend_idle_mode == "ma20":
				if (
					np.isfinite(div_close_arr[prev_i])
					and np.isfinite(div_ma20_arr[prev_i])
					and div_close_arr[prev_i] > div_ma20_arr[prev_i]
				):
					target_div_weight = idle_slot

		# 卖出/减仓（个股）
		for s_idx in list(positions.keys()):
			cur_val = positions[s_idx]
			tgt_val = equity_mid * target_idx_weights.get(s_idx, 0.0)
			diff = tgt_val - cur_val
			if diff >= 0.0 or (tgt_val > 0.0 and abs(diff) <= threshold):
				continue
			c_today = close_arr[pos_i, s_idx]
			v_today = vol_shares_arr[pos_i, s_idx]
			tradable = np.isfinite(c_today) and c_today > 0 and np.isfinite(v_today) and v_today > 0
			if costs.enforce_tradability and (not tradable or limit_down_arr[pos_i, s_idx]):
				continue
			sell_val = cur_val if tgt_val == 0.0 else min(cur_val, -diff)
			comm, stamp, slip = _trade_fee(sell_val, is_sell=True)
			total_commission += comm
			total_stamp_duty += stamp
			total_slippage += slip
			cash += max(0.0, sell_val - comm - stamp - slip)
			remaining = cur_val - sell_val
			if remaining <= 1e-6:
				positions.pop(s_idx, None)
			else:
				positions[s_idx] = remaining
			day_trade_notional += sell_val

		# 卖出/减仓（红利防御端，先释放现金供小市值买入）
		if use_div_idle and dividend_val > 0.0:
			tgt_div_val = equity_mid * target_div_weight
			div_diff = tgt_div_val - dividend_val
			if div_diff < 0.0 and (tgt_div_val == 0.0 or abs(div_diff) > threshold):
				sell_div = dividend_val if tgt_div_val == 0.0 else min(dividend_val, -div_diff)
				comm, slip = _etf_fee(sell_div)
				total_commission += comm
				total_slippage += slip
				cash += max(0.0, sell_div - comm - slip)
				dividend_val = max(0.0, dividend_val - sell_div)
				if dividend_val <= 1e-6:
					dividend_val = 0.0
				day_trade_notional += sell_div

		# 买入/加仓
		buy_requests: list[tuple[int, float]] = []
		for s_idx, w in target_idx_weights.items():
			if w <= 0.0:
				continue
			cur_val = positions.get(s_idx, 0.0)
			tgt_val = equity_mid * w
			diff = tgt_val - cur_val
			if diff <= threshold:
				continue
			c_today = close_arr[pos_i, s_idx]
			v_today = vol_shares_arr[pos_i, s_idx]
			tradable = np.isfinite(c_today) and c_today > 0 and np.isfinite(v_today) and v_today > 0
			if costs.enforce_tradability and (not tradable or limit_up_arr[pos_i, s_idx]):
				continue
			buy_requests.append((s_idx, diff))

		total_buy_req = sum(amount for _, amount in buy_requests)
		if total_buy_req > 0.0 and cash > 0.0:
			# 预留买方费用和滑点，按比例缩放以保证现金非负
			cost_mult = 1.0 + costs.commission_rate + costs.slippage_rate
			min_comm_budget = costs.min_commission * len(buy_requests) if costs.commission_rate > 0 else 0.0
			avail_for_notional = max(0.0, (cash - min_comm_budget) / cost_mult)
			scale = min(1.0, avail_for_notional / total_buy_req)
			if scale > 0.0:
				for s_idx, req in buy_requests:
					buy_val = req * scale
					comm, stamp, slip = _trade_fee(buy_val, is_sell=False)
					total_out = buy_val + comm + slip
					if total_out > cash:
						buy_val = max(0.0, (cash - comm) / (1.0 + costs.slippage_rate))
						if buy_val <= 0.0:
							continue
						comm, stamp, slip = _trade_fee(buy_val, is_sell=False)
						total_out = buy_val + comm + slip
						if total_out > cash:
							continue
					total_commission += comm
					total_stamp_duty += stamp
					total_slippage += slip
					cash -= total_out
					positions[s_idx] = positions.get(s_idx, 0.0) + buy_val
					day_trade_notional += buy_val

		# 买入/加仓（红利防御端：使用剩余闲置现金）
		if use_div_idle and target_div_weight > 0.0 and cash > 0.0:
			tgt_div_val = equity_mid * target_div_weight
			div_need = tgt_div_val - dividend_val
			if div_need > threshold:
				etf_mult = 1.0 + costs.commission_rate + costs.slippage_rate * 0.5
				min_c = costs.min_commission if costs.commission_rate > 0 else 0.0
				max_buy = max(0.0, (cash - min_c) / etf_mult)
				buy_div = min(div_need, max_buy)
				if buy_div > threshold:
					comm, slip = _etf_fee(buy_div)
					total_out = buy_div + comm + slip
					if total_out <= cash:
						total_commission += comm
						total_slippage += slip
						cash -= total_out
						dividend_val += buy_div
						day_trade_notional += buy_div

		# 6. 15:01 更新收盘净值与账户峰值
		equity_eod = cash + dividend_val + sum(positions.values())
		state.update_eod_peak(equity_eod)
		nav_records.append((day, equity_eod))
		daily_turnovers.append(day_trade_notional / equity_eod if equity_eod > 0 else 0.0)

		actual_exposure = sum(positions.values()) / equity_eod if equity_eod > 0 else 0.0
		dividend_exposure = dividend_val / equity_eod if equity_eod > 0 else 0.0
		risk_rows.append(
			{
				"date": day.strftime("%Y-%m-%d"),
				"equity": equity_eod,
				"holdings": len(positions),
				"target_exposure": decision.target_exposure,
				"actual_exposure": actual_exposure,
				"dividend_exposure": dividend_exposure,
				"regular_pos": decision.regular_pos,
				"mode": decision.mode,
				"panic_active": decision.panic_active,
				"panic_days_held": decision.panic_days_held,
				"take_profit_exits": len(tp_exits),
				"turnover": daily_turnovers[-1],
				"guard_market": decision.guards["market"],
				"guard_turnover": decision.guards["turnover"],
				"guard_drawdown": decision.guards["drawdown"],
				"guard_nikkei": decision.guards["nikkei"],
				"guard_month": decision.guards["month"],
				"guard_micro_timing": decision.guards["micro_timing"],
				"account_dd_prev": risk_inputs.account_drawdown,
				"pool_ret_prev": risk_inputs.pool_ret,
				"zz1000_dd250_prev": risk_inputs.zz1000_dd250,
				"zz1000_ret1_prev": risk_inputs.zz1000_ret1,
				"micro_timing_pos_prev": micro_pos_prev,
				"micro_bottom_active_prev": micro_bottom_active_prev,
				"micro_top_active_prev": micro_top_active_prev,
				"micro_regime_prev": micro_regime_prev,
			}
		)
		rebalance_history.append(
			{
				"signal_date": dates[prev_i].strftime("%Y-%m-%d"),
				"date": day.strftime("%Y-%m-%d"),
				"selected_names": selected,
				"scores": scores,
				"pre_open_target_weights_by_name": pre_open_target_weights,
				"target_weights_by_name": target_weights,
				"exposure": decision.target_exposure,
				"regular_pos": decision.regular_pos,
				"mode": decision.mode,
				"panic_active": decision.panic_active,
				"take_profit_exits": sorted(tp_exits),
			}
		)

	equity_series = pd.Series(
		[val for _, val in nav_records],
		index=pd.DatetimeIndex([dt for dt, _ in nav_records]),
		dtype=float,
	)
	nav = equity_series / float(initial_cash)
	daily_returns = equity_series.pct_change().fillna(nav.iloc[0] - 1.0)
	drawdown = drawdown_from_nav(nav)
	evaluation = evaluate_returns(daily_returns)

	return SmallCapV3PanelResult(
		daily_returns=daily_returns,
		nav=nav,
		drawdown=drawdown,
		evaluation=evaluation,
		risk_log=pd.DataFrame(risk_rows),
		rebalance_history=rebalance_history,
		final_equity=float(equity_series.iloc[-1]),
		total_commission=total_commission,
		total_stamp_duty=total_stamp_duty,
		total_slippage=total_slippage,
		avg_daily_turnover=float(np.mean(daily_turnovers)) if daily_turnovers else 0.0,
		panic_trigger_dates=panic_trigger_dates,
		panic_active_days=panic_active_days,
		take_profit_count=take_profit_count,
		final_state=state,
	)
