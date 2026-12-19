"""Daily milesone-1 paper trading. Market data only, with immutable auction decisions."""

import argparse
import json
import time
from contextlib import closing
from datetime import datetime
from datetime import time as clock
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from scripts.attack_husky_batch import FullMinuteBook, add_paths, schedule
from scripts.attack_husky_daily import (
    ENTRY_MODEL_KEYS,
    NOTIFICATION_PHASES,
    _append_daily_nav_log,
    _exclusive_lock,
    _notify_stage,
    _sleep_until,
)
from scripts.attack_husky_panel import KEY, daily_signals
from scripts.attack_husky_paper_book import (
    CAPITAL,
    VERSION,
    PortfolioState,
    check_models,
    close_day,
    decode,
    encode,
    instructions,
    predict_sell,
    shortlist,
)
from scripts.attack_husky_path import snapshot_path
from scripts.attack_husky_repair_bars import price_minutes
from scripts.attack_husky_volume_data import ROOT as VOLUME_ROOT
from scripts.attack_husky_volume_data import extra, records
from scripts.prepare_attack_husky import daily, snapshots
from src.atomic_file import atomic_file, atomic_file_batch
from src.datahub.auction_tick_repository import AuctionTickRepository
from src.datahub.bootstrap import create_service
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import read_frame
from src.datahub.intraday_windows import execution_bars
from src.datahub.models import DataKind, DataRequest
from src.utils import attack_husky_live as live
from src.utils.datahub_client import DataHubClient
from src.utils.small_cap_live import resolve_exchange_trade_dates, sync_v5_daily_data

ROOT = live.PAPER_STATE_DIR
MINUTES_ROOT = Path("data/tick_1m_parquet")


def now():
    return datetime.now(live.SHANGHAI)


def opening(root, previous):
    path = root / previous / "state.json"
    if path.exists():
        return decode(path.read_text(), previous)
    if any(root.glob("*/state.json")) or any(
        path.parent.name <= previous for path in root.glob("*/decision.parquet")
    ):
        raise RuntimeError(f"Previous paper session not settled: {previous}")
    return PortfolioState(CAPITAL, CAPITAL), pd.DatetimeIndex([])


def premarket_frame(root, day, previous):
    # Preserve the annual cumprod origin. A trailing 120-day calculation flips r3 < 0 on flat returns.
    today = pd.Timestamp(day)
    year = today.year
    index = read_frame(live.DEFAULT_RAW_DATA_DIR / "reference/index_000905.SH.duckdb")
    index = index.set_index(pd.to_datetime(index.trade_date)).close.sort_index().loc[:previous]
    index = pd.concat([index[index.index.year < year].tail(100), index[index.index.year == year]])
    if index.index[-1] != pd.Timestamp(previous) or len(index) < 100:
        raise ValueError("Incomplete prior calendar")
    history = records("daily", year, index.index)
    history = history.loc[history.index.get_level_values("date").isin(index.index)]
    extras = pd.concat([read_frame(VOLUME_ROOT / f"extra{y}.duckdb") for y in (year - 1, year)])
    history = history.join(extras.set_index(KEY, verify_integrity=True))
    recent = index.index[-30:]
    ticks = records("auction", year, recent)
    parts = [ticks.loc[ticks.index.get_level_values("date").isin(recent)]]
    additions = []
    for date in index.index.difference(history.index.get_level_values("date")):
        tag = date.strftime("%Y%m%d")
        frame = daily(tag).set_index(KEY).join(extra(tag).set_index(KEY))
        additions.append(frame)
    history = pd.concat([history, *additions]).sort_index()
    for date in recent.difference(parts[0].index.get_level_values("date")):
        cache = root / "auction_history" / f"{date:%Y%m%d}.parquet"
        if not cache.exists():
            symbols = history.index.get_level_values("ts_code").unique()
            quotes = matching(date.date().isoformat(), symbols[symbols.str.endswith((".SH", ".SZ"))])
            with atomic_file(cache) as staged:
                quotes.reset_index().assign(date=date).to_parquet(staged, index=False)
        parts.append(pd.read_parquet(cache).set_index(KEY))
    ticks = pd.concat(parts, verify_integrity=True).sort_index()
    growth = history.index.get_level_values("ts_code").str.startswith(("688", "30"))
    fallback = np.floor(history.pre_close * np.where(growth, 120, 110) + 0.500001) / 100
    upper = ticks.max57.reindex(history.index).fillna(fallback)
    history["limit_hit"] = (history.close >= upper - 0.0001).astype(float)
    # Only the date of this extra row is read. Every signal uses the preceding close.
    index.loc[today] = index.iloc[-1]
    result = daily_signals(history, index, year, volume_study=True, last_only=True).reset_index()
    result = result.loc[result.ts_code.str.endswith((".SH", ".SZ"))].copy()
    result["star"] = result.ts_code.str.startswith("688")
    result["hits"] = result[["u1", "u2", "u3"]].sum(axis=1)
    result["old_pool"] = result.hits.gt(0) & result.observations.eq(90)
    result["pool"] = result.hits.gt(0) | result.rotation
    for suffix in ("54", "57"):
        matched = ticks["last" + suffix] * ticks["bid_size1" + suffix] * 100
        prior = matched.unstack().reindex(index.index[-21:-1]).rolling(20).median().iloc[-1]
        result["prior_matched_" + suffix] = result.ts_code.map(prior)
    return result


