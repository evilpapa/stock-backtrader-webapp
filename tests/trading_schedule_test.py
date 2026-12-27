"""Offline tests. No user manager, QMT, exchange network or existing account files."""
from __future__ import annotations

import fcntl
import json
import os
import shlex
import shutil
import subprocess
from contextlib import closing
from datetime import date, datetime, time, timedelta
from pathlib import Path
from types import SimpleNamespace

import pandas as pd
import pytest

from scripts import trading_schedule as schedule
from scripts.trading_instance import account_bindings
from src.datahub.providers.tushare import TushareProvider
from src.trading.deployment import HUSKY, SMALL, instance_profile, load_manifest
from src.trading.market import SHANGHAI
from src.trading.portfolio import PortfolioLedger

BASE = Path(__file__).resolve().parents[1]
DAY = date(2026, 12, 23)
REAL_RUN = subprocess.run


def command(units, job, instance, home):
    text = (units / f"{job.name}@.service").read_text()
    line, = (s for s in text.splitlines() if s.startswith("ExecStart="))
    cmd = shlex.split(line.split("=", 1)[1].replace("%i", instance).replace("%h", str(home)))
    assert cmd[1:4] == ["-m", "scripts.trading_schedule", "run"]
    return cmd[3:]


def manager_reply(states=None, active=None):
    states = states or dict.fromkeys(schedule.LEGACY, "masked")
    blocks = []
    for unit, status in states.items():
        load = "masked" if status == "masked" else "loaded"
        blocks.append(f"Id={unit}\nLoadState={load}\nActiveState={(active or {}).get(unit, 'inactive')}\n"
                      f"UnitFileState={status}")
    return SimpleNamespace(stdout="\n\n".join(blocks))


@pytest.fixture
def setup(tmp_path, monkeypatch):
    config = tmp_path / ".config/quant/schedule.toml"
    config.parent.mkdir(parents=True)
    units = tmp_path / "units"
    schedule.render(units)
    manifest_path = config.with_name("instances.toml")
    shutil.copyfile(BASE / "deploy/trading/instances.example.toml", manifest_path)
    manifest = load_manifest(manifest_path)
    root = tmp_path / "sandbox"
    private = dict(manifest.sim.model_dump(), environment="sim", account_id="fake-sim",
                   username="fake-user", password="not-a-real-password")
    credentials = config.with_name("sim.toml")
    credentials.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in private.items()))
    credentials.chmod(0o600)
    config.write_text(f'''enabled = true
enable_orders = true
role = "sim"
hostname = "sim-host"
timezone = "Asia/Shanghai"
valid_from = 2026-12-01
valid_until = 2026-12-31
root = "{root}"
''')
    config.chmod(0o600)
    stable = {item.strategy_id: item for item in manifest.instances if item.role == "stable"}
    profile = instance_profile(manifest, "sim-small", private)
    ledger_path = manifest.account_ledger(root, "sim")
    with closing(PortfolioLedger(ledger_path)) as ledger:
        for item in stable.values():
            ledger.create_portfolio(profile.account_id, item.strategy_id, item.capital_yuan, DAY.isoformat())
            state = manifest.layout(root, item.instance_id).state
            state.mkdir(parents=True)
            (state / ".lock").touch()
            legacy = tmp_path / "data/trading" / item.strategy_id
            legacy.mkdir(parents=True)
            (legacy / ".lock").touch()
    (ledger_path.parent / "bindings.json").write_text(json.dumps(account_bindings(profile, stable.values())))
    ctx = SimpleNamespace(home=tmp_path, root=root, config=config, manifest=manifest, units=units,
                          stable=stable, calls=[], now=datetime(2026, 12, 23, 9, 19, 31, tzinfo=SHANGHAI),
                          response=manager_reply(), calendar=1)

    def show(cmd, **kw):
        assert cmd[:3] == ["/usr/bin/systemctl", "--user", "show"]
        assert tuple(cmd[-20:]) == schedule.LEGACY
        assert kw["check"] and kw["timeout"] == 5
        return ctx.response

    def trade_cal(self, method, **kwargs):
        assert method == "trade_cal"
        assert kwargs == dict(exchange="SSE", start_date="20261223", end_date="20261223")
        return pd.DataFrame([{"cal_date": "20261223", "exchange": "SSE", "is_open": ctx.calendar}])

    def run(manifest, instance, private, root, stage, *, enable_orders, start_guard):
        assert private["account_id"] == "fake-sim" and root == ctx.root
        start_guard()
        ctx.calls.append((instance, stage, enable_orders))
        return 3

    monkeypatch.setenv("TZ", "Asia/Shanghai")
    monkeypatch.setenv("TUSHARE_TOKEN", "mock")
    monkeypatch.setattr(schedule, "PROJECT", tmp_path)
    monkeypatch.setattr(schedule.socket, "gethostname", lambda: "sim-host")
    monkeypatch.setattr(schedule, "_now", lambda: ctx.now)
    monkeypatch.setattr(schedule.subprocess, "run", show)
    monkeypatch.setattr(TushareProvider, "_call", trade_cal)
    monkeypatch.setattr(schedule, "run_stage", run)
    return ctx


