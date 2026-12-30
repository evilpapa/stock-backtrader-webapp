"""Offline synthetic tests for Acer M1 rolling data maintenance and candidate generation."""

from __future__ import annotations

from datetime import date, datetime, timedelta
import json
from pathlib import Path
import shutil
from typing import Any

import numpy as np
import pandas as pd
import pytest

from deploy.trading.windows import rolling
from deploy.trading.windows.node_inputs import SESSIONS  # noqa: E402
from src.utils.attack_husky_live import SHANGHAI, VOLUME_FEATURES, build_premarket_candidates  # noqa: E402
from src.utils.auction_whole_quote import StreamingAuctionCollector  # noqa: E402


SYMBOLS: tuple[str, ...] = (
    "000001.SZ", "000002.SZ", "000063.SZ", "000333.SZ", "000651.SZ", "000858.SZ",
    "002027.SZ", "002230.SZ", "002415.SZ", "002594.SZ", "300015.SZ", "300059.SZ",
    "300124.SZ", "300750.SZ", "600000.SH", "600030.SH", "600036.SH", "600276.SH",
    "600519.SH", "601318.SH", "601899.SH", "688008.SH", "688111.SH", "688981.SH",
)


def _generate_history_weekdays(before_iso: str, count: int) -> list[str]:
    """Generate `count` synthetic weekdays strictly preceding `before_iso`."""
    cur = date.fromisoformat(before_iso) - timedelta(days=1)
    out: list[str] = []
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur -= timedelta(days=1)
    return list(reversed(out))


