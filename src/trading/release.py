"""Local, content-addressed simulation releases. Never copy or restore account state."""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import sys
import tomllib
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from src.datahub.duckdb_frames import file_sha256, read_frame
from src.trading.deployment import HUSKY, SMALL, Manifest, load_manifest
from src.trading.portfolio import PortfolioLedger
from src.trading.replay import read_targets
from src.trading.risk import SHANGHAI, Policy, RiskBook, bindings

# Normalized sqlite_master DDL for D13 + D14, including constraints and risk_history.
LEDGER_SCHEMA = "221cfa1e496d40b74d6ee4c9e144b7d54fc18c69b88f3e7127f5cca282af4d35"
Commit = Annotated[str, Field(pattern=r"^[a-f0-9]{40}$")]
Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")]


class _Metadata(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)


class Program(_Metadata):
    build: Label
    project_commit: Commit
    adapter_commit: Commit
    parser_commit: Commit
    ledger_schema: Digest
    risk_version: int = Field(gt=0)
    model_year: Literal[2026]
    variant: Literal["milestone-1"]


class Snapshot(_Metadata):
    source: Label
    version: Label
    trade_date: date
    signal_date: date
    cutoff: AwareDatetime
    available_at: AwareDatetime
    inputs_sha256: Digest


@dataclass(frozen=True)
class LocalInputs:
    program: Path
    data: Path | None
    signal_date: str | None


def _now():
    return datetime.now(SHANGHAI)


