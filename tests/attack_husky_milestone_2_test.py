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