def _make_synthetic_market(days: list[str], *, st_by_day: dict[str, list[str]] | None = None) -> dict[str, dict[str, Any]]:
    """Create deterministic synthetic daily + auction market frames yielding real M1 candidates."""
    rng = np.random.default_rng(20261230)
    n_days = len(days)
    n_syms = len(SYMBOLS)
    st_by_day = st_by_day or {}

    base_prices = np.linspace(12.0, 65.0, n_syms)
    prices = np.zeros((n_days, n_syms), dtype=np.float64)
    prev_prices = np.zeros((n_days, n_syms), dtype=np.float64)
    opens = np.zeros((n_days, n_syms), dtype=np.float64)
    highs = np.zeros((n_days, n_syms), dtype=np.float64)
    lows = np.zeros((n_days, n_syms), dtype=np.float64)
    amounts = np.zeros((n_days, n_syms), dtype=np.float64)
    vols = np.zeros((n_days, n_syms), dtype=np.float64)
    turns = np.zeros((n_days, n_syms), dtype=np.float64)
    circ_mvs = np.zeros((n_days, n_syms), dtype=np.float64)
    idx_close = np.zeros(n_days, dtype=np.float64)

    cur = base_prices.copy()
    idx_cur = 5800.0
    for i in range(n_days):
        rets = rng.normal(0.001, 0.018, size=n_syms)
        # Ensure several liquid stocks hit active/u1/u2/rotation criteria near the tail.
        if i >= n_days - 12:
            # Hot group (indices 12..19): strong spike then mild pullback (triggers active, u1, rotation)
            if i == n_days - 6:
                rets[12:20] = 0.085
            elif i == n_days - 5:
                rets[12:20] = 0.065
            elif i in (n_days - 3, n_days - 2, n_days - 1):
                rets[12:20] = -0.022
        prev_prices[i] = cur
        nxt = np.maximum(2.0, np.round(cur * (1.0 + rets), 2))
        prices[i] = nxt
        opens[i] = np.maximum(2.0, np.round(prev_prices[i] * (1.0 + rng.normal(0.0, 0.006, size=n_syms)), 2))
        highs[i] = np.round(np.maximum(opens[i], nxt) * (1.0 + rng.uniform(0.005, 0.025, size=n_syms)), 2)
        lows[i] = np.round(np.minimum(opens[i], nxt) * (1.0 - rng.uniform(0.005, 0.020, size=n_syms)), 2)

        base_amt = np.linspace(5e4, 8e5, n_syms)  # thousand CNY
        amt_scale = rng.uniform(0.85, 1.15, size=n_syms)
        if i >= n_days - 5:
            amt_scale[12:20] *= 1.6
        amounts[i] = np.round(base_amt * amt_scale, 2)
        vols[i] = np.round(amounts[i] * 10.0 / np.maximum(nxt, 1.0), 2)
        turns[i] = np.round(np.linspace(1.2, 9.5, n_syms) * rng.uniform(0.9, 1.15, size=n_syms), 3)
        if i >= n_days - 25:
            turns[i, 12:20] = np.round(np.linspace(6.5, 12.0, 8), 3)
        circ_mvs[i] = np.round(np.linspace(2e5, 8e6, n_syms), 2)

        idx_cur = round(idx_cur * (1.0 + float(rng.normal(0.0005, 0.008))), 2)
        idx_close[i] = idx_cur
        cur = nxt

    market: dict[str, dict[str, Any]] = {}
    for i, d in enumerate(days):
        daily_df = pd.DataFrame(
            {
                "ts_code": list(SYMBOLS),
                "trade_date": d,
                "open": opens[i],
                "high": highs[i],
                "low": lows[i],
                "close": prices[i],
                "pre_close": prev_prices[i],
                "vol": vols[i],
                "amount": amounts[i],
            }
        )
        basic_df = pd.DataFrame(
            {
                "ts_code": list(SYMBOLS),
                "trade_date": d,
                "turnover_rate": turns[i],
                "circ_mv": circ_mvs[i],
                "free_share": np.round(circ_mvs[i] / np.maximum(prices[i], 1.0) * 0.7, 2),
                "turnover_rate_f": np.round(turns[i] * 1.15, 3),
                "pe_ttm": np.where(np.arange(n_syms) % 7 == 0, np.nan, np.linspace(10.0, 45.0, n_syms)),
            }
        )
        mf_df = pd.DataFrame(
            {
                "ts_code": list(SYMBOLS),
                "trade_date": d,
                "buy_lg_amount": np.round(amounts[i] * 0.25, 2),
                "buy_elg_amount": np.round(amounts[i] * 0.15, 2),
                "sell_lg_amount": np.round(amounts[i] * 0.20, 2),
                "sell_elg_amount": np.round(amounts[i] * 0.10, 2),
                "net_mf_amount": np.round(amounts[i] * 0.10, 2),
            }
        )
        st_codes = st_by_day.get(d, [])
        if st_codes:
            st_df = pd.DataFrame({"ts_code": st_codes, "trade_date": d})
        else:
            st_df = pd.DataFrame({"ts_code": pd.Series(dtype="object"), "trade_date": pd.Series(dtype="object")})

        # Auction frozen frame matching StreamingAuctionCollector.extract_freeze_bundle()['frozen']
        bs54 = np.full(n_syms, 100.0 + i * 2.0)
        bs57 = np.full(n_syms, 120.0 + i * 2.5)
        last54 = np.round(prev_prices[i] * 1.005, 2)
        last57 = np.round(prev_prices[i] * 1.008, 2)
        frozen_df = pd.DataFrame(
            {
                "ts_code": list(SYMBOLS),
                "lastbase": np.round(prev_prices[i], 2),
                "bid_size1base": bs54 * 0.8,
                "last54": last54,
                "bid_size154": bs54,
                "bid_size254": np.full(n_syms, 30.0),
                "ask_size254": np.full(n_syms, 20.0),
                "pre_close54": prev_prices[i],
                "min54": np.round(prev_prices[i] * 0.9, 2),
                "max54": np.round(prev_prices[i] * 1.1, 2),
                "md_time54": np.full(n_syms, 92454000.0),
                "last57": last57,
                "bid_size157": bs57,
                "bid_size257": np.full(n_syms, 35.0),
                "ask_size257": np.full(n_syms, 18.0),
                "pre_close57": prev_prices[i],
                "min57": np.round(prev_prices[i] * 0.9, 2),
                "max57": np.round(prev_prices[i] * 1.1, 2),
                "md_time57": np.full(n_syms, 92457000.0),
                "date": pd.Timestamp(d).normalize(),
            }
        )

        market[d] = {
            "daily": daily_df,
            "daily_basic": basic_df,
            "moneyflow": mf_df,
            "stock_st": st_df,
            "index_close": float(idx_close[i]),
            "frozen": frozen_df,
        }
    return market


def _epoch_ms(day: str, hhmmss: str) -> int:
    dt = datetime.fromisoformat(f"{day}T{hhmmss}+08:00")
    return int(dt.timestamp() * 1000)


