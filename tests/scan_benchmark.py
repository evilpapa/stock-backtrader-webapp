"""Time the uncached daily MA page workload from local simulated bars to chart options.

python -m tests.scan_benchmark
Excludes process startup, fixture generation, remote APIs, Streamlit and browser rendering.
"""

import gc
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter

import numpy as np
import pandas as pd

from src.backtest_ohlcv import to_backtrader_ohlcv
from src.charts.results import draw_result_bar
from src.charts.stock import draw_pro_kline
from src.utils.datahub_client import to_chinese_ohlcv
from src.utils.processing import BACKTRADER_METRIC_COLUMNS, run_backtrader
from src.utils.schemas import BacktraderParams, StrategyBase


def simulated_bars(count=5000, seed=42):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range('2005-01-03', periods=count)
    close = (50 * np.exp(rng.normal(0.0002, 0.012, count).cumsum())).round(2)
    opening = (close * rng.uniform(0.99, 1.01, count)).round(2)
    return pd.DataFrame(dict(date=dates, open=opening, close=close, high=np.maximum(opening, close),
                             low=np.minimum(opening, close), volume=rng.integers(100, 100000, count)))


def scan(path, runner):
    bars = pd.read_parquet(path)
    draw_pro_kline(to_chinese_ohlcv(bars)).get_options()
    feed = to_backtrader_ohlcv(bars, require_unique_sessions=False)
    strategy = StrategyBase(name='Ma', params={'maperiod': range(10, 31)})
    params = BacktraderParams(start_date=feed.index[0].date(), end_date=feed.index[-1].date(),
                              start_cash=100000, stake=100, commission_fee=0.001)
    ranked = runner(feed, strategy, params).sort_values(['score', 'return'], ascending=False, na_position='last')
    metrics = ['score', *BACKTRADER_METRIC_COLUMNS]
    chart = draw_result_bar(ranked[['maperiod', *metrics]], n_scors=len(metrics))
    return ranked, chart.get_options()['series']


def benchmark(reference, candidate):
    with TemporaryDirectory() as directory:
        path = Path(directory) / 'simulated.parquet'
        simulated_bars().to_parquet(path)
        timings = {'reference': [], 'candidate': []}
        for trial in range(3):
            pair = [('reference', reference), ('candidate', candidate)]
            results = {}
            for name, runner in pair[::(-1 if trial % 2 else 1)]:
                gc.collect()
                start = perf_counter()
                results[name] = scan(path, runner)
                timings[name].append(perf_counter() - start)
            pd.testing.assert_frame_equal(results['reference'][0], results['candidate'][0], check_exact=True)
            assert [item['data'] for item in results['reference'][1]] == [item['data'] for item in results['candidate'][1]]
        print(timings)
        print(f"{median(timings['reference']) / median(timings['candidate']):.2f}x")


if __name__ == '__main__':
    from src.utils.processing import _run_cerebro

    benchmark(_run_cerebro, run_backtrader)
