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
    # 同一目录含其他策略（如旧 paper）记录时，新策略首日 require_history=False 应返回初始资金
    assert live.load_prev_nav(tmp_path, 1_000_000.0, account="99021736", strategy="attack_husky_milestone_1", require_history=False) == 1_000_000.0
    with pytest.raises(ValueError):
        live.load_prev_nav(tmp_path, 1_000_000.0, account="99021736", strategy="attack_husky_milestone_1", require_history=True)


def test_milestone_1_fee_batched_sell_targets_match_offline_schedule():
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


def test_milestone_1_live_scoring_uses_pay20_limits_without_pos_tight(monkeypatch):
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
    picks, _ = live.score_milestone_1_candidates(pd.DataFrame(), pd.DataFrame(), pd.DataFrame(), {})
    assert picks["ts_code"].tolist() == ["600000.SH", "600001.SH", "600002.SH", "600003.SH", "300001.SZ"]
    assert picks["limit"].tolist() == [10.15, 10.15, 10.15, 10.15, 9.18]
    assert picks["is_deep"].tolist() == [False, False, False, False, True]


def test_daily_auction_whole_quote_submits_milestone_1_orders_to_broker(tmp_path, monkeypatch):
    from src.datahub.router import RoutePolicy

    day = "2026-12-22"
    signal_day = "2026-12-21"
    state_dir = tmp_path / "attack_husky_milestone_1"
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

    def fake_milestone_score(pm, frozen, path_df, models):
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
    monkeypatch.setattr(daily, "score_milestone_1_candidates", fake_milestone_score)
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
            "milestone-1",
            "--account",
            "99021736",
            "--strategy",
            "attack_husky_milestone_1",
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


def test_submit_order_batch_validates_and_syncs_once_for_five_orders(tmp_path):
    from src.trading.portfolio import PortfolioLedger

    day = "2026-12-22"
    now_submit = datetime(2026, 12, 22, 9, 24, 57, 500000, tzinfo=live.SHANGHAI)
    symbols = [f"60000{i}.SH" for i in range(5)]
    ledger = PortfolioLedger(tmp_path / "ledger.sqlite")
    ledger.create_portfolio("99021736", "attack_husky_milestone_1", 1_000_000.0, day)

    class _CountingBroker:
        account_id = "99021736"
        requires_fresh_quotes = True

        def __init__(self):
            self.poll_calls = 0
            self.snapshot_calls = 0
            self.submitted = []

        def start(self, _cb):
            pass

        def stop(self):
            pass

        def poll(self):
            self.poll_calls += 1
            return []

        def snapshot(self):
            self.snapshot_calls += 1
            return {"account_id": "99021736", "cash": 5_000_000.0, "positions": {}}

        def submit(self, req):
            self.submitted.append(req)
            return f"B{len(self.submitted)}"

        def close(self):
            pass

    broker = _CountingBroker()
    engine = ExecutionEngine(ledger, broker, "attack_husky_milestone_1")
    planned = [
        live.PlannedBuyOrder(
            client_id=live.auction_buy_client_id(day, idx + 1, sym),
            symbol=sym,
            position=idx + 1,
            is_deep=False,
            quantity=1000,
            limit_price=10.15,
            budget_fraction=0.2,
            allocated_cash=10150.0,
            t0_meta={},
        )
        for idx, sym in enumerate(symbols)
    ]
    quotes = {
        sym: Quote(sym, 10.0, now_submit, "xtquant", 100, 100, 0.01, 11.0, 9.0, True)
        for sym in symbols
    }
    with patch.object(live, "datetime") as mock_live_dt, patch("src.trading.execution.datetime") as mock_exec_dt:
        mock_live_dt.now.return_value = now_submit
        mock_exec_dt.now.return_value = now_submit
        mock_exec_dt.fromisoformat = datetime.fromisoformat
        results = live.execute_auction_buy_orders(engine, planned, quotes, now=now_submit, allow_call_auction=True)
    assert len(results) == 5
    assert all(r["accepted"] for r in results)
    assert len(broker.submitted) == 5
    assert broker.poll_calls == 1
    assert broker.snapshot_calls == 1
    ledger.close()