class _FakeDataHubClient:
    """Offline DataHub-compatible mock client backed purely by synthetic frames."""

    def __init__(self, market: dict[str, dict[str, Any]]) -> None:
        self.market = market
        self.calls: list[tuple[str, str]] = []

    def query(self, api: str, **kwargs: Any) -> pd.DataFrame:
        if api == "index_daily":
            tag = str(kwargs["start_date"])
            day = f"{tag[:4]}-{tag[4:6]}-{tag[6:8]}"
            self.calls.append((api, day))
            close_val = self.market[day]["index_close"]
            return pd.DataFrame({"ts_code": ["000905.SH"], "trade_date": [tag], "close": [close_val]})
        tag = str(kwargs["trade_date"])
        day = f"{tag[:4]}-{tag[4:6]}-{tag[6:8]}"
        self.calls.append((api, day))
        frame = self.market[day][api].copy()
        if "trade_date" in frame.columns and not frame.empty:
            frame["trade_date"] = tag
        return frame


def _seed_node(
    tmp_path: Path,
    *,
    daily_count: int = 95,
    auction_count: int = 20,
    model_cutoff: str | None = "2027-12-31",
):
    """Seed a deployed-style node root through 2027-01-04 (ready to run Day 1 = 2027-01-05)."""
    root = tmp_path / "sbw-node"
    for sub in ("state", "inputs", "public", "private", "releases"):
        (root / sub).mkdir(parents=True, exist_ok=True)
    (root / "active.txt").write_text("synthetic-release\n", encoding="ascii")

    # SESSIONS[:5] = ["2026-12-28", "2026-12-29", "2026-12-30", "2026-12-31", "2027-01-04"]
    sessions_prefix = list(SESSIONS[:5])
    need_pre = max(0, daily_count - len(sessions_prefix))
    pre_days = _generate_history_weekdays(SESSIONS[0], need_pre)
    seed_days = pre_days + sessions_prefix
    day1 = SESSIONS[5]  # 2027-01-05
    day2 = SESSIONS[6]  # 2027-01-06
    all_days = seed_days + [day1]

    # Mark one hot stock (SYMBOLS[15] = 600030.SH) as ST on 2027-01-04, and confirmed ZERO ST on 2027-01-05!
    st_by_day = {
        "2027-01-04": [SYMBOLS[15]],
        "2027-01-05": [],
    }
    market = _make_synthetic_market(all_days, st_by_day=st_by_day)

    if pre_days:
        rolling.save_calendar(root, pre_days)
    if model_cutoff is not None:
        rolling.save_config(root, model_cutoff=model_cutoff)

    for d in seed_days:
        entry = market[d]
        rolling.write_daily_day(
            root,
            d,
            daily=entry["daily"],
            daily_basic=entry["daily_basic"],
            moneyflow=entry["moneyflow"],
            stock_st=entry["stock_st"],
            index_close=entry["index_close"],
            source="seed",
            allow_history=(d < SESSIONS[0]),
        )
    for d in seed_days[-auction_count:]:
        rolling.save_auction(
            root,
            d,
            market[d]["frozen"],
            source="seed_auction",
            allow_history=(d < SESSIONS[0]),
        )

    return root, seed_days, day1, day2, market


@pytest.fixture(scope="module")
def seeded_baseline(tmp_path_factory: pytest.TempPathFactory):
    base = tmp_path_factory.mktemp("baseline")
    return _seed_node(base, daily_count=95, auction_count=25, model_cutoff="2027-12-31")


def _clone_baseline(seeded_baseline, tmp_path: Path):
    src_root, seed_days, day1, day2, market = seeded_baseline
    root = tmp_path / "sbw-node"
    shutil.copytree(src_root, root)
    return root, seed_days, day1, day2, market


