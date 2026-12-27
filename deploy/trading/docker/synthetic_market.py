"""Synthetic daily and auction fixtures shared by offline tests and ARM64 acceptance."""
import numpy as np
import pandas as pd

from src.utils.attack_husky_live import AuctionCollector
from src.utils.small_cap_fundamentals import SmallCapV5FundamentalData
from src.utils.small_cap_panel import SmallCapV3MarketData


def daily_market(
    *,
    n_days: int = 80,
    n_stocks: int = 16,
    start: str = "2025-10-01",
    perturb_after: pd.Timestamp | None = None,
) -> SmallCapV3MarketData:
    rng = np.random.default_rng(42)
    dates = pd.bdate_range(start, periods=n_days)
    cols = pd.Index([f"60{i:04d}.SH" for i in range(n_stocks)])
    rets = rng.normal(0.0005, 0.015, size=(n_days, n_stocks))
    close = pd.DataFrame(10.0 * np.cumprod(1.0 + rets, axis=0), index=dates, columns=cols)
    open_p = close.shift(1).fillna(close.iloc[0]) * (1.0 + rng.normal(0.0, 0.002, size=(n_days, n_stocks)))
    high = pd.DataFrame(np.maximum(close.to_numpy(), open_p.to_numpy()) * 1.02, index=dates, columns=cols)
    low = pd.DataFrame(np.minimum(close.to_numpy(), open_p.to_numpy()) * 0.98, index=dates, columns=cols)
    pre_close = close.shift(1).fillna(close.iloc[0])
    pct_chg = (close / pre_close - 1.0) * 100.0
    vol = pd.DataFrame(rng.uniform(2e6, 5e6, size=(n_days, n_stocks)), index=dates, columns=cols)
    amount = close * vol / 1000.0
    mv = pd.DataFrame(rng.uniform(12.0, 50.0, size=(n_days, n_stocks)), index=dates, columns=cols)
    is_st = pd.DataFrame(False, index=dates, columns=cols)
    list_dates = pd.Series(pd.Timestamp("2020-01-01"), index=cols)
    main_net = pd.DataFrame(rng.normal(200.0, 800.0, size=(n_days, n_stocks)), index=dates, columns=cols)

    zz1000 = pd.Series(6000.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, size=n_days)), index=dates)
    hs300 = pd.Series(3800.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.008, size=n_days)), index=dates)
    zz2000 = pd.Series(2200.0 * np.cumprod(1.0 + rng.normal(0.0006, 0.011, size=n_days)), index=dates)
    nikkei = pd.Series(1.5 * np.cumprod(1.0 + rng.normal(0.0002, 0.008, size=n_days)), index=dates)

    prof = pd.DataFrame(rng.uniform(2e7, 2e8, size=(n_days, n_stocks)), index=dates, columns=cols)
    fcf = pd.DataFrame(rng.uniform(1e7, 1e8, size=(n_days, n_stocks)), index=dates, columns=cols)
    roe_m = pd.DataFrame(rng.uniform(0.05, 0.15, size=(n_days, n_stocks)), index=dates, columns=cols)
    roe_s = pd.DataFrame(rng.uniform(0.01, 0.05, size=(n_days, n_stocks)), index=dates, columns=cols)
    eq = pd.DataFrame(rng.uniform(-0.02, 0.08, size=(n_days, n_stocks)), index=dates, columns=cols)
    pe = pd.DataFrame(rng.uniform(10.0, 40.0, size=(n_days, n_stocks)), index=dates, columns=cols)
    dv = pd.DataFrame(rng.uniform(0.5, 4.0, size=(n_days, n_stocks)), index=dates, columns=cols)
    ind_names = ["机械", "化工", "电子", "医药", "银行", "有色金属"]
    ind = pd.DataFrame(
        np.tile([ind_names[i % len(ind_names)] for i in range(n_stocks)], (n_days, 1)),
        index=dates,
        columns=cols,
    )
    div_idx = pd.Series(5000.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.006, size=n_days)), index=dates)

    if perturb_after is not None:
        mask = dates > perturb_after
        close.loc[mask] *= 3.5
        high.loc[mask] *= 3.5
        low.loc[mask] *= 3.5
        pct_chg.loc[mask] = 9.0
        mv.loc[mask] *= 4.0
        pe.loc[mask] *= 5.0
        dv.loc[mask] = 0.0
        fcf.loc[mask] = -9e8
        zz1000.loc[mask] *= 0.3
        nikkei.loc[mask] *= 0.2

    fund = SmallCapV5FundamentalData(
        profit_ttm=prof,
        fcf_ttm=fcf,
        roe_ttm=roe_m,
        roe_12q_mean=roe_m,
        roe_12q_std=roe_s,
        earnings_quality=eq,
        pe_ttm=pe,
        dv_ttm=dv,
        industry=ind,
        dividend_index=div_idx,
        metadata={"source": "synthetic"},
    )
    return SmallCapV3MarketData(
        close=close,
        high=high,
        low=low,
        pre_close=pre_close,
        pct_chg=pct_chg,
        vol=vol,
        amount=amount,
        total_mv_yi=mv,
        is_st=is_st,
        list_dates=list_dates,
        zz1000=zz1000,
        hs300=hs300,
        nikkei=nikkei,
        open_price=open_p,
        main_net=main_net,
        zz2000=zz2000,
        fundamentals=fund,
        data_sources={"source": "synthetic"},
    )