def test_qmt_trading_provider_wait_settlement_false_accepts_submitted_and_fails_closed():
    from src.datahub.providers.qmt_trading import QmtTradingProvider
    from src.trading.models import OrderRequest

    calls = []

    class _FakeTrader:
        def __init__(self, result):
            self._result = result

        def order_stock_result(self, account, code, order_type, qty, price_type, price, strategy, remark, **kwargs):
            calls.append(dict(kwargs, remark=remark))
            return self._result

    provider = object.__new__(QmtTradingProvider)
    provider.enable_orders = True
    provider.account_id = "99021736"
    provider.account = object()
    provider._ensure_clock = lambda: None

    req = OrderRequest(
        client_id="ah20261222b1600000",
        account_id="99021736",
        strategy_id="attack_husky_milestone_1",
        batch_id="batch-1",
        trade_date="2026-12-22",
        symbol=SYMBOL,
        side="buy",
        quantity=100,
        limit_price=10.0,
    )

    # wait_settlement=False + SUBMITTED 且无 order_sys_id -> 返回空串表示已异步入柜台
    provider.trader = _FakeTrader({"status": "SUBMITTED", "order_sys_id": None, "message": "passorder submitted"})
    assert provider.submit(req, wait_settlement=False) == ""
    assert calls[-1]["wait_settlement"] is False

    # wait_settlement=False + REJECTED（即便带非空 order_sys_id）-> 依然失败关闭抛出 RuntimeError
    provider.trader = _FakeTrader({"status": "REJECTED", "order_sys_id": "99999", "message": "insufficient cash"})
    with pytest.raises(RuntimeError, match="insufficient cash"):
        provider.submit(req, wait_settlement=False)

    # wait_settlement=False + 泛化 OK 且无 order_sys_id -> 不得误当成已入柜台
    provider.trader = _FakeTrader({"status": "OK", "order_sys_id": None, "message": "generic ok"})
    with pytest.raises(RuntimeError, match="generic ok"):
        provider.submit(req, wait_settlement=False)

    # wait_settlement=True（默认）缺少 order_sys_id -> 失败关闭抛出 RuntimeError
    provider.trader = _FakeTrader({"status": "SUBMITTED", "order_sys_id": None, "message": "missing id"})
    with pytest.raises(RuntimeError, match="missing id"):
        provider.submit(req, wait_settlement=True)