def test_two_day_offline_autonomous_rollover(seeded_baseline, tmp_path: Path) -> None:
    """Full 2-day offline Acer rollover: Day1 prepare -> StreamingAuctionCollector save_auction -> incremental daily -> Day2 prepare."""
    root, seed_days, day1, day2, market = _clone_baseline(seeded_baseline, tmp_path)
    assert day1 == "2027-01-05"
    assert day2 == "2027-01-06"

    # --- Day 1 Premarket (2027-01-05, signal_date = 2027-01-04) ---
    cand1 = rolling.prepare(root, day1)
    assert not cand1.empty
    assert pd.to_datetime(cand1["date"]).dt.strftime("%Y-%m-%d").eq(day1).all()
    assert SYMBOLS[15] not in set(cand1["ts_code"])  # ST on 2027-01-04 excluded
    assert cand1["prior_matched_54"].notna().all()
    assert cand1["prior_matched_57"].notna().all()
    for col in ("r1", "r5", "r20", "r60", "excess", "dd", "turn20", "old_pool", "pool"):
        assert col in cand1.columns
    assert set(VOLUME_FEATURES).intersection(cand1.columns)  # daily subset present

    # Verify cached premarket parquet & metadata roundtrip
    cached1, meta1 = rolling.load_cached_premarket(root, day1)
    assert meta1["signal_date"] == "2027-01-04"
    assert meta1["daily_days"] == 95
    assert meta1["auction_days"] == 20
    assert meta1["candidate_count"] == len(cand1)
    pd.testing.assert_frame_equal(cached1, cand1)

    state1 = json.loads((root / "rolling" / "state.json").read_text(encoding="utf-8"))
    assert state1["latest_trade_date"] == day1
    assert state1["latest_signal_date"] == "2027-01-04"

    # --- Day 1 Live Auction Freeze via REAL StreamingAuctionCollector ---
    collector = StreamingAuctionCollector(day1, SYMBOLS)
    prev_close_map = dict(
        zip(market["2027-01-04"]["daily"]["ts_code"], market["2027-01-04"]["daily"]["close"], strict=True)
    )
    # Push base (09:23:45), 54s (09:24:54), 57s (09:24:57) with huge Day 1 volumes to shift 20-day median
    for hhmmss, mult_px, bid_vol in (
        ("09:23:45", 1.002, 500.0),
        ("09:24:54", 1.010, 900.0),
        ("09:24:57", 1.015, 1100.0),
    ):
        ts_ms = _epoch_ms(day1, hhmmss)
        payload = {}
        for code in SYMBOLS:
            pc = float(prev_close_map[code])
            px = round(pc * mult_px, 2)
            payload[code] = {
                "time": ts_ms,
                "lastPrice": px,
                "lastClose": pc,
                "bidPrice": [px, round(px - 0.01, 2)],
                "askPrice": [px, round(px + 0.01, 2)],
                "bidVol": [bid_vol, 80.0],
                "askVol": [bid_vol, 40.0],
                "stockStatus": 2,
            }
        collector.on_push(payload)

    bundle = collector.extract_freeze_bundle()
    frozen_day1 = bundle["frozen"]
    assert len(frozen_day1) == len(SYMBOLS)

    auction_receipt = rolling.save_auction(root, day1, frozen_day1, source="qmt_shm", min_symbols=len(SYMBOLS))
    assert auction_receipt["trade_date"] == day1
    assert auction_receipt["complete"] is True
    assert auction_receipt["symbols"] == len(SYMBOLS)
    assert auction_receipt["symbols_54"] == len(SYMBOLS)
    assert auction_receipt["symbols_57"] == len(SYMBOLS)
    assert len(auction_receipt["sha256"]) == 64

    # Strict causality check: re-running Day 1 prepare after saving Day 1 auction must NOT leak Day 1 auction
    cand1_again = rolling.prepare(root, day1)
    pd.testing.assert_frame_equal(cand1_again, cand1)

    # --- Day 1 Post-Close Incremental Daily Update (offline mock DataHub, confirmed zero ST!) ---
    fake_hub = _FakeDataHubClient(market)
    upd = rolling.update_daily(root, day1, client=fake_hub, source="fake_datahub", confirmed_empty_st_days=[day1])
    assert upd["through_day"] == day1
    assert upd["skipped_partitions"] == 5  # 2027-01-04 already valid and skipped
    for kind in rolling.DAILY_KINDS:
        assert upd["updated"][kind] == [day1]
    assert len(fake_hub.calls) == 5

    # Confirm 2027-01-05 stock_st partition recorded empty_confirmed=True
    st_meta = json.loads((root / "rolling" / "stock_st" / "20270105.meta.json").read_text(encoding="utf-8"))
    assert st_meta["rows"] == 0
    assert st_meta["empty_confirmed"] is True

    # Second update_daily call must be fully idempotent (0 API calls)
    fake_hub.calls.clear()
    upd2 = rolling.update_daily(root, day1, client=fake_hub, source="fake_datahub")
    assert fake_hub.calls == []
    assert all(v == [] for v in upd2["updated"].values())

    # --- Day 2 Premarket (2027-01-06, signal_date = 2027-01-05) ---
    cand2 = rolling.prepare(root, day2)
    assert not cand2.empty
    assert pd.to_datetime(cand2["date"]).dt.strftime("%Y-%m-%d").eq(day2).all()

    # Check exact parity with direct build_premarket_candidates & verify Day 1 auction shifted 20-day medians!
    _, meta2 = rolling.load_cached_premarket(root, day2)
    assert meta2["signal_date"] == day1
    assert meta2["daily_days"] == 96
    assert meta2["auction_days"] == 20
    assert meta2["auction_start"] == seed_days[-19]
    assert meta2["auction_end"] == day1

    # Compare Day 2 prior_matched_57 for a common candidate against expected 20-day median including Day 1's collector output
    common = sorted(set(cand1["ts_code"]).intersection(cand2["ts_code"]))
    assert common
    probe = common[0]
    expected_20_vals = []
    for d in seed_days[-19:]:
        row = market[d]["frozen"].loc[market[d]["frozen"]["ts_code"] == probe].iloc[0]
        expected_20_vals.append(float(row["last57"]) * float(row["bid_size157"]) * 100.0)
    row_d1 = frozen_day1.loc[frozen_day1["ts_code"] == probe].iloc[0]
    expected_20_vals.append(float(row_d1["last57"]) * float(row_d1["bid_size157"]) * 100.0)
    expected_median_57 = float(np.median(expected_20_vals))

    actual_day1_57 = float(cand1.loc[cand1["ts_code"] == probe, "prior_matched_57"].iloc[0])
    actual_day2_57 = float(cand2.loc[cand2["ts_code"] == probe, "prior_matched_57"].iloc[0])
    assert actual_day2_57 == pytest.approx(expected_median_57, rel=1e-9)
    assert actual_day2_57 > actual_day1_57  # Day 1's 1100-lot auction shifted the rolling 20-day median up!

    # Stock 15 was ST on 2027-01-04 (excluded on Day 1) and cleared ST on 2027-01-05 (confirmed empty ST)
    assert SYMBOLS[15] in set(cand2["ts_code"])

    # Cross-check exact equality against direct build_premarket_candidates call
    daily_w, auction_w = rolling._resolve_windows(root, day1)
    daily_df, idx_s, _ = rolling._load_daily_and_index(root, daily_w)
    pm_df, _ = rolling._load_prior_medians(root, auction_w)
    direct = build_premarket_candidates(daily_df, idx_s, trade_date=day2, prior_medians=pm_df)
    direct["date"] = pd.to_datetime(direct["date"]).astype("datetime64[ns]")
    pd.testing.assert_frame_equal(cand2, direct)


