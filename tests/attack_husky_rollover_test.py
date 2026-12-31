"""Cross-year model and ledger checks. All model files, ticks and calendars here are synthetic."""

import json
from unittest.mock import Mock

import numpy as np
import pandas as pd
import pytest

from scripts import attack_husky_paper as paper
from scripts import attack_husky_rollover as roll
from scripts.attack_husky_execution import Lot, PortfolioState


def fake_build(directory, root, days, next_days, cutoff, preview):
    hashes = {}
    for key, filename in roll.model_paths(directory).items():
        filename.parent.mkdir(parents=True, exist_ok=True)
        filename.write_text(key)
        hashes[key] = roll.file_sha256(filename)
    manifest = {
        "version": roll.VERSION,
        "year": 2027,
        "preview": preview,
        "first": roll.FIRST_SESSION,
        "last": roll.LAST_SESSION,
        "year_end": roll.LAST_LABEL,
        "through": str(cutoff.date()),
        "training": {
            name: {"rows": 20, "last_signal": "2026-12-17", "last_label": str(cutoff.date())}
            for name in roll.FAMILIES
        },
        "models": hashes,
        "lightgbm": roll.lgb.__version__,
        "seed": 42,
    }
    (directory / "manifest.json").write_text(json.dumps(manifest))


@pytest.fixture
def client(monkeypatch):
    # Keep these synthetic calendar tests independent of the on-disk shadow training archive.
    monkeypatch.setattr(paper, "_dispatch_shadow_hook", lambda hook: None)
    dates = pd.date_range("2026-01-01", "2027-12-31")
    mock = Mock()
    mock.query.return_value = pd.DataFrame(
        {"trade_date": dates, "is_open": ((dates.weekday < 5) & (dates != "2027-01-01")).astype(int)}
    )
    return mock


def test_rehearsal_cannot_fund_new_year_or_publish_early(tmp_path, monkeypatch, client):
    monkeypatch.setattr(roll, "build", fake_build)
    preview = roll.train(tmp_path, client, "2026-12-18", preview=True)
    assert not roll.active(tmp_path, roll.FIRST_SESSION)
    with pytest.raises(ValueError, match="vintage"):
        roll.metadata(preview)
    with pytest.raises(ValueError, match="final exchange"):
        roll.train(tmp_path, client, "2026-12-30")
    client.query.return_value = client.query.return_value.iloc[:-1]
    with pytest.raises(ValueError, match="calendar"):
        roll.train(tmp_path, client, roll.LAST_LABEL)


def test_retry_atomic_publish_and_pinned_year(tmp_path, monkeypatch, client):
    def fail(directory, *args):
        (directory / "unfinished").touch()
        raise RuntimeError("interrupted")

    monkeypatch.setattr(roll, "build", fail)
    with pytest.raises(RuntimeError, match="interrupted"):
        roll.train(tmp_path, client, roll.LAST_LABEL)
    assert not list((tmp_path / "models").iterdir())
    build = Mock(side_effect=fake_build)
    monkeypatch.setattr(roll, "build", build)
    bundle = roll.train(tmp_path, client, roll.LAST_LABEL)
    assert roll.train(tmp_path, client, roll.FIRST_SESSION) == bundle
    build.assert_called_once()
    assert roll.active(tmp_path, "2026-12-30") and not roll.active(tmp_path, roll.LAST_LABEL)
    assert roll.active(tmp_path, roll.FIRST_SESSION) and not roll.active(tmp_path, roll.LAST_SESSION)
    monkeypatch.setattr(roll.lgb, "Booster", lambda model_file: model_file)
    monkeypatch.setattr(roll.live, "load_frozen_models", lambda year, keys: year)
    assert roll.load_models(tmp_path, roll.LAST_LABEL, ("sell10",)) == 2026
    assert roll.load_models(tmp_path, roll.FIRST_SESSION, ("sell10",))["sell10"].endswith("sell10_2027.txt")
    roll.model_paths(bundle)["payoff"].write_text("corrupt")
    with pytest.raises(ValueError, match="hash"):
        roll.active(tmp_path, roll.FIRST_SESSION)