def prepare(root, day, previous):
    directory = root / day
    if (directory / "decision.parquet").exists():
        return "竞价已冻结"
    if day >= live.DEFAULT_MAX_BUY_DATE or pd.Timestamp(day).year != live.DEFAULT_MODEL_YEAR:
        return "已停止新增，继续处理旧仓"
    candidates = premarket_frame(root, day, previous)
    if candidates.empty or not candidates.prior_matched_57.notna().any():
        raise ValueError("Invalid premarket data")
    with atomic_file(directory / "premarket.parquet") as staged:
        candidates.assign(signal_day=previous).to_parquet(staged, index=False)
    return f"盘前候选 {len(candidates)} 只"


def score_ticks(premarket, ticks, day, models):
    # Exclude the opening match before constructing features, even on archived tick replays.
    dates = live._trading_dates(ticks["trade_date"] if "trade_date" in ticks else ticks["md_date"])
    before = ticks.loc[dates.eq(pd.Timestamp(day)) & ticks.md_time.between(92000000, 92457000)].copy()
    before = before.drop_duplicates(["security_id", "md_time"], keep="last")
    frozen = snapshots(before.assign(open=np.nan, total_volume_trade=np.nan, total_value_trade=np.nan))
    path = snapshot_path(before)
    if not premarket.date.eq(pd.Timestamp(day)).all() or path.empty:
        raise ValueError("Missing auction path or stale premarket data")
    return shortlist(premarket, frozen.drop(columns=["auction", "value", "lots"]), path, models)


def auction(root, day, previous):
    directory = root / day
    if (directory / "decision.parquet").exists():
        return "竞价已冻结"
    if day >= live.DEFAULT_MAX_BUY_DATE or pd.Timestamp(day).year != live.DEFAULT_MODEL_YEAR:
        return "已停止新增，继续处理旧仓"
    state, _ = opening(root, previous)
    premarket = pd.read_parquet(directory / "premarket.parquet")
    if not premarket.signal_day.eq(previous).all():
        raise ValueError("Stale daily signals")
    models = live.load_frozen_models(keys=ENTRY_MODEL_KEYS)
    chunks = []
    symbols = sorted(premarket.ts_code)
    with closing(create_service(config_path=live.DEFAULT_TRADING_CONFIG)) as service:
        _sleep_until(clock(9, 20))
        while now().time() < clock(9, 25):
            ticks = live.fetch_batched_realtime_ticks(service, symbols)
            valid = ticks.trade_date.eq(day) & ticks.md_time.between(92000000, 92457000)
            if valid.any():
                chunks.append(ticks.loc[valid])
            if now().time() >= clock(9, 24, 57):
                break
            time.sleep(0.2)
    if not chunks or now().time() >= clock(9, 25):
        raise RuntimeError("Missed auction window")
    raw = pd.concat(chunks, ignore_index=True).rename(columns={"ts_code": "security_id"})
    pool = score_ticks(premarket, raw, day, models)
    picks = instructions(pool, state)
    if now().time() >= clock(9, 25):
        raise RuntimeError("Auction scoring missed the 09:25 deadline")
    with atomic_file_batch(directory) as batch:
        raw.drop_duplicates(["security_id", "md_time"], keep="last").to_parquet(
            batch.path("ticks.parquet"), index=False
        )
        picks.to_csv(batch.path("instructions.csv"), index=False)
        pool.to_parquet(batch.path("decision.parquet"), index=False)
    return f"模拟委托 {len(picks)} 笔，等待竞价终值"