def test_increment_rejects_unconfirmed_empty_st_and_retries_just_the_gap(tmp_path):
    day = '2027-01-05'
    client = _FakeDataHubClient(_make_synthetic_market([day]))
    with pytest.raises(ValueError, match='Unconfirmed empty stock_st'):
        rolling.update_daily(tmp_path, day, client=client, days=[day], confirmed_empty_st_days=['2027-01-04'])
    assert not rolling._partition_is_valid(tmp_path, 'stock_st', day)
    client.calls.clear()
    rolling.update_daily(tmp_path, day, client=client, days=[day], confirmed_empty_st_days=[day])
    assert client.calls == [('stock_st', day), ('index_daily', day)]
    assert rolling._partition_is_valid(tmp_path, 'stock_st', day)


@pytest.mark.parametrize('api,column', [('daily', 'trade_date'), ('index_daily', 'ts_code')])
def test_increment_must_identify_its_own_date_and_index(tmp_path, api, column):
    day = '2027-01-05'
    class Incomplete(_FakeDataHubClient):
        def query(self, name, **kwargs):
            frame = super().query(name, **kwargs)
            return frame.drop(columns=[column]) if name == api else frame

    client = Incomplete(_make_synthetic_market([day], st_by_day={day: [SYMBOLS[0]]}))
    with pytest.raises(ValueError, match='missing columns'):
        rolling.update_daily(tmp_path, day, client=client, days=[day])
    assert not rolling._partition_is_valid(tmp_path, 'daily' if api == 'daily' else rolling.INDEX_KIND, day)


def test_auction_coverage_requires_same_symbols_at_both_cutoffs(tmp_path):
    day = '2027-01-05'
    frame = _make_synthetic_market([day])[day]['frozen'].iloc[:4].copy()
    frame.loc[:1, 'last54'] = 0
    frame.loc[2:, 'last57'] = 0
    with pytest.raises(ValueError, match='insufficient valid symbols'):
        rolling.save_auction(tmp_path, day, frame, min_symbols=2)
    assert not rolling._partition_is_valid(tmp_path, 'auction', day)


