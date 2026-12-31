"""Roll the frozen milestone-1 policy to the 2027 paper year, without modifying the research archive."""

import argparse
import hashlib
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts.attack_husky import r19_deep as deep
from scripts.attack_husky import r17_exit as sell
from scripts.attack_husky import r12_path as path
from scripts.attack_husky import r08_retention as retention
from scripts.attack_husky import r02_volume_model as volume
from scripts.attack_husky_daily import _exclusive_lock
from scripts.attack_husky_panel import KEY
from scripts.attack_husky_paper_book import MODEL_SHA, VERSION, check_models
from scripts.attack_husky_year_data import training_tail
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import file_sha256, read_frame
from src.utils import attack_husky_live as live
from src.utils.datahub_client import DataHubClient

YEAR = 2027
# Validated against the exchange calendar before fitting, and checked again at load time.
LAST_LABEL = "2026-12-31"
FIRST_SESSION = "2027-01-04"
LAST_SESSION = "2027-12-31"
CACHE = live.DEFAULT_CACHE_DIR
FAMILIES = ("volume", "deep", "retention", "path", "sell10")


def calendar(client):
    frame = client.query("trade_cal", exchange="SSE", start_date="20260101", end_date="20271231")
    frame = frame.set_index(pd.to_datetime(frame.trade_date)).sort_index()
    if not frame.index.equals(pd.date_range("2026-01-01", "2027-12-31")):
        raise ValueError("Incomplete rollover calendar")
    flags = pd.to_numeric(frame.is_open)
    if not flags.isin([0, 1]).all():
        raise ValueError("Invalid exchange calendar")
    days = frame.index[flags.eq(1)]
    prior, upcoming = days[days.year == YEAR - 1], days[days.year == YEAR]
    if (
        prior.empty
        or upcoming.empty
        or [prior[-1], upcoming[0], upcoming[-1]]
        != list(pd.to_datetime([LAST_LABEL, FIRST_SESSION, LAST_SESSION]))
    ):
        raise ValueError("Exchange calendar boundaries changed")
    return prior, upcoming


def model_paths(directory):
    return {key: directory / template.format(year=YEAR) for key, template in live.MODEL_SPECS.items()}


def metadata(directory, *, preview=False):
    manifest = json.loads((directory / "manifest.json").read_text())
    if (
        manifest["version"] != VERSION
        or manifest["year"] != YEAR
        or manifest["preview"] is not preview
        or manifest["first"] != FIRST_SESSION
        or manifest["last"] != LAST_SESSION
        or manifest["year_end"] != LAST_LABEL
        or manifest["through"] > LAST_LABEL
        or (not preview and manifest["through"] != LAST_LABEL)
        or manifest["lightgbm"] != lgb.__version__
        or manifest["seed"] != 42
        or set(manifest["training"]) != set(FAMILIES)
    ):
        raise ValueError("Unapproved model vintage")
    for key, stats in manifest["training"].items():
        if (
            stats["rows"] <= 0
            or stats["last_label"] != manifest["through"]
            or (key != "sell10" and stats["last_signal"] >= manifest["through"])
        ):
            raise ValueError("Incomplete annual training coverage")
    files = {k: file_sha256(f) for k, f in model_paths(directory).items()}
    if files != manifest["models"]:
        raise ValueError("Rolling model hash mismatch")
    return manifest


def active(root, day):
    year = pd.Timestamp(day).year
    if year == live.DEFAULT_MODEL_YEAR:
        return day < live.DEFAULT_MAX_BUY_DATE
    directory = root / "models" / str(year)
    if year != YEAR or not directory.exists():
        return False
    info = metadata(directory)
    return info["first"] <= day < info["last"]


def bundle_id(root, day):
    if pd.Timestamp(day).year == live.DEFAULT_MODEL_YEAR:
        return MODEL_SHA
    return file_sha256(root / "models" / str(YEAR) / "manifest.json")


def load_models(root, day, keys):
    year = pd.Timestamp(day).year
    if year == live.DEFAULT_MODEL_YEAR:
        return live.load_frozen_models(year=year, keys=keys)
    directory = root / "models" / str(year)
    if year != YEAR or not FIRST_SESSION <= day <= LAST_SESSION:
        raise ValueError("Missing model year")
    metadata(directory)
    paths = model_paths(directory)
    return {key: lgb.Booster(model_file=str(paths[key])) for key in keys}