def test_async_batch_dispatch_backfills_broker_id_and_cancels_late_confirmed_orders(tmp_path):
    from src.broker_contracts import BrokerEvent
    from src.trading.portfolio import PortfolioLedger
    from src.utils.small_cap_live import cleanup_v5_unfilled_orders

    day = "2026-12-22"
    now_submit = datetime(2026, 12, 22, 9, 24, 57, 500000, tzinfo=live.SHANGHAI)
    symbols = ["600000.SH", "600001.SH"]
    ledger = PortfolioLedger(tmp_path / "ledger.sqlite")
    ledger.create_portfolio("99021736", "attack_husky_milestone_1", 1_000_000.0, day)

    class _AsyncBroker:
        account_id = "99021736"
        requires_fresh_quotes = True

        def __init__(self):
            self.submitted: list[tuple[str, bool]] = []
            self.canceled: list[str] = []
            self.pending_events: list[list[BrokerEvent]] = []

        def start(self, _cb):
            pass

        def stop(self):
            pass

        def poll(self):
            return self.pending_events.pop(0) if self.pending_events else []

        def snapshot(self):
            active = []
            if len(self.submitted) == 2 and not self.canceled:
                pending = BrokerEvent("order", self.account_id, now_submit, self.submitted[1][0], "QMT-2",
                                      symbols[1], "buy", "submitted")
                active.append({"status": "submitted", "event": pending})
            return {"account_id": self.account_id, "cash": 5_000_000.0, "positions": [], "orders": active}

        def submit(self, req, *, wait_settlement: bool = True):
            self.submitted.append((req.client_id, wait_settlement))
            return "" if not wait_settlement else f"SYNC-{req.client_id}"

        def cancel(self, _order, broker_id: str):
            self.canceled.append(broker_id)
            self.pending_events.append(
                [
                    BrokerEvent(
                        "order", "99021736", now_submit, client_id=_order.client_id, broker_id=broker_id,
                        symbol=_order.symbol, side=_order.side, status="canceled",
                    )
                ]
            )

        def close(self):
            pass

    broker = _AsyncBroker()
    engine = ExecutionEngine(ledger, broker, "attack_husky_milestone_1")
    planned = [
        live.PlannedBuyOrder(
            client_id=live.auction_buy_client_id(day, idx + 1, sym),
            symbol=sym,
            position=idx + 1,
            is_deep=False,
            quantity=1000,
            limit_price=10.0,
            budget_fraction=0.2,
            allocated_cash=10000.0,
            t0_meta={},
        )
        for idx, sym in enumerate(symbols)
    ]
    quotes = {
        sym: Quote(sym, 10.0, now_submit, "xtquant", 100, 100, 0.01, 11.0, 9.0, True)
        for sym in symbols
    }

    with patch.object(live, "datetime") as mock_live_dt, patch("src.trading.execution.datetime") as mock_exec_dt:
        mock_live_dt.now.return_value = now_submit
        mock_exec_dt.now.return_value = now_submit
        mock_exec_dt.fromisoformat = datetime.fromisoformat
        results = live.execute_auction_buy_orders(
            engine, planned, quotes, now=now_submit, allow_call_auction=True, wait_settlement=False
        )

    assert len(results) == 2
    assert all(r["status"] == "sending" and not r["broker_id"] for r in results)
    assert all(ws is False for _, ws in broker.submitted)
    # 异步在途单必须继续锁定资金，未确认前 _confirmed_count == 0
    assert ledger.available_cash("99021736", "attack_husky_milestone_1") < 1_000_000.0
    assert daily._confirmed_count(engine, results) == 0

    cid0, cid1 = planned[0].client_id, planned[1].client_id
    # 第 1 次 sync：cid0 成交、cid1 仍无 broker_id；第 2 次 sync（撤单轮询内）：cid1 补回 broker_id，随后触发 broker.cancel 产生 canceled 事件
    broker.pending_events = [
        [
            BrokerEvent(
                "trade", "99021736", now_submit, client_id=cid0, broker_id="QMT-1",
                symbol=symbols[0], side="buy", status="filled",
                trade_id="F1", quantity=1000, price=10.0, filled_quantity=1000,
            ),
            BrokerEvent(
                "order", "99021736", now_submit, client_id=cid0, broker_id="QMT-1",
                symbol=symbols[0], side="buy", status="filled",
            ),
        ],
        [
            BrokerEvent(
                "order", "99021736", now_submit, client_id=cid1, broker_id="QMT-2",
                symbol=symbols[1], side="buy", status="submitted",
            ),
        ],
    ]
    summary = cleanup_v5_unfilled_orders(
        engine, cancel_unfilled=True, seconds=2.0, interval=0.0, sleep_fn=lambda *_: None
    )
    assert summary["remaining_unresolved"] == 0
    assert broker.canceled == ["QMT-2"]
    assert ledger.order(cid0)["broker_id"] == "QMT-1"
    assert ledger.order(cid1)["broker_id"] == "QMT-2"
    assert daily._confirmed_count(engine, results) == 2
    ledger.close()


