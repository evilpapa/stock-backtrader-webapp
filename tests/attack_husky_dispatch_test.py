"""R22 regression coverage for the CLI with local frames and an in-memory broker."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd
import pytest

from scripts import attack_husky_daily as daily
from scripts.attack_husky_exit import MINUTES, causal_schedule
from src.datahub.duckdb_frames import write_frame
from src.datahub.exceptions import DataValidationError
from src.datahub.providers.xtquant import XtQuantProvider
from src.datahub.router import DataRouter
from src.datahub.service import MarketDataService
from src.trading.execution import ExecutionEngine
from src.trading.models import Quote
from src.utils import attack_husky_live as live

SYMBOL = "600000.SH"
DAY = "2026-12-18"
NOW = datetime(2026, 12, 18, 9, 24, 57, tzinfo=live.SHANGHAI)


def test_history_only_complete_windows_and_idempotent_save(tmp_path):
    days = pd.bdate_range(end="2026-12-17", periods=20)
    keys = pd.DataFrame({"date": days, "ts_code": SYMBOL})
    history = keys.assign(last54=10.0, bid_size154=550, last57=10.0, bid_size157=600)
    other = history.iloc[1:].assign(ts_code="600001.SH")
    write_frame(tmp_path / "auction2026.duckdb", pd.concat([history, other], ignore_index=True))
    empty = pd.DataFrame()
    for frozen in (history.tail(1), empty, keys.tail(1).assign(last54=0.0, bid_size154=0)):
        live.save_auction_outputs(
            tmp_path,
            "2026-12-17",
            frozen=frozen,
            path_df=keys.tail(1).assign(ticks=17),
            picks=empty,
            shortlist=empty,
        )
    assert pd.read_csv(tmp_path / "picks.csv").empty
    assert pd.read_csv(tmp_path / "shortlist_20261217.csv").empty
    result = live._load_prior_auction_medians(DAY, state_dir=tmp_path, cache_dir=tmp_path, calendar=days)
    by_symbol = result.set_index("ts_code")
    assert by_symbol.loc[SYMBOL].tolist() == [550000.0, 600000.0]
    assert by_symbol.loc["600001.SH"].isna().all()


def test_preopen_unchanged_book_through_datahub():
    payload = dict(
        time=int(NOW.timestamp() * 1000),
        open=0,
        high=0,
        low=0,
        lastPrice=0,
        lastClose=10,
        volume=0,
        amount=0,
        bidPrice=np.array([9.8, 0]),
        askPrice=[9.8, 0],
        bidVol=np.array([100, 25]),
        askVol=[100, 0],
    )
    api = Mock()
    api.get_full_tick.side_effect = lambda codes: {c: payload for c in codes}
    service = MarketDataService(DataRouter({"xtquant": XtQuantProvider(api)}))
    symbols = [f"{600000 + i}.SH" for i in range(401)]
    parsed = live.fetch_batched_realtime_ticks(service, symbols)
    assert api.get_full_tick.call_count == 2
    assert live.AuctionCollector(DAY).ingest(parsed) == 401
    assert parsed["last"].eq(9.8).all() and parsed.bid_size2.eq(25).all()
    payload.update(askPrice=[9.9, 0])
    assert live.AuctionCollector(DAY).ingest(live.fetch_batched_realtime_ticks(service, [SYMBOL])) == 0
    payload.update(high=9.5, open=10, low=9, lastPrice=10)
    with pytest.raises(DataValidationError, match="OHLC"):
        live.fetch_batched_realtime_ticks(service, [SYMBOL])
    payload.update(time=int(NOW.replace(minute=30).timestamp() * 1000), open=0, high=0, low=0, lastPrice=0)
    with pytest.raises(DataValidationError, match="OHLC"):
        live.fetch_batched_realtime_ticks(service, [SYMBOL])


def test_reject_old_ticks_and_after_freeze():
    ticks = pd.DataFrame([dict(symbol=SYMBOL, datetime=NOW, close=10.0, pre_close=10.0)])
    ticks.attrs["execution_state"] = {
        SYMBOL: dict(bid_prices=[10], ask_prices=[10], bid_vols=[5], ask_vols=[5])
    }
    parsed = live.parse_realtime_auction_ticks(ticks)
    collector = live.AuctionCollector(DAY)
    assert collector.ingest(parsed.assign(trade_date="2026-12-17")) == 0
    assert collector.ingest(parsed.assign(md_time=92457001)) == 0
    assert collector.ingest(parsed) == 1


def test_auction_dispatch_checks_each_order_and_after_reservation():
    items = [
        SimpleNamespace(client_id=str(i), symbol=SYMBOL, quantity=100, limit_price=10.0) for i in range(2)
    ]
    engine = Mock()
    engine.submit_order.return_value = {"accepted": True, "status": "submitted"}
    deadline = NOW.replace(minute=25, second=0)
    with patch.object(live, "datetime") as clock:
        clock.now.side_effect = [NOW, deadline]
        results = live.execute_auction_buy_orders(engine, items, {SYMBOL: Mock()}, now=NOW)
    assert engine.submit_order.call_count == 1
    assert [daily._accepted(row) for row in results] == [True, False]
    with patch("src.trading.execution.datetime") as clock:
        clock.now.return_value = deadline
        ExecutionEngine._dispatch(engine, items[0], deadline=deadline)
    engine.broker.submit.assert_not_called()
    assert engine.ledger.update_status.call_args.args[1] == "rejected"


def test_restart_restores_targets_and_reprices_stale_orders(tmp_path):
    positions = {SYMBOL: {"quantity": 900, "sellable": 600}}
    lots = [
        dict(ts_code=SYMBOL, entry_date="2026-12-17", hold_days=1, qty=1000),
        dict(ts_code=SYMBOL, entry_date=DAY, hold_days=0, qty=300),
    ]
    rows = [
        dict(symbol=SYMBOL, filled=400, client_id=live.sell_slice_client_id(DAY, 1, SYMBOL), status="filled")
    ]
    opening = daily._opening_batches(positions, lots, rows, DAY)
    assert opening[SYMBOL] == [lots[0]]
    active = live.enrich_lots_for_sell_day(
        lots, trade_date=DAY, signal_date="2026-12-17", ledger_positions=positions, raw_data_dir=tmp_path
    )
    assert [lot["qty"] for lot in active] == [300, 600]
    engine = Mock()
    quote = Quote(SYMBOL, 10.0, NOW, "xtquant", lower_limit=9.0, upper_limit=11.0)
    daily._sell_slice(engine, SYMBOL, 1000, 600, rows, quote, 10.0, 100000, NOW)
    assert engine.submit_order.call_args.kwargs["quantity"] == 600
    assert engine.submit_order.call_args.kwargs["client_id"] == live.sell_slice_client_id(DAY, 2, SYMBOL)
    rows[0]["status"] = "partial"
    daily._sell_slice(engine, SYMBOL, 1000, 600, rows, quote, 10.0, 100000, NOW)
    engine.cancel.assert_called_once_with(rows[0]["client_id"])
    assert engine.submit_order.call_count == 1
    assert live.plan_sell_slice_quantity(1000, 0, 1000, symbol=SYMBOL, last_volume=21000) == 200
    assert live.plan_sell_slice_quantity(100, 0, 1000, symbol="688001.SH", last_volume=21000) == 0


def test_early_break_and_mixed_lots_match_offline_after_restart(tmp_path):
    prices = np.full(MINUTES, 10.0)
    prices[3:5] = 11.0
    batches = {SYMBOL: [dict(qty=1000, hold_days=1), dict(qty=500, hold_days=3)]}
    quote = SimpleNamespace(pre_close=10.0, open=10.0, board20=False)
    expected = sum(
        causal_schedule(
            "ml_sell_t2late", lot["qty"], quote, prices, 10.0, False, hold_day=lot["hold_days"], forecast=0.0
        )
        for lot in batches[SYMBOL]
    )
    collector = live.MinuteBarCollector()
    for i in range(35):
        collector.ingest_realtime(
            i,
            pd.DataFrame(
                [
                    dict(
                        symbol=SYMBOL,
                        close=prices[i],
                        open=10.0,
                        pre_close=10.0,
                        volume=i + 1,
                        amount=(i + 1) * 10.0,
                    )
                ]
            ),
        )
    collector.save(tmp_path / "bars.json")
    restored = live.MinuteBarCollector()
    restored.restore(tmp_path / "bars.json")
    for i in [4, 5, 6, 7, 34]:
        assert daily._sell_targets(restored, batches, {SYMBOL: 0.0}, i)[SYMBOL] == expected[i + 1]
    assert expected[7] == 1000


def test_unreconciled_equity_cannot_fund_buys(tmp_path):
    row = dict(
        trade_date="2026-12-17",
        equity=2e6,
        account_id="test",
        strategy_id="demo",
        reconciliation_ok=False,
        unresolved_count=0,
    )
    daily._append_daily_nav_log(tmp_path, row)
    with pytest.raises(ValueError):
        live.load_prev_nav(tmp_path, account="test", strategy="demo")
    daily._append_daily_nav_log(tmp_path, dict(row, reconciliation_ok=True))
    assert live.load_prev_nav(tmp_path, account="test", strategy="demo", signal_day="2026-12-17") == 2e6
    with pytest.raises(ValueError):
        live.load_prev_nav(tmp_path, account="test", strategy="demo", signal_day="2026-12-16")