def daily_quotes(day):
    tag = day.replace("-", "")
    path = live.DEFAULT_RAW_DATA_DIR / "raw/daily" / f"{tag}.duckdb"
    frame = read_frame(path)
    if frame.empty or not frame.trade_date.astype(str).eq(tag).all():
        raise ValueError("Missing or stale daily partition")
    frame["date"] = pd.Timestamp(day)
    frame["board20"] = frame.ts_code.str.startswith(("30", "688"))
    return frame.set_index(KEY, verify_integrity=True)


def matching(day, symbols):
    tag = day.replace("-", "")
    request = DataRequest(symbols=tuple(sorted(symbols)), start=tag, end=tag, frequency="tick", adjust="none")
    with closing(AuctionTickRepository()) as repo:
        result = repo.query(DataKind.TICK, request)
        if result is None or result.data.empty:
            raise FileNotFoundError(f"Waiting for auction archive {day}")
        return snapshots(result.data).set_index("ts_code", verify_integrity=True)


def execution_inputs(day, prior, state, quotes, matched):
    book = FullMinuteBook([])
    if not state.holdings:
        return book, {}
    codes = {lot.code for lot in state.holdings} | set(prior.ts_code)
    requested = quotes.loc[quotes.index.get_level_values("ts_code").isin(codes)].copy()
    if not requested[["open", "close", "pre_close"]].gt(0).all().all():
        raise ValueError("Invalid daily execution prices")
    if requested.empty:
        return book, {}
    dates = requested.index.to_frame(index=False)
    bars = execution_bars(MINUTES_ROOT, pd.Timestamp(day).year, dates)
    if len(bars) != live.MINUTES * len(requested):
        raise ValueError("Incomplete minute paths")
    fallback = np.floor(requested.pre_close * np.where(requested.board20, 80, 90) + 0.500001) / 100
    requested["floor"] = requested.index.get_level_values("ts_code").map(matched.min57).to_numpy()
    requested["floor"] = requested["floor"].fillna(fallback)
    bars = price_minutes(bars, requested[["floor"]]).sort_values(KEY + ["minute"])
    add_paths(book, bars)
    if prior.empty:
        return book, {}
    model = live.load_frozen_models(keys=("sell10",))["sell10"]
    forecasts = predict_sell(prior, bars, requested, model)
    return book, forecasts


def read_prior(root, previous):
    path = root / previous / "shortlist.parquet"
    if path.exists():
        return pd.read_parquet(path)
    if (root / previous / "state.json").exists():
        raise ValueError("Missing prior shortlist")
    return pd.DataFrame(columns=KEY)


def publish_nav(root, day):
    state, _ = decode((root / day / "state.json").read_text(), day)
    summary = json.loads((root / day / "summary.json").read_text())
    _append_daily_nav_log(
        root,
        {
            "trade_date": day,
            "account_id": "paper",
            "strategy_id": VERSION,
            "equity": state.nav,
            "cash": state.cash,
            "nav": state.nav / CAPITAL,
            "unresolved_count": 0,
            "reconciliation_ok": True,
            "updated_at": summary["settled_at"],
            "missed_auction": day < live.DEFAULT_MAX_BUY_DATE and not summary["decision"],
        },
    )
    return f"{day} 模拟权益 {state.nav:,.2f} 元"


