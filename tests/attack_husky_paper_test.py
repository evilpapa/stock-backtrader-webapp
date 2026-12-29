"""Daily milestone-1 paper account invariants with synthetic market data."""

import json
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from scripts import attack_husky_paper as paper
from scripts.attack_husky_execution import PortfolioState, fees
from scripts.attack_husky_paper_book import (
    RATE,
    close_day,
    decode,
    encode,
    instructions,
)


def pool(day):
    return pd.DataFrame(
        {
            "date": pd.Timestamp(day),
            "ts_code": ["000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ", "688888.SH"],
            "star": [False] * 5 + [True],
            "slot": [1, 2, 3, 4, 5, -11],
            "payoff": [0.01] * 5 + [0.016],
            "volatility": 0.02,
            "pred_night": 0.0,
            "pred_downside": 0.0,
            "deep_ret": -0.1,
            "deep_sweet_ret": -0.1,
            "limit": 11.0,
            "pred_price": 10.0,
            "indicative": 9.0,
        }
    )


def test_payoff_replacement_and_restarted_sell(tmp_path, monkeypatch):
    day = "2026-12-21"
    previous = "2026-12-18"
    frame = pool(day)
    state = PortfolioState(paper.CAPITAL, paper.CAPITAL)
    picks = instructions(frame, state)
    assert picks.ts_code.iloc[-1] == "688888.SH"
    assert picks.limit.tolist() == [10.15] * 4 + [9.18]
    directory = tmp_path / day
    directory.mkdir()
    picks.to_csv(directory / "instructions.csv", index=False)
    frame.to_parquet(directory / "decision.parquet", index=False)
    match = pd.DataFrame(
        {"auction": [10.0, 10.15, 11.0, 11.0, 11.0, 9.0], "lots": [200, 2000, 2000, 2000, 2000, 10]},
        index=frame.ts_code,
    )
    quotes = frame.assign(close=10.0, pre_close=10.0, open=10.0, board20=False).set_index(paper.KEY)
    monkeypatch.setattr(paper, "matching", lambda *_: match)
    monkeypatch.setattr(paper, "daily_quotes", lambda *_: quotes)
    paper.settle(tmp_path, day, previous)
    payload = (directory / "state.json").read_text()
    paper.settle(tmp_path, day, previous)
    assert (directory / "state.json").read_text() == payload
    assert len(paper.live.load_attack_husky_daily_profit(tmp_path, paper=True)) == 1
    assert paper.live.load_attack_husky_daily_profit(tmp_path).empty
    state, history = paper.opening(tmp_path, day)
    assert [(lot.code, lot.qty) for lot in state.holdings] == [("000001.SZ", 3000)]
    with pytest.raises(RuntimeError, match="not settled"):
        paper.opening(tmp_path, "2026-12-22")
    tomorrow = pd.Timestamp("2026-12-22")
    days = history.append(pd.DatetimeIndex([tomorrow]))
    quotes = quotes.reset_index().assign(date=tomorrow).set_index(paper.KEY)
    book = paper.FullMinuteBook([])
    key = (tomorrow, "000001.SZ")
    empty = instructions(pd.DataFrame(), state)
    with pytest.raises(ValueError, match="minute path"):
        close_day(state, days, empty, quotes, book, {})
    prices = np.full(229, 10.0)
    book.paths[key] = (prices, prices, np.full(229, 100), 10.0)
    with pytest.raises(ValueError, match="forecast"):
        close_day(state, days, empty, quotes, book, {})
    _, log = close_day(state, days, empty, quotes, book, {key: -0.01})
    assert log.attrs["sell_slices"] == 30
    assert log.fees.sum() == pytest.approx(30 * fees(1000 * (1 - 0.0015), tomorrow, True, RATE))
    assert not state.holdings
    assert decode(encode(state, days), tomorrow)[0].nav == state.cash
    corrupt = json.loads(payload)
    corrupt["nav"] += 10
    with pytest.raises(ValueError, match="balance"):
        decode(json.dumps(corrupt), day)


def test_missing_decision_never_buys_retroactively(tmp_path, monkeypatch):
    day = "2026-12-21"
    previous = "2026-12-18"
    (tmp_path / day).mkdir()
    monkeypatch.setattr(paper, "resolve_exchange_trade_dates", lambda *_: (True, previous, day))
    monkeypatch.setattr(paper, "daily_quotes", lambda *_: pool(day).assign(close=10.0).set_index(paper.KEY))
    paper.catch_up(tmp_path, day, None)
    state, _ = paper.opening(tmp_path, day)
    assert state.cash == paper.CAPITAL and not state.holdings
    assert not json.loads((tmp_path / day / "summary.json").read_text())["decision"]
    assert "停止新增" in paper.auction(tmp_path, "2026-12-31", day)
    assert "停止新增" in paper.prepare(tmp_path, "2027-01-04", day)


def test_timers_run_milestone_1_on_sim_account_with_live_orders():
    expected_env = "Environment=SERVICE_LOG_DIR=/data1/stock-backtrader-webapp/logs/attack_husky"
    order_stages = {"auction", "sell", "cleanup"}
    for stage in paper.NOTIFICATION_PHASES:
        lines = Path(f"deploy/systemd/attack-husky/attack-husky-{stage}.service").read_text().splitlines()
        commands = [line for line in lines if line.startswith("ExecStart=")]
        assert len(commands) == 1
        cmd = commands[0]
        assert f"-m scripts.attack_husky_daily {stage}" in cmd
        assert "--variant milestone-1" in cmd
        assert "--account 99021736" in cmd
        assert "--strategy attack_husky_milestone_1" in cmd
        assert "--state-dir data/trading/attack_husky_milestone_1" in cmd
        if stage in order_stages:
            assert "--enable-orders" in cmd
        else:
            assert "--enable-orders" not in cmd
        if stage == "cleanup":
            assert "--cancel-unfilled" in cmd
        assert expected_env in lines
    with pytest.raises(SystemExit):
        paper.main(["auction", "--enable-orders"])


def test_paper_main_writes_stage_and_error_logs(tmp_path, monkeypatch, capsys):
    log_dir = tmp_path / "logs" / "attack_husky"
    state_dir = tmp_path / "state"
    monkeypatch.setenv("SERVICE_LOG_DIR", str(log_dir))
    monkeypatch.setattr(paper, "ROOT", state_dir)
    monkeypatch.setattr(paper, "resolve_tushare_token", lambda **_: "fake-token")
    monkeypatch.setattr(paper, "DataHubClient", lambda **_: type("C", (), {"close": lambda self: None})())
    monkeypatch.setattr(paper, "_notify_stage", lambda *args, **kwargs: None)
    monkeypatch.setattr(paper, "run", lambda stage, root, day, client: "盘前候选 12 只")

    paper.main(["prepare"])
    assert "盘前候选 12 只" in capsys.readouterr().out

    def boom(stage, root, day, client):
        raise RuntimeError("竞价行情中断")

    monkeypatch.setattr(paper, "run", boom)
    with pytest.raises(RuntimeError, match="竞价行情中断"):
        paper.main(["auction"])

    log_files = list(log_dir.glob("????-??-??.log"))
    assert len(log_files) == 1
    text = log_files[0].read_text(encoding="utf-8")
    assert "attack_husky[prepare] | 启动阶段 prepare" in text
    assert "attack_husky[prepare] | 阶段结束 prepare" in text
    assert "outcome=盘前候选 12 只" in text
    assert "attack_husky[auction] | 阶段异常 auction" in text
    assert "RuntimeError: 竞价行情中断" in text
