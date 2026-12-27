"""No real broker, service, credentials, config directories or system changes."""
import json
import tomllib
from contextlib import closing
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from scripts import trading_preflight
from src.trading import ExecutionEngine, PaperBroker, PortfolioLedger, Quote
from src.trading.deployment import Manifest, load_manifest

EXAMPLE = Path(__file__).resolve().parents[1] / "deploy/trading/instances.example.toml"


@pytest.fixture
def raw():
    return tomllib.loads(EXAMPLE.read_text(encoding="utf-8"))


def test_locations_and_comparison(raw, tmp_path):
    raw["instances"][1].update(mode="shadow", capital_yuan=50000)
    config = Manifest.model_validate(raw)
    sim = config.layout(tmp_path, "sim-small")
    live = config.layout(tmp_path, "live-small")
    assert config.layout(tmp_path, "sim-husky").ledger == sim.ledger
    assert sim.ledger == tmp_path / "sim/paper-main/portfolios.sqlite"
    assert sim.state == tmp_path / "sim/paper-main/instances/sim-small"
    assert live.state == tmp_path / "live/production-main/shadow/live-small"
    assert config.layout(tmp_path, "candidate-small").state == tmp_path / "sim/paper-main/shadow/candidate-small"
    assert live.ledger is None
    assert config.layout(tmp_path, "live-husky").ledger is None
    assert config.layout(tmp_path, "candidate-small").ledger is None
    with pytest.raises(ValueError, match="unknown"):
        config.layout(tmp_path, "not-found")
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("updates", [
    {"mode": "auto", "capital_yuan": 10000}, {"mode": "sell_only"}, {"mode": "manual"},
    {"mode": "shadow", "capital_yuan": 0}, {"capital_yuan": -1}, {"capital_yuan": True},
    {"capital_yuan": "10000"}, {"instance_id": "../test"}, {"instance_id": "/tmp"},
    {"instance_id": "sim-small"}, {"role": "stable"}, {"release": "different"},
    {"strategy_id": "no-reference"}, {"enable_orders": True},
])
def test_invalid_production(raw, updates):
    raw["instances"][1].update(updates)
    with pytest.raises(ValidationError):
        Manifest.model_validate(raw)


@pytest.mark.parametrize("updates", [
    {"account_alias": "paper-main"}, {"account_alias": ".."}, {"channel": "sim-vk"},
    {"qmt_host": "192.168.0.100"}, {"password": "invalid"},
])
def test_invalid_topology(raw, updates):
    raw["live"].update(updates)
    with pytest.raises(ValidationError):
        Manifest.model_validate(raw)


def test_no_fallback_or_candidate_as_reference(raw):
    raw["instances"][0].update(role="candidate", mode="shadow")
    with pytest.raises(ValidationError, match="matching stable"):
        Manifest.model_validate(raw)
    raw["instances"][0].update(role="stable", mode="disabled")
    raw["instances"][1].update(mode="shadow", capital_yuan=50000)
    with pytest.raises(ValidationError, match="active stable"):
        Manifest.model_validate(raw)
    raw["instances"][1]["mode"] = "observe"
    raw["instances"][-1]["mode"] = "auto"
    with pytest.raises(ValidationError, match="only stable"):
        Manifest.model_validate(raw)


def test_cli_offline_and_host_check(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("BIGQMT_ACCOUNT_ID", "must-never-appear")
    args = [str(EXAMPLE), "--root", str(tmp_path)]
    assert trading_preflight.main(args) == 0
    output = capsys.readouterr().out
    assert "must-never-appear" not in output
    assert json.loads(output)["host_checks"] is None
    monkeypatch.setattr(trading_preflight.platform, "freedesktop_os_release",
                        lambda: {"ID": "debian", "VERSION_ID": "13"})
    monkeypatch.setattr(trading_preflight.platform, "machine", lambda: "aarch64")
    monkeypatch.setattr(trading_preflight.sys, "version_info", (3, 12))
    monkeypatch.setattr(Path, "is_dir", lambda self: str(self) == "/run/systemd/system")
    assert trading_preflight.main(args + ["--check-host"]) == 0
    assert all(json.loads(capsys.readouterr().out)["host_checks"].values())
    monkeypatch.setattr(trading_preflight.platform, "machine", lambda: "x86_64")
    assert trading_preflight.main(args + ["--check-host"]) == 1
    assert not json.loads(capsys.readouterr().out)["host_checks"]["arm64"]
    assert not list(tmp_path.iterdir())


def test_invalid_cli_input(tmp_path, capsys):
    invalid = tmp_path / "invalid.toml"
    invalid.write_text('[sim]\nchannel="one"\nchannel="two"\n', encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        trading_preflight.main([str(invalid), "--root", str(tmp_path)])
    assert exc.value.code == 2
    assert "部署清单不可用" in capsys.readouterr().err


def test_auction_deadline_after_reservation_prevents_paper_dispatch(tmp_path):
    now = datetime(2026, 12, 23, 9, 24, 59, tzinfo=ZoneInfo("Asia/Shanghai"))
    deadline = now.replace(minute=25, second=0)
    quote = Quote("000001.SZ", 10., now, "mock")
    broker = PaperBroker("fake")
    with closing(PortfolioLedger(tmp_path / "auction.sqlite")) as db:
        db.create_portfolio("fake", "first", 10000., now.date().isoformat())
        with closing(ExecutionEngine(db, broker, "first")) as engine:
            with patch("src.trading.execution.datetime", wraps=datetime) as clock:
                clock.now.return_value = deadline
                result = engine.submit_order(client_id="expired", symbol=quote.symbol, side="buy",
                                             quantity=100, limit_price=10., quote=quote, now=now,
                                             allow_call_auction=True, deadline=deadline)
            assert result["status"] == "rejected" and "deadline expired" in result["detail"]
            assert not broker.requests and not db.account_unresolved("fake")
            assert db.available_cash("fake", "first") == 10000.


def test_account_isolation_and_replay(tmp_path):
    """Exercise both directory layouts with two artificial accounts and deterministic fills."""
    config = load_manifest(EXAMPLE)
    now = datetime(2026, 12, 23, 10, tzinfo=ZoneInfo("Asia/Shanghai"))
    quote = Quote("000001.SZ", 10., now, "mock")
    for env, quantity in (("sim", 100), ("live", 200)):
        account = f"fake-{env}"
        path = config.account_ledger(tmp_path, env)
        broker = PaperBroker(account)
        with closing(PortfolioLedger(path)) as ledger:
            for strategy in ("first", "second"):
                ledger.create_portfolio(account, strategy, 10000., now.date().isoformat())
            with closing(ExecutionEngine(ledger, broker, "first")) as engine:
                for _ in range(2):
                    engine.submit_order(client_id="sameIntent", symbol=quote.symbol, side="buy",
                                        quantity=quantity, limit_price=10., quote=quote, now=now)
                    engine.sync()
                assert len(broker.requests) == 1
            assert ledger.wallet(account, "second")["cash"] == 10000
            assert not ledger.positions(account, "second")
    for env, quantity in (("sim", 100), ("live", 200)):
        with closing(PortfolioLedger(config.account_ledger(tmp_path, env), read_only=True)) as ledger:
            assert ledger.order("sameIntent")["filled"] == quantity
            assert ledger.positions(f"fake-{env}", "first")[quote.symbol]["quantity"] == quantity
            assert len(ledger.read_activity()[0].rows) == 1
