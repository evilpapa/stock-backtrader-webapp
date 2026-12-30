"""M1 post-auction research only. Separate from the terminal, no broker or ledger injection."""
from datetime import date, datetime, time
from hashlib import sha256
import json
from pathlib import Path
import tempfile
from zoneinfo import ZoneInfo

from .terminal_read import require

REFERENCE = 1_000_000  # Same fictional empty wallet as the synthetic trial.
STRATEGY = 'attack_husky_milestone_1'


def digest(path):
    with path.open('rb') as f:
        h = sha256()
        for block in iter(lambda: f.read(1024 * 1024), b''):
            h.update(block)
        return h.hexdigest()


def check_day(day, now):
    require(date.fromisoformat(day).isoformat() == day and day == now.date().isoformat()
            and now.time() >= time(9, 26), '只允许上海当日竞价结束后复算，不补单')


def build_orders(picks, day, simulated):
    from src.utils.attack_husky_live import plan_auction_buy_orders
    require(len(picks) <= 5 and (picks.empty or (picks.date.eq(day).all() and picks.ts_code.is_unique
            and picks.position.is_unique and picks.position.between(1, 5).all())), '候选日期、数量或排序异常')
    planned = plan_auction_buy_orders(picks, trade_date=day, prev_nav=REFERENCE, available_cash=REFERENCE,
                                      fee_fn=lambda n: max(5., n * .0000854), prefix='shadow')
    rows = []
    for p in planned:
        amount = round(p.quantity * p.limit_price, 2)
        rows.append(dict(client_id=p.client_id, symbol=p.symbol, rank=p.position, deep=p.is_deep,
                         side='buy', order_type='limit', quantity=p.quantity, limit_price=p.limit_price,
                         notional=amount, estimated_fee=round(p.allocated_cash - amount, 2),
                         allocated_cash=p.allocated_cash, budget_fraction=p.budget_fraction,
                         dispatch=False, cancel=False, executable=False))
    def signature(items):
        return sorted((r['symbol'], r['quantity'], r['limit_price']) for r in items)
    require(signature(simulated) == signature(rows), '影子计划与隔离回放不一致')
    return rows


def replay(day):
    check_day(day, datetime.now(ZoneInfo('Asia/Shanghai')))
    import pandas as pd
    from src.utils.auction_replay import find_auction_csv, run_auction_replay, PAPER_STATE_DIR
    tag = day.replace('-', '')
    meta = PAPER_STATE_DIR / f'premarket_{tag}.json'
    inputs = [meta, meta.with_suffix('.duckdb'), find_auction_csv(day)[1]]
    fingerprints = {p.name: digest(p) for p in inputs}
    info = json.loads(meta.read_text())
    require(info['trade_date'] == day and info['models_verified'] == 17, '盘前模型未通过')
    with tempfile.TemporaryDirectory(prefix='shadow-m1-') as tmp:
        # Only the offline simulator receives simulated instructions. Never reuse its fill prices as limits.
        report = run_auction_replay(variants=('milestone-1',), trade_date=day, capital=REFERENCE,
                                    account_id='synthetic', output_dir=Path(tmp))
        result, = report['results']
        require(report['passed'] and result['strategy_id'] == STRATEGY and result['trade_date'] == day
                and info['signal_date'] == result['signal_date'] < day and report['csv_stream_rows'] > 0
                and all(digest(p) == fingerprints[p.name] for p in inputs), '回放未通过或输入发生变化')
        path = Path(tmp) / STRATEGY / f'picks_{tag}.csv'
        picks = pd.read_csv(path, float_precision='round_trip')
        fingerprints[path.name] = digest(path)
        orders = build_orders(picks, day, result['execution']['orders'])
        return dict(source='post_auction_replay', trade_date=day, signal_date=result['signal_date'],
                    strategy_id=STRATEGY, instance_id='live-husky', models_verified=17,
                    csv_stream_rows=report['csv_stream_rows'], input_sha256=fingerprints,
                    reference_yuan=REFERENCE, live_budget_yuan=None, simulated_limits_match=True,
                    orders=orders, sell_orders=[], owned_positions=0,
                    notional=round(sum(o['notional'] for o in orders), 2),
                    estimated_cost=round(sum(o['allocated_cash'] for o in orders), 2))


def protect(plan, receipt):
    reasons = ['shadow_only', 'auction_closed', 'no_approved_budget', 'order_permission_off']
    if not receipt['covered']:
        reasons.append('reference_cost_exceeds_cash')
    if receipt['frozen']:
        reasons.append('frozen_cash')
    if receipt['orders_rows'] or receipt['trades_rows']:
        reasons.append('unattributed_activity')
    for row, conflict in zip(plan['orders'], receipt['protected'], strict=True):
        row['blocked_by'] = reasons + (['unassigned_symbol'] if conflict else [])
    plan['unassigned_positions'] = receipt['positions_rows']
    plan['conflicts'] = sum(receipt['protected'])