def test_prepare_early_panel_equivalence_and_partial_history_csv_upgrade(tmp_path, monkeypatch):
    from src.datahub.auction_tick_repository import AuctionTickRepository

    # 1. save_auction_outputs(write_history=False) 不写 auction_history，仅写 picks/shortlist
    saved = live.save_auction_outputs(
        tmp_path / "state",
        "2026-12-22",
        frozen=pd.DataFrame({"ts_code": [SYMBOL], "last54": [10.0], "bid_size154": [500.0]}),
        path_df=pd.DataFrame({"ts_code": [SYMBOL], "ticks": [5]}),
        picks=pd.DataFrame({"ts_code": [SYMBOL], "position": [1]}),
        shortlist=pd.DataFrame({"ts_code": [SYMBOL], "slot": [1]}),
        write_history=False,
    )
    assert saved["auction_history"] == ""
    assert not (tmp_path / "state" / "auction_history" / "20261222.duckdb").exists()
    assert (tmp_path / "state" / "picks_20261222.csv").is_file()

    # 2. 若 state_dir/auction_history 仅有部分标的，但全市场 CSV 存在，_load_prior_auction_medians 应从 CSV 补齐
    state_dir = tmp_path / "state2"
    cache_dir = tmp_path / "cache2"
    csv_root = tmp_path / "csv_root"
    day1 = pd.Timestamp("2026-12-21")
    write_frame(
        state_dir / "auction_history" / "20261221.duckdb",
        pd.DataFrame({"date": [day1], "ts_code": ["600000.SH"], "last54": [10.0], "bid_size154": [500.0], "last57": [10.0], "bid_size157": [600.0]}),
    )
    csv_path = csv_root / "202612" / "20261221.csv"
    csv_path.parent.mkdir(parents=True)
    pd.DataFrame(
        [
            {
                "security_id": "600000.SH", "md_date": 20261221, "md_time": 92454000, "min": 9.0, "max": 11.0,
                "pre_close": 10.0, "last": 10.0, "open": 0.0, "num_trades": 0, "total_volume_trade": 0.0,
                "total_value_trade": 0.0, "bid1": 10.0, "bid2": 0.0, "bid_size1": 500.0, "bid_size2": 0.0,
                "ask1": 10.0, "ask2": 0.0, "ask_size1": 500.0, "ask_size2": 0.0,
            },
            {
                "security_id": "600001.SH", "md_date": 20261221, "md_time": 92454000, "min": 18.0, "max": 22.0,
                "pre_close": 20.0, "last": 20.0, "open": 0.0, "num_trades": 0, "total_volume_trade": 0.0,
                "total_value_trade": 0.0, "bid1": 20.0, "bid2": 0.0, "bid_size1": 300.0, "bid_size2": 0.0,
                "ask1": 20.0, "ask2": 0.0, "ask_size1": 300.0, "ask_size2": 0.0,
            },
        ]
    ).to_csv(csv_path, index=False)
    monkeypatch.setattr(live, "AuctionTickRepository", lambda: AuctionTickRepository(root=csv_root, storage="csv"))
    # 2. 先请求子集 ("600000.SH",)，再请求 ("600000.SH", "600001.SH") 仍应覆盖两只标的，且 CSV 修复后缓存自动失效重算
    med_sub = live._load_prior_auction_medians(
        "2026-12-22",
        cache_dir=cache_dir,
        state_dir=state_dir,
        window=1,
        calendar=pd.DatetimeIndex([day1]),
        symbols=("600000.SH",),
    ).set_index("ts_code")
    assert med_sub.loc["600000.SH", "prior_matched_54"] == pytest.approx(500000.0)
    med = live._load_prior_auction_medians(
        "2026-12-22",
        cache_dir=cache_dir,
        state_dir=state_dir,
        window=1,
        calendar=pd.DatetimeIndex([day1]),
        symbols=("600000.SH", "600001.SH"),
    ).set_index("ts_code")
    assert med.loc["600000.SH", "prior_matched_54"] == pytest.approx(500000.0)
    assert med.loc["600001.SH", "prior_matched_54"] == pytest.approx(600000.0)

    # 修复 CSV 中的 bid_size1 后，sha256 变更应自动使旧缓存失效并读到新值
    repaired = pd.read_csv(csv_path, dtype={"security_id": str})
    repaired.loc[repaired["security_id"] == "600001.SH", ["bid_size1", "ask_size1"]] = 450.0
    repaired.to_csv(csv_path, index=False)
    med_repaired = live._load_prior_auction_medians(
        "2026-12-22",
        cache_dir=cache_dir,
        state_dir=state_dir,
        window=1,
        calendar=pd.DatetimeIndex([day1]),
        symbols=("600000.SH", "600001.SH"),
    ).set_index("ts_code")
    assert med_repaired.loc["600001.SH", "prior_matched_54"] == pytest.approx(900000.0)

    # 3. 若某日已在 full_paths（volume/auction_dec.duckdb）归档，即使 CSV 存在北交所同秒冲突也不重扫；
    #    若未归档但 CSV 含北交所同秒冲突，则自动回退至沪深标的查询不崩溃
    day2 = pd.Timestamp("2026-12-15")
    csv_path2 = csv_root / "202612" / "20261215.csv"
    pd.DataFrame(
        [
            {
                "security_id": "600000.SH", "md_date": 20261215, "md_time": 92454000,
                "min": 9.0, "max": 11.0, "pre_close": 10.0, "last": 10.0, "open": 0.0,
                "num_trades": 0, "total_volume_trade": 0.0, "total_value_trade": 0.0,
                "bid1": 10.0, "bid2": 0.0, "bid_size1": 500.0, "bid_size2": 0.0,
                "ask1": 10.0, "ask2": 0.0, "ask_size1": 500.0, "ask_size2": 0.0,
            },
            {
                "security_id": "920113.BJ", "md_date": 20261215, "md_time": 92150000,
                "min": 20.0, "max": 40.0, "pre_close": 34.5, "last": 36.36, "open": 0.0,
                "num_trades": 0, "total_volume_trade": 0.0, "total_value_trade": 0.0,
                "bid1": 36.36, "bid2": 0.0, "bid_size1": 289.0, "bid_size2": 0.0,
                "ask1": 36.36, "ask2": 0.0, "ask_size1": 289.0, "ask_size2": 11.0,
            },
            {
                "security_id": "920113.BJ", "md_date": 20261215, "md_time": 92150000,
                "min": 20.0, "max": 40.0, "pre_close": 34.5, "last": 36.25, "open": 0.0,
                "num_trades": 0, "total_volume_trade": 0.0, "total_value_trade": 0.0,
                "bid1": 36.25, "bid2": 0.0, "bid_size1": 289.0, "bid_size2": 0.0,
                "ask1": 36.25, "ask2": 0.0, "ask_size1": 289.0, "ask_size2": 7.0,
            },
        ]
    ).to_csv(csv_path2, index=False)
    med_bj_fallback = live._load_prior_auction_medians(
        "2026-12-16",
        cache_dir=tmp_path / "cache3",
        state_dir=tmp_path / "state3",
        window=1,
        calendar=pd.DatetimeIndex([day2]),
        symbols=("600000.SH", "920113.BJ"),
    ).set_index("ts_code")
    assert med_bj_fallback.loc["600000.SH", "prior_matched_54"] == pytest.approx(500000.0)