def auction_market() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
    """构造包含 6 只主池股 + 2 只深低开股（1 只确认、1 只未确认）的盘前候选与竞价快照。"""
    codes = [
        "000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ", "688001.SH",
        "300001.SZ", "300002.SZ",
    ]
    pre_rows = []
    for i, code in enumerate(codes):
        is_deep = code.startswith("300")
        pre_rows.append({
            "date": pd.Timestamp("2026-12-18"),
            "ts_code": code,
            "active": True, "u1": True, "u2": False, "u3": False, "rotation": False,
            "r1": -0.04, "r3": -0.05, "r5": -0.02, "r10": 0.05, "r20": 0.10, "r60": 0.15,
            "excess": -0.01, "dd": -0.06, "volatility": 0.02 + i * 0.005, "peak": 0.08,
            "upper": 0.2, "turn": 5.0, "turn20": 4.0, "activity": 0.9, "cap": 0.5,
            "price": 10.0, "amount": 100000.0, "body": -0.02, "lower": 0.1, "range": 0.04,
            "relative_volume": 1.2, "amplitude": 0.04, "gap_yesterday": 0.0,
            "large_flow": 0.05, "net_flow": 0.03, "flow5": 0.02, "observations": 90.0,
            "shrink": 0.8, "surge": 2.0, "vol_yday": 1.1, "amount20": 80000.0,
            "free_cap": 500000.0, "pe": 25.0, "turn_f": 6.0, "turn_rank": 0.7,
            "preceding_peak": 0.07, "prev_gap": 0.0, "limit_count": 1.0,
            "market": 0.01, "breadth": 0.55,
            "board20": code.startswith(("300", "688")),
            "star": code.startswith("688"),
            "hits": 1,
            "old_pool": not is_deep,
            "pool": True,
            "prior_matched_54": 500000.0,
            "prior_matched_57": 600000.0,
        })
    premarket = pd.DataFrame(pre_rows)

    # 构造竞价 ticks（09:23:55 base、09:24:30、09:24:51 path、09:24:54、09:24:57）
    collector = AuctionCollector("2026-12-18")
    times = [92003000, 92355000, 92430000, 92451000, 92454000, 92457000]
    for t_i, md_time in enumerate(times):
        tick_rows = []
        for i, code in enumerate(codes):
            pre_close = 10.0
            if code == "300001.SZ":
                # 确认深低开：gap=-0.045, slope > 0, imbalance > 0
                px = round(9.45 + t_i * 0.02, 2)
                b2, a2 = 500.0, 100.0
            elif code == "300002.SZ":
                # 未确认深低开：slope < 0, imbalance < 0
                px = round(9.65 - t_i * 0.02, 2)
                b2, a2 = 50.0, 500.0
            else:
                # 主池标的：gap 在 -0.01..+0.01 区间
                px = round(9.95 + i * 0.02 + t_i * 0.005, 2)
                b2, a2 = 300.0 + (6 - i) * 50.0, 100.0
            hi = 12.0 if code.startswith(("300", "688")) else 11.0
            lo = 8.0 if code.startswith(("300", "688")) else 9.0
            tick_rows.append({
                "ts_code": code, "md_time": md_time, "last": px, "bid1": px, "ask1": px,
                "bid_size1": 1000.0 + t_i * 100.0, "ask_size1": 1000.0 + t_i * 100.0,
                "bid_size2": b2, "ask_size2": a2, "pre_close": pre_close, "min": lo, "max": hi,
            })
        collector.ingest(pd.DataFrame(tick_rows))
    frozen, path_df = collector.build_snapshots()
    return premarket, frozen, path_df