def _digest(files):
    return hashlib.sha256(json.dumps(files, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def inventory(source: Path) -> dict[str, str]:
    """Hash relative paths and bytes. Refuse aliases, credentials and mutable state."""
    if source.is_symlink() or not source.is_dir():
        raise ValueError("expected a standalone directory")
    files = {}
    for entry in source.rglob("*"):
        if (entry.is_symlink() or entry.name.startswith(".") or entry.name == "__pycache__"
                or entry.name in {"bindings.json", "sim.toml", "live.toml", "risk.toml", "schedule.toml"}
                or entry.suffix in {".sqlite", ".db", ".pem", ".key", ".pyc", ".log", ".wal"}):
            raise ValueError(f"unsafe package entry: {entry.name}")
        if entry.is_dir():
            continue
        if not entry.is_file() or entry.stat().st_nlink != 1:
            raise ValueError("regular, independent files required")
        files[entry.relative_to(source).as_posix()] = file_sha256(entry)
    if not files:
        raise ValueError("empty package")
    return files


def describe(source: Path) -> dict:
    files = inventory(source)
    result = dict(sha256=_digest(files), files=files)
    if "release.json" in files:
        # A program rollback may reuse today's snapshot only under this decision contract.
        inputs = {k: v for k, v in files.items() if k == "instances.toml" or k.startswith("models/")}
        result["inputs_sha256"] = _digest(inputs)
    return result


def _program(path, description, *, load_models=False):
    from src.utils.attack_husky_live import MODEL_SPECS, load_frozen_models, verify_frozen_models

    meta = Program.model_validate_json((path / "release.json").read_bytes())
    files = description["files"]
    required = {"instances.toml", "project/uv.lock", "project/pyproject.toml",
                "project/scripts/trading_schedule.py", "project/scripts/trading_instance.py",
                "project/scripts/small_cap_v5_daily.py", "project/scripts/attack_husky_daily.py",
                "project/src/trading/release.py", "project/src/trading/risk.py", "project/src/trading/portfolio.py",
                "bigqmt-adapter/pyproject.toml", "qmt-parser/python/pyproject.toml"}
    if required - files.keys() or any(not (path / k).stat().st_size for k in required):
        raise ValueError("incomplete program or dependency lock")
    if any(k not in ("instances.toml", "release.json") and not k.startswith(
            ("project/", "bigqmt-adapter/", "qmt-parser/python/", "models/")) for k in files):
        raise ValueError("unexpected program content")
    if load_models:
        # Validate the two sibling projects against both uv inputs before building an environment.
        project = tomllib.loads((path / "project/pyproject.toml").read_text())
        sources = project.get("tool", {}).get("uv", {}).get("sources", {})
        lock = tomllib.loads((path / "project/uv.lock").read_text())
        packages = {pkg["name"]: pkg["source"] for pkg in lock.get("package", [])}
        for name, relative in (("bigqmt-adapter", "bigqmt-adapter"), ("qmt-parser", "qmt-parser/python")):
            local = tomllib.loads((path / relative / "pyproject.toml").read_text())
            if (local.get("project", {}).get("name") != name
                    or sources.get(name, {}).get("path") != f"../{relative}"
                    or packages.get(name, {}).get("editable") != f"../{relative}"
                    or not any(k.startswith(relative + "/") and k.endswith(".py") for k in files)):
                raise ValueError("local dependency or lock mismatch")
    if meta.ledger_schema != LEDGER_SCHEMA:
        raise ValueError("unsupported ledger schema")
    frozen = {f"models/{s.format(year=meta.model_year)}" for s in MODEL_SPECS.values()}
    if frozen - files.keys() or any(not (path / k).stat().st_size for k in frozen):
        raise ValueError("incomplete frozen models")
    if load_models:
        load_frozen_models(path / "models", meta.model_year)
    else:
        verify_frozen_models(path / "models", meta.model_year)
    return meta, load_manifest(path / "instances.toml")


def _snapshot(path, description, now):
    from src.utils.attack_husky_live import MODEL_SPECS, STRATEGY_ID, VARIANT_NAME

    meta = Snapshot.model_validate_json((path / "snapshot.json").read_bytes())
    cutoff = meta.cutoff.astimezone(SHANGHAI)
    day, signal = meta.trade_date, meta.signal_date
    if (day.weekday() >= 5 or signal.weekday() >= 5 or not 1 <= (day - signal).days <= 7
            or cutoff.date() != signal or cutoff.time() < time(15)
            or not cutoff <= meta.available_at <= now or meta.available_at >= datetime.combine(day, time(9, 15), SHANGHAI)):
        raise ValueError("invalid snapshot cutoff or availability")
    tag = day.strftime("%Y%m%d")
    targets, pool = f"targets_{tag}.csv", f"premarket_{tag}"
    required = {"snapshot.json", targets, f"{pool}.duckdb", f"{pool}.json",
                f"raw/daily/{signal:%Y%m%d}.duckdb"}
    if required - description["files"].keys():
        raise ValueError("incomplete snapshot")
    for name in description["files"]:
        if name.startswith("raw/daily/") and re.fullmatch(r"raw/daily/[0-9]{8}\.duckdb", name):
            partition = datetime.strptime(Path(name).stem, "%Y%m%d").date()
            if partition > signal:
                raise ValueError("future daily partition")
            frame = read_frame(path / name)
            if (frame.empty or not {"ts_code", "trade_date", "close"} <= set(frame)
                    or frame.ts_code.duplicated().any()
                    or set(frame.trade_date.astype(str).str.replace("-", "")) != {partition.strftime("%Y%m%d")}):
                raise ValueError("wrong daily partition contents")
        elif name not in required:
            raise ValueError("unexpected snapshot file")
    frame = read_targets(path / targets)
    if ("strategy_id" not in frame or set(frame.strategy_id) != {SMALL}
            or set(frame.trade_date) != {str(day)} or set(frame.signal_date) != {str(signal)}):
        raise ValueError("target identity or date mismatch")
    header = json.loads((path / f"{pool}.json").read_bytes())
    candidates = read_frame(path / f"{pool}.duckdb")
    if (header.get("strategy_id") != STRATEGY_ID or header.get("variant") != VARIANT_NAME
            or header.get("snapshot_version") != 22 or header.get("models_verified") != len(MODEL_SPECS)
            or header.get("trade_date") != str(day) or header.get("signal_date") != str(signal)
            or header.get("candidate_count") != len(candidates)
            or not {"ts_code", "date"} <= set(candidates) or candidates.ts_code.duplicated().any()
            or any(str(d)[:10] != str(day) for d in candidates.date)):
        raise ValueError("premarket identity or date mismatch")
    prepared = datetime.fromisoformat(header["prepared_at"])
    if prepared.utcoffset() is None or not cutoff <= prepared <= meta.available_at:
        raise ValueError("premarket outside snapshot window")
    return meta


def _checked(path, expected):
    desc = describe(path)
    if desc["sha256"] != expected:
        raise ValueError("package checksum mismatch")
    return desc


def _home(ledger):
    if ledger.resolve() != ledger or not ledger.is_file():
        raise ValueError("registered account ledger required")
    home = ledger.parent / "publication"
    if home.is_symlink():
        raise ValueError("unexpected publication link")
    return home


@contextmanager
def _lock(home, *, write):
    fd = os.open(home, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
    try:
        fcntl.flock(fd, (fcntl.LOCK_EX if write else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        yield
    finally:
        os.close(fd)


def _location(home, kind, digest):
    if kind not in ("programs", "snapshots") or not re.fullmatch("[a-f0-9]{64}", digest):
        raise ValueError("invalid package address")
    directory = home / kind / digest
    if directory.resolve() != directory:
        raise ValueError("unexpected package link")
    return directory


def install(ledger: Path, source: Path, digest: str, kind: str):
    """Stage and verify independent bytes before exposing an immutable package."""
    home = _home(ledger)
    bindings(ledger)
    destination = _location(home, kind, digest)
    if home.is_relative_to(source.resolve()) or source.resolve().is_relative_to(ledger.parent):
        raise ValueError("keep imports separate from account state")
    _checked(source, digest)
    with TemporaryDirectory(dir=ledger.parent, prefix=".import-") as tmp:
        bundle = Path(tmp) / "bundle"
        shutil.copytree(source, bundle, symlinks=True)
        desc = _checked(bundle, digest)
        if kind == "programs":
            _program(bundle, desc, load_models=True)
        else:
            _snapshot(bundle, desc, _now())
        for name in desc["files"]:
            (bundle / name).chmod(0o400)
        home.mkdir(mode=0o700, exist_ok=True)
        with _lock(home, write=True):
            destination.parent.mkdir(mode=0o700, exist_ok=True)
            if destination.exists():
                _checked(destination / "bundle", digest)
            else:
                Path(tmp).rename(destination)
    return destination


def _pointer(home, name):
    kind = {"current": "programs", "daily": "snapshots"}[name]
    link = (home / name).readlink()
    target = _location(home, kind, link.name)
    if link != target.relative_to(home):
        raise ValueError("invalid local release pointer")
    return target


def _compatibility(ledger, program, manifest, *, require_risk=True):
    profile, items = bindings(ledger)
    account = profile.pop("account_id")
    if (profile != {"environment": "sim", **manifest.sim.model_dump()} or set(items) != {SMALL, HUSKY}
            or any(manifest.instance(item.instance_id) != item for item in items.values())):
        raise ValueError("program differs from registered deployment")
    with PortfolioLedger.query_snapshot(ledger) as book:
        db = book._db
        rows = db.execute("SELECT sql FROM sqlite_master WHERE sql IS NOT NULL ORDER BY type,name")
        ddl = "\n".join(" ".join(row[0].split()) for row in rows)
        if hashlib.sha256(ddl.encode()).hexdigest() != program.ledger_schema:
            raise ValueError("incompatible account schema")
        if {(w["account"], w["strategy"], w["initial_cash"]) for w in book.wallets()} != {
                (account, item.strategy_id, item.capital_yuan) for item in items.values()}:
            raise ValueError("incompatible wallets")
        state = RiskBook(book, account).state()
        if require_risk:
            policy = Policy.model_validate_json(json.dumps(state["policy"]))
            if policy.account_alias != manifest.sim.account_alias or policy.version != program.risk_version:
                raise ValueError("risk version mismatch")
        return dict(revision=state["revision"], mode=state["mode"], pending=len(book.account_unresolved(account)))


def _verify_program(directory, ledger, *, require_risk=True):
    path = directory / "bundle"
    desc = _checked(path, directory.name)
    program, manifest = _program(path, desc)
    status = _compatibility(ledger, program, manifest, require_risk=require_risk)
    return desc, manifest, dict(status, build=program.build, sha256=directory.name)


def _verify_data(directory, program, now):
    path = directory / "bundle"
    data = _snapshot(path, _checked(path, directory.name), now)
    if data.inputs_sha256 != program["inputs_sha256"]:
        raise ValueError("snapshot model or deployment mismatch")
    return data


def select(ledger: Path, action: str, digest: str, *, manifest: Manifest | None = None):
    """Change one pointer only. Program switches never rewrite data, grants, or the ledger."""
    home = _home(ledger)
    if action not in ("activate", "rollback", "publish"):
        raise ValueError("invalid selection")
    with _lock(home, write=True):
        now = _now()
        if now.weekday() < 5 and time(8, 20) <= now.time() < time(16, 20):
            raise ValueError("inside protected trading window")
        current = home / "current"
        if action == "rollback" and not current.is_symlink():
            raise ValueError("no active program")
        if action == "publish":
            name = "daily"
            target = _location(home, "snapshots", digest)
            program, expected, status = _verify_program(_pointer(home, "current"), ledger)
            data = _verify_data(target, program, now)
            if data.trade_date < now.date():
                raise ValueError("expired snapshot")
            if (home / name).is_symlink():
                previous = _pointer(home, name)
                old = _snapshot(previous / "bundle", _checked(previous / "bundle", previous.name), now)
                if data.trade_date < old.trade_date or data.available_at < old.available_at:
                    raise ValueError("cannot regress snapshot")
            status.update(snapshot=digest, trade_date=str(data.trade_date))
        else:
            name = "current"
            target = _location(home, "programs", digest)
            program, expected, status = _verify_program(target, ledger)
            env = target / ".venv"
            if env.is_symlink() or not os.access(env / "bin/python", os.X_OK):
                raise ValueError("missing local release interpreter")
            if not re.search(r"(?m)^version(?:_info)? = 3\.12(?:\.\d+)?$", (env / "pyvenv.cfg").read_text()):
                raise ValueError("expected Python 3.12 release environment")
            if action == "rollback" and (home / "daily").is_symlink():
                _verify_data(_pointer(home, "daily"), program, now)
        if manifest is not None and manifest != expected:
            raise ValueError("deployment manifest mismatch")
        finished = _now()
        if finished.date() != now.date() or (now.weekday() < 5 and time(8, 20) <= finished.time() < time(16, 20)):
            raise ValueError("protected trading window reached during verification")
        with TemporaryDirectory(dir=home) as tmp:
            link = Path(tmp) / name
            link.symlink_to(target.relative_to(home))
            link.replace(home / name)
        return status


@contextmanager
def published_inputs(ledger: Path, manifest: Manifest, stage: str, now: datetime):
    home = _home(ledger)
    required = os.environ.get("QUANT_RELEASE_HOME")
    if required is not None and required != str(home):
        raise ValueError("wrong release home")
    if not home.exists() and required is None:
        yield None
        return
    with _lock(home, write=False):
        directory = _pointer(home, "current")
        path = directory / "bundle"
        if (Path(__file__).resolve().parents[2] != path / "project"
                or Path(sys.prefix).resolve() != directory / ".venv" or sys.version_info[:2] != (3, 12)):
            raise ValueError("wrong running program or environment")
        needs_data = stage not in {"cleanup", "reconcile"}
        program, expected, _ = _verify_program(directory, ledger, require_risk=needs_data)
        if expected != manifest:
            raise ValueError("deployment manifest mismatch")
        inputs = LocalInputs(path, None, None)
        if stage != "cleanup":
            try:
                snapshot = _pointer(home, "daily")
                data = _verify_data(snapshot, program, now)
                if data.trade_date != now.date():
                    raise ValueError("snapshot is not for today")
                inputs = LocalInputs(path, snapshot / "bundle", str(data.signal_date))
            except (OSError, ValueError) as exc:
                if stage != "reconcile":
                    raise
                print(f"snapshot unavailable, reconcile without lot pruning: {exc}", file=sys.stderr)
        yield inputs
