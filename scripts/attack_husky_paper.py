"""Daily milestone-1 paper trading. Market data only, with immutable auction decisions."""

import argparse
import json
import os
import time
from contextlib import closing
from datetime import datetime
from datetime import time as clock
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pandas as pd

from scripts import attack_husky_rollover as rollover
from scripts.attack_husky.r23_batch import FullMinuteBook, add_paths, schedule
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
from scripts.attack_husky.r12_path import snapshot_path
from scripts.attack_husky.r04_repair_bars import price_minutes
from scripts.attack_husky_year_data import decision_inputs, market_history, matching
from scripts.prepare_attack_husky import snapshots
from src.atomic_file import atomic_file, atomic_file_batch
from src.datahub.auction_tick_repository import AuctionTickRepository
from src.datahub.bootstrap import create_service
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import read_frame
from src.datahub.intraday_windows import execution_bars
from src.datahub.models import DataRequest
from src.utils import attack_husky_live as live
from src.utils.auction_whole_quote import WholeQuoteAuctionStream
from src.utils.datahub_client import DataHubClient
from src.utils.logs import get_service_logger, service_log_session
from src.utils.small_cap_live import resolve_exchange_trade_dates, sync_v5_daily_data

ROOT = live.PAPER_STATE_DIR
SHADOW_ROOT: Path | None = None
_POST_LOCK_HOOKS: list | None = None
MINUTES_ROOT = Path("data/tick_1m_parquet")


def _shadow_root(root: Path) -> Path:
    if SHADOW_ROOT is not None:
        return SHADOW_ROOT
    return (
        live.SHADOW_V2_VOL50_STATE_DIR
        if Path(root).resolve() == live.PAPER_STATE_DIR.resolve()
        else Path(root) / ".shadow_v2_vol50"
    )


def _dispatch_shadow_hook(fn) -> None:
    if _POST_LOCK_HOOKS is not None:
        _POST_LOCK_HOOKS.append(fn)
    else:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 - shadow hook must never break main paper pipeline
            _SERVICE_LOGGER.warning("V2_vol50 影子旁路异常（不影响主盘）: %s", exc)
DEFAULT_LOG_DIR = Path(__file__).resolve().parents[1] / "logs" / "attack_husky"
_SERVICE_LOGGER = get_service_logger("attack_husky")


AUCTION_CUTOFF = clock(9, 24, 57, 400_000)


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
    history, index, ticks = market_history(root, year, previous)
    # Only the date of this extra row is read. Every signal uses the preceding close.
    index.loc[today] = index.iloc[-1]
    signals = daily_signals(history, index, year, volume_study=True, last_only=True)
    return decision_inputs(signals, ticks)


def prepare(root, day, previous):
    directory = root / day
    if (directory / "decision.parquet").exists():
        return "竞价已冻结"
    if not rollover.active(root, day):
        return "已停止新增，继续处理旧仓"
    candidates = premarket_frame(root, day, previous)
    if candidates.empty or not candidates.prior_matched_57.notna().any():
        raise ValueError("Invalid premarket data")
    with atomic_file(directory / "premarket.parquet") as staged:
        candidates.assign(signal_day=previous, bundle_id=rollover.bundle_id(root, day)).to_parquet(
            staged, index=False
        )
    return f"盘前候选 {len(candidates)} 只"


def _auction_inputs_from_ticks(premarket, ticks, day):
    # Exclude the opening match before constructing features, even on archived tick replays.
    dates = live._trading_dates(ticks["trade_date"] if "trade_date" in ticks else ticks["md_date"])
    before = ticks.loc[dates.eq(pd.Timestamp(day)) & ticks.md_time.between(92000000, 92457000)].copy()
    before = before.drop_duplicates(["security_id", "md_time"], keep="last")
    frozen = snapshots(before.assign(open=np.nan, total_volume_trade=np.nan, total_value_trade=np.nan))
    path = snapshot_path(before)
    if not premarket.date.eq(pd.Timestamp(day)).all() or path.empty:
        raise ValueError("Missing auction path or stale premarket data")
    return frozen.drop(columns=["auction", "value", "lots"]), path


