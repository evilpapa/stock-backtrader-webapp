"""R22 regression coverage for the CLI with local frames and an in-memory broker."""

from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock, patch

import numpy as np
import pandas as pd
import pytest

from scripts import attack_husky_daily as daily
from scripts.attack_husky.r17_exit import MINUTES, causal_schedule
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


def test_milesone_1_fee_batched_sell_targets_match_offline_schedule():
    from scripts.attack_husky.r23_batch import schedule as r23_schedule

    prices = np.full(MINUTES, 10.0)
    batches = {SYMBOL: [dict(qty=20000, hold_days=1)]}
    quote = SimpleNamespace(pre_close=10.0, open=10.0, board20=False)
    expected = r23_schedule(
        20000, quote, prices, 10.0, False, batch="fee", hold_day=1, forecast=0.0, early_forecast=None
    )
    collector = live.MinuteBarCollector()
    for i in range(115):
        collector.ingest_realtime(
            i,
            pd.DataFrame(
                [dict(symbol=SYMBOL, close=prices[i], open=10.0, pre_close=10.0, volume=1000 * (i + 1), amount=10000.0 * (i + 1))]
            ),
        )
    for m in (30, 50, 75, 108, 109, 114):
        assert daily._sell_targets(collector, batches, {SYMBOL: 0.0}, m, batch_mode="fee")[SYMBOL] == int(expected[m + 1])


def test_milesone_1_live_scoring_uses_pay20_limits_without_pos_tight(monkeypatch):
    shortlist = pd.DataFrame(
        {
            "date": pd.Timestamp(DAY),
            "ts_code": [f"60000{i}.SH" for i in range(5)] + ["300001.SZ"],
            "slot": [1, 2, 3, 4, 5, -11],
            "payoff": [0.02, 0.019, 0.018, 0.017, 0.010, 0.016],
            "deep_ret": [np.nan] * 5 + [-0.05],
            "pred_price": [10.0] * 6,
            "indicative": [9.0] * 6,
            "wide_limit": [11.0] * 6,
            "floor": [9.0] * 6,
            "ceiling": [11.0] * 6,
            "volatility": [0.02] * 6,
            "matched": [1_000_000.0] * 6,
        }
    )
    monkeypatch.setattr(live, "score_auction_shortlist", lambda *args, **kwargs: shortlist.copy())
    picks, _ = live.score_milesone_1_candidates(pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), {})
    assert picks["ts_code"].tolist() == ["600000.SH", "600001.SH", "600002.SH", "600003.SH", "300001.SZ"]
    assert picks["limit"].tolist() == [10.15, 10.15, 10.15, 10.15, 9.18]
    assert picks["is_deep"].tolist() == [False, False, False, False, True]