def auction(ctx, instance="sim-husky", enable=True):
    return schedule.dispatch(ctx.config, schedule.JOBS["attack-husky-auction"], instance, enable_orders=enable)


def test_render_matches_legacy_and_verifies_in_isolation(tmp_path):
    units = tmp_path / "user"
    assert schedule.main(["render", "--output", str(units)]) == 0
    assert len(list(units.iterdir())) == 20
    with pytest.raises(FileExistsError):
        schedule.render(units)
    for name, job in schedule.JOBS.items():
        legacy = BASE / "deploy/systemd" / schedule.PREFIX[job.strategy]
        for kind, key in (("timer", "OnCalendar="), ("service", "TimeoutStartSec=")):
            old = (legacy / f"{name}.{kind}").read_text()
            new = (units / f"{name}@.{kind}").read_text()
            assert [s for s in old.splitlines() if s.startswith(key)] == [
                s for s in new.splitlines() if s.startswith(key)]
        timer = (units / f"{name}@.timer").read_text()
        assert f"Unit={name}@%i.service" in timer and "Persistent=false" in timer
        assert "Restart=no" in new and "Environment=TZ=Asia/Shanghai" in new
        assert ("--enable-orders" in new) == job.orders
        assert "--account" not in new and "--ledger" not in new and "--private" not in new
    if shutil.which("systemd-analyze"):
        REAL_RUN(["systemd-analyze", "--user", "verify", "--man=no", *sorted(units.iterdir())],
                 env=dict(os.environ, SYSTEMD_UNIT_PATH=f"{units}:/usr/lib/systemd/user"), check=True)


@pytest.mark.parametrize("job", schedule.JOBS.values(), ids=schedule.JOBS.keys())
def test_each_timer_dispatches_only_its_own_stage(setup, job):
    instance = setup.stable[job.strategy].instance_id
    args = command(setup.units, job, instance, setup.home)
    for start in job.starts:
        setup.now = datetime.combine(DAY, time.fromisoformat(start), SHANGHAI)
        assert schedule.main(args) == 3
        assert setup.calls.pop() == (instance, job.stage, job.orders)
        logs = setup.manifest.layout(setup.root, instance).state / "logs/2026-12-23.log"
        assert instance in logs.read_text() and "not-a-real-password" not in logs.read_text()
        for delta in (-1, job.grace_seconds):
            bad = setup.now + timedelta(seconds=delta)
            with pytest.raises(ValueError, match="no catch-up"):
                job.window(bad)
        assert job.window(setup.now + timedelta(seconds=job.grace_seconds - 1)) == setup.now
    assert not setup.calls


