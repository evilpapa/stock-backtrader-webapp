"""日线全额成交模型的归纳依据：初始空仓且现金为本金。
若第 t 日持仓等于此前最后一次非平局指令，则平局不变，严格大小比较
分别将下一日持仓置一或零；故前缀最后非平局索引给出相同仓位，且不读未来。
变位必从买开始交替，故第 k 次卖出的成本来自第 k 次买入。逐日按相同
顺序加减本金、已实现损益和佣金，现金相等，按同一收盘价估值则权益相等。
该论证以信号相同且订单不被拒绝为前提，不证明任意浮点输入的均线等价。
"""

from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from src.strategy.ma import MaStrategy
from src.utils import processing
from src.utils.schemas import BacktraderParams, StrategyBase
from tests.scan_benchmark import simulated_bars


@pytest.mark.parametrize('seed', range(10))
def test_daily_returns_match_cerebro(seed):
    bars = simulated_bars(64, seed)
    bars.loc[12:25, 'close'] = 49.1
    bars.loc[30, 'open'] *= 1.5
    strategy = StrategyBase(name='Ma', params={'maperiod': [7, 1, 3, 7]})
    params = BacktraderParams(start_date=bars.date.iloc[seed], end_date=bars.date.iloc[-3],
                              start_cash=100000, stake=1 + seed * 37, commission_fee=seed / 10000)
    with patch.object(processing, 'evaluate_returns', wraps=processing.evaluate_returns) as evaluate:
        expected = processing._run_cerebro(bars, strategy, params)
        with patch.object(processing, '_run_cerebro', side_effect=AssertionError):
            actual = processing.run_backtrader(bars, strategy, params)
    paths = [call.args[0] for call in evaluate.call_args_list]
    np.testing.assert_array_equal(paths[:4], paths[4:])
    pd.testing.assert_frame_equal(actual, expected, check_exact=True)
    close = bars.close.to_numpy()
    for window in range(1, 12):
        prefix = MaStrategy.daily_position(close[:32], window)
        np.testing.assert_array_equal(prefix, MaStrategy.daily_position(close, window)[:32])


@pytest.mark.parametrize('price,opening', [(110, 90), (90, 110)])
def test_margin_rejection_falls_back(price, opening):
    bars = simulated_bars(5)
    bars.loc[1, 'close'] = price
    bars.loc[2, 'open'] = opening
    params = BacktraderParams(start_date=bars.date.iloc[0], end_date=bars.date.iloc[-1],
                              start_cash=100, stake=1, commission_fee=0)
    strategy = StrategyBase(name='Ma', params={'maperiod': [2]})
    with patch.object(processing, '_run_cerebro', wraps=processing._run_cerebro) as fallback:
        processing.run_backtrader(bars, strategy, params)
        fallback.assert_called_once()