def test_run_auction_staged_clock_warmup_prebuilds_and_skips_partial_history(tmp_path, monkeypatch):
    from src.datahub.router import RoutePolicy

    day = "2026-12-22"
    signal_day = "2026-12-21"
    state_dir = tmp_path / "attack_husky_milestone_1"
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

    class _FakeWholeApi:
        def get_trading_calendar(self, market, start, end):
            return ["20261222"]

        def get_instrument_detail(self, code):
            return {"UpStopPrice": 11.22, "DownStopPrice": 9.18, "PriceTick": 0.01, "IsTrading": True}

        def subscribe_whole_quote(self, code_list, callback=None):
            if callback:
                for ts, px in ((tbase, 9.95), (t51, 9.98), (t54, 10.0), (t57, 10.1)):
                    callback(
                        {
                            SYMBOL: {
                                "time": ts, "lastPrice": px, "open": 0.0, "lastClose": 10.2,
                                "bidPrice": [px, 0.0], "askPrice": [px, 0.0], "bidVol": [500, 10], "askVol": [500, 0],
                                "securityStatus": 12,
                            }
                        }
                    )
            return 888

        def unsubscribe_quote(self, seq):
            raise RuntimeError("simulated unsubscribe failure")

    provider = XtQuantProvider(_FakeWholeApi())
    service = MarketDataService(
        DataRouter(
            {"xtquant": provider},
            {
                "realtime": RoutePolicy(("xtquant",), retries=0),
                "trade_calendar": RoutePolicy(("xtquant",), retries=0),
                "instrument": RoutePolicy(("xtquant",), retries=0),
            },
        )
    )

    clock_calls = []
    early_calls = []
    score_received_early = []
    cleanup_calls = []
    live_quote_fallbacks = []

    broker = SimpleNamespace(
        account_id="99021736",
        clock_skew=lambda force=False, correct=False: clock_calls.append((force, correct)),
    )
    ledger = Mock()
    ledger.available_cash.return_value = 1_000_000.0
    ledger.orders.return_value = []
    ledger.positions.return_value = {}
    engine = Mock()
    engine.submit_order.return_value = {"accepted": True, "status": "sending", "client_id": "ah20261222b1600000"}
    engine.order_status.return_value = {"accepted": True, "status": "filled", "client_id": "ah20261222b1600000"}

    fake_early = pd.DataFrame({"ts_code": [SYMBOL], "score": [0.5]})
    fake_picks = pd.DataFrame(
        {
            "ts_code": [SYMBOL], "position": [1], "is_deep": [False], "indicative": [10.1],
            "limit": [10.25], "budget_fraction": [0.2], "gap": [-0.01], "volatility": [0.02],
            "payoff": [0.01], "loss": [0.05], "t0_log_matched": [12.0],
        }
    )
    fake_shortlist = pd.DataFrame({"ts_code": [SYMBOL], "slot": [1], "gap": [-0.01], "indicative": [10.1]})

    def fake_prepare_early(pm, frozen_early, models):
        early_calls.append(list(frozen_early.columns))
        return fake_early

    def fake_score(pm, frozen, path_df, models, *, precomputed_early=None):
        score_received_early.append(precomputed_early is fake_early)
        return fake_picks, fake_shortlist

    times = iter(
        [
            datetime(2026, 12, 22, 9, 24, 40, 100000, tzinfo=live.SHANGHAI),
            datetime(2026, 12, 22, 9, 24, 51, 600000, tzinfo=live.SHANGHAI),
            datetime(2026, 12, 22, 9, 24, 54, 600000, tzinfo=live.SHANGHAI),
            datetime(2026, 12, 22, 9, 24, 57, 100000, tzinfo=live.SHANGHAI),
        ]
    )
    fallback_time = datetime(2026, 12, 22, 9, 24, 57, 200000, tzinfo=live.SHANGHAI)

    class _SteppedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return next(times, fallback_time)

    monkeypatch.setattr(daily, "datetime", _SteppedDatetime)
    monkeypatch.setattr(live, "datetime", _SteppedDatetime)
    monkeypatch.setattr(daily.time_mod, "sleep", lambda *_: None)
    monkeypatch.setattr(daily, "_sleep_until", lambda *_: None)
    monkeypatch.setattr(daily, "load_frozen_models", lambda **_: {"volume": object()})
    monkeypatch.setattr(daily, "prepare_early_cutoff_panel", fake_prepare_early)
    monkeypatch.setattr(daily, "score_milestone_1_candidates", fake_score)
    monkeypatch.setattr(
        daily,
        "live_quotes",
        lambda *a, **k: live_quote_fallbacks.append(True) or {},
    )
    monkeypatch.setattr(
        daily,
        "cleanup_v5_unfilled_orders",
        lambda *args, **kwargs: cleanup_calls.append(kwargs) or {"cancel_errors": [], "remaining_unresolved": 0},
    )
    monkeypatch.setattr(daily, "sync_filled_lots", lambda *args, **kwargs: [{"ts_code": SYMBOL, "qty": 9700}])
    monkeypatch.setattr(
        daily,
        "export_v5_run_snapshot",
        lambda *args, **kwargs: {"reconciliation_ok": True, "unresolved_count": 0, "cash": 900000.0, "equity": 1000000.0, "positions_count": 1},
    )

    args = daily.parse_args(
        [
            "auction", "--variant", "milestone-1", "--account", "99021736",
            "--strategy", "attack_husky_milestone_1", "--state-dir", str(state_dir),
            "--raw-data-dir", str(raw_dir), "--enable-orders",
        ]
    )
    code, _ = daily._run_auction(args, day, state_dir / "runs" / "20261222", ledger, broker, service, engine, signal_day)
    assert code == 0
    assert clock_calls == [(True, True)]
    assert engine.sync.call_count >= 1
    assert len(early_calls) == 1 and "last54" in early_calls[0] and "last57" not in early_calls[0]
    assert score_received_early == [True]
    # 预加载的合约控制完整 -> 0 次 live_quotes RPC；且退订失败不阻断 09:25 与 09:30 两次撤单清理
    assert live_quote_fallbacks == []
    assert len(cleanup_calls) == 2
    # 流式模式不写部分候选 auction_history
    assert not (state_dir / "auction_history" / "20261222.duckdb").exists()
    assert (state_dir / "picks_20261222.csv").is_file()