@pytest.mark.parametrize("old,new", [
    ('role = "sim"', 'role = "live"'), ('"sim-host"', '"wrong"'), ("Asia/Shanghai", "UTC"),
    ("2026-12-01", "2026-12-24"), ("2026-12-31", "2026-12-22"),
    ("enabled = true", "enabled = false"), ("enable_orders = true", "enable_orders = false"),
])
def test_host_gates_precede_calendar_and_stage(setup, monkeypatch, old, new):
    monkeypatch.setattr(schedule, "exchange_open", lambda _: pytest.fail("queried calendar"))
    setup.config.write_text(setup.config.read_text().replace(old, new))
    with pytest.raises(ValueError):
        auction(setup)
    assert not setup.calls


@pytest.mark.parametrize("instance", ["live-husky", "candidate-small", "sim-small", "unknown"])
def test_wrong_instance(setup, instance):
    with pytest.raises(ValueError):
        auction(setup, instance)
    assert not setup.calls


def test_missing_approval_or_wrong_process_timezone(setup, monkeypatch):
    with pytest.raises(ValueError, match="permission"):
        auction(setup, enable=False)
    with pytest.raises(ValueError, match="permission"):
        schedule.dispatch(setup.config, schedule.JOBS["attack-husky-reconcile"], "sim-husky", enable_orders=True)
    monkeypatch.setenv("TZ", "UTC")
    with pytest.raises(ValueError, match="Asia/Shanghai"):
        auction(setup)
    assert not setup.calls


def test_closed_calendar_weekend_and_unavailable(setup, monkeypatch, capsys):
    setup.calendar = 0
    assert auction(setup) == 0 and "exchange_closed" in capsys.readouterr().out
    setup.calendar = 7
    with pytest.raises(ValueError, match="calendar"):
        auction(setup)
    monkeypatch.setattr(schedule, "exchange_open", lambda _: pytest.fail("calendar requested"))
    setup.now += timedelta(days=3)
    assert auction(setup) == 0 and "weekend" in capsys.readouterr().out
    assert not setup.calls and not list(setup.root.rglob("*.log"))


@pytest.mark.parametrize("data", [[], [{"exchange": "SSE", "trade_date": "2026-12-22", "is_open": 1}],
                                  [{"exchange": "SZSE", "trade_date": "2026-12-23", "is_open": 1}]])
def test_calendar_refuses_unknown_day_or_exchange(setup, monkeypatch, data):
    monkeypatch.setattr(TushareProvider, "_call", lambda *a, **kw: pd.DataFrame(data))
    from src.datahub import DataHubError
    with pytest.raises((ValueError, DataHubError)):
        auction(setup)
    assert not setup.calls


def test_slow_calendar_cannot_start_late_auction(setup, monkeypatch):
    def late(day):
        setup.now = setup.now.replace(minute=20, second=0)
        return True

    monkeypatch.setattr(schedule, "exchange_open", late)
    with pytest.raises(ValueError, match="no catch-up"):
        auction(setup)
    assert not setup.calls


def test_cannot_move_between_resume_slots(setup, monkeypatch):
    setup.now = setup.now.replace(hour=10, minute=0, second=0)

    def jump(*args, start_guard, **kw):
        setup.now = setup.now.replace(hour=13, minute=30)
        start_guard()
        pytest.fail("ran late")

    monkeypatch.setattr(schedule, "run_stage", jump)
    with pytest.raises(ValueError, match="slot changed"):
        schedule.dispatch(setup.config, schedule.JOBS["small-cap-v5-resume"], "sim-small", enable_orders=True)


def test_missing_migration_does_not_prepare_fresh_wallet(setup):
    setup.now = setup.now.replace(hour=8, minute=30)
    registry = setup.manifest.account_ledger(setup.root, "sim").parent / "bindings.json"
    registry.unlink()
    with pytest.raises(ValueError, match="missing migrated"):
        schedule.dispatch(setup.config, schedule.JOBS["small-cap-v5-prepare"], "sim-small")
    assert not registry.exists() and not setup.calls