def settle(root, day, previous):
    directory = root / day
    if (directory / "state.json").exists():
        return publish_nav(root, day)
    state, history = opening(root, previous)
    prior = read_prior(root, previous)
    decision = directory / "decision.parquet"
    pool = pd.read_parquet(decision) if decision.exists() else pd.DataFrame(columns=KEY)
    picks = instructions(pool, state)
    if decision.exists():
        frozen = pd.read_csv(directory / "instructions.csv", float_precision="round_trip")
        fields = ["ts_code", "slot", "limit", "budget_fraction", "wanted"]
        pd.testing.assert_frame_equal(frozen[fields], picks[fields], check_exact=True, check_dtype=False)
    quotes = daily_quotes(day)
    symbols = set(pool.ts_code) | {lot.code for lot in state.holdings}
    matched = matching(day, symbols) if symbols else pd.DataFrame()
    if not pool.empty:
        if not pool.date.eq(pd.Timestamp(day)).all():
            raise ValueError("Wrong auction decision date")
        outcomes = quotes[["close"]].join(matched[["auction", "lots"]], on="ts_code")
        pool = pool.join(outcomes, on=KEY)
        picks = picks.join(outcomes, on=KEY)
        if not (pool.auction.gt(0) & pool.lots.ge(0) & pool.close.gt(0)).all():
            raise ValueError("Missing auction match or closing price")
    book, forecasts = execution_inputs(day, prior, state, quotes, matched)
    days = history.append(pd.DatetimeIndex([day]))
    _, orders = close_day(state, days, picks, quotes, book, forecasts)
    with atomic_file_batch(directory) as batch:
        pool.to_parquet(batch.path("shortlist.parquet"), index=False)
        orders.to_csv(batch.path("orders.csv"), index=False)
        stats = {
            "version": VERSION,
            "day": day,
            "settled_at": now().isoformat(),
            "decision": decision.exists(),
            "sell_slices": int(orders.attrs["sell_slices"]),
            "forecasts": {code: value for (_, code), value in forecasts.items()},
        }
        batch.path("summary.json").write_text(json.dumps(stats, allow_nan=False))
        batch.path("state.json").write_text(encode(state, days))
    return publish_nav(root, day)


def preview(directory, state, history, prior, collector, minute, model):
    # Only the elapsed prefix is visible. Indicative targets never update the settled ledger.
    if minute < 29:
        return
    day = pd.Timestamp(directory.name)
    forecasts = {}
    if not prior.empty:
        records = []
        for code in prior.ts_code.unique():
            observed = collector.history(code)
            if not all(i in observed for i in range(30)):
                return
            records.extend((day, code, i, *observed[i]) for i in range(30))
        bars = pd.DataFrame(records, columns=KEY + ["minute", "close", "vol", "amount"])
        refs = pd.DataFrame.from_dict(collector.daily_ref, orient="index", columns=["open", "pre_close"])
        quotes = refs.rename_axis("ts_code").reset_index().assign(date=day).set_index(KEY)
        forecasts = predict_sell(prior, bars, quotes, model)
    rows = []
    for lot in state.holdings:
        observed = collector.history(lot.code)
        if not all(i in observed for i in range(minute + 1)) or lot.code not in collector.daily_ref:
            continue
        opening_price, reference = collector.daily_ref[lot.code]
        quote = SimpleNamespace(
            open=opening_price, pre_close=reference, board20=lot.code.startswith(("30", "688"))
        )
        path = np.array([observed[i] for i in range(minute + 1)])
        closes = np.full(live.MINUTES, np.nan)
        closes[: minute + 1] = path[:, 0]
        volume = path[:30, 1].sum()
        vwap = path[:30, 2].sum() / volume if volume else np.nan
        age = len(history) - history.get_loc(lot.bought)
        forecast = forecasts.get((day, lot.code))
        if age == 1 and forecast is None:
            continue
        target = schedule(
            lot.qty,
            quote,
            closes,
            vwap,
            lot.code.startswith("688"),
            batch="fee",
            hold_day=age,
            forecast=forecast,
            early_forecast=None,
        )
        rows.append(
            {
                "ts_code": lot.code,
                "entry": lot.bought.date(),
                "minute": minute,
                "qty": lot.qty,
                "forecast": forecast,
                "target": int(target[min(minute + 1, live.MINUTES - 1)]),
            }
        )
    if rows:
        with atomic_file(directory / "sell_preview.csv") as staged:
            pd.DataFrame(rows).to_csv(staged, index=False)


