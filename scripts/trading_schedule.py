"""Render user units offline or dispatch a single time-bounded simulation stage."""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import re
import socket
import subprocess
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from string import Template
from typing import Literal

from pydantic import BaseModel, ConfigDict

from scripts.trading_instance import check_scheduled_wallet, load_private, run_stage
from src.datahub import DataRequest, create_service
from src.datahub.config import DataHubConfig, resolve_tushare_token
from src.trading.deployment import HUSKY, ORDER_STAGES, SMALL, instance_profile, load_manifest
from src.trading.market import SHANGHAI
from src.utils.logs import service_log_session

PROJECT = Path(__file__).resolve().parents[1]
TEMPLATES = PROJECT / "deploy/trading/systemd"
PREFIX = {SMALL: "small-cap-v5", HUSKY: "attack-husky"}


class Host(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)
    enabled: bool = False
    enable_orders: bool = False
    role: Literal["sim"]
    hostname: str
    timezone: Literal["Asia/Shanghai"]
    valid_from: date
    valid_until: date
    root: str


@dataclass(frozen=True)
class Job:
    strategy: str
    stage: str
    starts: tuple[str, ...]
    grace_seconds: int
    timeout_minutes: int

    @property
    def name(self):
        return f"{PREFIX[self.strategy]}-{self.stage}"

    @property
    def orders(self):
        return self.stage in ORDER_STAGES[self.strategy]

    def window(self, now: datetime) -> datetime:
        for start in self.starts:
            scheduled = datetime.combine(now.date(), time.fromisoformat(start), SHANGHAI)
            if scheduled <= now < scheduled + timedelta(seconds=self.grace_seconds):
                return scheduled
        raise ValueError("outside scheduled start window, no catch-up")


# Keep the two intraday resume slots and both reconciliation rounds distinct.
JOBS = {job.name: job for job in (
    Job(SMALL, "prepare", ("08:30:00",), 900, 20),
    Job(SMALL, "execute", ("09:31:00",), 60, 15),
    Job(SMALL, "resume", ("10:00:00", "13:30:00"), 60, 10),
    Job(SMALL, "cleanup", ("14:50:00",), 60, 5),
    Job(SMALL, "reconcile", ("15:10:00", "16:00:00"), 900, 5),
    Job(HUSKY, "prepare", ("08:35:00",), 900, 20),
    Job(HUSKY, "auction", ("09:19:30",), 30, 15),
    Job(HUSKY, "sell", ("09:30:30",), 60, 340),
    Job(HUSKY, "cleanup", ("14:53:00",), 60, 5),
    Job(HUSKY, "reconcile", ("15:15:00", "16:05:00"), 900, 5),
)}
LEGACY = tuple(f"{name}.{kind}" for name in JOBS for kind in ("service", "timer"))


def render(output: Path, *, release_home: Path | None = None) -> None:
    """Generate templates only. Never edit a manager's units or wants links."""
    project = PROJECT
    interpreter = PROJECT / ".venv/bin/python"
    environment = ""
    if release_home is not None:
        if not release_home.is_absolute() or release_home.resolve() != release_home:
            raise ValueError("release home must be an absolute local path")
        project = release_home / "current/bundle/project"
        interpreter = release_home / "current/.venv/bin/python"
        environment = f"Environment=QUANT_RELEASE_HOME={release_home}\nEnvironment=PYTHONDONTWRITEBYTECODE=1\n"
    if not re.fullmatch(r"[/a-zA-Z0-9._+-]+", str(project)):
        raise ValueError("unsupported characters in systemd project path")
    templates = {kind: Template((TEMPLATES / f"stage@.{kind}.in").read_text()) for kind in ("service", "timer")}
    output.mkdir(mode=0o700)
    for name, job in JOBS.items():
        calendar = []
        for start in job.starts:
            # Existing Small Cap end-of-day refresh runs daily, with an exchange calendar gate.
            days = "" if job.strategy == SMALL and start == "16:00:00" else "Mon..Fri "
            calendar.append(f"OnCalendar={days}*-*-* {start} Asia/Shanghai")
        for kind, template in templates.items():
            unit = template.substitute(project=project, interpreter=interpreter, environment=environment,
                                       job=name, timeout=job.timeout_minutes,
                                       permission=" --enable-orders" if job.orders else "",
                                       calendar="\n".join(calendar))
            (output / f"{name}@.{kind}").write_text(unit)


def require_legacy_masked() -> None:
    """A loaded but disabled timer can still be running. Inspect both states for every unit."""
    result = subprocess.run(
        ["/usr/bin/systemctl", "--user", "show", "--no-pager", "--all",
         "--property=Id,LoadState,ActiveState,UnitFileState", *LEGACY],
        capture_output=True, text=True, check=True, timeout=5,
    )
    seen = set()
    for block in result.stdout.strip().split("\n\n"):
        fields = dict(line.split("=", 1) for line in block.splitlines())
        unit = fields.get("Id")
        if (unit not in LEGACY or unit in seen or fields.get("LoadState") != "masked"
                or fields.get("UnitFileState") != "masked" or fields.get("ActiveState") != "inactive"):
            raise ValueError("legacy service or timer not persistently masked and inactive")
        seen.add(unit)
    if seen != set(LEGACY):
        raise ValueError("incomplete legacy unit status")


