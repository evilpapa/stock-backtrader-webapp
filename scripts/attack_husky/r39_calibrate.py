"""As-of calibration of jump probabilities and upper bid quantiles."""

import numpy as np
import pandas as pd

from scripts.attack_husky.r32_price import cents
from scripts.attack_husky.r34_route import dates_for
from scripts.attack_husky.r35_review import YEARS
from scripts.attack_husky.r36_jump import DEEP
from scripts.attack_husky.r38_clock import DEST, PRIOR
from scripts.attack_husky_panel import CACHE, KEY
from src.atomic_file import atomic_file_batch
from src.datahub.duckdb_frames import read_frame, write_frame


def archive(year, stamp):
    data = read_frame(PRIOR / f"jump{year}_{stamp}.duckdb")
    ref = "pre_close" + stamp
    ticks = read_frame(CACHE / f"auction{year}.duckdb", columns=KEY + [ref])
    data = data.join(ticks.set_index(KEY), on=KEY, validate="one_to_one")
    data["gap"] = data.price / data.pop(ref) - 1
    if not data.gap.lt(DEEP).all():
        raise ValueError("Invalid deep sample")
    return data


def bins(p):
    return np.minimum(9, (p * 10).astype(int))


def calibrate(frame, calendar):
    data = frame.sort_values(KEY).reset_index(drop=True)
    if data.duplicated(KEY).any() or not np.array_equal(data.date.unique(), calendar):
        raise ValueError("Missing or duplicate trading sessions")
    if not data.prob_jump.between(0, 1).all() or not np.isfinite(data.upper_jump).all():
        raise ValueError("Invalid prior")
    day = calendar.get_indexer(data.date)
    venue = data.ts_code.str.endswith(".SZ").astype(int)
    data["stratum"] = 2 * venue + data.gap.lt(-0.06).astype(int)
    group = data.stratum.to_numpy()
    prob = data.prob_jump.to_numpy()
    cell = group * 10 + bins(prob)
    realized = data.jump.to_numpy()
    residual = realized - data.upper_jump.to_numpy()
    calibrated = prob.copy()
    upper = data.upper_jump.to_numpy(copy=True)
    offsets = np.searchsorted(day, np.arange(len(calendar) + 1))
    for i in range(20, len(calendar)):
        current = slice(offsets[i], offsets[i + 1])
        history = slice(offsets[max(i - 60, 0)], offsets[i])
        valid = np.isfinite(realized[history])
        labels = realized[history][valid]
        classes = cell[history][valid]
        n = np.bincount(classes, minlength=40)
        hits = np.bincount(classes, weights=labels >= 0.02, minlength=40)
        local = cell[current]
        calibrated[current] = (hits[local] + 100 * prob[current]) / (n[local] + 100)
        shifts = np.zeros(4)
        for k in range(4):
            errors = residual[history][valid & (group[history] == k)]
            if errors.size:
                shifts[k] = np.quantile(errors, 0.8) * errors.size / (errors.size + 100)
        upper[current] += shifts[group[current]]
    return data.assign(prob_cal=calibrated, upper_cal=upper)


def quality(data, stamp):
    rows = []
    valid = data[data.jump.notna()]
    for y, year in valid.groupby(valid.date.dt.year):
        for group, part in [("all", year), *year.groupby("stratum")]:
            event = part.jump.ge(0.02).to_numpy()
            for kind, p, q in [
                ("raw", part.prob_jump, part.upper_jump),
                ("adjusted", part.prob_cal, part.upper_cal),
            ]:
                ece = (p - event).groupby(bins(p)).sum().abs().sum() / len(part)
                rows.append(
                    {
                        "year": y,
                        "stamp": stamp,
                        "group": group,
                        "model": kind,
                        "rows": len(part),
                        "brier": ((p - event) ** 2).mean(),
                        "ece": ece,
                        "coverage": part.jump.le(q).mean(),
                        "recall": p[event].ge(0.35).mean(),
                        "jumps": event.sum(),
                    }
                )
    return pd.DataFrame(rows)


def prepare():
    diagnostics = []
    calendar = pd.DatetimeIndex(np.concatenate([dates_for(y).to_numpy() for y in YEARS]))
    for stamp in ("54", "57"):
        frame = pd.concat([archive(y, stamp) for y in YEARS], ignore_index=True)
        data = calibrate(frame, calendar)
        write_frame(DEST / f"calibration{stamp}.duckdb", data)
        diagnostics.append(quality(data, stamp))
    with atomic_file_batch(DEST) as batch:
        pd.concat(diagnostics, ignore_index=True).to_csv(batch.path("quality.csv"), index=False)


def calibration(clock):
    pieces = []
    for stamp in ("54", "57") if clock == "mix" else (clock,):
        frame = read_frame(
            DEST / f"calibration{stamp}.duckdb", columns=KEY + ["price", "prob_cal", "upper_cal"]
        )
        if clock == "mix":
            frame = frame.loc[frame.ts_code.str.endswith(".SZ" if stamp == "54" else ".SH")]
        pieces.append(frame)
    return (
        pd.concat(pieces, ignore_index=True)
        .rename(columns={"price": "cal_price"})
        .set_index(KEY, verify_integrity=True)
    )


def adjusted(picks, forecast, mode):
    if mode == "r38":
        return picks.copy()
    f = picks.join(forecast, on=KEY, validate="one_to_one")
    low = f.gap.lt(DEEP)
    if not np.isfinite(f.loc[low, ["prob_cal", "upper_cal"]]).all().all():
        raise ValueError("Missing calibration")
    np.testing.assert_allclose(f.loc[low, "cal_price"], f.loc[low, "indicative"], rtol=0, atol=1e-8)
    padding = (f.jump + 0.005).clip(0.02, 0.06).where(f.slot.eq(-35), 0.02) if "jump" in f else 0.02
    basic = cents(f.indicative * (1 + padding))
    upper = cents(f.indicative * (1 + (f.upper_cal + 0.005).clip(0.02, 0.08)))
    thresholds = {"p35": 0.35, "p25": 0.25, "p45": 0.45, "profit": 0.25, "hybrid": 0.35, "upper": 2.0}
    active = f.prob_cal.ge(thresholds[mode])
    if mode == "profit":
        active &= f.after_jump.gt(0)
    limit = np.maximum(basic, upper) if mode in ("upper", "hybrid") else basic
    f.loc[low, "limit"] = np.minimum(f.ceiling_bid, limit.where(~active, f.ceiling_bid))[low]
    if not f.limit.gt(0).all() or f.limit.gt(f.ceiling_bid + 1e-8).any():
        raise ValueError("Bid outside price band")
    return f


if __name__ == "__main__":
    prepare()