def sell(root, day, previous):
    state, history = opening(root, previous)
    if not state.holdings:
        return "无隔夜持仓"
    directory = root / day
    prior = read_prior(root, previous)
    symbols = tuple(sorted(set(prior.ts_code) | {lot.code for lot in state.holdings}))
    collector = live.MinuteBarCollector()
    checkpoint = directory / "sell_bars.json"
    collector.restore(checkpoint)
    model = live.load_frozen_models(keys=("sell10",))["sell10"]
    request = DataRequest(symbols=symbols, frequency="tick", adjust="none")
    last = None
    with closing(create_service(config_path=live.DEFAULT_TRADING_CONFIG)) as service:
        while now().time() < clock(14, 51):
            minute = live.minute_index_from_clock(now())
            if minute is None or minute == last:
                time.sleep(0.5)
                continue
            ticks = service.get_realtime(request, use_cache=False)
            collector.ingest_realtime(minute, ticks, now=now())
            collector.save(checkpoint)
            preview(directory, state, history, prior, collector, minute, model)
            last = minute
    return "盘中目标采集结束，成交以本地分钟数据结算"


def catch_up(root, previous, client):
    # Walk back to the latest committed close, then process missed days oldest first.
    # Days without a frozen auction have no buys, but old lots still need their exit path.
    sessions = sorted(p.name for p in root.glob("????-??-??") if p.is_dir() and p.name <= previous)
    if not sessions:
        return
    pending = []
    while previous >= sessions[0]:
        if (root / previous / "state.json").exists():
            publish_nav(root, previous)
            break
        opened, earlier, _ = resolve_exchange_trade_dates(client, previous)
        if not opened or not earlier or earlier >= previous:
            raise ValueError("Broken trading calendar")
        pending.append((previous, earlier))
        previous = earlier
    for day, signal in reversed(pending):
        settle(root, day, signal)


def run(stage, root, day, client):
    is_open, previous, _ = resolve_exchange_trade_dates(client, day)
    if not is_open:
        return "非交易日"
    check_models()
    directory = root / day
    if (directory / "state.json").exists():
        return publish_nav(root, day)
    if stage == "prepare":
        sync_v5_daily_data(previous, client=client)
        catch_up(root, previous, client)
        opening(root, previous)
        directory.mkdir(parents=True, exist_ok=True)
        return prepare(root, day, previous)
    if stage == "auction":
        return auction(root, day, previous)
    if stage == "sell":
        return sell(root, day, previous)
    if stage == "cleanup":
        state, _ = opening(root, previous)
        path = directory / "sell_preview.csv"
        if state.holdings and (not path.exists() or not pd.read_csv(path).minute.eq(live.MINUTES - 1).all()):
            return "盘中预览不完整，待本地分钟归档"
        return f"盘尾核验隔夜批次 {len(state.holdings)}，待结算"
    if now().time() < clock(15):
        raise RuntimeError("Cannot close an unfinished session")
    tag = day.replace("-", "")
    if not AuctionTickRepository().csv_path(tag).is_file():
        return "等待本地竞价归档，下次对账或次日盘前补结"
    sync_v5_daily_data(day, client=client)
    catch_up(root, previous, client)
    return settle(root, day, previous)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=tuple(NOTIFICATION_PHASES))
    stage = parser.parse_args(argv).stage
    day = now().date().isoformat()
    phase = f"{VERSION} {NOTIFICATION_PHASES[stage]}"
    try:
        with (
            _exclusive_lock(ROOT / ".lock", wait_seconds=30),
            closing(DataHubClient(token=resolve_tushare_token(dotenv_path=Path(".env")))) as client,
        ):
            result = run(stage, ROOT, day, client)
    except Exception as exc:
        _notify_stage(phase, day, type(exc).__name__, 1)
        raise
    print(day, phase, result, flush=True)
    if result != "非交易日":
        _notify_stage(phase, day, result, 0)


if __name__ == "__main__":
    main()
