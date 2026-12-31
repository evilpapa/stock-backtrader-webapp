"""Synthetic probes for the independent QMT simulation wallet."""

from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

pytest.importorskip("lightgbm")
from scripts import attack_husky_daily as daily
from scripts import attack_husky_milestone_2 as m2
from scripts.attack_husky.r23_batch import schedule
from scripts.attack_husky.r44_exit import advance
from src.utils import attack_husky_live as live


def test_milestone_2_wallet_binding_and_calendar(tmp_path, monkeypatch):
    args = daily.parse_args(["auction", "--variant", "milestone-2", "--enable-orders"])
    assert args.strategy == m2.STRATEGY and args.state_dir == m2.ROOT
    assert args.account == live.DEFAULT_SIM_ACCOUNT_ID and args.capital == 1_000_000
    assert not daily._milestone_buy_blocked_reason(args, m2.START)
    assert daily._milestone_buy_blocked_reason(args, "2026-12-31")
    monkeypatch.setattr(daily, "PAPER_STATE_DIR", tmp_path)
    assert daily._milestone_buy_blocked_reason(args, "2027-01-04")
    ledger_path = tmp_path / "wallet.sqlite"
    args.ledger = ledger_path
    monkeypatch.setattr(live, "DEFAULT_LEDGER_PATH", ledger_path)
    ledger = live.PortfolioLedger(ledger_path)
    ledger.create_portfolio(args.account, m2.STRATEGY, m2.CAPITAL, m2.START)
    ledger.close()
    m2.validate(args, m2.START)
    with pytest.raises(ValueError):
        m2.validate(args, "2026-12-29")
    for key, wrong in [("account", "other"), ("capital", 10), ("state_dir", tmp_path), ("strategy", "other")]:
        with pytest.raises(ValueError):
            m2.validate(SimpleNamespace(**{**vars(args), key: wrong}), m2.START)


def test_same_symbol_and_position_cannot_collide_with_legacy_order():
    picks = pd.DataFrame([{"ts_code": "600001.SH", "limit": 10.0, "position": 1, "budget_fraction": 0.34}])
    args = {
        "trade_date": m2.START,
        "prev_nav": 1e6,
        "available_cash": 1e6,
        "fee_fn": daily._commission_fee_fn,
    }
    old = live.plan_auction_buy_orders(picks, **args)[0]
    new = live.plan_auction_buy_orders(picks, prefix="ah2", **args)[0]
    assert new.client_id != old.client_id and new.quantity == old.quantity == 16900
    assert new.allocated_cash <= 170000
    engine = Mock(strategy_id=m2.STRATEGY)
    now = datetime(2026, 12, 31, 10, 30, tzinfo=live.SHANGHAI)
    quote = SimpleNamespace(price_tick=0.01, lower_limit=9.0, upper_limit=11.0, price=10.0)
    daily._sell_slice(engine, old.symbol, 1000, 1000, [], quote, 10, 100000, now)
    cid = engine.submit_order.call_args.kwargs["client_id"]
    assert cid.startswith("ah2") and cid != live.sell_slice_client_id("2026-12-31", 1, old.symbol)


def test_auction_retries_only_before_account_lock(monkeypatch):
    now = datetime.now(live.SHANGHAI).replace(hour=9, minute=24, second=57)
    clock = Mock()
    clock.now.return_value = now
    monkeypatch.setattr(daily, "datetime", clock)
    dispatch = Mock(side_effect=[daily.AccountExecutionBusy(), [1], RuntimeError("uncertain")])
    monkeypatch.setattr(daily, "execute_auction_buy_orders", dispatch)
    assert daily._auction_dispatch(None, [], {}, now) == [1]
    with pytest.raises(RuntimeError, match="uncertain"):
        daily._auction_dispatch(None, [], {}, now)
    clock.now.return_value = now + timedelta(seconds=3)
    dispatch.side_effect = daily.AccountExecutionBusy()
    with pytest.raises(daily.AccountExecutionBusy):
        daily._auction_dispatch(None, [], {}, now)
    assert dispatch.call_count == 4


@pytest.mark.parametrize("hold", [1, 2, 3])
def test_completed_bar_exit_parity(hold):
    code = "600001.SH"
    quote = SimpleNamespace(open=9.7, pre_close=10, board20=False)
    close = np.full(229, 9.6)
    close[0] = 9.8
    close[11:16] = 11
    qty = 120000
    target = schedule(
        qty, quote, close, 9.7, False, batch="fee", hold_day=hold, forecast=-0.005, early_forecast=None
    )
    expected = advance(code, target, qty, quote, close, hold, None, lookup={code: (False, 0)}, mode="failed")
    lot = {"qty": qty, "hold_days": hold}
    history = {}
    for i in range(228):
        history[i] = (close[i], 10000, 97000)
        signal = -0.005 if i >= 29 else None
        actual = m2.sell_target(code, lot, history, i, 9.7, 10, 9.7, signal)
        assert actual == expected[i + 1]