def test_st_empty_confirmed_vs_missing_partition(seeded_baseline, tmp_path: Path) -> None:
    """Confirm empty ST passes, while missing ST partition or unconfirmed empty ST is strictly rejected."""
    root, _, day1, _, market = _clone_baseline(seeded_baseline, tmp_path)

    # Confirm 2026-12-31 had confirmed empty ST -> verify_rolling & prepare succeed
    audit = rolling.verify_rolling(root, day1)
    assert "2026-12-31" in audit["empty_st_days"]
    assert not rolling.prepare(root, day1).empty

    # 1. Missing ST partition (delete stock_st for signal_date 2027-01-04) -> FileNotFoundError
    st_parquet = root / "rolling" / "stock_st" / "20270104.parquet"
    st_meta = root / "rolling" / "stock_st" / "20270104.meta.json"
    backup_pq = st_parquet.read_bytes()
    backup_meta = st_meta.read_text(encoding="utf-8")
    st_parquet.unlink()
    with pytest.raises(FileNotFoundError, match="stock_st"):
        rolling.prepare(root, day1)

    # Restore signal_date ST
    st_parquet.write_bytes(backup_pq)
    st_meta.write_text(backup_meta, encoding="utf-8")

    # 2. Unconfirmed empty ST (0-row parquet with empty_confirmed=False) -> ValueError
    zero_meta_path = root / "rolling" / "stock_st" / "20261231.meta.json"
    zero_meta = json.loads(zero_meta_path.read_text(encoding="utf-8"))
    assert zero_meta["rows"] == 0 and zero_meta["empty_confirmed"] is True
    zero_meta["empty_confirmed"] = False
    zero_meta_path.write_text(json.dumps(zero_meta), encoding="utf-8")
    with pytest.raises(ValueError, match="Unconfirmed empty stock_st"):
        rolling.prepare(root, day1)

    # 3. Passing stock_st=None to write_daily_day -> rejected immediately
    with pytest.raises(ValueError, match="stock_st"):
        rolling.write_daily_day(
            root,
            day1,
            daily=market[day1]["daily"],
            daily_basic=market[day1]["daily_basic"],
            moneyflow=market[day1]["moneyflow"],
            stock_st=None,  # type: ignore[arg-type]
            index_close=market[day1]["index_close"],
        )


def test_missing_days_and_incomplete_auction_rejected(seeded_baseline, tmp_path: Path) -> None:
    """Missing daily day, missing auction day, incomplete auction flag, or <90 days must fail closed."""
    root, seed_days, day1, _, market = _clone_baseline(seeded_baseline, tmp_path)

    # 1. Delete one mid-window moneyflow day -> rejected
    mid_day = seed_days[40]
    mf_path = root / "rolling" / "moneyflow" / f"{mid_day.replace('-', '')}.parquet"
    mf_backup = mf_path.read_bytes()
    mf_path.unlink()
    with pytest.raises(FileNotFoundError, match="moneyflow"):
        rolling.prepare(root, day1)
    mf_path.write_bytes(mf_backup)

    # 2. Delete one day in trailing 20 auction days -> rejected
    auc_day = seed_days[-10]
    auc_path = root / "rolling" / "auction" / f"{auc_day.replace('-', '')}.parquet"
    auc_backup = auc_path.read_bytes()
    auc_path.unlink()
    with pytest.raises(FileNotFoundError, match="auction"):
        rolling.prepare(root, day1)
    auc_path.write_bytes(auc_backup)

    # 3. Mark an auction partition incomplete (complete=False) -> rejected
    rolling.save_auction(root, "2027-01-04", market["2027-01-04"]["frozen"], complete=False)
    with pytest.raises(ValueError, match="Incomplete auction"):
        rolling.prepare(root, day1)
    rolling.save_auction(root, "2027-01-04", market["2027-01-04"]["frozen"], complete=True)

    # 4. Fewer than 90 daily days -> rejected
    short_root, _, short_day1, _, _ = _seed_node(tmp_path / "short", daily_count=85)
    with pytest.raises(ValueError, match="Insufficient daily history"):
        rolling.prepare(short_root, short_day1)