def score_ticks(premarket, ticks, day, models):
    frozen, path = _auction_inputs_from_ticks(premarket, ticks, day)
    return shortlist(premarket, frozen, path, models)


def auction(root, day, previous):
    directory = root / day
    if (directory / "decision.parquet").exists():
        return "竞价已冻结"
    if not rollover.active(root, day):
        return "已停止新增，继续处理旧仓"
    state, _ = opening(root, previous)
    premarket = live.husky_universe(pd.read_parquet(directory / "premarket.parquet"))
    if premarket.empty:
        raise ValueError("No Shanghai/Shenzhen auction candidates")
    if not premarket.signal_day.eq(previous).all():
        raise ValueError("Stale daily signals")
    if not premarket.bundle_id.eq(rollover.bundle_id(root, day)).all():
        raise ValueError("Model changed since premarket")
    models = rollover.load_models(root, day, ENTRY_MODEL_KEYS)
    symbols = set(premarket.ts_code)
    with (
        closing(create_service(config_path=live.DEFAULT_TRADING_CONFIG)) as service,
        WholeQuoteAuctionStream(
            service,
            target_date=day,
            markets=live.HUSKY_MARKETS,
            symbols=symbols,
            min_md_time=92000000,
            max_md_time=92457000,
        ) as stream,
    ):
        _sleep_until(clock(9, 20))
        while now().time() < AUCTION_CUTOFF:
            time.sleep(0.1)
        raw = stream.collector.to_attack_husky_frame(min_md_time=92000000, max_md_time=92457000)
        if raw.empty and now().time() < clock(9, 25):
            stream.supplement_snapshot(types=("stock",), timeout_seconds=1.5)
            raw = stream.collector.to_attack_husky_frame(min_md_time=92000000, max_md_time=92457000)
        stats = stream.collector.stats
        _SERVICE_LOGGER.info(
            "竞价全推统计 | trade_date=%s pushes=%d raw_events=%d accepted_rows=%d unique_symbols=%d",
            day,
            stats["pushes"],
            stats["raw_events"],
            stats["accepted_rows"],
            int(raw["security_id"].nunique()) if not raw.empty else 0,
        )
    if raw.empty or now().time() >= clock(9, 25):
        raise RuntimeError("Missed auction window")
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
    if day >= rollover.FIRST_SESSION:
        def _run_shadow_freeze():
            from scripts import attack_husky_shadow as shadow

            shadow.maybe_freeze_from_ticks(root, _shadow_root(root), day, previous, premarket, raw)

        _dispatch_shadow_hook(_run_shadow_freeze)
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


def execution_inputs(day, prior, state, quotes, matched, *, root=ROOT):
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
    model = rollover.load_models(root, day, ("sell10",))["sell10"]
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
            "missed_auction": summary.get("buy_session", day < live.DEFAULT_MAX_BUY_DATE)
            and not summary["decision"],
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
    book, forecasts = execution_inputs(day, prior, state, quotes, matched, root=root)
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
            "buy_session": day < live.DEFAULT_MAX_BUY_DATE
            or rollover.FIRST_SESSION <= day < rollover.LAST_SESSION,
            "bundle_id": rollover.bundle_id(root, day) if decision.exists() or forecasts else None,
            "model_year": pd.Timestamp(day).year if decision.exists() or forecasts else None,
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
    model = None if prior.empty else rollover.load_models(root, day, ("sell10",))["sell10"]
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
        outcome = settle(root, day, signal)
        _SERVICE_LOGGER.info("补结交易日 %s（signal=%s）: %s", day, signal, outcome)