def test_old_and_new_are_mutually_exclusive_in_temporary_units(setup, monkeypatch):
    if not shutil.which("systemctl"):
        pytest.skip("systemctl unavailable")
    root = setup.home / "offline-root"
    units = root / "etc/systemd/user"
    shutil.copytree(setup.units, units)
    wants = units / "timers.target.wants"
    wants.mkdir()
    for prefix in schedule.PREFIX.values():
        shutil.copytree(BASE / "deploy/systemd" / prefix, units, dirs_exist_ok=True)
    for name, job in schedule.JOBS.items():
        (wants / f"{name}.timer").symlink_to(f"../{name}.timer")
        instance = setup.stable[job.strategy].instance_id
        (wants / f"{name}@{instance}.timer").symlink_to(f"../{name}@.timer")

    def inspect():
        timers = [f"{name}@{setup.stable[job.strategy].instance_id}.timer" for name, job in schedule.JOBS.items()]
        result = REAL_RUN(["systemctl", "--global", f"--root={root}", "is-enabled", *schedule.LEGACY, *timers],
                          capture_output=True, text=True, check=True)
        states = dict(zip([*schedule.LEGACY, *timers], result.stdout.splitlines(), strict=True))
        assert all(states.pop(timer) == "enabled" for timer in timers)
        return states

    states = inspect()
    assert set(states.values()) == {"enabled", "static"}
    setup.response = manager_reply(states)
    with pytest.raises(ValueError, match="masked"):
        auction(setup)
    for unit in schedule.LEGACY:
        (wants / unit).unlink(missing_ok=True)
        (units / unit).unlink()
        (units / unit).symlink_to("/dev/null")
    states = inspect()
    assert set(states.values()) == {"masked"}
    setup.response = manager_reply(states, {"small-cap-v5-execute.service": "activating"})
    with pytest.raises(ValueError, match="inactive"):
        auction(setup)
    setup.response = manager_reply(states)
    lock = setup.home / "data/trading" / HUSKY / ".lock"
    with lock.open() as old:
        fcntl.flock(old, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(BlockingIOError):
            auction(setup)

    def running(*args, **kwargs):
        with lock.open() as old:
            with pytest.raises(BlockingIOError):
                fcntl.flock(old, fcntl.LOCK_EX | fcntl.LOCK_NB)
        return 0

    monkeypatch.setattr(schedule, "run_stage", running)
    assert auction(setup) == 0
    with lock.open() as old:
        fcntl.flock(old, fcntl.LOCK_EX | fcntl.LOCK_NB)


def test_missing_unit_or_manager_fails_closed(setup, monkeypatch):
    setup.response = manager_reply(dict.fromkeys(schedule.LEGACY[1:], "masked"))
    with pytest.raises(ValueError, match="incomplete"):
        auction(setup)

    def offline(*args, **kwargs):
        raise subprocess.TimeoutExpired("systemctl", 5)

    monkeypatch.setattr(schedule.subprocess, "run", offline)
    with pytest.raises(subprocess.TimeoutExpired):
        auction(setup)
    assert not setup.calls


@pytest.mark.parametrize("name", ["attack-husky-auction", "small-cap-v5-execute"])
def test_clock_skew_check_cannot_start_late_stage(setup, monkeypatch, name):
    from contextlib import contextmanager

    from scripts import attack_husky_daily, small_cap_v5_daily, trading_instance
    from src.trading import PaperBroker

    job = schedule.JOBS[name]
    instance = setup.stable[job.strategy].instance_id
    setup.now = datetime.combine(DAY, time.fromisoformat(job.starts[0]), SHANGHAI)
    daily = small_cap_v5_daily if job.strategy == SMALL else attack_husky_daily

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return setup.now

    def late(*, correct):
        assert correct
        setup.now += timedelta(seconds=job.grace_seconds)

    broker = PaperBroker("fake-sim")
    broker.clock_skew = late

    @contextmanager
    def paper_bridge(manifest, instance_id, private, *, order_stage):
        assert instance == instance_id and order_stage == job.stage
        with closing(broker):
            yield broker, None

    state = setup.manifest.layout(setup.root, instance).state
    if job.strategy == SMALL:
        (state / "targets_20261223.csv").write_text(
            "strategy_id,signal_date,trade_date,symbol,target_weight\n"
            "small_cap_v5_blend50,2026-12-22,2026-12-23,000001.SZ,0.25\n")
    monkeypatch.setattr(schedule, "run_stage", trading_instance.run_stage)
    monkeypatch.setattr(trading_instance, "open_instance_bridge", paper_bridge)
    monkeypatch.setattr(trading_instance, "datetime", Clock)
    monkeypatch.setattr(daily, "datetime", Clock)
    monkeypatch.setattr(daily, "_check_is_trading_day", lambda day: (True, "2026-12-22", day))
    monkeypatch.setattr(attack_husky_daily, "_run_auction", lambda *a: pytest.fail("late auction"))
    monkeypatch.setattr(small_cap_v5_daily, "execute_v5_rebalance_session",
                        lambda *a, **kw: pytest.fail("late rebalance"))
    with pytest.raises(ValueError, match="no catch-up"):
        schedule.main(command(setup.units, job, instance, setup.home))
    assert not broker.requests and broker.callback is None
    assert "阶段失败" in (state / "logs/2026-12-23.log").read_text()


@pytest.mark.parametrize("name", ["attack-husky-prepare", "small-cap-v5-prepare"])
def test_real_instance_prepare_is_isolated_and_no_orders(setup, monkeypatch, name):
    from scripts import attack_husky_daily, small_cap_v5_daily, trading_instance

    job = schedule.JOBS[name]
    instance = setup.stable[job.strategy].instance_id
    setup.now = datetime.combine(DAY, time.fromisoformat(job.starts[0]), SHANGHAI)
    state = setup.manifest.layout(setup.root, instance).state

    def prepare(**options):
        assert options["state_dir"] == state
        with (state / ".lock").open() as stream:
            with pytest.raises(BlockingIOError):
                fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        setup.calls.append(instance)
        return dict(status="ok", candidate_count=1)

    monkeypatch.setattr(schedule, "run_stage", trading_instance.run_stage)
    monkeypatch.setattr(trading_instance, "open_instance_bridge", lambda *a, **kw: pytest.fail("bridge"))
    monkeypatch.setattr(attack_husky_daily, "prepare_attack_husky_daily_pipeline", prepare)
    monkeypatch.setattr(small_cap_v5_daily, "prepare_v5_daily_pipeline", prepare)
    assert schedule.main(command(setup.units, job, instance, setup.home)) == 0
    assert setup.calls == [instance]


@pytest.mark.parametrize("fault", ["role_file", "release", "log_link", "account", "missing_ledger"])
def test_schedule_rejects_drift_before_external_io(setup, monkeypatch, fault):
    monkeypatch.setattr(schedule, "exchange_open", lambda _: pytest.fail("calendar"))
    if fault == "role_file":
        setup.config.chmod(0o644)
    elif fault == "release":
        manifest = setup.config.with_name("instances.toml")
        manifest.write_text(manifest.read_text().replace("husky-m1-example", "new-release"))
    elif fault == "log_link":
        state = setup.manifest.layout(setup.root, "sim-husky").state
        (state / "logs").symlink_to(setup.home)
    elif fault == "account":
        profile = setup.config.with_name("sim.toml")
        profile.write_text(profile.read_text().replace("fake-sim", "other"))
    else:
        setup.manifest.account_ledger(setup.root, "sim").unlink()
    with pytest.raises(ValueError):
        auction(setup)
    assert not setup.calls
