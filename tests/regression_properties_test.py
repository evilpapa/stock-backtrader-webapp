"""离线回归属性与证明范围，测试名中的短哈希对应历史提交。

行业矩阵：设日期 D 严格递增、非空值且时区一致，证券和行业为非空字符串。
由 lower_bound 定义，a <= D[i] < b 等价于 lb(a) <= i < lb(b)，缺 b 取 len(D)。
固定一个证券日，令 S 为已处理且覆盖该日的行业集合。归纳不变式为：空集编码 0，
单元素集 {x} 编码 code(x)+2，多元素集编码 1。初始为 0。加入行业 x 时，
0 先变为 x 的编码，相同编码不变，其他编码（含 1）变为 1，正好表示 S∪{x}。
不覆盖的区间不改变该格。故对任意有限输入，顺序和重复次数不影响输出，冲突不可逆；
仅单元素集返回行业。三标签穷举覆盖空、相同、不同、已冲突四类转移。

海龟：对非负整数风险股数 n、正整数手数 k，欧几里得除法 n=qk+r，0<=r<k，
故 qk 是不超过 n 的最大整手数。此结论不证明浮点风险预算或成交价格准确。

批量发布：两次 replace 之间故障产生 (新,旧)，否定跨文件原子性；不是单文件反例。
其他生成式测试检验有限输入，不构成对全系统、外部服务或并发调度的证明。
"""

import sqlite3
from datetime import datetime, timedelta, timezone
from itertools import product
from pathlib import Path
from random import Random
from types import SimpleNamespace
from unittest.mock import Mock, patch

import backtrader as bt
import pandas as pd
import pytest

from src.atomic_file import atomic_file_batch
from src.datahub.exceptions import StorageError
from src.datahub.models import DataRequest
from src.datahub.providers import qmt_cli
from src.datahub.providers.tushare import TushareProvider
from src.datahub.resource_lifecycle import close_resources
from src.datahub.storage import SQLiteRepository
from src.strategy._just_buy_hold import JustBuyHoldStrategy
from src.strategy.turtle_trading import TurtleTradingStrategy
from src.utils.datahub_client import DataHubClient
from src.utils.industry_history import build_industry_matrix
from src.utils.micro_cap_data import listing_matrix
from src.utils.small_cap_backtest import _yearly_returns
from src.utils.turtle_backtest import DEFAULT_LOT_SIZE


def test_industry_matches_active_set_under_permutations():
    random = Random(42)
    dates = pd.date_range('2020-01-01', periods=8)
    boundaries = [None, *dates]
    for _ in range(40):
        rows = [(random.choice('ABC'), random.choice('xyz'), random.choice(boundaries),
                 random.choice(boundaries)) for _ in range(20)]
        members = pd.DataFrame(rows, columns=['ts_code', 'l1_name', 'in_date', 'out_date'])
        actual = build_industry_matrix(members, dates[::-1].append(dates))
        pd.testing.assert_frame_equal(actual, build_industry_matrix(members.iloc[::-1], dates), check_freq=False)
        for day, symbol in product(dates, actual.columns):
            active = {name for code, name, start, end in rows if code == symbol and start is not None
                      and start <= day and (end is None or day < end)}
            value = actual.at[day, symbol]
            assert (value in active) if len(active) == 1 else pd.isna(value)


def test_a59d381_listing_age_uses_shanghai_calendar():
    days = pd.bdate_range('2024-01-01', periods=10)
    symbols = pd.Index(['000001.SZ'])
    for field, hour in product(('symbol', 'ts_code'), range(24)):
        instant = pd.Timestamp('2024-01-04', tz='UTC') + pd.Timedelta(hours=hour)
        frame = pd.DataFrame({field: symbols, 'list_date': [instant]})
        with patch('src.utils.micro_cap_data.read_frame', return_value=frame):
            actual = listing_matrix(days, symbols)
        expected = 3 + int(hour >= 16)
        assert actual.iloc[:, 0].tolist() == list(range(-expected, len(days) - expected))
        injected = listing_matrix(days, symbols, list_dates=frame.set_index(field).list_date)
        pd.testing.assert_frame_equal(actual, injected)


def test_18c6318_bulk_only_keeps_ascii_stock_codes():
    client = Mock()
    codes = [f'{prefix}.{market}' for prefix, market in product(
        ('000001', '12345', '1234567', '１２３４５６', '833243!1'), ('SH', 'BJ', 'SZ', 'sh', 'XX'))]
    client.stock_basic.return_value = pd.DataFrame({'ts_code': codes})
    provider = TushareProvider(pro_client=client)
    assert provider.get_stock_basic(DataRequest()).data.ts_code.tolist() == codes[:3]
    assert provider.get_stock_basic(DataRequest(symbols=('000001.SZ',))).data.ts_code.tolist() == codes


def test_d09d690_sqlite_constructor_closes_on_failure(tmp_path):
    for stage, cleanup_failure in product(('execute', 'commit'), (False, True)):
        connection = Mock()
        failure = sqlite3.OperationalError(stage)
        getattr(connection, stage).side_effect = failure
        if cleanup_failure:
            connection.close.side_effect = RuntimeError('cleanup')
        with patch('sqlite3.connect', return_value=connection), pytest.raises(StorageError) as caught:
            SQLiteRepository(tmp_path / 'test.db')
        assert caught.value.__cause__ is failure
        connection.close.assert_called_once()