def run(stage, root, day, client):
    is_open, previous, _ = resolve_exchange_trade_dates(client, day)
    if not is_open:
        return "非交易日"
    if pd.Timestamp(day).year == live.DEFAULT_MODEL_YEAR:
        check_models()
    directory = root / day
    if (directory / "state.json").exists():
        result = publish_nav(root, day)
        if stage == "reconcile" and day == rollover.LAST_LABEL:
            rollover.train(root, client, day)
            def _train_shadow():
                from scripts import attack_husky_shadow as shadow

                shadow.maybe_train_2027(root, _shadow_root(root), client, day)

            _dispatch_shadow_hook(_train_shadow)
        elif stage == "reconcile" and day >= rollover.FIRST_SESSION:
            def _rec_shadow():
                from scripts import attack_husky_shadow as shadow

                shadow.maybe_reconcile(root, _shadow_root(root), day, previous, client, base_source="paper")

            _dispatch_shadow_hook(_rec_shadow)
        return result
    if stage == "prepare":
        sync_v5_daily_data(previous, client=client)
        catch_up(root, previous, client)
        opening(root, previous)
        if pd.Timestamp(day).year == rollover.YEAR and not (root / "models" / str(rollover.YEAR)).exists():
            rollover.train(root, client, previous)
        if pd.Timestamp(day).year == rollover.YEAR:
            def _prep_shadow():
                from scripts import attack_husky_shadow as shadow

                shadow.maybe_prepare(root, _shadow_root(root), day, previous, client)

            _dispatch_shadow_hook(_prep_shadow)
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
    result = settle(root, day, previous)
    if day == rollover.LAST_LABEL:
        rollover.train(root, client, day)
        def _train_shadow_end():
            from scripts import attack_husky_shadow as shadow

            shadow.maybe_train_2027(root, _shadow_root(root), client, day)

        _dispatch_shadow_hook(_train_shadow_end)
    elif day >= rollover.FIRST_SESSION:
        def _rec_shadow_end():
            from scripts import attack_husky_shadow as shadow

            shadow.maybe_reconcile(root, _shadow_root(root), day, previous, client, base_source="paper")

        _dispatch_shadow_hook(_rec_shadow_end)
    return result


def _resolve_log_dir() -> Path | None:
    env_dir = os.environ.get("SERVICE_LOG_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return DEFAULT_LOG_DIR if ROOT == live.PAPER_STATE_DIR else None


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("stage", choices=tuple(NOTIFICATION_PHASES))
    stage = parser.parse_args(argv).stage
    day = now().date().isoformat()
    phase = f"{VERSION} {NOTIFICATION_PHASES[stage]}"
    started = time.monotonic()
    with service_log_session(_resolve_log_dir(), "attack_husky", stage) as log:
        log.info("启动阶段 %s | trade_date=%s pid=%d root=%s", stage, day, os.getpid(), ROOT)
        global _POST_LOCK_HOOKS
        post_lock_hooks = []
        try:
            with closing(DataHubClient(token=resolve_tushare_token(dotenv_path=Path(".env")))) as client:
                _POST_LOCK_HOOKS = post_lock_hooks
                try:
                    with _exclusive_lock(ROOT / ".lock", wait_seconds=30):
                        result = run(stage, ROOT, day, client)
                finally:
                    _POST_LOCK_HOOKS = None
                for hook in post_lock_hooks:
                    try:
                        hook()
                    except Exception as exc:  # noqa: BLE001 - post-lock shadow hook must never fail main exit
                        log.warning("V2_vol50 影子释锁后钩子异常（不影响主盘）: %s", exc)
        except SystemExit as exc:
            elapsed = time.monotonic() - started
            if exc.code not in (None, 0):
                log.error("阶段退出 %s | trade_date=%s code=%r elapsed=%.2fs", stage, day, exc.code, elapsed)
                _notify_stage(phase, day, str(exc.code), 1)
            raise
        except Exception as exc:
            elapsed = time.monotonic() - started
            log.exception("阶段异常 %s | trade_date=%s elapsed=%.2fs", stage, day, elapsed)
            _notify_stage(phase, day, type(exc).__name__, 1)
            raise
        elapsed = time.monotonic() - started
        print(day, phase, result, flush=True)
        log.info("阶段结束 %s | trade_date=%s exit_code=0 outcome=%s elapsed=%.2fs", stage, day, result, elapsed)
        if result != "非交易日":
            _notify_stage(phase, day, result, 0)


if __name__ == "__main__":
    main()