def test_preload_exchange_controls_shares_daily_cache_and_respects_deadline(tmp_path, monkeypatch):
    queried_chunks: list[tuple[str, ...]] = []

    class _FakeService:
        def get_trade_calendar(self, req, use_cache=False):
            return pd.DataFrame({"trade_date": ["2026-12-30"], "is_open": [1]})

        def query(self, kind, req, use_cache=False):
            queried_chunks.append(tuple(req.symbols))
            df = pd.DataFrame(
                [
                    {"symbol": s, "UpStopPrice": 11.0, "DownStopPrice": 9.0, "PriceTick": 0.01, "IsTrading": False}
                    for s in req.symbols
                ]
            )
            df.attrs["source"] = "xtquant"
            return df

    cache_path = tmp_path / ".auction_exchange_controls_2026-12-30.json"
    cal1, meta1, limits1 = daily._preload_auction_exchange_controls(
        _FakeService(),
        ["000001.SZ", "600000.SH", "688001.SH"],
        "2026-12-30",
        cache_path=cache_path,
        chunk_size=2,
        max_seconds=60.0,
    )
    assert cal1 is True
    assert set(meta1) == {"000001.SZ", "600000.SH", "688001.SH"}
    assert limits1["600000.SH"] == (9.0, 11.0)
    assert len(queried_chunks) == 2

    # Second strategy (M1 after M2) reuses shared daily cache with zero instrument RPCs.
    queried_chunks.clear()
    cal2, meta2, limits2 = daily._preload_auction_exchange_controls(
        _FakeService(),
        ["000001.SZ", "600000.SH"],
        "2026-12-30",
        cache_path=cache_path,
        chunk_size=2,
        max_seconds=60.0,
    )
    assert cal2 is True
    assert set(meta2) == {"000001.SZ", "600000.SH"}
    assert limits2["000001.SZ"] == (9.0, 11.0)
    assert queried_chunks == []

    # Deadline cutoff stops fetching new chunks cleanly and persists partial results.
    now_clock = [100.0]

    class _SlowService(_FakeService):
        def query(self, kind, req, use_cache=False):
            now_clock[0] += 10.0
            return super().query(kind, req, use_cache=use_cache)

    monkeypatch.setattr(daily.time_mod, "monotonic", lambda: now_clock[0])
    queried_chunks.clear()
    cal3, meta3, _ = daily._preload_auction_exchange_controls(
        _SlowService(),
        ["000001.SZ", "000002.SZ", "600001.SH", "600002.SH"],
        "2026-12-30",
        cache_path=cache_path,
        chunk_size=1,
        max_seconds=15.0,
    )
    assert cal3 is True
    assert len(queried_chunks) == 2  # stops once monotonic exceeds started + 15.0
    assert "000001.SZ" in meta3 and len(meta3) == 3  # 1 cached + 2 fetched before cutoff


def test_milestone_2_auction_preloads_only_orderable_symbols_after_stream_starts(tmp_path, monkeypatch):
    state_dir = tmp_path / "attack_husky_milestone_2"
    state_dir.mkdir(parents=True)
    pm = pd.DataFrame({"ts_code": ["600000.SH", "920001.BJ"], "pre_close": [10.0, 5.0]})
    from src.datahub.duckdb_frames import write_frame

    write_frame(state_dir / "premarket_20261230.duckdb", pm)
    (state_dir / "premarket_20261230.json").write_text(
        '{"snapshot_version": 22, "signal_date": "2026-12-29"}', encoding="utf-8"
    )

    events: list[tuple[str, object]] = []

    class _FakeStream:
        def __init__(self, service, *, target_date, markets, collector):
            assert markets == ("SH", "SZ")
            self.collector = collector
            events.append(("stream_init", set(collector._codes)))

        def __enter__(self):
            events.append(("stream_enter", True))
            return self

        def __exit__(self, *exc):
            return False

        def supplement_snapshot(self, **kwargs):
            return 0

    def fake_preload(service, symbols, target_day, **kwargs):
        events.append(("preload", list(symbols)))
        return True, {"600000.SH": {"upper": 11.0, "lower": 9.0, "tick": 0.01, "is_trading": False}}, {
            "600000.SH": (9.0, 11.0)
        }

    fake_ctx = SimpleNamespace(
        daily_symbols={"600000.SH", "000001.SZ", "000002.SZ", "300001.SZ", "920003.BJ"},
        touch=pd.DataFrame({"ts_code": ["000001.SZ", "920002.BJ"]}),
    )
    monkeypatch.setattr(m2, "prepare", lambda *a, **k: fake_ctx)
    monkeypatch.setattr(daily, "WholeQuoteAuctionStream", _FakeStream)
    monkeypatch.setattr(daily, "_preload_auction_exchange_controls", fake_preload)
    monkeypatch.setattr(daily, "_load_daily_models", lambda *a, **k: {"volume": object()})
    monkeypatch.setattr(daily, "_sleep_until", lambda *a, **k: None)
    monkeypatch.setattr(daily, "load_prev_nav", lambda *a, **k: 1_000_000.0)
    monkeypatch.setattr(m2, "score", lambda *a, **k: (pd.DataFrame(), pd.DataFrame()))

    class _PastCutoff(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 30, 9, 25, 1, tzinfo=live.SHANGHAI)

    monkeypatch.setattr(daily, "datetime", _PastCutoff)
    ledger = Mock()
    ledger.available_cash.return_value = 1_000_000.0
    ledger.orders.return_value = []
    ledger.positions.return_value = {}
    broker = SimpleNamespace(account_id="99021736")
    args = daily.parse_args(["auction", "--variant", "milestone-2", "--enable-orders"])
    args.state_dir = state_dir
    args.raw_data_dir = tmp_path

    daily._run_auction(args, "2026-12-30", state_dir / "runs" / "20261230", ledger, broker, Mock(), Mock(), "2026-12-29")

    # 1. Stream collects full daily_symbols (4) and starts BEFORE preloading instrument controls.
    # 2. Preload ONLY queries orderable symbols (premarket | touch = 2), NOT breadth-only daily_symbols.
    assert [name for name, _ in events] == ["stream_init", "stream_enter", "preload"]
    assert events[0][1] == {"600000.SH", "000001.SZ", "000002.SZ", "300001.SZ"}
    assert events[2][1] == ["000001.SZ", "600000.SH"]