def test_quotes_from_frozen_enforces_exchange_controls_and_security_status():
    now_submit = datetime(2026, 12, 22, 9, 24, 57, 500000, tzinfo=live.SHANGHAI)
    planned = [SimpleNamespace(symbol=SYMBOL)]
    frozen = pd.DataFrame({"ts_code": [SYMBOL], "last57": [10.1], "md_time57": [92457000]})
    meta = {SYMBOL: {"upper": 11.0, "lower": 9.0, "tick": 0.01, "is_trading": True}}

    # 未通过日历预校验或缺少合约元数据 -> 返回空 dict 强制回落 live_quotes
    assert daily._quotes_from_frozen(planned, frozen, "2026-12-22", now_submit, instrument_meta=meta, calendar_verified=False) == {}
    assert daily._quotes_from_frozen(planned, frozen, "2026-12-22", now_submit, instrument_meta={}, calendar_verified=True) == {}

    # 缺少真实交易所时间戳（md_time57 < 92442000）-> 拒绝伪造时间戳
    bad_ts = frozen.assign(md_time57=0)
    assert daily._quotes_from_frozen(planned, bad_ts, "2026-12-22", now_submit, instrument_meta=meta, calendar_verified=True) == {}

    # 停牌证券状态（非 {11, 12, 13}）-> tradable=False
    q_halted = daily._quotes_from_frozen(
        planned, frozen, "2026-12-22", now_submit, instrument_meta=meta, security_statuses={SYMBOL: 10}, calendar_verified=True
    )
    assert q_halted[SYMBOL].tradable is False

    # Big QMT 静态 IsTrading=False 时：若有实时 openInt=12 则 tradable=True；若缺实时阶段则留空回落 live_quotes
    meta_static_false = {SYMBOL: {**meta[SYMBOL], "is_trading": False}}
    q_openint = daily._quotes_from_frozen(
        planned, frozen, "2026-12-22", now_submit, instrument_meta=meta_static_false, security_statuses={SYMBOL: 12}, calendar_verified=True
    )
    assert q_openint[SYMBOL].tradable is True
    q_missing_phase = daily._quotes_from_frozen(
        planned, frozen, "2026-12-22", now_submit, instrument_meta=meta_static_false, security_statuses={}, calendar_verified=True
    )
    assert q_missing_phase == {}


