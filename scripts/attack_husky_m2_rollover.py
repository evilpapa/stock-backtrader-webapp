"""Fit the nine milestone-2 extensions for 2027 and bind them to the verified milestone-1 year."""

import argparse
import hashlib
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts import attack_husky_milestone_2 as m2
from scripts import attack_husky_rollover as base
from scripts.attack_husky import r33_universe as touch
from scripts.attack_husky import r36_jump as jump
from scripts.attack_husky import r37_margin as margin
from scripts.attack_husky import r38_clock as clocks
from scripts.attack_husky import r43_value as value
from scripts.attack_husky.m2_year_data import training_tail
from scripts.attack_husky_daily import _exclusive_lock
from scripts.attack_husky_panel import KEY
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import file_sha256, read_frame
from src.utils import attack_husky_live as live
from src.utils.datahub_client import DataHubClient

YEARS = range(base.YEAR - 5, base.YEAR)
FAMILIES = ("touch", "jump", "delta", "value")


def paths(directory):
    return {name: directory / f"{name}.txt" for name in m2.EXTRA}


def metadata(directory, shared):
    info = json.loads((directory / "manifest.json").read_text())
    if (
        info["version"] != m2.VERSION
        or info["year"] != base.YEAR
        or info["preview"] is not False
        or info["through"] != base.LAST_LABEL
        or info["first"] != base.FIRST_SESSION
        or info["last"] != base.LAST_SESSION
        or info["lightgbm"] != lgb.__version__
        or info["seed"] != 42
        or info["base_sha256"] != file_sha256(shared / "manifest.json")
        or info["source_sha256"] != m2.MODEL_SHA
        or set(info["training"]) != set(FAMILIES)
    ):
        raise ValueError("Unapproved milestone-2 vintage or shared model mismatch")
    for family, stats in info["training"].items():
        if (
            stats["rows"] <= 0
            or stats["last_label"] != base.LAST_LABEL
            or stats["last_signal"] != (base.LAST_LABEL if family == "jump" else "2026-12-30")
        ):
            raise ValueError("Incomplete milestone-2 training coverage")
    if info["models"] != {k: file_sha256(p) for k, p in paths(directory).items()}:
        raise ValueError("Milestone-2 model hash mismatch")
    return info


def annual_paths(root, shared_root, day):
    if not base.FIRST_SESSION <= day < base.LAST_SESSION:
        raise ValueError("Outside milestone-2 entry dates")
    shared = shared_root / "models" / str(base.YEAR)
    directory = root / "models" / str(base.YEAR)
    base.metadata(shared)
    metadata(directory, shared)
    return {**base.model_paths(shared), **paths(directory)}


def append_tail(prior, tail, days, family):
    """Check overlapping archived sessions before admitting new, fully matured observations."""
    budget = family in clocks.CLOCKS
    keys = KEY + (["budget"] if budget else [])
    same_day = family == "jump"
    last = prior.date.max()
    overlap = days[days <= last]
    if len(overlap) != (2 if same_day else 1):
        raise ValueError(f"Unexpected {family} archive boundary")

    def comparable(data):
        frame = data.loc[data.date.isin(overlap)].sort_values(keys).reset_index(drop=True)
        if not budget:
            return frame
        return pd.concat(
            [
                frame[keys + ["end_date", "limit", "qty", "reward"]],
                margin.explanatory(frame).drop(columns="budget"),
            ],
            axis=1,
        )

    pd.testing.assert_frame_equal(comparable(prior), comparable(tail), check_dtype=False, atol=1e-9, rtol=0)
    required = days if same_day else days[:-1]
    if not pd.DatetimeIndex(tail.date.unique()).sort_values().equals(required):
        raise ValueError(f"Incomplete {family} signal dates")
    if not same_day and not tail.end_date.eq(tail.date.map(days.to_series().shift(-1))).all():
        raise ValueError(f"Invalid {family} T+1 labels")
    if budget and (
        not tail.groupby("date").size().eq(6 * len(clocks.BUDGETS)).all()
        or set(tail.budget) != set(clocks.BUDGETS)
    ):
        raise ValueError("Incomplete fifth-seat budgets")
    if tail.duplicated(keys).any():
        raise ValueError(f"Duplicate {family} rows")
    return pd.concat([prior, tail[tail.date > last]], ignore_index=True)


