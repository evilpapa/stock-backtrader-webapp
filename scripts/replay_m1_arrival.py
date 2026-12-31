"""Offline M1 arrival replay. The research bundle is not a deployable strategy input."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import hashlib
import json
from pathlib import Path
import time
from zipfile import ZipFile, ZIP_DEFLATED

import pandas as pd

from deploy.trading.windows.shadow_worker import ENTRY_MODEL_KEYS, _configure_offline, _load_booster
from src.utils import attack_husky_live as live
from src.utils.auction_whole_quote import StreamingAuctionCollector

DAY = '2026-12-31'
SIGNAL = '2026-12-30'
START_MS = int(datetime.fromisoformat(DAY).replace(tzinfo=timezone(timedelta(hours=8))).timestamp()) * 1000
FREEZE_US = (START_MS + (9 * 3600 + 24 * 60 + 57) * 1000) * 1000
MARKETS = ('.SH', '.SZ')


def digest(data):
    return hashlib.sha256(data).hexdigest()


def export(state: Path, output: Path):
    """Read the original pre-open snapshot and frozen 2026 weights, excluding the sell model."""
    from deploy.trading.windows.build_inputs import _load_verified_premarket, paper_book

    signal, candidates = _load_verified_premarket(state, DAY)
    if signal != SIGNAL:
        raise ValueError('signal day')
    candidates = candidates.loc[candidates.ts_code.str.endswith(MARKETS)]
    meta = json.loads((state / 'premarket_20261231.json').read_text(encoding='utf-8'))
    paper_book.check_models()
    files = live.verify_frozen_models(year=2026)
    payload = {k + '.txt': Path(files[k]).read_bytes() for k in ENTRY_MODEL_KEYS}
    payload['candidates.parquet'] = candidates.to_parquet(index=False)
    info = dict(research_only=True, day=DAY, signal=signal, prepared=meta['prepared_at'],
                model_sha256=paper_book.MODEL_SHA, files={k: digest(v) for k, v in payload.items()})
    with ZipFile(output, 'x', compression=ZIP_DEFLATED) as archive:
        for key, data in payload.items():
            archive.writestr(key, data)
        archive.writestr('research.json', json.dumps(info))
    print(digest(output.read_bytes()))


def inputs(directory):
    info = json.loads((directory / 'research.json').read_text())
    keys = {k + '.txt' for k in ENTRY_MODEL_KEYS} | {'candidates.parquet'}
    if (info['day'], info['signal'], info['research_only']) != (DAY, SIGNAL, True) or set(info['files']) != keys:
        raise ValueError('research manifest')
    for name in keys:
        if digest((directory / name).read_bytes()) != info['files'][name]:
            raise ValueError('input digest')
    pre = pd.read_parquet(directory / 'candidates.parquet')
    if (pre.empty or not pre.ts_code.str.endswith(MARKETS).all() or pre.ts_code.duplicated().any()
            or not pd.to_datetime(pre.date).eq(pd.Timestamp(DAY)).all()):
        raise ValueError('candidate pool')
    return info, pre, {k: _load_booster(directory / (k + '.txt')) for k in ENTRY_MODEL_KEYS}


def arrivals(frame, symbols):
    """Keep ingest order within one poll. Even an invalid correction must reach the collector."""
    if not frame.md_date.astype(str).eq(DAY.replace('-', '')).all() or frame.received_us.isna().any():
        raise ValueError('clock or date')
    rows = frame.loc[frame.security_id.isin(symbols) & frame.md_time.between(92000000, 92457000)]
    if not rows.received_us.is_monotonic_increasing:
        raise ValueError('non-monotone receive clock')
    for t in rows.itertuples(index=False):
        mm, sub = divmod(int(t.md_time) - 90000000, 100000)
        if sub >= 60000:
            raise ValueError('invalid timestamp')
        stamp = START_MS + (9 * 3600 + mm * 60) * 1000 + sub
        yield int(t.received_us) - FREEZE_US, t.security_id, dict(
            time=stamp, lastPrice=t.last, lastClose=t.pre_close, lowerLimit=t.min, upperLimit=t.max,
            bidPrice=[t.bid1, t.bid2], askPrice=[t.ask1, t.ask2],
            bidVol=[t.bid_size1, t.bid_size2], askVol=[t.ask_size1, t.ask_size2])


def replay(frame, pre, models, *, every_batch=True):
    symbols = set(pre.ts_code)
    collector = StreamingAuctionCollector(DAY, symbols)
    ticks = list(arrivals(frame, symbols))
    idx = 0

    def advance(cut):
        nonlocal idx
        while idx < len(ticks) and (cut is None or ticks[idx][0] <= cut):
            _, symbol, tick = ticks[idx]
            collector.on_push({symbol: tick})
            idx += 1

    advance(-2_500_000)  # precompute as of 09:24:54.500, invalidate on subsequent revisions
    ev, early = collector.snapshot_early_with_version()
    pv, path = collector.snapshot_path_with_version()
    panel = live.prepare_early_cutoff_panel(pre, early, models) if not early.empty else None
    cuts = set(range(0, 3_000_001, 100_000))
    if every_batch:
        cuts.update(stamp for stamp, _, _ in ticks if stamp > 0)
    records = []
    for cut in [*sorted(cuts), None]:
        advance(cut)
        before = time.perf_counter()
        b = collector.extract_freeze_bundle(expected_path_version=pv, expected_early_version=ev)
        picks, short = live.score_milestone_1_candidates(
            pre, b['frozen'], path if b['path_reused'] else b['path_df'], models,
            precomputed_early=panel if b['early_reused'] else None)
        elapsed = round((time.perf_counter() - before) * 1000, 3)
        chosen = []
        for p in picks.itertuples(index=False):
            chosen.append(dict(code=p.ts_code, slot=int(p.slot), payoff=round(p.payoff, 9),
                               weight=round(p.budget_fraction, 9), limit=p.limit))
        core = short.loc[short.slot > 0, 'ts_code'].tolist() if len(short) else []
        both = int(b['frozen'][['md_time54', 'md_time57']].notna().all(axis=1).sum())
        records.append(dict(delay_us=cut, observations=idx, both=both, reused=bool(b['early_reused']),
                            scoring_ms=elapsed, top=chosen, core=core))
    return records


def crosscheck(frame, pre, models, records):
    """Independently reconstruct key cuts with the batch features, without early caching."""
    ticks = frame[frame.security_id.isin(pre.ts_code) & frame.md_time.between(92000000, 92457000)]
    ticks = ticks.rename(columns={'security_id': 'ts_code'})
    checks = []
    prior = None
    for row in records:
        cut = row['delay_us']
        codes = [p['code'] for p in row['top']]
        if codes == prior and cut is not None and cut % 500_000:
            continue
        prior = codes
        available = ticks if cut is None else ticks[ticks.received_us <= FREEZE_US + cut]
        collector = live.AuctionCollector(DAY)
        collector.ingest(available.drop_duplicates(['ts_code', 'md_time'], keep='last'))
        frozen, path = collector.build_snapshots()
        picks, short = live.score_milestone_1_candidates(pre, frozen, path, models)
        core = short[short.slot.gt(0)]
        if (codes != picks.ts_code.tolist() or row['core'] != core.ts_code.tolist()
                or [p['limit'] for p in row['top']] != picks.limit.tolist()
                or [p['weight'] for p in row['top']] != picks.budget_fraction.round(9).tolist()):
            raise ValueError(f'batch mismatch at {cut}')
        checks.append(dict(delay_us=cut, fifth=core.iloc[4].ts_code, fifth_payoff=round(float(core.iloc[4].payoff), 9)))
    return checks


def analyze(directory: Path, capture: Path):
    import pyarrow as pa
    import pyarrow.parquet as pq
    pa.set_cpu_count(1)
    pa.set_io_thread_count(1)
    info, pre, models = inputs(directory)
    files = sorted(capture.glob('run-*/ticks-*.parquet'))
    if len(files) != 42 or len({p.parent for p in files}) != 1:
        raise ValueError('incomplete capture')
    frame = pd.concat([pq.read_table(p, use_threads=False).to_pandas(use_threads=False) for p in files],
                      ignore_index=True)
    if len(frame) != 186130:
        raise ValueError('capture rows')
    records = replay(frame, pre, models)
    return dict(research_only=True, dispatch=False, **{k: info[k] for k in ('day','signal','prepared','model_sha256')},
                candidates=len(pre), candidates_sha256=info['files']['candidates.parquet'], models=len(models),
                rows=len(frame), shards=len(files), capture_sha256=digest(''.join(digest(p.read_bytes()) for p in files).encode()),
                checks=crosscheck(frame, pre, models, records), results=records)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode', choices=('export', 'replay'))
    parser.add_argument('directory', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--capture', type=Path)
    args = parser.parse_args()
    if args.mode == 'export':
        export(args.directory, args.output)
    else:
        if not args.capture:
            parser.error('--capture required')
        _configure_offline()
        report = analyze(args.directory, args.capture)
        with args.output.open('x', encoding='utf-8') as f:
            json.dump(report, f, allow_nan=False)
        print(digest(args.output.read_bytes()))


if __name__ == '__main__':
    main()