def test_submit_order_batch_guards_duplicates_unknown_halts_and_allows_sending_replay(tmp_path):
    from src.trading.portfolio import PortfolioLedger

    day = "2026-12-22"
    now_submit = datetime(2026, 12, 22, 9, 24, 57, 500000, tzinfo=live.SHANGHAI)
    ledger = PortfolioLedger(tmp_path / "ledger.sqlite")
    ledger.create_portfolio("99021736", "attack_husky_milestone_1", 1_000_000.0, day)

    class _FlakyBroker:
        account_id = "99021736"
        requires_fresh_quotes = True

        def __init__(self):
            self.calls = []
            self.fail_on: set[str] = set()

        def start(self, _cb):
            pass

        def stop(self):
            pass

        def poll(self):
            return []

        def snapshot(self):
            return {"account_id": "99021736", "cash": 5_000_000.0, "positions": {}}

        def submit(self, req, *, wait_settlement: bool = True):
            self.calls.append(req.client_id)
            if req.client_id in self.fail_on:
                raise TimeoutError("rpc timeout")
            return ""

        def close(self):
            pass

    broker = _FlakyBroker()
    engine = ExecutionEngine(ledger, broker, "attack_husky_milestone_1")
    q1 = Quote("600000.SH", 10.0, now_submit, "xtquant", 100, 100, 0.01, 11.0, 9.0, True)
    q2 = Quote("600001.SH", 10.0, now_submit, "xtquant", 100, 100, 0.01, 11.0, 9.0, True)

    with patch("src.trading.execution.datetime") as mock_exec_dt:
        mock_exec_dt.now.return_value = now_submit
        mock_exec_dt.fromisoformat = datetime.fromisoformat

        # 1. 拒绝同批次重复 (symbol, side) 与重复 client_id
        with pytest.raises(ValueError, match="duplicate"):
            engine.submit_order_batch(
                [
                    {"client_id": "dup1", "symbol": "600000.SH", "side": "buy", "quantity": 100, "limit_price": 10.0},
                    {"client_id": "dup2", "symbol": "600000.SH", "side": "buy", "quantity": 100, "limit_price": 10.0},
                ],
                {"600000.SH": q1},
                now=now_submit,
                allow_call_auction=True,
                allow_concurrent_same_day=True,
                wait_settlement=False,
            )

        # 2. 首单超时落入 unknown 后，立即停止派发后续新单
        broker.fail_on.add("cidTimeout1")
        res = engine.submit_order_batch(
            [
                {"client_id": "cidTimeout1", "symbol": "600000.SH", "side": "buy", "quantity": 100, "limit_price": 10.0},
                {"client_id": "cidNext2", "symbol": "600001.SH", "side": "buy", "quantity": 100, "limit_price": 10.0},
            ],
            {"600000.SH": q1, "600001.SH": q2},
            now=now_submit,
            allow_call_auction=True,
            allow_concurrent_same_day=True,
            wait_settlement=False,
        )
        assert [r["status"] for r in res] == ["unknown", "skipped_unresolved"]
        assert broker.calls == ["cidTimeout1"]

        # 3. 对已有未决订单做只读重放（即使未传行情），不得被行情检查或 unresolved 闸门报错
        replayed = engine.submit_order_batch(
            [{"client_id": "cidTimeout1", "symbol": "600000.SH", "side": "buy", "quantity": 100, "limit_price": 10.0}],
            {},
            now=now_submit,
            allow_call_auction=True,
            allow_concurrent_same_day=True,
            wait_settlement=False,
        )
        assert len(replayed) == 1 and replayed[0]["status"] == "unknown"

        # 4. _confirmed_count 应计入最初 unknown 但对账后已确认成交的委托，并排除 skipped_*
        fake_engine = Mock()
        fake_engine.order_status.side_effect = lambda cid: {"accepted": True, "status": "filled"} if cid == "cidTimeout1" else {"accepted": False, "status": "rejected"}
        assert daily._confirmed_count(fake_engine, res) == 1
    ledger.close()