def samples(days, reference):
    year = YEARS[-1]
    previous = read_frame(touch.DEST / f"train{year}.duckdb")
    dates = days[days >= previous.date.max()]
    if len(dates) < 3 or dates[1] != previous.end_date.max() or dates[-1] != pd.Timestamp(base.LAST_LABEL):
        raise ValueError("Invalid annual boundary")
    tail = training_tail(live.PAPER_STATE_DIR, dates, reference)
    current = append_tail(previous, tail["touch"], dates, "touch")
    yield (
        "touch",
        pd.concat(
            [read_frame(touch.DEST / f"train{y}.duckdb") for y in YEARS[:-1]] + [current], ignore_index=True
        ),
    )
    current = append_tail(jump.dataset(year, "57"), tail["jump"], dates, "jump")
    yield "jump", pd.concat([jump.dataset(y, "57") for y in YEARS[:-1]] + [current], ignore_index=True)

    seats = {}
    for clock in clocks.CLOCKS:
        archived = clocks.historical_labels(clock, year)
        seats[clock] = append_tail(archived, tail[clock], dates, clock)
    yield (
        "delta",
        pd.concat(
            [read_frame(margin.DEST / f"labels{y}.duckdb") for y in YEARS[:-1]] + [seats["57"]],
            ignore_index=True,
        ),
    )
    parts = []
    for y in YEARS:
        for clock in clocks.CLOCKS:
            if y < year:
                rows = read_frame(clocks.DEST / f"training{y}_{clock}.duckdb")
                parts.append(value.sample(rows, clock, y + 1))
            else:
                state = value.state(clock)
                extra = tail["state_" + clock]
                market = pd.concat([state, extra.loc[extra.index > state.index.max()]], verify_integrity=True)
                parts.append(value.sample(seats[clock], clock, y + 1, market=market))
    yield "value", pd.concat(parts, ignore_index=True)


def fit(directory, family, data):
    same_day = family == "jump"
    end = data.date if same_day else data.end_date
    keys = KEY + (["budget"] if family in ("delta", "value") else [])
    if family == "value":
        keys += ["sh57", "sz57"]
    if (
        not data.date.dt.year.isin(YEARS).all()
        or data.duplicated(keys).any()
        or not data.ts_code.str.endswith(live.HUSKY_SUFFIXES).all()
        or (not same_day and not data.date.lt(end).all())
        or end.max() != pd.Timestamp(base.LAST_LABEL)
    ):
        raise ValueError(f"Invalid {family} training sample")
    if family in ("touch", "jump"):
        (touch if family == "touch" else jump).fit_sample(data, directory)
    else:
        if family == "delta":
            new, old, x = margin.compare(data)
            target, weights = new.reward - old.reward, margin.day_weights(new)
        else:
            if not data.groupby("date").size().eq(6 * len(clocks.BUDGETS) * len(clocks.CLOCKS)).all():
                raise ValueError("Unbalanced value sample")
            x = data.drop(columns=[*KEY, "end_date", *value.FIELDS])
            target, weights = data.value, margin.day_weights(data)
        if not np.isfinite(target).all():
            raise ValueError(f"Invalid {family} target")
        model = margin.fit_regression(x, target, weights)
        model.save_model(str(paths(directory)[family]))
    return {
        "rows": len(data),
        "start": str(data.date.min().date()),
        "last_signal": str(data.date.max().date()),
        "last_label": str(end.max().date()),
        "sha256": hashlib.sha256(pd.util.hash_pandas_object(data, index=True).values.tobytes()).hexdigest(),
    }


def train(client):
    shared = live.PAPER_STATE_DIR / "models" / str(base.YEAR)
    base.metadata(shared)
    target = m2.ROOT / "models" / str(base.YEAR)
    if target.exists():
        metadata(target, shared)
        return target
    if lgb.__version__ != "4.6.0":
        raise ValueError("Expected LightGBM 4.6.0")
    days, _ = base.calendar(client)
    manifest = {
        "version": m2.VERSION,
        "year": base.YEAR,
        "preview": False,
        "through": base.LAST_LABEL,
        "first": base.FIRST_SESSION,
        "last": base.LAST_SESSION,
        "lightgbm": lgb.__version__,
        "seed": 42,
        "base_sha256": file_sha256(shared / "manifest.json"),
        "source_sha256": m2.MODEL_SHA,
        "training": {},
    }
    reference = m2.load_models(m2.START, tuple(live.MODEL_SPECS))
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".training-") as tmp:
        directory = Path(tmp) / "bundle"
        directory.mkdir()
        for family, data in samples(days, reference):
            stats = fit(directory, family, data)
            manifest["training"][family] = stats
            print(family, stats, flush=True)
            del data
        manifest["models"] = base.validate_models(directory, reference, files=paths(directory))
        (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
        metadata(directory, shared)
        directory.rename(target)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--year", required=True, choices=[base.YEAR], type=int)
    parser.parse_args()
    with (
        _exclusive_lock(m2.ROOT / ".lock"),
        closing(DataHubClient(token=resolve_tushare_token(dotenv_path=Path(".env")))) as client,
    ):
        print(train(client))