def test_wrong_dates_and_model_cutoff_rejected(seeded_baseline, tmp_path: Path) -> None:
    """Invalid dates, non-trading days, M1 cutoff dates, and mismatched payload dates are rejected."""
    root, _, day1, _, market = _clone_baseline(seeded_baseline, tmp_path)
    (root / "rolling" / "config.json").unlink()

    for bad_day in (
        "20270105",      # non-ISO format
        "2027-02-30",    # nonexistent date
        "2027-01-01",    # New Year holiday
        "2027-01-02",    # weekend
        "2026-12-28",    # SESSIONS[0], no previous session
        "2026-12-31",    # M1 year-end cutoff
        "2027-12-31",    # 2027 M1 year-end cutoff
        "2028-01-04",    # beyond SESSIONS
    ):
        with pytest.raises(ValueError):
            rolling.prepare(root, bad_day)

    # Explicit config model_cutoff="2026-12-31" blocks 2027-01-05 until 2027 models are approved
    rolling.save_config(root, model_cutoff="2026-12-31")
    with pytest.raises(ValueError, match="model_cutoff"):
        rolling.prepare(root, day1)
    # Earlier eligible 2026 day (2026-12-30) still passes!
    cand_2026 = rolling.prepare(root, "2026-12-30")
    assert not cand_2026.empty
    assert pd.to_datetime(cand_2026["date"]).dt.strftime("%Y-%m-%d").eq("2026-12-30").all()

    # Restore cutoff to 2027-12-31
    rolling.save_config(root, model_cutoff="2027-12-31")

    # Wrong date inside frozen frame passed to save_auction -> rejected
    bad_frozen = market["2027-01-04"]["frozen"].copy()
    with pytest.raises(ValueError, match="mismatched date"):
        rolling.save_auction(root, day1, bad_frozen)

    # Non-trading day passed to save_auction -> rejected
    holiday_frozen = bad_frozen.copy()
    holiday_frozen["date"] = pd.Timestamp("2027-01-01")
    with pytest.raises(ValueError, match="not a valid exchange session"):
        rolling.save_auction(root, "2027-01-01", holiday_frozen)

    # Wrong trade_date inside daily frame passed to write_daily_day -> rejected
    bad_daily = market[day1]["daily"].copy()
    bad_daily.loc[0, "trade_date"] = "2027-01-04"
    with pytest.raises(ValueError, match="mismatched trade_date"):
        rolling.write_daily_day(
            root,
            day1,
            daily=bad_daily,
            daily_basic=market[day1]["daily_basic"],
            moneyflow=market[day1]["moneyflow"],
            stock_st=market[day1]["stock_st"],
            index_close=market[day1]["index_close"],
        )

    # Stray non-trading day partition planted on disk -> rejected during prepare
    stray = root / "rolling" / "daily" / "20270101.parquet"
    stray.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="non-trading date"):
        rolling.prepare(root, day1)


def test_checksum_tampering_detected_and_repaired(seeded_baseline, tmp_path: Path) -> None:
    """Bit-flip in daily, auction, or cached premarket parquet is detected; update_daily(repair=True) heals daily."""
    root, _, day1, _, market = _clone_baseline(seeded_baseline, tmp_path)
    rolling.prepare(root, day1)

    # 1. Tamper cached premarket parquet -> load_cached_premarket rejects
    pm_pq = root / "rolling" / "premarket" / f"{day1}.parquet"
    pm_pq.write_bytes(pm_pq.read_bytes() + b"\x00")
    with pytest.raises(ValueError, match="checksum mismatch"):
        rolling.load_cached_premarket(root, day1)

    # 2. Tamper auction parquet -> prepare rejects
    auc_pq = root / "rolling" / "auction" / "20270104.parquet"
    auc_orig = auc_pq.read_bytes()
    auc_pq.write_bytes(auc_orig[:-1] + bytes([auc_orig[-1] ^ 0xFF]))
    with pytest.raises(ValueError, match="checksum mismatch"):
        rolling.prepare(root, day1)
    auc_pq.write_bytes(auc_orig)

    # 3. Tamper daily parquet -> prepare rejects, then update_daily(repair=True) heals it
    daily_pq = root / "rolling" / "daily" / "20270104.parquet"
    daily_orig = daily_pq.read_bytes()
    daily_pq.write_bytes(daily_orig[:-1] + bytes([daily_orig[-1] ^ 0xFF]))
    with pytest.raises(ValueError, match="checksum mismatch"):
        rolling.prepare(root, day1)

    fake_hub = _FakeDataHubClient(market)
    res = rolling.update_daily(root, "2027-01-04", client=fake_hub, days=["2027-01-04"], repair=True)
    assert res["updated"]["daily"] == ["2027-01-04"]
    assert not rolling.prepare(root, day1).empty