def test_cleanup_retries_after_pre_claim_transient_sync_failure(tmp_path):
    from src.broker_contracts import BrokerEvent
    from src.trading.portfolio import PortfolioLedger
    from src.utils.small_cap_live import cleanup_v5_unfilled_orders

    day = "2026-12-22"
    now_submit = datetime(2026, 12, 22, 9, 24, 57, 500000, tzinfo=live.SHANGHAI)
    ledger = PortfolioLedger(tmp_path / "ledger.sqlite")
    ledger.create_portfolio("99021736", "attack_husky_milestone_1", 1_000_000.0, day)

    class _TransientPollBroker:
        account_id = "99021736"
        requires_fresh_quotes = True

        def __init__(self):
            self.poll_calls = 0
            self.canceled = []
            self.events = []
            self.active = []

        def start(self, _cb):
            pass

        def stop(self):
            pass

        def poll(self):
            self.poll_calls += 1
            # 第 3 次 poll（发生在第 1 次 engine.cancel 的 pre-claim self.sync）模拟瞬时网络报错
            if self.poll_calls == 3:
                raise RuntimeError("transient rpc read error")
            return self.events.pop(0) if self.events else []

        def snapshot(self):
            return {"account_id": self.account_id, "cash": 5_000_000.0, "positions": [], "orders": self.active}

        def submit(self, req, *, wait_settlement: bool = True):
            event = BrokerEvent("order", self.account_id, now_submit, req.client_id, "QMT-99",
                                req.symbol, req.side, "submitted")
            self.active.append({"status": event.status, "event": event})
            return "QMT-99"

        def cancel(self, order, broker_id):
            self.canceled.append(broker_id)
            self.events.append([
                BrokerEvent("order", "99021736", now_submit, client_id=order.client_id, broker_id=broker_id,
                            symbol=order.symbol, side=order.side, status="canceled")
            ])

        def close(self):
            pass

    broker = _TransientPollBroker()
    engine = ExecutionEngine(ledger, broker, "attack_husky_milestone_1")
    q = Quote(SYMBOL, 10.0, now_submit, "xtquant", 100, 100, 0.01, 11.0, 9.0, True)
    with patch("src.trading.execution.datetime") as mock_exec_dt:
        mock_exec_dt.now.return_value = now_submit
        mock_exec_dt.fromisoformat = datetime.fromisoformat
        engine.submit_order(
            client_id="cidRetry1", symbol=SYMBOL, side="buy", quantity=100,
            limit_price=10.0, quote=q, now=now_submit, allow_call_auction=True,
        )
    summary = cleanup_v5_unfilled_orders(engine, cancel_unfilled=True, seconds=2.0, interval=0.0, sleep_fn=lambda *_: None)
    assert summary["remaining_unresolved"] == 0
    assert summary["cancel_errors"] == {}
    assert broker.canceled == ["QMT-99"]
    ledger.close()


def test_predict_booster_numpy_matches_pandas_with_reordered_columns_and_nan():
    lgb = pytest.importorskip("lightgbm")
    rng = np.random.default_rng(7)
    x = pd.DataFrame({"f1": rng.normal(size=40), "f2": rng.normal(size=40), "f3": rng.normal(size=40)})
    x.loc[[3, 17], "f2"] = np.nan
    y = 2.0 * x["f1"].fillna(0.0) - x["f3"].fillna(0.0)
    booster = lgb.train(
        {"objective": "regression", "verbosity": -1, "num_leaves": 7, "min_data_in_leaf": 2},
        lgb.Dataset(x, label=y),
        num_boost_round=5,
    )
    reordered = x[["f3", "f1", "f2"]]
    pred_fast = live._predict_booster(booster, reordered, ("f1", "f2", "f3"))
    pred_ref = np.asarray(booster.predict(reordered[["f1", "f2", "f3"]]), dtype=float)
    np.testing.assert_allclose(pred_fast, pred_ref, rtol=1e-12, atol=1e-12)
