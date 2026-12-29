"""Shanghai wall-clock scheduler for isolated fixed-input paper sessions only."""
from contextlib import closing
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
import time

from deploy.trading.docker import kiri_service as service, strategy_drill as drill
from deploy.trading.docker.recovery_drill import counter_snapshot, require, write_once
from src.trading import ExecutionEngine, PaperBroker, PortfolioLedger, Quote
from src.trading.deployment import HUSKY, SMALL
from src.trading.nav import nav_fields
from src.trading.risk import RiskBook

TZ = timezone(timedelta(hours=8))
# Explicit simulation enrollment. No market calendar lookup or cross-year rollover.
DAYS = ('2026-12-25', '2026-12-28', '2026-12-29', '2026-12-30', '2026-12-31')
JOBS = (
    ('073000', '082000', 'preflight'), ('083000', '084500', 'small_prepare'),
    ('083500', '085000', 'husky_prepare'), ('090000', '091000', 'morning'),
    ('091930', '092000', 'collect'), ('092457', '092500', 'auction'),
    ('093030', '093130', 'sell'), ('093100', '093200', 'execute'),
    ('100000', '100100', 'resume_am'), ('133000', '133100', 'resume_pm'),
    ('145000', '145100', 'small_cleanup'), ('145300', '145400', 'husky_cleanup'),
    ('151000', '152500', 'small_check'), ('151500', '153000', 'husky_check'),
    ('160000', '161500', 'small_final'), ('160500', '162000', 'husky_final'),
    ('163000', '164500', 'archive'),
)
ACCOUNT = drill.ACCOUNT
REFERENCE = 'a3592e65afd6f9ea107876cbb0e7e1d575def0ccfe40c558e45dc2ba45d6e1b2'


def read(path):
    return json.loads(path.read_bytes())


def local_now():
    return datetime.now(TZ)


def plan(db, app, expected):
    with TemporaryDirectory() as folder:
        for pattern in drill.husky.MODEL_SPECS.values():
            path = Path(folder) / pattern.format(year=2026)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes((app / 'fixture.txt').read_bytes())
        models = drill.husky.load_frozen_models(Path(folder), 2026)
    picks, ranking = drill.husky.score_milestone_1_candidates(*drill.auction_market(), models)
    items = drill.husky.plan_auction_buy_orders(picks, trade_date=drill.DAY, prev_nav=drill.CAPITAL,
                                                 available_cash=drill.CAPITAL, fee_fn=db.fee)
    require(ranking.ts_code.tolist() == expected[HUSKY]['ranking'] and len(items) == 5, 'auction mismatch')
    return [dict(client_id=p.client_id, symbol=p.symbol, side='buy', quantity=p.quantity,
                 limit_price=p.limit_price, price=p.t0_meta['indicative']) for p in items]


def execute(folder, db, expected, strategy, guard):
    received = []
    orders = expected[strategy]['orders']

    class Counter(PaperBroker):
        def submit(self, order):
            guard()
            require(vars(order) == orders[len(self.requests)], 'order mismatch')
            return super().submit(order)

        def poll(self):
            events = super().poll()
            received.extend(asdict(event) for event in events)
            return events

    broker = Counter(ACCOUNT)
    require(not db.orders(ACCOUNT, strategy), 'existing orders')
    with closing(ExecutionEngine(db, broker, strategy)) as engine:
        if strategy == HUSKY:
            at = datetime.fromisoformat(drill.DAY + 'T09:24:57+08:00')
            batch = read(folder / 'collect.json')['result']
            quotes = {o['symbol']: Quote(o['symbol'], o.pop('price'), at, 'mock') for o in batch}
            guard()
            engine.submit_order_batch(batch, quotes, now=at, allow_call_auction=True)
            engine.sync()
        else:
            at = datetime.fromisoformat(drill.DAY + 'T09:31:00+08:00')
            signal = read(folder / 'small_prepare.json')['result']
            weights = signal['weights']
            quotes = {s: Quote(s, 10., at, 'mock') for s in weights}
            guard()
            result = engine.rebalance(weights, quotes, signal_date=signal['signal_date'], trade_date=drill.DAY, now=at)
            require(result['status'] == 'completed', 'incomplete rebalance')
        require(drill._fills(db, broker, strategy) == orders, 'unexpected paper fills')
    return dict(accepted=list(broker.requests), events=received)


def reconcile(folder, db, expected):
    receipts = [read(folder / (name + '.json'))['result'] for name in ('auction','execute')]
    payload = {key: receipts[0][key] + receipts[1][key] for key in ('accepted','events')}
    snapshot, _ = counter_snapshot(payload, expected, db.fee)
    report = db.reconciliation(ACCOUNT, snapshot)
    require(report['ok'] and not report['unallocated_positions'] and
            abs(report['allocated_cash'] - report['broker_cash_and_frozen']) < 1e-6, 'counter mismatch')
    balances = service.reconcile(db, expected)
    at = datetime.fromisoformat(drill.DAY + 'T15:00:00+08:00')
    marks = {p['symbol']: Quote(p['symbol'], p['price'], at, 'mock') for p in snapshot['positions']}
    for strategy in (SMALL, HUSKY):
        with closing(ExecutionEngine(db, PaperBroker(ACCOUNT), strategy)) as engine:
            row = dict(engine.snapshot(marks), initial_cash=drill.CAPITAL, **db.allocations(ACCOUNT).capital(strategy))
            balances[strategy].update(nav_fields(row))
    return balances