def test_daily_auction_whole_quote_submits_milesone_1_orders_to_broker(tmp_path, monkeypatch):
    from src.datahub.router import RoutePolicy

    day = "2026-12-22"
    signal_day = "2026-12-21"
    state_dir = tmp_path / "attack_husky_milesone_1"
    state_dir.mkdir()
    premarket = pd.DataFrame({"date": [pd.Timestamp(day)], "ts_code": [SYMBOL]})
    write_frame(state_dir / "premarket_20261222.duckdb", premarket)
    (state_dir / "premarket_20261222.json").write_text(
        '{"snapshot_version": 22, "signal_date": "2026-12-21"}', encoding="utf-8"
    )
    raw_dir = tmp_path / "raw_data"
    write_frame(raw_dir / "raw" / "daily" / "20261221.duckdb", pd.DataFrame({"ts_code": [SYMBOL]}))

    tbase = int(datetime(2026, 12, 22, 9, 23, 50, tzinfo=live.SHANGHAI).timestamp() * 1000)
    t51 = int(datetime(2026, 12, 22, 9, 24, 51, tzinfo=live.SHANGHAI).timestamp() * 1000)
    t54 = int(datetime(2026, 12, 22, 9, 24, 54, tzinfo=live.SHANGHAI).timestamp() * 1000)
    t57 = int(datetime(2026, 12, 22, 9, 24, 57, tzinfo=live.SHANGHAI).timestamp() * 1000)
    sub_log = []
    unsub_log = []

    class _FakeWholeApi:
        def subscribe_whole_quote(self, code_list, callback=None):
            sub_log.append(list(code_list))
            if callback:
                for ts, px in ((tbase, 9.95), (t51, 9.98), (t54, 10.0), (t57, 10.1)):
                    callback(
                        {
                            SYMBOL: {
                                "time": ts,
                                "lastPrice": px,
                                "open": 0.0,
                                "lastClose": 10.2,
                                "bidPrice": [px, 0.0],
                                "askPrice": [px, 0.0],
                                "bidVol": [500, 10],
                                "askVol": [500, 0],
                            }
                        }
                    )
            return 777

        def unsubscribe_quote(self, seq):
            unsub_log.append(int(seq))
            return 0

    provider = XtQuantProvider(_FakeWholeApi())
    service = MarketDataService(DataRouter({"xtquant": provider}, {"realtime": RoutePolicy(("xtquant",), retries=0)}))

    fake_picks = pd.DataFrame(
        {
            "ts_code": [SYMBOL],
            "position": [1],
            "is_deep": [False],
            "indicative": [10.1],
            "limit": [10.25],
            "budget_fraction": [0.2],
            "gap": [-0.01],
            "volatility": [0.02],
            "payoff": [0.01],
            "loss": [0.05],
            "t0_log_matched": [12.0],
        }
    )
    fake_shortlist = pd.DataFrame({"ts_code": [SYMBOL], "slot": [1], "gap": [-0.01], "indicative": [10.1]})
    called_variant = []

    def fake_milesone_score(pm, frozen, path_df, models):
        called_variant.append((len(frozen), len(path_df)))
        return fake_picks, fake_shortlist

    ledger = Mock()
    ledger.available_cash.return_value = 1_000_000.0
    ledger.orders.return_value = []
    ledger.positions.return_value = {}
    broker = SimpleNamespace(account_id="99021736")
    engine = Mock()
    engine.submit_order.return_value = {"accepted": True, "status": "submitted", "client_id": "ah20261222b1600000"}
    engine.order_status.return_value = {"accepted": True, "status": "filled", "client_id": "ah20261222b1600000"}

    fixed_now = datetime(2026, 12, 22, 9, 24, 57, 500000, tzinfo=live.SHANGHAI)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_now

    monkeypatch.setattr(daily, "datetime", _FixedDatetime)
    monkeypatch.setattr(live, "datetime", _FixedDatetime)
    monkeypatch.setattr(daily, "_sleep_until", lambda *_: None)
    monkeypatch.setattr(daily, "load_frozen_models", lambda **_: {"volume": object()})
    monkeypatch.setattr(daily, "score_milesone_1_candidates", fake_milesone_score)
    monkeypatch.setattr(
        daily,
        "live_quotes",
        lambda svc, syms, now, allow_call_auction=True: {
            SYMBOL: Quote(SYMBOL, 10.1, fixed_now, "xtquant", lower_limit=9.18, upper_limit=11.22)
        },
    )
    monkeypatch.setattr(daily, "cleanup_v5_unfilled_orders", lambda *args, **kwargs: {"cancel_errors": [], "remaining_unresolved": 0})
    monkeypatch.setattr(daily, "sync_filled_lots", lambda *args, **kwargs: [{"ts_code": SYMBOL, "qty": 9700}])
    monkeypatch.setattr(
        daily,
        "export_v5_run_snapshot",
        lambda *args, **kwargs: {"reconciliation_ok": True, "unresolved_count": 0, "cash": 900000.0, "equity": 1000000.0, "positions_count": 1},
    )

    args = daily.parse_args(
        [
            "auction",
            "--variant",
            "milesone-1",
            "--account",
            "99021736",
            "--strategy",
            "attack_husky_milesone_1",
            "--state-dir",
            str(state_dir),
            "--raw-data-dir",
            str(raw_dir),
            "--enable-orders",
        ]
    )
    code, outcome = daily._run_auction(args, day, state_dir / "runs" / "20261222", ledger, broker, service, engine, signal_day)
    assert code == 0
    assert "竞价买入完成" in outcome
    assert sub_log == [["SH", "SZ", "BJ"]]
    assert unsub_log == [777]
    assert called_variant == [(1, 1)]
    assert engine.submit_order.call_count == 1
    assert engine.submit_order.call_args.kwargs["symbol"] == SYMBOL
    assert engine.submit_order.call_args.kwargs["limit_price"] == 10.25
    assert engine.submit_order.call_args.kwargs["allow_call_auction"] is True