def test_prepare_retries_rollover_and_preserves_lots(tmp_path, monkeypatch, client):
    prior = tmp_path / roll.LAST_LABEL
    prior.mkdir()
    days = pd.to_datetime(["2026-12-30", roll.LAST_LABEL])
    lot = Lot("600001.SH", days[0], 1000, 10.0)
    state = PortfolioState(500000.0, 510000.0, [lot])
    (prior / "state.json").write_text(paper.encode(state, days))
    (prior / "summary.json").write_text(
        json.dumps({"decision": False, "settled_at": "2026-12-31T23:45:00+08:00"})
    )
    monkeypatch.setattr(roll, "build", fake_build)
    monkeypatch.setattr(
        paper, "resolve_exchange_trade_dates", lambda *_: (True, roll.LAST_LABEL, roll.FIRST_SESSION)
    )
    monkeypatch.setattr(paper, "sync_v5_daily_data", lambda *args, **kw: None)
    monkeypatch.setattr(paper, "premarket_frame", lambda *_: pd.DataFrame({"prior_matched_57": [1.0]}))
    assert "候选" in paper.run("prepare", tmp_path, roll.FIRST_SESSION, client)
    pre = pd.read_parquet(tmp_path / roll.FIRST_SESSION / "premarket.parquet")
    assert pre.bundle_id.iloc[0] == roll.bundle_id(tmp_path, roll.FIRST_SESSION)
    opening, history = paper.opening(tmp_path, roll.LAST_LABEL)
    assert opening == state
    new_day = pd.Timestamp(roll.FIRST_SESSION)
    key = new_day, lot.code
    quotes = pd.DataFrame(
        {"open": [10.0], "pre_close": [10.0], "close": [10.0], "board20": [False]},
        index=pd.MultiIndex.from_tuples([key], names=paper.KEY),
    )
    book = paper.FullMinuteBook([])
    price = np.full(229, 10.0)
    book.paths[key] = (price, price, np.full(229, 1000), 10.0)
    _, orders = paper.close_day(
        opening,
        history.append(pd.DatetimeIndex([new_day])),
        paper.instructions(pd.DataFrame(), opening),
        quotes,
        book,
        {},
    )
    assert orders.shares.sum() == 1000 and not opening.holdings
    assert orders.entry.eq(days[0]).all()


def test_training_rejects_cross_year_label(monkeypatch):
    days = pd.to_datetime(["2026-12-30", roll.LAST_LABEL])
    monkeypatch.setattr(
        roll,
        "read_frame",
        lambda *_: pd.DataFrame({"date": days[:1] - pd.Timedelta(days=1), "end_date": days[:1]}),
    )
    tail = pd.DataFrame({"date": days[:1], "end_date": [pd.Timestamp(roll.FIRST_SESSION)]})
    with pytest.raises(ValueError, match=r"T\+1"):
        roll.samples("volume", tail, days, pd.Timestamp(roll.FIRST_SESSION))


def test_year_end_close_publishes_once_after_settlement(tmp_path, monkeypatch, client):
    day = roll.LAST_LABEL
    monkeypatch.setattr(paper, "resolve_exchange_trade_dates", lambda *_: (True, "2026-12-30", day))
    monkeypatch.setattr(paper, "check_models", lambda: None)
    monkeypatch.setattr(paper, "now", lambda: pd.Timestamp("2026-12-31 23:45:00"))
    monkeypatch.setattr(paper, "sync_v5_daily_data", lambda *args, **kwargs: None)
    monkeypatch.setattr(paper.AuctionTickRepository, "csv_path", lambda *_: tmp_path / "archive.csv")
    monkeypatch.setattr(
        paper,
        "daily_quotes",
        lambda *_: pd.DataFrame(columns=["date", "ts_code", "close"]).set_index(paper.KEY),
    )

    def build(*args):
        assert (tmp_path / day / "state.json").exists()
        fake_build(*args)

    trainer = Mock(side_effect=build)
    monkeypatch.setattr(roll, "build", trainer)
    assert "等待" in paper.run("reconcile", tmp_path, day, client)
    trainer.assert_not_called()
    (tmp_path / "archive.csv").touch()
    paper.run("reconcile", tmp_path, day, client)
    paper.run("reconcile", tmp_path, day, client)
    trainer.assert_called_once()
    assert roll.active(tmp_path, roll.FIRST_SESSION)
    assert not roll.active(tmp_path, roll.LAST_LABEL)
