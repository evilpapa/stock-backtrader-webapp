"""Small Cap V5 严格时点 (PIT) 财报质量、价值三因子、中信一级行业与红利指数面板装配。

依据申万宏源《如何降低微盘股组合的波动与回撤？》（2026-12-02）：
1. 质量两层反向剔除（PIT 公告日口径，禁止修订回填前视）：
   - 剔除最近一年（TTM）归母净利润 <= 0；
   - 剔除过去 12 季度 ROE_TTM 均值后 20% ∪ ROE_TTM 波动率前 20% ∪ 最近一年盈利质量后 20%。
2. 价值三因子（MAD 去极值 + Z-score 标准化等权）：
   - 市盈率倒数 (EP = 1 / PE_TTM)、股息率 (DV_TTM / DV_ratio)、自由现金流率 (FCF_TTM / 总市值)；
   - 银行、非银行金融、房地产行业剔除自由现金流率，仅由 EP 与 DV 等权合成。
3. 行业约束：复用 ``data/free_cash_flow/reference/citic_member_by_stock.duckdb`` 构造历史 PIT 中信一级行业矩阵。
4. 红利杠铃/防御端：复用 ``data/free_cash_flow/reference/index_H00922.CSI.duckdb``（中证红利全收益）。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from src.datahub.duckdb_frames import frame_paths, read_frame
from src.utils.free_cash_flow_data import DATA_DIR as DEFAULT_FCF_DATA_DIR
from src.utils.industry_history import build_industry_matrix

SHENWAN_FIN_RE_INDUSTRIES = frozenset({"银行", "非银行金融", "综合金融", "房地产"})


@dataclass(frozen=True)
class SmallCapV5FundamentalData:
	"""对齐到全市场交易日与证券列的严格 PIT 财报、估值、行业与红利指数面板。"""

	profit_ttm: pd.DataFrame  # TTM 归母净利润（元）
	fcf_ttm: pd.DataFrame  # TTM 自由现金流（元）
	roe_ttm: pd.DataFrame  # TTM ROE（小数）
	roe_12q_mean: pd.DataFrame  # 过去 12 季度 ROE_TTM 均值
	roe_12q_std: pd.DataFrame  # 过去 12 季度 ROE_TTM 样本标准差
	earnings_quality: pd.DataFrame  # (经营现金流TTM - 营业利润TTM) / 总资产
	pe_ttm: pd.DataFrame  # daily_basic.pe_ttm
	dv_ttm: pd.DataFrame  # daily_basic.dv_ttm (缺值回退 dv_ratio)
	industry: pd.DataFrame  # 历史 PIT 中信一级行业名称矩阵（缺失/冲突为 NaN）
	dividend_index: pd.Series | None  # 中证红利全收益 H00922.CSI 收盘价
	metadata: dict[str, Any]


def _normalize_dates(series: pd.Series) -> pd.Series:
	parsed = pd.to_datetime(series, errors="coerce")
	if getattr(parsed.dt, "tz", None) is not None:
		parsed = parsed.dt.tz_localize(None)
	return parsed.dt.normalize()


def _load_fcf_tables(fcf_data_dir: Path) -> dict[str, pd.DataFrame]:
	tables: dict[str, pd.DataFrame] = {}
	for table in ("income", "cashflow", "balancesheet"):
		files = frame_paths(fcf_data_dir / "financial" / table)
		frames = [read_frame(path) for path in files]
		frames = [f.dropna(axis=1, how="all") for f in frames if not f.empty]
		frames = [f for f in frames if not f.empty and len(f.columns) > 0]
		if not frames:
			raise FileNotFoundError(f"缺少本地财报缓存: {fcf_data_dir / 'financial' / table}")
		combined = pd.concat(frames, ignore_index=True)
		for col in ("ann_date", "f_ann_date", "end_date"):
			if col in combined.columns:
				combined[col] = _normalize_dates(combined[col])
		tables[table] = combined
	return tables


def build_pit_fundamental_panels(
	tables: dict[str, pd.DataFrame],
	trade_dates: pd.DatetimeIndex,
	symbols: pd.Index,
	*,
	roe_quarters: int = 12,
	min_roe_quarters: int = 4,
) -> dict[str, pd.DataFrame]:
	"""按严格公告日时序事件回放构造全市场日频 PIT 财报质量与自由现金流矩阵。

	每条记录的可见日期为 ``vis_date = max(ann_date, f_ann_date)``，确保修订报绝不会
	回填泄漏至修订公告日之前；在交易日 ``d`` 仅可见 ``vis_date <= d`` 的已公告数据。
	"""
	sym_set = set(symbols.astype(str))
	col_to_idx = {str(code): idx for idx, code in enumerate(symbols)}
	n_dates = len(trade_dates)
	n_cols = len(symbols)
	date_ns = pd.DatetimeIndex(trade_dates).normalize().to_numpy(dtype="datetime64[ns]")

	# 收集三表标准化事件：(symbol, vis_date, table_id, end_year, end_month, vals...)
	events_by_sym: dict[str, list[tuple[np.datetime64, int, int, int, int, tuple[float, float]]]] = {}

	def _ingest(table_id: int, df: pd.DataFrame, val_cols: tuple[str, str], *, is_capex: bool = False) -> None:
		sub = df[df["symbol"].astype(str).isin(sym_set)].copy()
		if sub.empty:
			return
		ann = _normalize_dates(sub["ann_date"]) if "ann_date" in sub.columns else pd.Series(pd.NaT, index=sub.index)
		f_ann = _normalize_dates(sub["f_ann_date"]) if "f_ann_date" in sub.columns else pd.Series(pd.NaT, index=sub.index)
		vis = pd.concat([ann, f_ann], axis=1).max(axis=1)
		end = _normalize_dates(sub["end_date"])
		valid = vis.notna() & end.notna()
		sub = sub.loc[valid]
		vis = vis.loc[valid]
		end = end.loc[valid]
		if sub.empty:
			return
		uf = pd.to_numeric(sub["update_flag"], errors="coerce").fillna(0).astype(int).to_numpy() if "update_flag" in sub.columns else np.zeros(len(sub), dtype=int)
		v0 = pd.to_numeric(sub[val_cols[0]], errors="coerce").to_numpy(dtype=float)
		v1 = pd.to_numeric(sub[val_cols[1]], errors="coerce").to_numpy(dtype=float)
		if is_capex:
			# 资本开支缺失按 NaN 保留，不盲目填零以免夸大自由现金流
			pass
		syms = sub["symbol"].astype(str).to_numpy()
		vis_arr = vis.to_numpy(dtype="datetime64[ns]")
		yr_arr = end.dt.year.to_numpy(dtype=int)
		mo_arr = end.dt.month.to_numpy(dtype=int)
		for i in range(len(syms)):
			events_by_sym.setdefault(syms[i], []).append(
				(vis_arr[i], int(uf[i]), table_id, int(yr_arr[i]), int(mo_arr[i]), (float(v0[i]), float(v1[i])))
			)

	_ingest(0, tables["income"], ("n_income_attr_p", "operate_profit"))
	_ingest(1, tables["cashflow"], ("n_cashflow_act", "c_pay_acq_const_fiolta"), is_capex=True)
	_ingest(2, tables["balancesheet"], ("total_assets", "total_hldr_eqy_exc_min_int"))

	out_profit = np.full((n_dates, n_cols), np.nan, dtype=float)
	out_fcf = np.full((n_dates, n_cols), np.nan, dtype=float)
	out_roe = np.full((n_dates, n_cols), np.nan, dtype=float)
	out_roe_mean = np.full((n_dates, n_cols), np.nan, dtype=float)
	out_roe_std = np.full((n_dates, n_cols), np.nan, dtype=float)
	out_eq = np.full((n_dates, n_cols), np.nan, dtype=float)

	def _calc_ttm(store: dict[tuple[int, int], tuple[float, float]], key: tuple[int, int], field_i: int) -> float:
		cur = store.get(key)
		if cur is None or not np.isfinite(cur[field_i]):
			return float("nan")
		yr, mo = key
		if mo == 12:
			return cur[field_i]
		prev_ann = store.get((yr - 1, 12))
		prev_same = store.get((yr - 1, mo))
		if prev_ann is None or prev_same is None:
			return float("nan")
		va, vs = prev_ann[field_i], prev_same[field_i]
		if not (np.isfinite(va) and np.isfinite(vs)):
			return float("nan")
		return cur[field_i] + va - vs

	for sym, evs in events_by_sym.items():
		col_i = col_to_idx.get(sym)
		if col_i is None:
			continue
		# 按 (vis_date, update_flag, year, month, table_id) 严格因果排序
		evs.sort(key=lambda item: (item[0], item[1], item[3], item[4], item[2]))
		inc_map: dict[tuple[int, int], tuple[float, float]] = {}
		cf_map: dict[tuple[int, int], tuple[float, float]] = {}
		bs_map: dict[tuple[int, int], tuple[float, float]] = {}
		roe_by_period: dict[tuple[int, int], float] = {}

		snap_dates: list[np.datetime64] = []
		snap_vals: list[tuple[float, float, float, float, float, float]] = []

		idx = 0
		n_ev = len(evs)
		while idx < n_ev:
			cur_vis = evs[idx][0]
			touched_periods: set[tuple[int, int]] = set()
			while idx < n_ev and evs[idx][0] == cur_vis:
				_, _, tid, yr, mo, vals = evs[idx]
				pk = (yr, mo)
				if tid == 0:
					inc_map[pk] = vals
				elif tid == 1:
					cf_map[pk] = vals
				else:
					bs_map[pk] = vals
				touched_periods.add(pk)
				# 修订年报/同期也可能影响后续已公告的季报 TTM
				for fut_mo in (3, 6, 9):
					if (yr + 1, fut_mo) in inc_map and (yr + 1, fut_mo) in bs_map:
						touched_periods.add((yr + 1, fut_mo))
				idx += 1

			# 更新受影响报告期的 ROE_TTM
			for pk in touched_periods:
				if pk in inc_map and pk in bs_map:
					p_ttm = _calc_ttm(inc_map, pk, 0)
					eqy = bs_map[pk][1]
					if np.isfinite(p_ttm) and np.isfinite(eqy) and eqy > 0.0:
						roe_by_period[pk] = p_ttm / eqy
					elif pk in roe_by_period:
						roe_by_period.pop(pk, None)

			common = inc_map.keys() & cf_map.keys() & bs_map.keys()
			if not common:
				continue
			latest_pk = max(common)
			profit_ttm = _calc_ttm(inc_map, latest_pk, 0)
			op_ttm = _calc_ttm(inc_map, latest_pk, 1)
			ocf_ttm = _calc_ttm(cf_map, latest_pk, 0)
			capex_ttm = _calc_ttm(cf_map, latest_pk, 1)
			fcf_ttm = ocf_ttm - capex_ttm if (np.isfinite(ocf_ttm) and np.isfinite(capex_ttm)) else float("nan")
			assets, equity = bs_map[latest_pk]
			roe_ttm = profit_ttm / equity if (np.isfinite(profit_ttm) and np.isfinite(equity) and equity > 0.0) else float("nan")
			eq_val = (
				(ocf_ttm - op_ttm) / assets
				if (np.isfinite(ocf_ttm) and np.isfinite(op_ttm) and np.isfinite(assets) and assets > 0.0)
				else float("nan")
			)

			# 最近 roe_quarters 个季度的 ROE_TTM 均值与样本标准差
			eligible_roe_keys = sorted(k for k in roe_by_period if k <= latest_pk)[-roe_quarters:]
			if len(eligible_roe_keys) >= min_roe_quarters:
				arr = np.fromiter((roe_by_period[k] for k in eligible_roe_keys), dtype=float)
				roe_mean = float(np.mean(arr))
				roe_std = float(np.std(arr, ddof=1)) if arr.size >= 2 else float("nan")
			else:
				roe_mean = float("nan")
				roe_std = float("nan")

			snap_dates.append(cur_vis)
			snap_vals.append((profit_ttm, fcf_ttm, roe_ttm, roe_mean, roe_std, eq_val))

		if not snap_dates:
			continue
		sd_arr = np.asarray(snap_dates, dtype="datetime64[ns]")
		pos = np.searchsorted(sd_arr, date_ns, side="right") - 1
		valid_mask = pos >= 0
		if not valid_mask.any():
			continue
		vals_mat = np.asarray(snap_vals, dtype=float)
		sel_pos = pos[valid_mask]
		out_profit[valid_mask, col_i] = vals_mat[sel_pos, 0]
		out_fcf[valid_mask, col_i] = vals_mat[sel_pos, 1]
		out_roe[valid_mask, col_i] = vals_mat[sel_pos, 2]
		out_roe_mean[valid_mask, col_i] = vals_mat[sel_pos, 3]
		out_roe_std[valid_mask, col_i] = vals_mat[sel_pos, 4]
		out_eq[valid_mask, col_i] = vals_mat[sel_pos, 5]

	def _df(arr: np.ndarray) -> pd.DataFrame:
		return pd.DataFrame(arr, index=trade_dates, columns=symbols)

	return {
		"profit_ttm": _df(out_profit),
		"fcf_ttm": _df(out_fcf),
		"roe_ttm": _df(out_roe),
		"roe_12q_mean": _df(out_roe_mean),
		"roe_12q_std": _df(out_roe_std),
		"earnings_quality": _df(out_eq),
	}


def load_small_cap_v5_fundamental_data(
	trade_dates: pd.DatetimeIndex,
	symbols: pd.Index,
	*,
	raw_data_dir: Path = Path("data") / "micro_cap_timing_plus",
	fcf_data_dir: Path = DEFAULT_FCF_DATA_DIR,
	load_start: str = "2018-01-01",
	roe_quarters: int = 12,
	min_roe_quarters: int = 4,
	pe_ttm: pd.DataFrame | None = None,
	dv_ttm: pd.DataFrame | None = None,
) -> SmallCapV5FundamentalData:
	"""加载并装配 Small Cap V5 所需的严格 PIT 财报、日频估值、历史行业与红利指数。"""
	tables = _load_fcf_tables(fcf_data_dir)
	fin_panels = build_pit_fundamental_panels(
		tables,
		trade_dates,
		symbols,
		roe_quarters=roe_quarters,
		min_roe_quarters=min_roe_quarters,
	)

	# 读取 daily_basic 中的 pe_ttm、dv_ttm、dv_ratio（若调用方尚未预载）
	if pe_ttm is None or dv_ttm is None:
		start_tag = pd.Timestamp(load_start).strftime("%Y%m%d")
		db_files = [p for p in frame_paths(raw_data_dir / "raw" / "daily_basic") if p.stem >= start_tag]
		db_frames = [
			read_frame(path, columns=["ts_code", "trade_date", "pe_ttm", "dv_ttm", "dv_ratio"])
			for path in db_files
		]
		db = pd.concat([f for f in db_frames if not f.empty], ignore_index=True)
		db["trade_date"] = pd.to_datetime(db["trade_date"]).dt.normalize()
		db["dv_eff"] = pd.to_numeric(db["dv_ttm"], errors="coerce").combine_first(
			pd.to_numeric(db["dv_ratio"], errors="coerce")
		)
		if pe_ttm is None:
			pe_ttm = (
				db.pivot(index="trade_date", columns="ts_code", values="pe_ttm")
				.sort_index()
				.reindex(index=trade_dates, columns=symbols)
			)
		if dv_ttm is None:
			dv_ttm = (
				db.pivot(index="trade_date", columns="ts_code", values="dv_eff")
				.sort_index()
				.reindex(index=trade_dates, columns=symbols)
			)
	else:
		pe_ttm = pe_ttm.reindex(index=trade_dates, columns=symbols)
		dv_ttm = dv_ttm.reindex(index=trade_dates, columns=symbols)

	# 严格历史 PIT 中信一级行业矩阵（仅在 in_date / out_date 变更点求值再前向填充，与逐日求值数学等价）
	citic_path = fcf_data_dir / "reference" / "citic_member_by_stock.duckdb"
	citic = read_frame(citic_path)
	td_norm = pd.DatetimeIndex(pd.to_datetime(trade_dates)).normalize().sort_values().unique()
	in_dt = pd.to_datetime(citic["in_date"], errors="coerce").dropna().dt.normalize()
	out_dt = pd.to_datetime(citic["out_date"], errors="coerce").dropna().dt.normalize()
	change_pts = pd.DatetimeIndex(pd.concat([in_dt, out_dt], ignore_index=True).unique())
	change_pts = change_pts[(change_pts > td_norm[0]) & (change_pts <= td_norm[-1])]
	eval_dates = pd.DatetimeIndex([td_norm[0]]).union(change_pts).sort_values()
	ind_events = build_industry_matrix(citic, eval_dates)
	industry = ind_events.reindex(td_norm, method="ffill").reindex(columns=symbols)

	# 中证红利全收益 H00922.CSI
	div_path = fcf_data_dir / "reference" / "index_H00922.CSI.duckdb"
	dividend_index: pd.Series | None = None
	if div_path.exists():
		div_df = read_frame(div_path)
		div_df["trade_date"] = pd.to_datetime(div_df["trade_date"]).dt.normalize()
		dividend_index = div_df.set_index("trade_date")["close"].astype(float).sort_index()

	return SmallCapV5FundamentalData(
		profit_ttm=fin_panels["profit_ttm"],
		fcf_ttm=fin_panels["fcf_ttm"],
		roe_ttm=fin_panels["roe_ttm"],
		roe_12q_mean=fin_panels["roe_12q_mean"],
		roe_12q_std=fin_panels["roe_12q_std"],
		earnings_quality=fin_panels["earnings_quality"],
		pe_ttm=pe_ttm,
		dv_ttm=dv_ttm,
		industry=industry,
		dividend_index=dividend_index,
		metadata={
			"fcf_data_dir": str(fcf_data_dir),
			"citic_path": str(citic_path),
			"dividend_index_code": "H00922.CSI" if dividend_index is not None else None,
			"dividend_index_range": (
				(dividend_index.index.min().strftime("%Y-%m-%d"), dividend_index.index.max().strftime("%Y-%m-%d"))
				if dividend_index is not None and not dividend_index.empty
				else None
			),
			"roe_quarters": roe_quarters,
			"min_roe_quarters": min_roe_quarters,
		},
	)
