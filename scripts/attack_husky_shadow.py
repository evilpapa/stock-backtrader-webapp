"""2027 V2_vol50 shadow / dual-track paper account.

Strictly read-only toward broker and milestone-1:
- Shares the exact same verified 2027 base 17-model bundle and frozen 09:24:57 auction inputs as milestone-1.
- Adds only 1 yearly rolling LightGBM binary model (`hit.txt`, 97 PATH_FEATURES) predicting closing
  limit-up probability (`close >= ceiling`), trained strictly on 2022–2026 (`date < 2027-01-01`).
- Keeps milestone-1 picks, order, deep replacement, and +1.5% / +2.0% limits unchanged; tilts only
  inverse-volatility weights by `1 + 0.50 * signal` (deep replacements stay neutral at 1.0, capped at 0.34).
- Runs an isolated 1,000,000 CNY paper ledger starting 2027-01-04 and maintains paired daily excess
  attribution (`paired_nav_log.csv`, `paired_summary.json`) toward the 60-day contiguous review gate.
- Never accepts order-submission flags or touches any QMT account or shared SQLite broker ledger.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections.abc import Iterable
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

import lightgbm as lgb
import numpy as np
import pandas as pd

from scripts import attack_husky_rollover as rollover
from scripts.attack_husky import r02_volume as volume_mod
from scripts.attack_husky import r02_volume_model as volume_model
from scripts.attack_husky import r08_retention as retention
from scripts.attack_husky import r12_path as path_mod
from scripts.attack_husky.r02_volume_data import quote_panel
from scripts.attack_husky.r17_exit import block_bootstrap_diff
from scripts.attack_husky.r23_batch import RATE
from scripts.attack_husky_daily import ENTRY_MODEL_KEYS, _append_daily_nav_log, _exclusive_lock
from scripts.attack_husky_execution import Lot, PortfolioState, order_size
from scripts.attack_husky_milestone_1 import select_orders
from scripts.attack_husky_panel import KEY, daily_signals, execution
from scripts.attack_husky_paper_book import CAPITAL, close_day
from scripts.attack_husky_year_data import MINUTES_ROOT, market_history, matching
from src.atomic_file import atomic_file, atomic_file_batch
from src.datahub.auction_tick_repository import AuctionTickRepository
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import file_sha256, frame_exists, read_frame
from src.datahub.intraday_windows import execution_windows
from src.utils import attack_husky_live as live
from src.utils.datahub_client import DataHubClient
from src.utils.logs import get_service_logger
from src.utils.small_cap_live import resolve_exchange_trade_dates

VERSION = live.SHADOW_V2_VOL50_VERSION
STRATEGY_ID = live.SHADOW_V2_VOL50_STRATEGY_ID
ROOT = live.SHADOW_V2_VOL50_STATE_DIR
BASE_ROOT = live.PAPER_STATE_DIR
TILT = live.SHADOW_V2_VOL50_TILT
YEAR = rollover.YEAR
TRAIN_START_YEAR = YEAR - 5
EXPECTED_TRAIN_YEARS = list(range(TRAIN_START_YEAR, YEAR))
FIRST_SESSION = rollover.FIRST_SESSION
LAST_SESSION = rollover.LAST_SESSION
LAST_LABEL = rollover.LAST_LABEL
REVIEW_MIN_DAYS = 60
BOOTSTRAP_MIN_DAYS = 10
MAX_EARLY_MD_TIME = 92454000
MAX_AUCTION_MD_TIME = 92457000
VALID_FREEZE_SOURCES = frozenset({"paper", "daily"})
HOOK_LOCK_WAIT_SECONDS = 2.0
CACHE = live.DEFAULT_CACHE_DIR
FEATURES = list(live.PATH_FEATURES)

HIT_LGB_PARAMS: dict[str, Any] = {
    "objective": "binary",
    "learning_rate": 0.05,
    "num_leaves": 15,
    "min_data_in_leaf": 300,
    "feature_fraction": 0.85,
    "lambda_l2": 5.0,
    "seed": 42,
    "deterministic": True,
    "force_col_wise": True,
    "num_threads": 3,
    "verbosity": -1,
}
HIT_BOOST_ROUNDS = 120
_LOGGER = get_service_logger("attack_husky")


def _features_sha256() -> str:
    return hashlib.sha256(",".join(FEATURES).encode("utf-8")).hexdigest()


def _frame_sha256(frame: pd.DataFrame) -> str:
    if frame.empty:
        return hashlib.sha256(b"empty").hexdigest()
    ordered = frame.reindex(sorted(frame.columns), axis=1).reset_index(drop=True)
    return hashlib.sha256(pd.util.hash_pandas_object(ordered, index=True).values.tobytes()).hexdigest()


def hit_model_path(directory: Path) -> Path:
    return Path(directory) / live.HIT_MODEL_SPEC.format(year=YEAR)


def hit_metadata(directory: Path, *, preview: bool = False) -> dict[str, Any]:
    """Verify the 2027 V2_vol50 hit model bundle manifest, coverage, and SHA-256."""
    manifest = json.loads((Path(directory) / "manifest.json").read_text(encoding="utf-8"))
    if (
        manifest.get("version") != VERSION
        or manifest.get("base_version") != rollover.VERSION
        or manifest.get("year") != YEAR
        or not np.isclose(float(manifest.get("tilt", -1.0)), TILT, atol=1e-12, rtol=0)
        or manifest.get("preview") is not preview
        or manifest.get("first") != FIRST_SESSION
        or manifest.get("last") != LAST_SESSION
        or manifest.get("year_end") != LAST_LABEL
        or manifest.get("through", "") > LAST_LABEL
        or (not preview and manifest.get("through") != LAST_LABEL)
        or manifest.get("lightgbm") != lgb.__version__
        or manifest.get("seed") != 42
        or manifest.get("num_boost_round") != HIT_BOOST_ROUNDS
        or manifest.get("features_sha256") != _features_sha256()
        or set(manifest.get("training", {})) != {"hit"}
    ):
        raise ValueError("Unapproved V2_vol50 hit model vintage")
    stats = manifest["training"]["hit"]
    start_str = str(stats.get("start", ""))
    years = stats.get("years")
    if (
        stats.get("rows", 0) <= 0
        or years != EXPECTED_TRAIN_YEARS
        or not start_str
        or start_str < f"{TRAIN_START_YEAR}-01-01"
        or start_str[:4] != str(TRAIN_START_YEAR)
        or stats.get("last_signal") != manifest["through"]
        or stats.get("last_label") != manifest["through"]
        or stats.get("last_label", "") >= FIRST_SESSION
    ):
        raise ValueError("Incomplete or leaked hit model training coverage")
    expected_sha = manifest.get("models", {}).get("hit")
    actual_sha = file_sha256(hit_model_path(directory))
    if not expected_sha or actual_sha != expected_sha:
        raise ValueError("V2_vol50 hit model hash mismatch")
    return manifest


def hit_active(shadow_root: Path, day: str) -> bool:
    year = pd.Timestamp(day).year
    directory = Path(shadow_root) / "models" / str(year)
    if year != YEAR or not directory.exists():
        return False
    info = hit_metadata(directory)
    return info["first"] <= day < info["last"]


def bundles_ready(base_root: Path, shadow_root: Path, day: str) -> bool:
    """True when both milestone-1 and hit 2027 bundles exist and pass integrity checks for `day`."""
    year = pd.Timestamp(day).year
    if year != YEAR or not FIRST_SESSION <= day <= LAST_SESSION:
        return False
    base_dir = Path(base_root) / "models" / str(YEAR)
    hit_dir = Path(shadow_root) / "models" / str(YEAR)
    if not base_dir.is_dir() or not hit_dir.is_dir():
        return False
    rollover.metadata(base_dir)
    hit_metadata(hit_dir)
    return True


def shadow_active(base_root: Path, shadow_root: Path, day: str) -> bool:
    """True only during 2027 buy sessions when both milestone-1 and hit 2027 bundles are verified."""
    return rollover.active(Path(base_root), day) and hit_active(Path(shadow_root), day)


def hit_bundle_id(shadow_root: Path, day: str) -> str:
    year = pd.Timestamp(day).year
    if year != YEAR or not FIRST_SESSION <= day <= LAST_SESSION:
        raise ValueError("V2_vol50 shadow only serves the 2027 session")
    directory = Path(shadow_root) / "models" / str(YEAR)
    hit_metadata(directory)
    return file_sha256(directory / "manifest.json")


def load_hit_model(shadow_root: Path, day: str) -> lgb.Booster:
    year = pd.Timestamp(day).year
    if year != YEAR or not FIRST_SESSION <= day <= LAST_SESSION:
        raise ValueError("Missing V2_vol50 hit model year")
    directory = Path(shadow_root) / "models" / str(year)
    hit_metadata(directory)
    model = lgb.Booster(model_file=str(hit_model_path(directory)))
    if model.feature_name() != FEATURES:
        raise ValueError("V2_vol50 hit model feature contract mismatch")
    return model


def _history_hit_frame(year: int) -> pd.DataFrame:
    """Build causal hit training rows for one archived research year (2022..2026)."""
    p57, _, _ = volume_mod.load_period(year, 57)
    p54, _, _ = volume_mod.load_period(year, 54)
    c57 = volume_model.candidates(p57)
    c54 = volume_model.candidates(p54)
    meta = c57[KEY + ["old_pool", "price", "gap", "close", "ceiling"]].merge(
        c54[KEY], on=KEY, how="inner", validate="one_to_one"
    )
    valid = (
        meta["old_pool"].astype(bool)
        & meta["price"].ge(2.0)
        & meta["gap"].ge(path_mod.DEEP)
        & meta["close"].gt(0)
        & meta["ceiling"].gt(0)
    )
    meta = meta.loc[valid, KEY + ["close", "ceiling"]].copy()
    meta["hit"] = (meta["close"] >= meta["ceiling"]).astype(int)
    feats = read_frame(CACHE / "path" / f"train{year}.duckdb", columns=KEY + FEATURES)
    frame = meta[KEY + ["hit"]].merge(feats, on=KEY, how="inner", validate="one_to_one")
    if len(frame) != len(meta):
        raise ValueError(f"Hit training feature mismatch for {year}: {len(frame)} != {len(meta)}")
    return frame


def _tail_hit_frame(base_root: Path, dates: pd.DatetimeIndex) -> pd.DataFrame:
    """Build causal hit training rows from local post-archive partitions through cutoff."""
    year = int(dates[-1].year)
    history, index, ticks = market_history(Path(base_root), year, dates[-1], lookback=len(dates) + 30)
    if not index.loc[dates[0] :].index.equals(dates):
        raise ValueError("Hit training index disagrees with exchange calendar")
    if not ticks.last57.groupby(level="date").count().reindex(dates).gt(0).all():
        raise ValueError("Missing auction session for hit tail")
    minute = execution_windows(MINUTES_ROOT, year).set_index(KEY, verify_integrity=True)
    if not minute.bars.groupby(level="date").max().reindex(dates).eq(201).all():
        raise ValueError("Incomplete minute archive for hit tail")
    sales = execution(history, minute, ticks, year)
    signals = daily_signals(history, index, year, volume_study=True).loc[dates[0] : dates[-1]]

    def panel(cutoff: int) -> pd.DataFrame:
        df = quote_panel(signals, ticks, sales, cutoff).reset_index().replace([np.inf, -np.inf], np.nan)
        return volume_mod.eligible_panel(df.sort_values(KEY).reset_index(drop=True))

    p57 = panel(57)
    p54 = panel(54)
    c57 = volume_model.candidates(p57)
    c54 = volume_model.candidates(p54)
    traj = retention.trajectory(c57.copy(), p54)
    paths = pd.concat(
        [path_mod.extract((day, tuple(group.ts_code))) for day, group in c57.groupby("date")],
        ignore_index=True,
    )
    full = path_mod.join_path(traj, paths)
    if not full.ticks.groupby(full.date).count().reindex(dates).gt(0).all():
        raise ValueError("Missing auction paths for hit tail")

    joined = full.merge(c54[KEY], on=KEY, how="inner", validate="one_to_one")
    valid = (
        joined["old_pool"].astype(bool)
        & joined["price"].ge(2.0)
        & joined["gap"].ge(path_mod.DEEP)
        & joined["close"].gt(0)
        & joined["ceiling"].gt(0)
    )
    filtered = joined.loc[valid].copy()
    filtered["hit"] = (filtered["close"] >= filtered["ceiling"]).astype(int)
    return filtered[KEY + ["hit"] + FEATURES].reset_index(drop=True)


def hit_samples(base_root: Path, days: pd.DatetimeIndex, cutoff: pd.Timestamp) -> pd.DataFrame:
    """Assemble strictly causal 5-year (2022–2026) hit training samples up to `cutoff`."""
    archived_last_year = _history_hit_frame(YEAR - 1)
    archive_last = archived_last_year["date"].max()
    prior_years = [_history_hit_frame(y) for y in range(TRAIN_START_YEAR, YEAR - 1)]

    if cutoff <= archive_last:
        current_year_part = archived_last_year.loc[archived_last_year["date"].le(cutoff)].copy()
        parts = [*prior_years, current_year_part]
    else:
        tail_dates = days[(days > archive_last) & (days <= cutoff)]
        if tail_dates.empty or tail_dates[-1] != cutoff:
            raise ValueError("Missing post-archive dates for hit training")
        tail = _tail_hit_frame(Path(base_root), tail_dates)
        parts = [*prior_years, archived_last_year, tail]

    sample = pd.concat(parts, ignore_index=True).sort_values(KEY).reset_index(drop=True)
    if sample.duplicated(KEY).any():
        raise ValueError("Duplicate keys in hit training sample")
    present_years = sorted(int(y) for y in sample["date"].dt.year.unique())
    if present_years != EXPECTED_TRAIN_YEARS:
        raise ValueError(f"Incomplete hit training years: {present_years} != {EXPECTED_TRAIN_YEARS}")
    if (
        sample["date"].min() < pd.Timestamp(TRAIN_START_YEAR, 1, 1)
        or sample["date"].max() != cutoff
        or not sample["date"].lt(pd.Timestamp(YEAR, 1, 1)).all()
    ):
        raise ValueError("Invalid or leaked date boundary in hit training sample")
    if not sample["hit"].isin([0, 1]).all():
        raise ValueError("Invalid binary hit label")
    return sample


def validate_hit_model(file_path: Path) -> str:
    model = lgb.Booster(model_file=str(file_path))
    if model.feature_name() != FEATURES or model.num_trees() != HIT_BOOST_ROUNDS:
        raise ValueError("Incompatible V2_vol50 hit model contract")
    score = model.predict(np.zeros((1, len(FEATURES))), num_threads=1)
    if not np.isfinite(score).all() or not np.all((score >= 0.0) & (score <= 1.0)):
        raise ValueError("Invalid V2_vol50 hit model prediction")
    return file_sha256(file_path)


def build_hit(
    directory: Path,
    base_root: Path,
    days: pd.DatetimeIndex,
    next_days: pd.DatetimeIndex,
    cutoff: pd.Timestamp,
    preview: bool,
) -> None:
    if lgb.__version__ != "4.6.0":
        raise ValueError("Expected LightGBM 4.6.0")
    sample = hit_samples(base_root, days, cutoff)
    digest = hashlib.sha256(pd.util.hash_pandas_object(sample, index=True).values.tobytes()).hexdigest()
    dataset = lgb.Dataset(sample[FEATURES], label=sample["hit"])
    model = lgb.train(HIT_LGB_PARAMS, dataset, num_boost_round=HIT_BOOST_ROUNDS)
    out = hit_model_path(directory)
    out.parent.mkdir(parents=True, exist_ok=True)
    model.save_model(str(out))
    model_sha = validate_hit_model(out)
    manifest = {
        "version": VERSION,
        "base_version": rollover.VERSION,
        "year": YEAR,
        "tilt": TILT,
        "preview": preview,
        "through": str(cutoff.date()),
        "first": str(next_days[0].date()),
        "last": str(next_days[-1].date()),
        "year_end": str(days[-1].date()),
        "features_sha256": _features_sha256(),
        "training": {
            "hit": {
                "rows": int(len(sample)),
                "years": sorted(int(y) for y in sample["date"].dt.year.unique()),
                "hit_rate": float(sample["hit"].mean()),
                "start": str(sample["date"].min().date()),
                "last_signal": str(sample["date"].max().date()),
                "last_label": str(sample["date"].max().date()),
                "sha256": digest,
            }
        },
        "models": {"hit": model_sha},
        "lightgbm": lgb.__version__,
        "seed": 42,
        "num_boost_round": HIT_BOOST_ROUNDS,
    }
    (directory / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    hit_metadata(directory, preview=preview)


def train_hit(shadow_root: Path, base_root: Path, client: Any, through: str, *, preview: bool = False) -> Path:
    """Atomically train (or verify existing) 2027 V2_vol50 hit model bundle."""
    days, next_days = rollover.calendar(client)
    cutoff = pd.Timestamp(through)
    if pd.isna(cutoff) or (not preview and cutoff < days[-1]):
        raise ValueError("Waiting for final exchange session")
    if not preview:
        cutoff = days[-1]
    target = Path(shadow_root) / "models" / (f"preview-{cutoff.date()}" if preview else str(YEAR))
    if target.exists():
        hit_metadata(target, preview=preview)
        return target
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=target.parent, prefix=".training-hit-") as tmp:
        staging = Path(tmp) / "bundle"
        staging.mkdir()
        build_hit(staging, Path(base_root), days, next_days, cutoff, preview)
        staging.rename(target)
    return target


# ---------------------------------------------------------------------------
# Isolated V2_vol50 Shadow Paper Ledger (2027+)
# ---------------------------------------------------------------------------


def encode_shadow(state: PortfolioState, days: pd.DatetimeIndex) -> str:
    lots = [dict(asdict(lot), bought=lot.bought.date().isoformat()) for lot in state.holdings]
    return json.dumps(
        {
            "version": VERSION,
            "base_version": rollover.VERSION,
            "tilt": TILT,
            "cash": state.cash,
            "nav": state.nav,
            "holdings": lots,
            "days": days.strftime("%Y-%m-%d").tolist(),
        },
        allow_nan=False,
    )


def decode_shadow(payload: str, previous: str) -> tuple[PortfolioState, pd.DatetimeIndex]:
    data = json.loads(payload)
    days = pd.DatetimeIndex(data["days"])
    if data.get("version") != VERSION or days.empty or days[-1] != pd.Timestamp(previous):
        raise ValueError("Shadow version or previous session mismatch")
    lots = [Lot(**dict(item, bought=pd.Timestamp(item["bought"]))) for item in data["holdings"]]
    state = PortfolioState(data["cash"], data["nav"], lots)
    expected = state.cash + sum(lot.mark * lot.qty for lot in lots if lot.missing_days < 20)
    if (
        not np.isfinite(expected)
        or state.cash < -1e-6
        or not np.isclose(expected, state.nav, atol=1e-6, rtol=0)
    ):
        raise ValueError("Invalid shadow balance")
    if any(lot.bought not in days or lot.qty <= 0 or lot.qty % 100 or not lot.mark > 0 for lot in lots):
        raise ValueError("Invalid shadow holdings")
    return state, days


def opening_shadow(shadow_root: Path, previous: str) -> tuple[PortfolioState, pd.DatetimeIndex]:
    root = Path(shadow_root)
    path = root / previous / "state.json"
    if path.exists():
        return decode_shadow(path.read_text(encoding="utf-8"), previous)
    if any(root.glob("????-??-??/state.json")) or any(
        p.parent.name <= previous for p in root.glob("????-??-??/decision.parquet")
    ):
        raise RuntimeError(f"Previous shadow session not settled: {previous}")
    return PortfolioState(CAPITAL, CAPITAL), pd.DatetimeIndex([])


def shadow_instructions(pool: pd.DataFrame, state: PortfolioState, *, tilt: float = TILT) -> pd.DataFrame:
    """Compute V2_vol50 buy quantities from a hit-scored shortlist and isolated shadow state."""
    if pool.empty:
        return pd.DataFrame(columns=KEY + ["budget_fraction", "budget_cap", "wanted"])
    base_picks = select_orders(pool)
    picks = live.apply_v2_vol50_weights(base_picks, pool, tilt=tilt)
    budget = np.minimum(min(state.cash, state.nav / 2.0) * picks["budget_fraction"], picks["budget_cap"])
    picks["wanted"] = order_size(picks["limit"], budget, picks["star"], RATE).astype(int)
    return picks


def _validate_freeze_inputs(
    day: str,
    previous: str,
    premarket: pd.DataFrame,
    frozen: pd.DataFrame,
    path_df: pd.DataFrame,
    *,
    source: str,
) -> None:
    """Strictly verify source, dates, and 09:24:54 / 09:24:57 cutoff timestamps before freezing."""
    if source not in VALID_FREEZE_SOURCES:
        raise ValueError(f"Unsupported shadow freeze source: {source}")
    target = pd.Timestamp(day)
    if premarket.empty or "date" not in premarket.columns:
        raise ValueError("Missing premarket candidates or date column")
    if not pd.to_datetime(premarket["date"]).eq(target).all():
        raise ValueError(f"Premarket date mismatch for shadow day {day}")
    if "signal_day" in premarket.columns and not premarket["signal_day"].astype(str).eq(previous).all():
        raise ValueError(f"Stale premarket signal_day for shadow day {day}")
    if frozen.empty:
        raise ValueError("Empty frozen auction snapshot")
    for date_col in ("date", "trade_date", "md_date"):
        if date_col in frozen.columns:
            parsed = live._trading_dates(frozen[date_col])
            if parsed.isna().any() or not parsed.eq(target).all():
                raise ValueError(f"Frozen snapshot {date_col} mismatch for shadow day {day}")
    time_limits = (
        ("md_time54", MAX_EARLY_MD_TIME, "last54"),
        ("md_time57", MAX_AUCTION_MD_TIME, "last57"),
        ("md_time", MAX_AUCTION_MD_TIME, None),
    )
    for time_col, limit, price_col in time_limits:
        if time_col in frozen.columns:
            series = frozen[time_col]
            if price_col and price_col in frozen.columns:
                active = pd.to_numeric(frozen[price_col], errors="coerce").gt(0)
                if active.any() and series.loc[active].isna().any():
                    raise ValueError(f"Missing {time_col} on active quote rows")
            elif series.isna().any():
                raise ValueError(f"Missing {time_col} in frozen snapshot")
            non_null = series.dropna()
            if not non_null.empty:
                numeric = pd.to_numeric(non_null, errors="coerce")
                if numeric.isna().any() or not np.isfinite(numeric).all():
                    raise ValueError(f"Invalid non-numeric {time_col} in frozen snapshot")
                if numeric.lt(0).any() or numeric.gt(limit).any():
                    raise ValueError(f"Frozen snapshot {time_col} out of [0, {limit}]")
    if path_df.empty:
        raise ValueError("Empty auction path frame")
    if "date" in path_df.columns and not pd.to_datetime(path_df["date"]).eq(target).all():
        raise ValueError(f"Auction path date mismatch for shadow day {day}")


FREEZE_ARTIFACTS = (
    "decision_meta.json",
    "decision.parquet",
    "instructions.csv",
    "premarket_input.parquet",
    "frozen_input.parquet",
    "path_input.parquet",
)


def _inspect_freeze_state(directory: Path) -> str:
    """Return 'none' if completely unfrozen, 'complete' if all 6 artifacts exist, else raise on partial state."""
    present = [name for name in FREEZE_ARTIFACTS if (directory / name).exists()]
    if not present:
        return "none"
    if len(present) == len(FREEZE_ARTIFACTS):
        return "complete"
    missing = [name for name in FREEZE_ARTIFACTS if name not in present]
    raise ValueError(f"Partial or corrupted shadow freeze artifacts in {directory}: missing={missing}")


def _base_source_evidence_path(base_root: Path, day: str, source: str) -> Path:
    day_tag = day.replace("-", "")
    if source == "paper":
        return Path(base_root) / day / "decision.parquet"
    if source == "daily":
        return Path(base_root) / "runs" / day_tag / "auction_frozen.json"
    raise ValueError(f"Unsupported shadow freeze source: {source}")


def _verify_base_source_evidence(base_root: Path, day: str, source: str) -> tuple[Path, str]:
    """Require an existing, immutable main-track auction success artifact and return (path, sha256)."""
    evidence_path = _base_source_evidence_path(base_root, day, source)
    if not evidence_path.is_file():
        raise ValueError(f"Missing verified base auction evidence for source={source}: {evidence_path}")
    if source == "daily":
        payload = json.loads(evidence_path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("trade_date") != day or payload.get("status") != "ok":
            raise ValueError(f"Invalid daily auction_frozen.json evidence for {day}")
    return evidence_path, file_sha256(evidence_path)


def freeze_decision(
    shadow_root: Path,
    base_root: Path,
    day: str,
    previous: str,
    premarket: pd.DataFrame,
    frozen: pd.DataFrame,
    path_df: pd.DataFrame,
    *,
    source: str = "paper",
) -> str:
    """Freeze today's V2_vol50 shadow shortlist & buy plan from verified 2027 models and 09:24:57 snapshot."""
    sroot = Path(shadow_root)
    broot = Path(base_root)
    directory = sroot / day
    if _inspect_freeze_state(directory) == "complete":
        existing = _verify_frozen_decision_meta(directory, broot, sroot, day, previous)
        if existing.get("source") != source:
            raise ValueError(f"Shadow decision already frozen by different source: {existing.get('source')} != {source}")
        return "影子竞价已冻结"
    if not shadow_active(broot, sroot, day):
        return "影子未激活，跳过冻结"
    _validate_freeze_inputs(day, previous, premarket, frozen, path_df, source=source)

    base_evidence, base_evidence_sha = _verify_base_source_evidence(broot, day, source)
    state, _ = opening_shadow(sroot, previous)
    base_bundle = rollover.bundle_id(broot, day)
    hit_bundle = hit_bundle_id(sroot, day)
    models = rollover.load_models(broot, day, ENTRY_MODEL_KEYS)
    models["hit"] = load_hit_model(sroot, day)

    clean_frozen = frozen.drop(columns=[c for c in ("auction", "value", "lots") if c in frozen.columns])
    pool = live.score_auction_shortlist(premarket, clean_frozen, path_df, models)
    if pool.empty:
        raise ValueError("No valid shadow auction candidates")
    if not pd.to_datetime(pool["date"]).eq(pd.Timestamp(day)).all():
        raise ValueError("Scored shadow shortlist date mismatch")
    for name in ("deep_ret", "deep_sweet_ret"):
        if name not in pool:
            pool[name] = np.nan
    picks = shadow_instructions(pool, state)

    directory.mkdir(parents=True, exist_ok=True)
    with atomic_file_batch(directory) as batch:
        pm_path = batch.path("premarket_input.parquet")
        fr_path = batch.path("frozen_input.parquet")
        pa_path = batch.path("path_input.parquet")
        inst_path = batch.path("instructions.csv")
        dec_path = batch.path("decision.parquet")
        premarket.to_parquet(pm_path, index=False)
        clean_frozen.to_parquet(fr_path, index=False)
        path_df.to_parquet(pa_path, index=False)
        picks.to_csv(inst_path, index=False)
        pool.to_parquet(dec_path, index=False)
        meta = {
            "version": VERSION,
            "base_version": rollover.VERSION,
            "tilt": TILT,
            "day": day,
            "previous": previous,
            "source": source,
            "base_bundle_id": base_bundle,
            "hit_bundle_id": hit_bundle,
            "base_evidence_relpath": str(base_evidence.relative_to(broot)),
            "base_evidence_sha256": base_evidence_sha,
            "premarket_sha256": file_sha256(pm_path),
            "frozen_sha256": file_sha256(fr_path),
            "path_sha256": file_sha256(pa_path),
            "decision_sha256": file_sha256(dec_path),
            "instructions_sha256": file_sha256(inst_path),
            "picks_count": int(len(picks)),
        }
        batch.path("decision_meta.json").write_text(
            json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    return f"影子委托 {len(picks)} 笔已冻结"


def _verify_frozen_decision_meta(
    directory: Path,
    base_root: Path,
    shadow_root: Path,
    day: str,
    previous: str,
) -> dict[str, Any]:
    """Verify full freeze attestation including persisted input snapshots, artifacts, and base source evidence."""
    meta_path = directory / "decision_meta.json"
    if not meta_path.is_file():
        raise ValueError("Missing decision_meta.json for frozen shadow decision")
    meta = json.loads(meta_path.read_text(encoding="utf-8"))
    if not isinstance(meta, dict):
        raise ValueError("Corrupted decision_meta.json")
    source = meta.get("source")
    if (
        meta.get("version") != VERSION
        or meta.get("base_version") != rollover.VERSION
        or not np.isclose(float(meta.get("tilt", -1.0)), TILT, atol=1e-12, rtol=0)
        or meta.get("day") != day
        or meta.get("previous") != previous
        or source not in VALID_FREEZE_SOURCES
        or meta.get("base_bundle_id") != rollover.bundle_id(base_root, day)
        or meta.get("hit_bundle_id") != hit_bundle_id(shadow_root, day)
    ):
        raise ValueError("Shadow decision attestation metadata mismatch")

    artifact_checks = (
        ("premarket_input.parquet", "premarket_sha256"),
        ("frozen_input.parquet", "frozen_sha256"),
        ("path_input.parquet", "path_sha256"),
        ("decision.parquet", "decision_sha256"),
        ("instructions.csv", "instructions_sha256"),
    )
    for filename, hash_key in artifact_checks:
        file_path = directory / filename
        expected = meta.get(hash_key)
        if not file_path.is_file() or not isinstance(expected, str) or len(expected) != 64:
            raise ValueError(f"Missing shadow artifact or digest: {filename}")
        if file_sha256(file_path) != expected:
            raise ValueError(f"Shadow {filename} SHA-256 mismatch")

    expected_evidence, actual_base_sha = _verify_base_source_evidence(base_root, day, source)
    recorded_base_sha = meta.get("base_evidence_sha256")
    if (
        meta.get("base_evidence_relpath") != str(expected_evidence.relative_to(base_root))
        or not isinstance(recorded_base_sha, str)
        or len(recorded_base_sha) != 64
        or actual_base_sha != recorded_base_sha
    ):
        raise ValueError("Shadow base source evidence SHA-256 mismatch")
    return meta


def read_prior_shadow(shadow_root: Path, previous: str) -> pd.DataFrame:
    root = Path(shadow_root)
    path = root / previous / "shortlist.parquet"
    if path.exists():
        return pd.read_parquet(path)
    if (root / previous / "state.json").exists():
        raise ValueError("Missing prior shadow shortlist")
    return pd.DataFrame(columns=KEY)


def _verify_settled_archive(shadow_root: Path, day: str) -> tuple[PortfolioState, dict[str, Any]]:
    """Verify settled day archive integrity (state/summary/orders/shortlist + freeze artifacts consistency)."""
    directory = Path(shadow_root) / day
    for name in ("state.json", "summary.json", "orders.csv", "shortlist.parquet"):
        if not (directory / name).is_file():
            raise ValueError(f"Incomplete settled shadow archive for {day}: missing {name}")
    state, _ = decode_shadow((directory / "state.json").read_text(encoding="utf-8"), day)
    summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    if not isinstance(summary, dict) or summary.get("day") != day or summary.get("version") != VERSION:
        raise ValueError(f"Corrupted shadow summary.json for {day}")
    freeze_state = _inspect_freeze_state(directory)
    expected_state = "complete" if summary.get("decision") else "none"
    if freeze_state != expected_state:
        raise ValueError(
            f"Settled shadow freeze archive mismatch for {day}: summary.decision={summary.get('decision')} vs {freeze_state}"
        )
    return state, summary


def publish_shadow_nav(shadow_root: Path, day: str) -> str:
    root = Path(shadow_root)
    state, summary = _verify_settled_archive(root, day)
    _append_daily_nav_log(
        root,
        {
            "trade_date": day,
            "account_id": "shadow",
            "strategy_id": VERSION,
            "equity": state.nav,
            "cash": state.cash,
            "nav": state.nav / CAPITAL,
            "unresolved_count": 0,
            "reconciliation_ok": True,
            "updated_at": summary["settled_at"],
            "missed_auction": summary.get("buy_session", False) and not summary["decision"],
        },
    )
    return f"{day} 影子权益 {state.nav:,.2f} 元"


def settle_shadow_day(shadow_root: Path, base_root: Path, day: str, previous: str) -> str:
    """Advance the isolated V2_vol50 shadow ledger by one completed session."""
    from scripts import attack_husky_paper as paper

    sroot = Path(shadow_root)
    broot = Path(base_root)
    directory = sroot / day
    if (directory / "state.json").exists():
        return publish_shadow_nav(sroot, day)
    if not bundles_ready(broot, sroot, day):
        raise ValueError("2027 base or hit model bundle unavailable for shadow settlement")
    state, history = opening_shadow(sroot, previous)
    prior = read_prior_shadow(sroot, previous)
    freeze_state = _inspect_freeze_state(directory)
    has_decision = freeze_state == "complete"
    decision = directory / "decision.parquet"
    decision_meta: dict[str, Any] = {}
    if has_decision:
        decision_meta = _verify_frozen_decision_meta(directory, broot, sroot, day, previous)
    pool = pd.read_parquet(decision) if has_decision else pd.DataFrame(columns=KEY)
    picks = shadow_instructions(pool, state)
    if has_decision:
        frozen_inst = pd.read_csv(directory / "instructions.csv", float_precision="round_trip")
        fields = ["ts_code", "slot", "limit", "budget_fraction", "wanted"]
        pd.testing.assert_frame_equal(frozen_inst[fields], picks[fields], check_exact=True, check_dtype=False)
    quotes = paper.daily_quotes(day)
    symbols = set(pool["ts_code"]) | {lot.code for lot in state.holdings}
    matched = matching(day, symbols) if symbols else pd.DataFrame()
    if not pool.empty:
        if not pool["date"].eq(pd.Timestamp(day)).all():
            raise ValueError("Wrong shadow auction decision date")
        outcomes = quotes[["close"]].join(matched[["auction", "lots"]], on="ts_code")
        pool = pool.join(outcomes, on=KEY)
        picks = picks.join(outcomes, on=KEY)
        if not (pool["auction"].gt(0) & pool["lots"].ge(0) & pool["close"].gt(0)).all():
            raise ValueError("Missing shadow auction match or closing price")
    book, forecasts = paper.execution_inputs(day, prior, state, quotes, matched, root=broot)
    days = history.append(pd.DatetimeIndex([day]))
    _, orders = close_day(state, days, picks, quotes, book, forecasts)
    directory.mkdir(parents=True, exist_ok=True)
    with atomic_file_batch(directory) as batch:
        pool.to_parquet(batch.path("shortlist.parquet"), index=False)
        orders.to_csv(batch.path("orders.csv"), index=False)
        stats = {
            "version": VERSION,
            "base_version": rollover.VERSION,
            "tilt": TILT,
            "day": day,
            "previous": previous,
            "settled_at": paper.now().isoformat(),
            "decision": decision.exists(),
            "source": decision_meta.get("source"),
            "buy_session": FIRST_SESSION <= day < LAST_SESSION,
            "base_bundle_id": decision_meta.get("base_bundle_id")
            or (rollover.bundle_id(broot, day) if forecasts else None),
            "hit_bundle_id": decision_meta.get("hit_bundle_id"),
            "model_year": pd.Timestamp(day).year if decision.exists() or forecasts else None,
            "sell_slices": int(orders.attrs["sell_slices"]),
            "forecasts": {code: value for (_, code), value in forecasts.items()},
        }
        batch.path("summary.json").write_text(json.dumps(stats, allow_nan=False), encoding="utf-8")
        batch.path("state.json").write_text(encode_shadow(state, days), encoding="utf-8")
    return publish_shadow_nav(sroot, day)


def catch_up_shadow(shadow_root: Path, base_root: Path, previous: str, client: Any) -> int:
    """Settle any unsettled shadow sessions up through `previous`. Returns count of newly settled days."""
    sroot = Path(shadow_root)
    broot = Path(base_root)
    if previous < FIRST_SESSION:
        return 0
    sessions = sorted(
        p.name for p in sroot.glob("????-??-??") if p.is_dir() and FIRST_SESSION <= p.name <= previous
    )
    if not sessions:
        return 0
    pending: list[tuple[str, str]] = []
    cur = previous
    while cur >= sessions[0]:
        if (sroot / cur / "state.json").exists():
            publish_shadow_nav(sroot, cur)
            break
        opened, earlier, _ = resolve_exchange_trade_dates(client, cur)
        if not opened or not earlier or earlier >= cur:
            raise ValueError("Broken shadow trading calendar")
        pending.append((cur, earlier))
        cur = earlier
    for day, signal in reversed(pending):
        outcome = settle_shadow_day(sroot, broot, day, signal)
        _LOGGER.info("补结 V2_vol50 影子交易日 %s（signal=%s）: %s", day, signal, outcome)
    return len(pending)


# ---------------------------------------------------------------------------
# Strict Dual-Track Paired Comparison (Pinned Source, Calendar & Contiguous Gate)
# ---------------------------------------------------------------------------


def _load_local_trade_calendar() -> list[str]:
    """Load local CSI-500 reference trading dates when available (read-only, offline)."""
    ref_path = live.DEFAULT_RAW_DATA_DIR / "reference" / "index_000905.SH.duckdb"
    if not frame_exists(ref_path):
        return []
    df = read_frame(ref_path, columns=["trade_date"])
    if df.empty:
        return []
    return sorted(pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d").unique().tolist())


def _parse_strict_bool(series: pd.Series) -> tuple[pd.Series, pd.Series]:
    """Parse strict boolean tokens (`true`/`false`/`1`/`0`); anything else is marked unknown."""
    norm = series.where(series.notna(), "").astype(str).str.strip().str.lower()
    is_true = norm.isin({"true", "1"})
    is_false = norm.isin({"false", "0"})
    return is_true, (is_true | is_false)


def _prepare_leg_returns(
    raw: pd.DataFrame,
    *,
    account_id: str,
    strategy_id: str,
) -> pd.DataFrame:
    """Compute true single-session returns on one pinned (account_id, strategy_id) series.

    Never fills internal NaN NAVs with 1.0: only row 0 (when the leg has no prior archive) uses 1.0.
    Strictly parses boolean quality flags and requires `missed_auction` on BOTH legs.
    """
    df = raw.loc[raw["account_id"].eq(account_id) & raw["strategy_id"].eq(strategy_id)].copy()
    if df.empty:
        return pd.DataFrame()
    df["trade_date"] = pd.to_datetime(df["trade_date"]).dt.strftime("%Y-%m-%d")
    df = df.drop_duplicates("trade_date", keep="last").sort_values("trade_date").reset_index(drop=True)

    nav = pd.to_numeric(df["nav"], errors="coerce").astype(float)
    nav = nav.where(np.isfinite(nav) & nav.gt(0.0), np.nan)
    if "reconciliation_ok" in df.columns:
        rec_true, rec_known = _parse_strict_bool(df["reconciliation_ok"])
        rec_ok = rec_true & rec_known
    else:
        rec_ok = pd.Series(False, index=df.index)
    unres = (
        pd.to_numeric(df["unresolved_count"], errors="coerce").fillna(-1).astype(int)
        if "unresolved_count" in df.columns
        else pd.Series(-1, index=df.index)
    )
    if "missed_auction" in df.columns:
        missed, missed_known = _parse_strict_bool(df["missed_auction"])
    else:
        missed_known = pd.Series(False, index=df.index)
        missed = pd.Series(False, index=df.index)

    row_nav_clean = nav.notna() & rec_ok & unres.eq(0)
    prev_nav = nav.shift(1)
    prev_date = df["trade_date"].shift(1).fillna("")
    prev_clean = row_nav_clean.shift(1, fill_value=False)

    # Only the very first archived row of a leg has a synthetic opening baseline of 1.0.
    prev_nav.iloc[0] = 1.0
    prev_clean.iloc[0] = True

    ret = np.where(nav.notna() & prev_nav.notna() & prev_nav.gt(0.0), (nav / prev_nav) - 1.0, np.nan)
    out = pd.DataFrame(
        {
            "trade_date": df["trade_date"],
            "equity": pd.to_numeric(df["equity"], errors="coerce").astype(float),
            "nav": nav,
            "prev_date": prev_date,
            "prev_clean": prev_clean.astype(bool),
            "ret": ret,
            "reconciliation_ok": rec_ok.astype(bool),
            "unresolved_count": unres,
            "missed_auction": missed.astype(bool),
            "missed_known": missed_known.astype(bool),
        }
    )
    return out.loc[out["trade_date"].ge(FIRST_SESSION)].reset_index(drop=True)


def _resolve_pinned_source(
    shadow_root: Path,
    base_source: str | None,
    *,
    allow_rebind: bool = False,
) -> tuple[str, str, str]:
    """Pin one comparison source in `paired_config.json`; reject silent source switches."""
    mapping = {
        "paper": ("paper", live.PAPER_VERSION, f"{live.PAPER_VERSION}(paper)"),
        "sim": (
            live.DEFAULT_SIM_ACCOUNT_ID,
            live.MILESTONE_1_STRATEGY_ID,
            f"{live.MILESTONE_1_STRATEGY_ID}({live.DEFAULT_SIM_ACCOUNT_ID})",
        ),
    }
    cfg_path = Path(shadow_root) / "paired_config.json"
    pinned: str | None = None
    if cfg_path.exists():
        if not cfg_path.is_file() or cfg_path.stat().st_size == 0:
            raise ValueError(f"Corrupted or empty paired_config.json: {cfg_path}")
        try:
            payload = json.loads(cfg_path.read_text(encoding="utf-8"))
        except ValueError as exc:
            raise ValueError(f"Corrupted paired_config.json: {cfg_path}") from exc
        if not isinstance(payload, dict):
            raise ValueError(f"Invalid paired_config.json object: {cfg_path}")
        pinned = payload.get("base_source")
        if pinned not in mapping:
            raise ValueError(f"Invalid pinned base_source in {cfg_path}: {pinned}")

    if base_source is not None:
        if base_source not in mapping:
            raise ValueError(f"Unsupported base_source: {base_source}")
        if pinned is not None and pinned != base_source and not allow_rebind:
            raise ValueError(f"Paired base_source conflict: pinned={pinned}, requested={base_source}")
        chosen = base_source
    elif pinned is not None:
        chosen = pinned
    else:
        chosen = "paper"
    return chosen, mapping[chosen][0], mapping[chosen][1]


def _longest_contiguous_valid_slice(valid_mask: pd.Series) -> tuple[int, int, int]:
    """Return `(length, start_idx, end_idx_exclusive)` of the longest contiguous True run."""
    best_len, best_start, best_end = 0, 0, 0
    cur_start = -1
    for i, flag in enumerate(valid_mask.to_numpy(dtype=bool)):
        if flag:
            if cur_start < 0:
                cur_start = i
            cur_len = i - cur_start + 1
            if cur_len >= best_len:
                best_len, best_start, best_end = cur_len, cur_start, i + 1
        else:
            cur_start = -1
    return best_len, best_start, best_end


def _clear_paired_outputs(shadow_root: Path) -> None:
    for name in ("paired_nav_log.csv", "paired_summary.json"):
        target = Path(shadow_root) / name
        if target.exists():
            target.unlink()


def refresh_paired_comparison(
    shadow_root: Path,
    base_root: Path,
    *,
    base_source: str | None = None,
    calendar_dates: Iterable[str] | None = None,
) -> dict[str, Any]:
    """Build dual-track paired ledger with pinned source, calendar contiguity, and contiguous-run review gate."""
    sroot = Path(shadow_root)
    broot = Path(base_root)
    source_key, base_acct, base_strat = _resolve_pinned_source(sroot, base_source)
    base_label = f"{base_strat}({base_acct})"

    empty_summary: dict[str, Any] = {
        "version": VERSION,
        "base_version": base_label,
        "base_source": source_key,
        "paired_days": 0,
        "valid_paired_days": 0,
        "longest_contiguous_valid_days": 0,
        "review_target_days": REVIEW_MIN_DAYS,
        "review_ready": False,
    }
    shadow_log = sroot / "daily_nav_log.csv"
    base_log = broot / "daily_nav_log.csv"
    if not shadow_log.is_file() or not shadow_log.stat().st_size or not base_log.is_file() or not base_log.stat().st_size:
        _clear_paired_outputs(sroot)
        return empty_summary

    s_raw = pd.read_csv(shadow_log, dtype={"account_id": str})
    b_raw = pd.read_csv(base_log, dtype={"account_id": str})
    s_leg = _prepare_leg_returns(s_raw, account_id="shadow", strategy_id=VERSION)
    b_leg = _prepare_leg_returns(b_raw, account_id=base_acct, strategy_id=base_strat)
    if s_leg.empty or b_leg.empty:
        _clear_paired_outputs(sroot)
        return empty_summary

    paired = b_leg.add_prefix("base_").rename(columns={"base_trade_date": "trade_date"}).merge(
        s_leg.add_prefix("shadow_").rename(columns={"shadow_trade_date": "trade_date"}),
        on="trade_date",
        how="inner",
        validate="one_to_one",
    )
    if paired.empty:
        _clear_paired_outputs(sroot)
        return empty_summary

    paired = paired.sort_values("trade_date").reset_index(drop=True)

    # Strict per-row calendar verification: any date outside the known calendar (empty or partial calendar,
    # or non-trading day) is marked calendar_covered=False & contiguous=False and NEVER counts toward review_ready.
    cal_list = (
        sorted(pd.to_datetime(list(calendar_dates)).strftime("%Y-%m-%d").unique().tolist())
        if calendar_dates is not None
        else _load_local_trade_calendar()
    )
    cal_prev: dict[str, str] = {}
    if len(cal_list) >= 2:
        cal_prev = {cal_list[i]: cal_list[i - 1] for i in range(1, len(cal_list))}

    calendar_covered = pd.Series(False, index=paired.index)
    contiguous = pd.Series(False, index=paired.index)
    for i in range(len(paired)):
        day = str(paired.at[i, "trade_date"])
        b_prev = str(paired.at[i, "base_prev_date"])
        s_prev = str(paired.at[i, "shadow_prev_date"])
        expected_prev = cal_prev.get(day)
        if expected_prev is None:
            continue
        calendar_covered.iloc[i] = True
        if i == 0:
            s_ok = s_prev in {"", expected_prev}
            b_ok = b_prev == expected_prev or (day == FIRST_SESSION and b_prev == "")
            contiguous.iloc[i] = bool(s_ok and b_ok)
        else:
            prev_day = str(paired.at[i - 1, "trade_date"])
            contiguous.iloc[i] = bool(
                prev_day == expected_prev and b_prev == expected_prev and s_prev == expected_prev
            )

    valid_pair = (
        calendar_covered
        & contiguous
        & paired["base_prev_clean"]
        & paired["shadow_prev_clean"]
        & paired["base_reconciliation_ok"]
        & paired["shadow_reconciliation_ok"]
        & paired["base_unresolved_count"].eq(0)
        & paired["shadow_unresolved_count"].eq(0)
        & paired["base_missed_known"]
        & paired["shadow_missed_known"]
        & (~paired["base_missed_auction"])
        & (~paired["shadow_missed_auction"])
        & np.isfinite(paired["base_ret"])
        & np.isfinite(paired["shadow_ret"])
    )
    paired["calendar_covered"] = calendar_covered
    paired["contiguous"] = contiguous
    paired["valid_pair"] = valid_pair
    paired["diff_bp"] = np.where(valid_pair, (paired["shadow_ret"] - paired["base_ret"]) * 10000.0, np.nan)

    valid_base_ret = paired["base_ret"].where(valid_pair, 0.0)
    valid_shadow_ret = paired["shadow_ret"].where(valid_pair, 0.0)
    paired["base_cum"] = (1.0 + valid_base_ret).cumprod()
    paired["shadow_cum"] = (1.0 + valid_shadow_ret).cumprod()
    paired["rel_cum"] = paired["shadow_cum"] / paired["base_cum"] - 1.0

    valid_rows = paired.loc[valid_pair]
    valid_days = int(len(valid_rows))
    run_len, run_start, run_end = _longest_contiguous_valid_slice(valid_pair)
    contig_rows = paired.iloc[run_start:run_end] if run_len > 0 else paired.iloc[:0]

    contig_mean_bp = float(contig_rows["diff_bp"].mean()) if run_len > 0 else 0.0
    all_valid_mean_bp = float(valid_rows["diff_bp"].mean()) if valid_days > 0 else 0.0
    contig_excess = (
        float((1.0 + contig_rows["shadow_ret"]).prod() / (1.0 + contig_rows["base_ret"]).prod() - 1.0)
        if run_len > 0
        else 0.0
    )

    summary: dict[str, Any] = {
        "version": VERSION,
        "base_version": base_label,
        "base_source": source_key,
        "tilt": TILT,
        "calendar_checked": bool(calendar_covered.all()),
        "calendar_covered_days": int(calendar_covered.sum()),
        "first_paired_date": str(paired["trade_date"].iloc[0]),
        "last_paired_date": str(paired["trade_date"].iloc[-1]),
        "paired_days": int(len(paired)),
        "valid_paired_days": valid_days,
        "longest_contiguous_valid_days": int(run_len),
        "contiguous_start_date": str(contig_rows["trade_date"].iloc[0]) if run_len > 0 else None,
        "contiguous_end_date": str(contig_rows["trade_date"].iloc[-1]) if run_len > 0 else None,
        "excluded_days": int(len(paired) - valid_days),
        "review_target_days": REVIEW_MIN_DAYS,
        "review_ready": bool(run_len >= REVIEW_MIN_DAYS),
        "base_total_return": float(paired["base_cum"].iloc[-1] - 1.0),
        "shadow_total_return": float(paired["shadow_cum"].iloc[-1] - 1.0),
        "excess_return": float(paired["rel_cum"].iloc[-1]),
        "contiguous_excess_return": contig_excess,
        "mean_diff_bp": contig_mean_bp,
        "all_valid_mean_diff_bp": all_valid_mean_bp,
        "win_days_ratio": float(contig_rows["diff_bp"].gt(0).mean()) if run_len > 0 else 0.0,
    }
    if run_len >= BOOTSTRAP_MIN_DAYS:
        idx = pd.to_datetime(contig_rows["trade_date"])
        boot = block_bootstrap_diff(
            pd.Series(contig_rows["shadow_ret"].to_numpy(), index=idx),
            pd.Series(contig_rows["base_ret"].to_numpy(), index=idx),
        )
        summary.update(
            {
                "bootstrap_window_days": int(run_len),
                "bootstrap_daily_diff_bp": float(boot["daily_diff_bp"]),
                "bootstrap_t_stat": float(boot["t_stat"]),
                "bootstrap_ci_lo_bp": float(boot["ci_lo_bp"]),
                "bootstrap_ci_hi_bp": float(boot["ci_hi_bp"]),
            }
        )
    sroot.mkdir(parents=True, exist_ok=True)
    with atomic_file_batch(sroot) as batch:
        paired.to_csv(batch.path("paired_nav_log.csv"), index=False)
        batch.path("paired_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
        )
    if not (sroot / "paired_config.json").exists():
        with atomic_file(sroot / "paired_config.json") as staged:
            staged.write_text(json.dumps({"base_source": source_key}, indent=2) + "\n", encoding="utf-8")
    return summary


# ---------------------------------------------------------------------------
# Non-blocking Hooks Called by Main Paper / Daily Pipelines (Fault-Isolated)
# ---------------------------------------------------------------------------


def maybe_train_2027(base_root: Path, shadow_root: Path, client: Any, day: str) -> str | None:
    """Safely trigger 2027 hit model training at 2026-12-31 close or 2027 prepare catch-up."""
    try:
        sroot = Path(shadow_root)
        broot = Path(base_root)
        target = sroot / "models" / str(YEAR)
        if target.exists():
            hit_metadata(target)
            return None
        if day == LAST_LABEL or (pd.Timestamp(day).year == YEAR and day >= FIRST_SESSION):
            with _exclusive_lock(sroot / ".lock", wait_seconds=HOOK_LOCK_WAIT_SECONDS):
                bundle = train_hit(sroot, broot, client, LAST_LABEL, preview=False)
            _LOGGER.info("V2_vol50 影子 2027 hit 模型就绪 | bundle=%s", bundle)
            return f"影子 2027 hit 模型已发布: {bundle}"
    except Exception as exc:  # noqa: BLE001 - shadow failure must never break milestone-1
        _LOGGER.warning("V2_vol50 影子 2027 模型训练跳过/失败（不影响主盘）| day=%s err=%s", day, exc)
    return None


def maybe_prepare(base_root: Path, shadow_root: Path, day: str, previous: str, client: Any) -> str | None:
    """Safely catch up any unsettled shadow sessions before 2027 auction and ensure hit bundle exists."""
    if pd.Timestamp(day).year != YEAR:
        return None
    try:
        sroot = Path(shadow_root)
        broot = Path(base_root)
        maybe_train_2027(broot, sroot, client, day)
        if not bundles_ready(broot, sroot, day):
            return None
        with _exclusive_lock(sroot / ".lock", wait_seconds=HOOK_LOCK_WAIT_SECONDS):
            settled = catch_up_shadow(sroot, broot, previous, client)
            refresh_paired_comparison(sroot, broot)
        return f"影子盘前补结 {settled} 日" if settled else "无待补结影子日"
    except Exception as exc:  # noqa: BLE001 - shadow failure must never break milestone-1
        _LOGGER.warning("V2_vol50 影子盘前补结失败（不影响主盘）| day=%s err=%s", day, exc)
    return None


def maybe_freeze_auction(
    base_root: Path,
    shadow_root: Path,
    day: str,
    previous: str,
    premarket: pd.DataFrame,
    frozen: pd.DataFrame,
    path_df: pd.DataFrame,
    *,
    source: str = "paper",
) -> str | None:
    """Safely freeze V2_vol50 shadow auction plan after main milestone-1 auction finishes."""
    if day < FIRST_SESSION or day >= LAST_SESSION:
        return None
    try:
        sroot = Path(shadow_root)
        with _exclusive_lock(sroot / ".lock", wait_seconds=HOOK_LOCK_WAIT_SECONDS):
            outcome = freeze_decision(
                sroot, Path(base_root), day, previous, premarket, frozen, path_df, source=source
            )
        _LOGGER.info("V2_vol50 影子竞价冻结 | day=%s source=%s outcome=%s", day, source, outcome)
        return outcome
    except Exception as exc:  # noqa: BLE001 - shadow failure must never break milestone-1
        _LOGGER.warning("V2_vol50 影子竞价冻结失败（不影响主盘）| day=%s err=%s", day, exc)
        return None


def maybe_freeze_from_ticks(
    base_root: Path,
    shadow_root: Path,
    day: str,
    previous: str,
    premarket: pd.DataFrame,
    ticks: pd.DataFrame,
) -> str | None:
    """Safely extract 09:24:57 snapshot from raw ticks and freeze shadow decision (all inside try/except)."""
    if day < FIRST_SESSION or day >= LAST_SESSION:
        return None
    try:
        from scripts import attack_husky_paper as paper

        frozen_inputs, path_inputs = paper._auction_inputs_from_ticks(premarket, ticks, day)
        return maybe_freeze_auction(
            base_root, shadow_root, day, previous, premarket, frozen_inputs, path_inputs, source="paper"
        )
    except Exception as exc:  # noqa: BLE001 - shadow failure must never break milestone-1
        _LOGGER.warning("V2_vol50 影子 tick 抽取/冻结失败（不影响主盘）| day=%s err=%s", day, exc)
        return None


def maybe_reconcile(
    base_root: Path,
    shadow_root: Path,
    day: str,
    previous: str,
    client: Any,
    *,
    base_source: str | None = None,
) -> str | None:
    """Safely train 2027 hit model at year-end, settle 2027+ shadow day when both bundles are verified."""
    try:
        sroot = Path(shadow_root)
        broot = Path(base_root)
        if day == LAST_LABEL:
            return maybe_train_2027(broot, sroot, client, day)
        if not (FIRST_SESSION <= day <= LAST_SESSION):
            return None
        if not (sroot / "models" / str(YEAR)).exists():
            maybe_train_2027(broot, sroot, client, day)
        if not bundles_ready(broot, sroot, day):
            return None
        tag = day.replace("-", "")
        if not AuctionTickRepository().csv_path(tag).is_file():
            return "影子等待本地竞价归档"
        with _exclusive_lock(sroot / ".lock", wait_seconds=HOOK_LOCK_WAIT_SECONDS):
            catch_up_shadow(sroot, broot, previous, client)
            outcome = settle_shadow_day(sroot, broot, day, previous)
            summary = refresh_paired_comparison(sroot, broot, base_source=base_source)
        _LOGGER.info(
            "V2_vol50 影子对账完成 | day=%s outcome=%s contig_valid=%d/%d",
            day,
            outcome,
            summary.get("longest_contiguous_valid_days", 0),
            REVIEW_MIN_DAYS,
        )
        return outcome
    except Exception as exc:  # noqa: BLE001 - shadow failure must never break milestone-1
        _LOGGER.warning("V2_vol50 影子对账失败（不影响主盘）| day=%s err=%s", day, exc)
        return None


def read_status(shadow_root: Path = ROOT, base_root: Path = BASE_ROOT) -> dict[str, Any]:
    """Pure read-only inspection of 2027 hit bundle integrity and archived paired summary (zero writes)."""
    sroot = Path(shadow_root)
    broot = Path(base_root)
    hit_dir = sroot / "models" / str(YEAR)
    base_dir = broot / "models" / str(YEAR)

    hit_ready, hit_err = False, None
    if hit_dir.is_dir():
        try:
            hit_metadata(hit_dir)
            hit_ready = True
        except Exception as exc:  # noqa: BLE001
            hit_err = str(exc)

    base_ready, base_err = False, None
    if base_dir.is_dir():
        try:
            rollover.metadata(base_dir)
            base_ready = True
        except Exception as exc:  # noqa: BLE001
            base_err = str(exc)

    _, paired_summary = live.load_attack_husky_shadow_comparison(sroot)
    if not paired_summary:
        paired_summary = {
            "paired_days": 0,
            "valid_paired_days": 0,
            "longest_contiguous_valid_days": 0,
            "review_target_days": REVIEW_MIN_DAYS,
            "review_ready": False,
        }
    return {
        "version": VERSION,
        "tilt": TILT,
        "shadow_root": str(sroot),
        "base_root": str(broot),
        "base_model_2027_ready": base_ready,
        "base_model_2027_error": base_err,
        "hit_model_2027_ready": hit_ready,
        "hit_model_2027_error": hit_err,
        "dual_track_ready": bool(base_ready and hit_ready),
        "previews": sorted(p.name for p in (sroot / "models").glob("preview-*")) if (sroot / "models").is_dir() else [],
        "paired_summary": paired_summary,
    }


# ---------------------------------------------------------------------------
# Standalone CLI (Strictly Offline / Shadow Only — No Broker or Order Flags)
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_train = sub.add_parser("train", help="训练或预演 2027 V2_vol50 涨停概率模型（hit.txt）")
    group = p_train.add_mutually_exclusive_group(required=True)
    group.add_argument("--preview-through", help="使用截至该交易日的已归档数据生成隔离预演包")
    group.add_argument("--year", type=int, choices=(YEAR,), help="训练正式 2027 年度模型包（需覆盖至 2026-12-31）")

    p_rec = sub.add_parser("reconcile", help="独立推进影子账本结算并刷新双轨对照表")
    p_rec.add_argument("--trade-date", default=None, help="目标交易日 YYYY-MM-DD（默认今日）")
    p_rec.add_argument("--base-source", choices=("paper", "sim"), default=None, help="固定主盘对照来源")

    p_cmp = sub.add_parser("compare", help="刷新并输出 milestone-1 与 V2_vol50 影子双轨对照摘要")
    p_cmp.add_argument("--base-source", choices=("paper", "sim"), default=None, help="固定主盘对照来源")

    sub.add_parser("status", help="只读查看 V2_vol50 影子模型包校验状态与累计样本进度")

    args = parser.parse_args(argv)
    if args.command == "train":
        with (
            _exclusive_lock(ROOT / ".lock", wait_seconds=30),
            closing(DataHubClient(token=resolve_tushare_token(dotenv_path=Path(".env")))) as client,
        ):
            if args.preview_through:
                out = train_hit(ROOT, BASE_ROOT, client, args.preview_through, preview=True)
            else:
                out = train_hit(ROOT, BASE_ROOT, client, LAST_LABEL, preview=False)
        print(out)
        return 0

    if args.command == "reconcile":
        from scripts import attack_husky_paper as paper

        day = args.trade_date or paper.now().date().isoformat()
        with closing(DataHubClient(token=resolve_tushare_token(dotenv_path=Path(".env")))) as client:
            is_open, previous, _ = resolve_exchange_trade_dates(client, day)
            if not is_open:
                print(day, "非交易日")
                return 0
            outcome = maybe_reconcile(BASE_ROOT, ROOT, day, previous, client, base_source=args.base_source)
        print(day, outcome or "影子未激活")
        return 0

    if args.command == "compare":
        summary = refresh_paired_comparison(ROOT, BASE_ROOT, base_source=args.base_source)
        print(json.dumps(summary, ensure_ascii=False, indent=2))
        return 0

    print(json.dumps(read_status(ROOT, BASE_ROOT), ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