def _exercise_node(root, market, days, package, sha):
    """Run both local mornings with only the first day's history installed."""
    from unittest.mock import patch
    from deploy.trading.windows import annual_models, node_inputs, preparation, shadow_worker
    from deploy.trading.windows.node_session import check_orders

    annual_models.receive(root, package, sha)
    version = 'a' * 64
    (root / 'state/input-source.json').write_text('"local"', encoding='ascii')
    result = {}
    for day in days:
        stamp = datetime.fromisoformat(day + 'T08:34:00+08:00')
        with patch.object(preparation, 'now', return_value=stamp):
            assert preparation.prepare(root, version, day, morning=True) == 'ready'
        directory = root / 'inputs' / day / 'M1'
        node_inputs.verify(directory, day, 'M1', version)
        candidates, meta = rolling.load_cached_premarket(root, day)
        assert meta['signal_date'] == node_inputs.PREVIOUS[day] == meta['auction_end']
        scorer = shadow_worker.ShadowAuction('M1', day, directory)
        # --- Day 1 Live Auction Freeze via REAL StreamingAuctionCollector ---
        collector = StreamingAuctionCollector(day, SYMBOLS)
        prev_close_map = dict(
            zip(market[node_inputs.PREVIOUS[day]]["daily"]["ts_code"], market[node_inputs.PREVIOUS[day]]["daily"]["close"], strict=True)
        )
        # Push base (09:23:45), 54s (09:24:54), 57s (09:24:57) with huge Day 1 volumes to shift 20-day median
        for hhmmss, mult_px, bid_vol in (
            ("09:23:45", 1.002, 500.0),
            ("09:24:54", 1.010, 900.0),
            ("09:24:57", 1.015, 1100.0),
        ):
            ts_ms = _epoch_ms(day, hhmmss)
            payload = {}
            for code in SYMBOLS:
                pc = float(prev_close_map[code])
                px = round(pc * mult_px, 2)
                payload[code] = {
                    "time": ts_ms,
                    "lastPrice": px,
                    "lastClose": pc,
                    "bidPrice": [px, round(px - 0.01, 2)],
                    "askPrice": [px, round(px + 0.01, 2)],
                    "bidVol": [bid_vol, 80.0],
                    "askVol": [bid_vol, 40.0],
                    "stockStatus": 2,
                }
            collector.on_push(payload)
            scorer.on_push(payload)
            if hhmmss == "09:24:54":
                scorer.early()

        bundle = collector.extract_freeze_bundle()
        frozen_day = bundle["frozen"]
        assert len(frozen_day) == len(SYMBOLS)

        auction_receipt = rolling.save_auction(root, day, frozen_day, source="qmt_shm", min_symbols=len(SYMBOLS))
        assert auction_receipt["trade_date"] == day
        assert auction_receipt["complete"] is True
        assert auction_receipt["symbols"] == len(SYMBOLS)
        assert auction_receipt["symbols_54"] == len(SYMBOLS)
        assert auction_receipt["symbols_57"] == len(SYMBOLS)
        assert len(auction_receipt["sha256"]) == 64
        reply = scorer.freeze()
        orders = check_orders(reply['orders'], [])
        assert all(o['dispatch'] is False for o in orders)
        result[day] = [meta['signal_date'], len(candidates), reply['matched'], len(orders)]
        if day != days[-1]:
            rolling.update_daily(root, day, client=_FakeDataHubClient(market), source='synthetic',
                                 confirmed_empty_st_days=[day])
    assert result[days[1]][0] == days[0]
    return result


def test_two_local_mornings_with_models(seeded_baseline, tmp_path, monkeypatch):
    from deploy.trading.windows import annual_models, build_inputs, node_inputs
    from tests.trading_node_shadow_worker_test import _feature_list_for_model, _train_tiny_model

    root, _, first, second, market = _clone_baseline(seeded_baseline, tmp_path)
    paths = {name: tmp_path / (name + '.txt') for name in node_inputs.BASE}
    for name, path in paths.items():
        _train_tiny_model(_feature_list_for_model(name), path)
    monkeypatch.setattr(build_inputs, '_resolve_m1_models', lambda *a, **kw: paths)
    package = tmp_path / 'synthetic.zip'
    sha = annual_models.export_models(first, package)
    result = _exercise_node(root, market, (first, second), package, sha)
    assert all(row[1] >= row[2] > 0 for row in result.values())
