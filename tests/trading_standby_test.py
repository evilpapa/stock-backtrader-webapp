"""Kiri standby control tests. No daemon, SSH, QMT data or user directories."""
import base64
from copy import deepcopy
from datetime import datetime
from pathlib import Path

import pytest

from deploy.trading.docker import daily_drill, sbw_env as ctl, standby_history as archive


class Machine:
    def __init__(self, name, active, log):
        self.name, self.log = name, log
        self.roles = set(ctl.ROLES) if active else set()
        self.days = {"2026-12-25": {"verified": True}} if active else {}
        self.offline = False

    def inspect(self):
        if self.offline:
            raise ctl.Offline()
        return {r: (self.name + r, "running", "healthy") if r in self.roles
                else (self.name + r, "exited", "-") for r in ctl.ROLES}

    def stop(self):
        self.inspect()
        self.log.append(self.name + " stopped")
        self.roles.clear()

    def start(self, role):
        self.log.append(self.name + " " + role)
        self.roles.add(role)

    def transfer(self, days=None):
        if days is None:
            return deepcopy(self.days)
        self.days = deepcopy(days)
        self.log.append(self.name + " synced")


@pytest.fixture
def pair(tmp_path, monkeypatch):
    monkeypatch.setattr(ctl, "TICKET", tmp_path / "ticket")
    monkeypatch.setattr(ctl, "observer", lambda host: {"issued": 100})
    monkeypatch.setattr(ctl, "confirm", lambda host, issued: None)
    check = archive.check_window
    monkeypatch.setattr(archive, "check_window", lambda days: check(days, datetime.fromisoformat("2026-12-26T10:00:00+08:00")))
    log = []
    return Machine("local", False, log), Machine("mac", True, log)


def test_switch_and_switch_back(pair):
    local, mac = pair
    ctl.handover(local, mac, prepare=True)
    assert not local.roles and mac.roles and local.days == mac.days
    assert not ctl.TICKET.exists()
    ctl.handover(local, mac)
    assert local.log.index("mac stopped") < local.log.index("local daily")
    ctl.handover(local, mac)
    assert local.log.count("local daily") == 1
    assert not mac.roles and ctl.TICKET.is_file()
    ctl.handover(mac, local)
    assert not local.roles and mac.roles and not ctl.TICKET.exists()


def test_unreachable_only_after_verified_handover(pair):
    local, mac = pair
    mac.offline = True
    with pytest.raises(ctl.Offline):
        ctl.handover(local, mac)
    assert not local.roles
    mac.offline = False
    ctl.handover(local, mac)
    mac.offline = True
    local.stop()
    ctl.handover(local, mac)
    assert "daily" in local.roles
    local.stop()
    ctl.TICKET.write_text("other")
    with pytest.raises(ctl.Offline):
        ctl.handover(local, mac)


def test_stop_local_despite_offline_mac(pair, monkeypatch):
    local, mac = pair
    local.roles.add("daily")
    mac.offline = True
    monkeypatch.setattr(ctl, "Host", {"local": local, "mac": mac}.get)
    with pytest.raises(ValueError, match="mac 未确认"):
        ctl.main("stop")
    assert not local.roles


@pytest.mark.parametrize("failure", ["conflict", "startup", "unstoppable", "race", "double"])
def test_failure_never_starts_second_scheduler(pair, failure):
    local, mac = pair
    if failure == "conflict":
        local.days = {"2026-12-25": {"verified": False}}
    elif failure == "startup":
        def fail(role):
            raise ValueError(role)
        local.start = fail
    elif failure == "unstoppable":
        mac.stop = lambda: None
    elif failure == "race":
        mac.stop = lambda: (mac.roles.clear(), mac.days.clear())
    else:
        local.roles.add("daily")
    with pytest.raises(ValueError):
        ctl.handover(local, mac)
    assert "local daily" not in local.log
    if failure != "double":
        assert not local.roles
    if failure in ("conflict", "startup"):
        assert "daily" in mac.roles


def test_calendar_matches_pinned_scheduler():
    assert archive.DAYS == daily_drill.DAYS
    assert archive.JOBS == [job for _, _, job in daily_drill.JOBS]
    for stamp in ("2026-12-28T07:25", "2026-12-28T16:44", "2027-01-01T10:00", "2026-12-29T01:00"):
        with pytest.raises(ValueError):
            archive.check_window(archive.DAYS[:1], datetime.fromisoformat(stamp))
    archive.check_window(archive.DAYS[:1], datetime.fromisoformat("2026-12-28T07:24"))
    archive.check_window(archive.DAYS[:2], datetime.fromisoformat("2026-12-28T16:45"))


def test_copy_only_complete_day(tmp_path, pair):
    source = tmp_path / "source"
    target = tmp_path / "target"
    source.mkdir()
    target.mkdir()
    daily_drill.smoke(source, Path(__file__).resolve().parents[1] / "docs/trading/examples/d18/kiri")
    days = archive.history(source)
    day = archive.DAYS[0]
    assert not any("portfolios" in k for k in days[day])
    for name in ("archive.json", "auction.started", "backup.sqlite"):
        bad = deepcopy(days)
        bad[day][name] = base64.b64encode(b"{}").decode()
        with pytest.raises((KeyError, ValueError)):
            archive.install(bad, target)
        assert not list(target.iterdir())
    (target / day).mkdir()
    archive.install(days, target)
    archive.install(days, target)
    assert archive.history(target) == days
    with pytest.raises(ValueError):
        archive.install({}, target)
    (target / day / "auction.started").unlink()
    with pytest.raises(ValueError):
        archive.history(target)


def test_reject_foreign_container():
    item = dict(Name="/sbw-daily", Mounts=[], Config={"Labels": {"sbw.drill": "0"}}, HostConfig={})
    with pytest.raises(ValueError):
        ctl.verify(item, "local", "daily")


def test_bad_observer_prevents_retiring_old_host(pair, monkeypatch):
    local, mac = pair
    def unavailable(host):
        raise ValueError("observer unavailable")
    monkeypatch.setattr(ctl, "observer", unavailable)
    with pytest.raises(ValueError, match="observer unavailable"):
        ctl.handover(local, mac)
    assert not local.roles and "daily" in mac.roles


def test_acknowledgment_requires_correct_fresh_pair(monkeypatch):
    monkeypatch.setattr(ctl.time, "time", lambda: 150)
    packet = dict(time=148, daily=144, executor=146, ok=True, safe=True)
    state = dict(host="mac", checked=148, last=packet, pending=None, connected=True, active=[])
    assert ctl.observing(state, "mac", 140)
    assert not ctl.observing(state, "local", 140)
    assert not ctl.observing(state, "mac", 145)
    for change in (dict(active=["link_stale"]), dict(checked=100), dict(pending="local"), dict(connected=False)):
        assert not ctl.observing({**state, **change}, "mac")