def samples(family, tail, days, first):
    if family == "sell10":
        base = [sell.build_sell_dataset(y) for y in range(2021, YEAR)]
        prior = pd.concat(base).drop(columns="target_after15")
        prior = prior[prior.index.get_level_values("date") <= days[0]]
        sample = pd.concat([prior, tail], verify_integrity=True).sort_index()
        dated = sample.index.get_level_values("date")
        if dated.max() != days[-1] or not days[1:].isin(dated).all():
            raise ValueError("Unresolved sell labels")
        return sample
    history = [read_frame(CACHE / family / f"train{year}.duckdb") for year in range(YEAR - 5, YEAR)]
    if history[-1].end_date.max() != days[0] or history[-1].date.max() >= days[0]:
        raise ValueError(f"Invalid {family} cache boundary")
    tomorrow = tail.date.map(days.to_series().shift(-1))
    if not days[:-1].isin(tail.date).all() or not tail.end_date.eq(tomorrow).all():
        raise ValueError(f"Invalid {family} T+1 labels")
    sample = pd.concat([*history, tail], ignore_index=True)
    if (
        sample.duplicated(KEY).any()
        or not (sample.date.lt(sample.end_date) & sample.end_date.lt(pd.Timestamp(YEAR, 1, 1))).all()
    ):
        raise ValueError(f"Duplicate or unresolved {family} labels")
    if family == "volume":
        sample = sample[sample.date >= first - pd.DateOffset(years=5)]
    return sample


def fit_family(directory, family, sample, first):
    if family in ("retention", "path", "deep"):
        module = {"retention": retention, "path": path, "deep": deep}[family]
        module.fit_sample(YEAR, sample, directory / family)
    else:
        out = model_paths(directory)[family]
        out.parent.mkdir(parents=True, exist_ok=True)
        model = volume.fit(sample, first) if family == "volume" else sell.fit_sell10(sample)
        model.save_model(str(out))


def validate_models(directory, reference, *, files=None):
    files = model_paths(directory) if files is None else files
    for name, file in files.items():
        model = lgb.Booster(model_file=str(file))
        expected = reference[name]
        if model.feature_name() != expected.feature_name() or model.num_trees() != expected.num_trees():
            raise ValueError(f"Incompatible model {name}")
        scores = model.predict(np.zeros((1, model.num_feature())), num_threads=1)
        if not np.isfinite(scores).all():
            raise ValueError(f"Invalid prediction {name}")
    return {key: file_sha256(file) for key, file in files.items()}


def build(directory, root, days, next_days, cutoff, preview):
    if lgb.__version__ != "4.6.0":
        raise ValueError("Expected LightGBM 4.6.0")
    check_models()
    models = live.load_frozen_models()
    last = read_frame(CACHE / "volume/train2026.duckdb", columns=["end_date"]).end_date.max()
    dates = days[(days >= last) & (days <= cutoff)]
    if len(dates) < 2 or dates[-1] != cutoff or dates[0] != last:
        raise ValueError("Missing T+1 training period")
    tail = training_tail(root, dates, models)
    stats = {}
    for family in FAMILIES:
        sample = samples(family, tail[family], dates, next_days[0])
        signal = sample.date if family != "sell10" else sample.index.get_level_values("date")
        end = sample.end_date if family != "sell10" else signal
        digest = hashlib.sha256(pd.util.hash_pandas_object(sample, index=True).values.tobytes()).hexdigest()
        stats[family] = {
            "rows": len(sample),
            "start": str(signal.min().date()),
            "last_signal": str(signal.max().date()),
            "last_label": str(end.max().date()),
            "sha256": digest,
        }
        print(family, stats[family], flush=True)
        fit_family(directory, family, sample, next_days[0])
        del sample, signal, end
    manifest = {
        "version": VERSION,
        "year": YEAR,
        "preview": preview,
        "through": str(cutoff.date()),
        "training": stats,
        "first": str(next_days[0].date()),
        "last": str(next_days[-1].date()),
        "year_end": str(days[-1].date()),
        "models": validate_models(directory, models),
        "lightgbm": lgb.__version__,
        "seed": 42,
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    metadata(directory, preview=preview)


def train(root, client, through, *, preview=False):
    days, next_days = calendar(client)
    cutoff = pd.Timestamp(through)
    if pd.isna(cutoff) or (not preview and cutoff < days[-1]):
        raise ValueError("Waiting for final exchange session")
    if not preview:
        cutoff = days[-1]
    target = root / "models" / ("preview-" + str(cutoff.date()) if preview else str(YEAR))
    if target.exists():
        metadata(target, preview=preview)
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".training-") as tmp:
        staging = Path(tmp) / "bundle"
        staging.mkdir()
        build(staging, root, days, next_days, cutoff, preview)
        staging.rename(target)
    return target


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--preview-through", required=True, help="Isolated rehearsal through this session")
    args = parser.parse_args()
    with (
        _exclusive_lock(live.PAPER_STATE_DIR / ".lock"),
        closing(DataHubClient(token=resolve_tushare_token(dotenv_path=Path(".env")))) as client,
    ):
        print(train(live.PAPER_STATE_DIR, client, args.preview_through, preview=True))
