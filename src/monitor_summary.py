"""Public, credential-free monitoring contract. No imports from the execution stack."""
from datetime import datetime
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Annotated, Literal, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

Mode = Literal["normal", "sell_only", "paused", "emergency_stop"]
Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Count = Annotated[int, Field(ge=0)]


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True, hide_input_in_errors=True)


class InstanceSummary(_Record):
    instance_id: Name
    strategy_id: Name
    release: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
    mode: Mode
    ledger_day: str | None = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    positions: Count | None
    pending: Count | None


class RiskEvent(_Record):
    id: int = Field(gt=0)
    at: AwareDatetime
    kind: Literal["denied", "control", "control_rejected"]
    instance: Name | None
    rule: Name


class Summary(_Record):
    schema_version: Literal[1] = 1
    environment: Literal["sim", "live"]
    account_alias: Name
    collected_at: AwareDatetime
    mode: Mode
    revision: Count
    policy_version: Count | None
    authorization_window: Literal["missing", "future", "current", "expired"]
    unresolved: Count
    unknown: Count
    instances: list[InstanceSummary] = Field(min_length=1, max_length=64)
    events: list[RiskEvent] = Field(max_length=20)

    @model_validator(mode="after")
    def unique(self) -> Self:
        if len({i.instance_id for i in self.instances}) != len(self.instances):
            raise ValueError("duplicate instance")
        return self

    def is_stale(self, now: datetime, max_age_seconds: int) -> bool:
        if now.utcoffset() is None or max_age_seconds <= 0:
            raise ValueError("aware time and positive freshness limit required")
        return not 0 <= now.timestamp() - self.collected_at.timestamp() <= max_age_seconds


def parse_summary(payload: bytes, *, environment: str, account_alias: str) -> Summary:
    if len(payload) > 131072:
        raise ValueError("oversized summary")
    summary = Summary.model_validate_json(payload)
    if (summary.environment, summary.account_alias) != (environment, account_alias):
        raise ValueError("wrong monitoring identity")
    return summary


def read_summary(path: Path, *, environment: str, account_alias: str) -> Summary:
    if path.is_symlink() or not path.is_file():
        raise ValueError("summary unavailable")
    with path.open("rb") as stream:
        return parse_summary(stream.read(131073), environment=environment, account_alias=account_alias)


def store_summary(directory: Path, summary: Summary) -> None:
    """Serialize publishers and preserve the original collection time during transport."""
    import fcntl
    import os

    if not directory.is_absolute() or directory.resolve() != directory:
        raise ValueError("absolute local directory required")
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    target = directory / f"{summary.environment}.json"
    fd = os.open(directory, os.O_DIRECTORY | os.O_RDONLY | os.O_NOFOLLOW)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        if target.is_symlink():
            raise ValueError("invalid summary target")
        if target.exists():
            current = read_summary(target, environment=summary.environment, account_alias=summary.account_alias)
            if summary == current:
                return
            if summary.collected_at <= current.collected_at or summary.revision < current.revision:
                raise ValueError("monitoring state regression")
        # Avoid recursive temp-directory cleanup on virtualized directory mounts.
        # A private sibling keeps the same-filesystem atomic replacement guarantee.
        with NamedTemporaryFile(dir=directory, prefix=f".{target.name}.", delete=False) as staged:
            try:
                staged.write((summary.model_dump_json() + "\n").encode("utf-8"))
                staged.flush()
                os.fsync(staged.fileno())
                os.replace(staged.name, target)
            except BaseException:
                Path(staged.name).unlink(missing_ok=True)
                raise
    finally:
        os.close(fd)


class ShadowStatus(_Record):
    strategy: Literal['M1']
    mode: Literal['disabled', 'observe', 'shadow']
    stage: Literal['missing', 'ready', 'closed', 'calendar', 'running', 'stopped', 'missed',
                   'offline', 'worker', 'push', 'clock', 'input', 'done', 'disabled', 'observe',
                   'interrupted', 'memory', 'timeout', 'unverified']
    plans: Count = 0
    protected: Count = 0


class AutonomousSummary(_Record):
    host: Literal['acer']
    issued: AwareDatetime
    release: str = Field(pattern='^[0-9a-f]{64}$')
    session: int = Field(gt=0)
    phase: Literal['idle', 'running', 'stopped', 'shutdown', 'blocked']
    stopped: bool
    dispatch: Literal[False]
    account: Literal['ok', 'offline', 'idle']
    checked: AwareDatetime | None
    unknown: Count | None
    frozen: bool | None
    workers: list[ShadowStatus] = Field(min_length=1, max_length=1)
    watch: bool
    review: bool
    backup: bool
    source: Literal['published', 'local'] = 'published'
    preparation: Literal['waiting', 'running', 'seed', 'source', 'daily', 'auction', 'model',
                         'candidate', 'ready', 'matched', 'mismatch', 'closed', 'error'] = 'waiting'
    data_day: str | None = Field(default=None, pattern=r'^[0-9]{4}-[0-9]{2}-[0-9]{2}$')
    clock_ok: bool | None = None
    outbox: bool = False

    @model_validator(mode='after')
    def scope(self) -> Self:
        if [w.strategy for w in self.workers] != ['M1']:
            raise ValueError('unexpected strategy scope')
        ok = self.account == 'ok'
        if (ok != (self.unknown is not None) or ok != (self.frozen is not None)
                or ok != (self.checked is not None) or self.checked and self.checked > self.issued):
            raise ValueError('inconsistent account check')
        if self.stopped != (self.phase == 'stopped') and self.phase != 'shutdown':
            raise ValueError('inconsistent stop state')
        if any(w.protected > w.plans for w in self.workers):
            raise ValueError('invalid counts')
        return self


def autonomous_snapshot(raw: bytes, host: str, now: datetime, max_age: int = 60) -> AutonomousSummary:
    if len(raw) > 8192:
        raise ValueError('oversized node summary')
    item = AutonomousSummary.model_validate_json(raw)
    if item.host != host or not 0 <= (now - item.issued).total_seconds() <= max_age:
        raise ValueError('wrong or stale node summary')
    return item