def exchange_open(day: date) -> bool:
    token = resolve_tushare_token(dotenv_path=PROJECT / ".env")
    if not token:
        raise ValueError("missing exchange calendar credentials")
    # Never consult an implicit QMT endpoint if the exchange calendar is unavailable.
    config = DataHubConfig(providers={"tushare": {"enabled": True}}, cache={"enabled": False})
    with closing(create_service(config, tushare_token=token, tushare_timeout=5)) as service:
        frame = service.get_trade_calendar(DataRequest(exchange="SSE", start=day, end=day), use_cache=False)
    if frame is None or len(frame) != 1 or "trade_date" not in frame:
        raise ValueError("missing or ambiguous exchange calendar")
    row = frame.iloc[0]
    if (str(row.get("exchange")) != "SSE" or str(row.get("source")) != "tushare"
            or not isinstance(row["trade_date"], datetime) or row["trade_date"].date() != day
            or str(row.get("is_open")) not in ("0", "1")):
        raise ValueError("unexpected exchange calendar response")
    return str(row["is_open"]) == "1"


def _now():
    return datetime.now(SHANGHAI)


def _legacy_lock(stack, strategy):
    # Masking stops the timers. Reuse the old CLI lock too, including manually started jobs.
    path = PROJECT / "data/trading" / strategy / ".lock"
    if path.resolve() != path:
        raise ValueError("legacy lock cannot be a symlink")
    if path.exists():
        if not path.is_file():
            raise ValueError("invalid legacy lock")
        stream = stack.enter_context(path.open("rb"))
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)


def dispatch(config: Path, job: Job, instance: str, *, enable_orders: bool = False) -> int:
    host = Host.model_validate(load_private(config))
    now = _now()
    if not host.enabled or host.hostname != socket.gethostname():
        raise ValueError("scheduler disabled or wrong host")
    if os.environ.get("TZ") != host.timezone or now.tzinfo != SHANGHAI:
        raise ValueError("scheduler requires Asia/Shanghai")
    if not host.valid_from <= now.date() <= host.valid_until:
        raise ValueError("schedule authorization outside validity period")
    if enable_orders != job.orders or (job.orders and not host.enable_orders):
        raise ValueError("stage order permission mismatch")
    root = Path(host.root)
    if not root.is_absolute() or root.resolve() != root or root == Path("/"):
        raise ValueError("invalid schedule data root")
    manifest = load_manifest(config.with_name("instances.toml"))
    item = manifest.instance(instance)
    if item.role != "stable" or item.mode != "auto" or item.strategy_id != job.strategy:
        raise ValueError("job requires its stable automatic simulation instance")
    private = load_private(config.with_name("sim.toml"))
    profile = instance_profile(manifest, instance, private)
    layout = manifest.layout(root, instance)
    scheduled = job.window(now)

    def guard():
        if job.window(_now()) != scheduled:
            raise ValueError("scheduled slot changed")

    if now.weekday() >= 5:
        print(json.dumps({"instance": instance, "job": job.name, "status": "weekend"}))
        return 0
    require_legacy_masked()
    with ExitStack() as stack:
        _legacy_lock(stack, job.strategy)
        log_dir = layout.state / "logs"
        log_file = log_dir / f"{now.date()}.log"
        if any(p.resolve() != p for p in (layout.ledger, log_file, layout.state / ".lock")):
            raise ValueError("unexpected scheduled path link")
        check_scheduled_wallet(layout, item, profile, now.date().isoformat())
        if not exchange_open(now.date()):
            print(json.dumps({"instance": instance, "job": job.name, "status": "exchange_closed"}))
            return 0
        guard()
        logger_name = "small_cap" if item.strategy_id == SMALL else "attack_husky"
        log = stack.enter_context(service_log_session(log_dir, logger_name, job.stage, now=now))
        log.info("实例 %s 版本 %s 计划时间 %s", instance, item.release, scheduled.isoformat())
        try:
            result = run_stage(manifest, instance, private, root, job.stage,
                               enable_orders=enable_orders, start_guard=guard)
        except (Exception, SystemExit) as exc:
            log.error("实例 %s 阶段失败 %s", instance, type(exc).__name__)
            raise
        log.info("实例 %s 阶段退出码 %d", instance, result)
        return result


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    commands = parser.add_subparsers(dest="command", required=True)
    generate = commands.add_parser("render", allow_abbrev=False)
    generate.add_argument("--output", required=True, type=Path)
    generate.add_argument("--release-home", type=Path)
    run = commands.add_parser("run", allow_abbrev=False)
    run.add_argument("job", choices=sorted(JOBS))
    run.add_argument("--instance", required=True)
    run.add_argument("--config", type=Path, required=True)
    run.add_argument("--enable-orders", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "render":
        render(args.output, release_home=args.release_home)
        return 0
    return dispatch(args.config, JOBS[args.job], args.instance, enable_orders=args.enable_orders)


if __name__ == "__main__":
    raise SystemExit(main())