def stage(folder, name, app, guard):
    require(service.digest(app / 'x86.json') == REFERENCE, 'reference changed')
    expected = read(app / 'x86.json')['decisions']
    require(service.digest(app / 'fixture.txt') == expected['model_sha256'], 'model changed')
    path = folder / 'sim' / service.ALIAS / 'portfolios.sqlite'
    if name == 'preflight':
        require(not path.exists(), 'nonempty ledger')
    with closing(PortfolioLedger(path, existing_only=name != 'preflight')) as db:
        require(not db.account_unresolved(ACCOUNT) and not db.has_unresolved_cancellation(ACCOUNT), 'pending orders')
        if name == 'preflight':
            for strategy in (SMALL, HUSKY):
                db.create_portfolio(ACCOUNT, strategy, drill.CAPITAL, drill.DAY)
            return dict(reference=REFERENCE, model=expected['model_sha256'], fixture_day=drill.DAY)
        if name == 'small_prepare':
            signal = drill.small_signal()
            require(signal.target_weights == expected[SMALL]['weights'], 'signal mismatch')
            return dict(weights=signal.target_weights, signal_date=str(signal.signal_date))
        if name == 'husky_prepare':
            market, ticks, _ = drill.auction_market()
            require(len(market) and len(ticks), 'empty market')
            return dict(candidates=len(market), model=expected['model_sha256'])
        if name == 'morning':
            require(len(db.wallets()) == 2 and all(w['cash'] == drill.CAPITAL for w in db.wallets()), 'wallet mismatch')
            return dict(wallets=2, broker='PaperBroker')
        if name == 'collect':
            return plan(db, app, expected)
        if name in ('auction', 'execute'):
            return execute(folder, db, expected, HUSKY if name == 'auction' else SMALL, guard)
        if name == 'sell':
            require(not any(p['sellable'] for p in db.positions(ACCOUNT, HUSKY).values()), 'unexpected sellable')
            return dict(sellable=0)
        balances = reconcile(folder, db, expected)
        if name != 'archive':
            return dict(balances=balances, pending=0)
        write_once(path.with_name('bindings.json'), service.registration(service.load_manifest(service.MANIFEST)))
        RiskBook(db, ACCOUNT).change(mode='emergency_stop', operator='drill', reason='end of session')
    copy = folder / 'backup.sqlite'
    require(not copy.exists(), 'backup exists')
    with closing(sqlite3.connect(path.as_uri() + '?mode=ro', uri=True)) as src, closing(sqlite3.connect(copy)) as dst:
        src.backup(dst)
        require(dst.execute('pragma integrity_check').fetchall() == [('ok',)], 'backup failed')
    return dict(balances=balances, pending=0, mode='emergency_stop', backup=service.digest(copy))


def tick(root, app, clock=local_now):
    now = clock()
    day = now.date().isoformat()
    key = now.strftime('%H%M%S')
    if day > DAYS[-1]:
        return 'expired', 0
    for prior in DAYS:
        if prior >= day:
            break
        require((root / prior / 'archive.json').is_file(), 'previous archive missing')
    if day not in DAYS:
        return 'waiting', 0
    folder = root / day
    folder.mkdir(exist_ok=True)
    for i, (start, end, name) in enumerate(JOBS):
        output = folder / (name + '.json')
        claim = folder / (name + '.started')
        if output.exists():
            require(claim.exists() and key >= start, 'clock rollback or missing claim')
            continue
        require(not claim.exists(), 'interrupted stage')
        if key < start:
            return ('running' if i else 'waiting'), i

        def guard():
            current = clock()
            require(current.date() == now.date() and start <= current.strftime('%H%M%S') < end, 'expired stage')

        write_once(claim, {'at': now.isoformat()})
        guard()
        result = stage(folder, name, app, guard)
        tmp = folder / (name + '.pending')
        write_once(tmp, dict(stage=name, started=now.isoformat(), ended=clock().isoformat(), result=result))
        tmp.replace(output)
        return ('complete' if i + 1 == len(JOBS) else 'running'), i + 1
    return 'complete', len(JOBS)


def smoke(root, app):
    # Only called against an empty, disposable filesystem. Never point at a scheduled session.
    require(not any(root.iterdir()), 'smoke requires an empty folder')
    for start, _, name in JOBS:
        now = datetime.strptime(DAYS[0] + start, '%Y-%m-%d%H%M%S').replace(tzinfo=TZ)
        state, count = tick(root, app, lambda: now)
        require((root / DAYS[0] / (name + '.json')).exists(), name)
    require((state, count) == ('complete', len(JOBS)), 'incomplete replay')
    print(json.dumps(dict(stages=count, **read(root / DAYS[0] / 'archive.json')['result'])))


def run(root, app):
    with (root / 'scheduler.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        last, written = None, 0.
        while True:
            try:
                state, completed = tick(root, app)
            except Exception as error:
                state, completed = 'failed', 0
                if last != (state, completed):
                    print('session stopped', local_now().isoformat(), type(error).__name__, str(error)[:120], flush=True)
            if last != (state, completed) or time.monotonic() - written >= 5:
                tmp = root / 'heartbeat.tmp'
                tmp.write_text(json.dumps(dict(source='paper-daily-v1', time=int(time.time()),
                                               state=state, completed=completed)))
                tmp.replace(root / 'heartbeat.json')
                last, written = (state, completed), time.monotonic()
            time.sleep(.2 if '092450' <= local_now().strftime('%H%M%S') <= '092500' else 2)


if __name__ == '__main__':
    os.umask(0o077)
    if sys.argv[1:] == ['smoke']:
        smoke(Path('/daily'), service.APP)
    elif sys.argv[1:] == ['run']:
        run(Path('/daily'), service.APP)
    else:
        raise SystemExit('expected run or smoke')