def test_824b16c_cleanup_attempts_every_identity_once():
    for failures in product((False, True), repeat=3):
        resources = [Mock() for _ in failures]
        for index, fails in enumerate(failures):
            if fails:
                resources[index].close.side_effect = RuntimeError(str(index))
        sequence = [None, *resources, *reversed(resources)]
        if any(failures):
            with pytest.raises(RuntimeError, match=str(failures.index(True))):
                close_resources(sequence)
        else:
            close_resources(sequence)
        for resource in resources:
            resource.close.assert_called_once()


def test_a709599_local_time_round_trip(monkeypatch):
    output = {}
    monkeypatch.setattr(qmt_cli, '_ok', lambda data, **kwargs: output.update(data))
    for hour in range(24):
        instant = datetime(2024, 2, 29, hour, tzinfo=timezone(timedelta(hours=8)))
        args = SimpleNamespace(format='%Y-%m-%d %H:%M:%S', table=False)
        args.datetime_str = instant.strftime(args.format)
        qmt_cli.cmd_datetime_to_timetag(args)
        args.timetag = output['result']
        assert args.timetag == int(instant.timestamp()) * 1000
        qmt_cli.cmd_timetag_to_datetime(args)
        assert output['result'] == args.datetime_str


def test_2246a63_history_uses_extended_market_api():
    for symbol in ('000001.SZ', '600000.SH'):
        adapter = Mock(spec=['get_market_data_ex'])
        adapter.get_market_data_ex.return_value = {symbol: pd.DataFrame([dict(
            time='20240102', open=10, close=10, low=9, high=11, volume=100)])}
        client = DataHubClient(xtdata_client=adapter)
        try:
            client.history_ohlcv(symbol, '2024-01-02', '2024-01-03', dividend_type='qfq')
            assert adapter.get_market_data_ex.call_args.kwargs['stock_list'] == [symbol]
        finally:
            client.close()


def test_3d56fc6_turtle_floor_to_lot():
    for size, lot in product(range(301), (DEFAULT_LOT_SIZE, 10, 100)):
        strategy = SimpleNamespace(broker=Mock(), p=SimpleNamespace(risk_pct=0.5, lot_size=lot), atr=[1])
        strategy.broker.getvalue.return_value = 2 * size
        result = TurtleTradingStrategy._calculate_unit_size(strategy)
        assert result % lot == 0 and result <= size < result + lot
        if lot == DEFAULT_LOT_SIZE:
            assert result == size


def test_3a81c1e_buy_hold_captures_post_fill_gains():
    for price, gain in product((10, 100), (1, 3)):
        engine = bt.Cerebro()
        prices = [price, price, price + gain]
        frame = pd.DataFrame(dict.fromkeys(('open', 'high', 'low', 'close'), prices),
                             index=pd.date_range('2024-01-01', periods=3))
        engine.adddata(bt.feeds.PandasData(dataname=frame))
        engine.addstrategy(JustBuyHoldStrategy)
        engine.broker.setcash(10000)
        engine.broker.setcommission(commission=0.001)
        engine.run()
        assert engine.broker.getvalue() == pytest.approx(10000 + (9900 // price) * (gain - price * 0.001))


def test_yearly_compounding_matches_daily_product():
    for values in product((None, -1., -0.1, 0.2), repeat=3):
        daily = pd.DataFrame({'arm': values}, dtype=float, index=pd.date_range('2023-12-30', periods=3))
        expected = daily.groupby(daily.index.year).apply(lambda group: (1 + group).prod() - 1)
        pd.testing.assert_frame_equal(_yearly_returns(daily), expected.rename_axis('年份').reset_index())


def test_industry_transition_preserves_distinct_label_summary():
    labels = frozenset('ABC')
    for mask, incoming in product(range(8), labels):
        previous = {name for index, name in enumerate(sorted(labels)) if mask & (1 << index)}
        day = pd.Timestamp('2020-01-01')
        rows = [('symbol', name, day, None) for name in [*sorted(previous), incoming]]
        frame = pd.DataFrame(rows, columns=['ts_code', 'l1_name', 'in_date', 'out_date'])
        actual = build_industry_matrix(frame, pd.DatetimeIndex([day])).iat[0, 0]
        assert actual == incoming if previous <= {incoming} else pd.isna(actual)


def test_batch_atomicity_counterexample(tmp_path, monkeypatch):
    original = Path.replace
    for name in ('nav', 'metrics'):
        (tmp_path / name).write_text('old')

    def fail_second(source, target):
        if target.name == 'metrics':
            raise OSError('interrupted')
        return original(source, target)

    monkeypatch.setattr(Path, 'replace', fail_second)
    with pytest.raises(OSError, match='interrupted'), atomic_file_batch(tmp_path) as batch:
        for name in ('nav', 'metrics'):
            batch.path(name).write_text('new')
    assert [(tmp_path / name).read_text() for name in ('nav', 'metrics')] == ['new', 'old']
