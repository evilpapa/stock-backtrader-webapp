from contextlib import closing
from importlib import import_module

import backtrader as bt
import backtrader.analyzers as btanalyzers
import numpy as np
import pandas as pd

from src.strategy_evaluation import SCORE_COLUMNS, SCORE_VERSION, evaluate_returns

from .logs import logger
from .datahub_client import DataHubClient, to_chinese_ohlcv
from .schemas import BacktraderParams, MarketDataParams, StrategyBase

BACKTRADER_METRIC_COLUMNS = ("return", "total_return", "dd", "sharpe", "calmar", "annual_volatility")
BACKTRADER_PERIODS = {
    "1d": (bt.TimeFrame.Days, 252),
    "1w": (bt.TimeFrame.Weeks, 52),
    "1mon": (bt.TimeFrame.Months, 12),
}


def load_stock_ohlcv(market_data_params: MarketDataParams) -> pd.DataFrame:
    """读取单标的 OHLCV 及其溯源属性，查询结束后关闭客户端。"""
    with closing(DataHubClient(
        token=market_data_params.tushare_token or None,
        timeout=market_data_params.tushare_timeout,
    )) as client:
        return client.history_ohlcv(
            symbol=market_data_params.symbol,
            period=market_data_params.period,
            start_date=market_data_params.start_date,
            end_date=market_data_params.end_date,
            dividend_type=market_data_params.dividend_type,
        )


def gen_stock_df(market_data_params: MarketDataParams) -> pd.DataFrame:
    """保留旧调用方使用的中文 OHLCV 和空表格式。"""
    bars = load_stock_ohlcv(market_data_params)
    return pd.DataFrame() if bars.empty else to_chinese_ohlcv(bars)


def run_backtrader(
    stock_df: pd.DataFrame, strategy: StrategyBase, bt_params: BacktraderParams, *, period: str = "1d", with_history=False
) -> pd.DataFrame | tuple[pd.DataFrame, pd.DataFrame]:
    """运行参数寻优并为每组回测参数生成评分。"""
    if period == '1d' and strategy.name == 'Ma' and set(strategy.params) == {'maperiod'}:
        result = _daily_ma_scan(stock_df, strategy.params['maperiod'], bt_params, with_history=with_history)
        if result is not None:
            return result
    return _run_cerebro(stock_df, strategy, bt_params, period=period, with_history=with_history)


def _daily_ma_scan(frame, windows, params, *, with_history=False):
    """仅加速标准日线固定股数扫描；无法证明全额成交时整组交还 Cerebro。"""
    from src.risk.report import format_risk_summary
    from src.strategy.ma import MaStrategy

    if not isinstance(windows, (list, tuple, range)) or not windows or not frame.columns.is_unique:
        return None
    if not 0 < params.stake <= 2**53 or not 0 < params.start_cash < np.inf or not 0 <= params.commission_fee < 1:
        return None
    dates = pd.DatetimeIndex(pd.to_datetime(frame['date']))
    if dates.tz or not dates.is_normalized or not dates.is_monotonic_increasing or not dates.is_unique:
        return None
    if not 1678 <= params.start_date.year <= params.end_date.year <= 2261:
        return None
    bounds = dates.slice_indexer(str(params.start_date), str(params.end_date))
    sample = frame.iloc[bounds]
    if any(type(window) is not int or not 1 <= window <= min(len(sample), 512) for window in windows):
        return None
    if not all(column in frame and frame[column].dtype.kind in 'ifu' and not frame[column].hasnans
               for column in ('open', 'high', 'low', 'close', 'volume')):
        return None
    opening, close = sample[['open', 'close']].to_numpy(dtype=float).T
    if not all(np.isfinite(prices).all() and prices.min() > 0 for prices in (opening, close)):
        return None
    rows, endings = [], []
    for window in windows:
        position = MaStrategy.daily_position(close, window)
        equity = _fixed_size_equity(opening, close, position, params)
        if equity is None:
            return None
        endings.append(equity[-1])
        returns = np.r_[0., equity[1:] / equity[:-1] - 1.]
        rows.append(_metric_row({'maperiod': window}, returns, BACKTRADER_PERIODS['1d'][1]))
    day = dates[bounds][-1].date()
    for window, value in zip(windows, endings):
        logger.info(f'{day}, (Ma maperiod_{window}) Ending Value {value:.2f}')
        logger.info(f'{day}, {format_risk_summary(None)}')
    results = pd.DataFrame(rows, columns=['maperiod', *BACKTRADER_METRIC_COLUMNS, *SCORE_COLUMNS])
    if not with_history:
        return results
    ranked = results.sort_values(['score', 'return'], ascending=False)
    position = MaStrategy.daily_position(close, int(ranked.iloc[0]['maperiod']))
    history = pd.DataFrame({'date': dates[bounds], 'value': _fixed_size_equity(opening, close, position, params),
                            'close': close, 'position': position * params.stake})
    return ranked, history


def _fixed_size_equity(opening, close, position, params):
    """按券商的本金、盈亏、佣金顺序记现金，按收盘标记未实现盈亏。"""
    size = params.stake
    fee = size * params.commission_fee
    trades = np.flatnonzero(np.diff(position, prepend=False))
    buys, sells = trades[::2], trades[1::2]
    entry = opening[buys[:len(sells)]]
    flows = np.zeros((len(close), 2))
    flows[0, 0] = params.start_cash
    flows[buys, 0] = -size * opening[buys]
    flows[sells, 0] = size * entry + size * (opening[sells] - entry)
    flows[trades, 1] = -fee * opening[trades]
    cash = flows.cumsum()[1::2]
    submitted = close[buys - 1]
    if (cash < 0).any() or (cash[buys - 1] - size * submitted - fee * submitted < 0).any():
        return None
    last_buy = np.zeros(len(close), dtype=np.intp)
    last_buy[buys] = buys
    np.maximum.accumulate(last_buy, out=last_buy)
    pnl = size * (close - opening[last_buy])
    equity = cash + np.where(position, (size * close - pnl) + pnl, 0.0)
    if not np.isfinite(equity).all() or (equity <= 0).any():
        return None
    return equity


class _PortfolioHistory(bt.Analyzer):
    def next(self):
        self.rets[self.data.datetime.datetime()] = (
            self.strategy.broker.getvalue(), self.data.close[0], self.strategy.position.size
        )


def _run_cerebro(stock_df, strategy, bt_params, *, period='1d', with_history=False):
    timeframe, periods_per_year = BACKTRADER_PERIODS[period]
    # Backtrader 需要以日期作为数据源索引。
    stock_df = stock_df.set_index(pd.to_datetime(stock_df["date"]))

    # 将页面上传入的行情 DataFrame 包装为 Backtrader 数据源。
    data = bt.feeds.PandasData(
        dataname=stock_df, fromdate=bt_params.start_date, todate=bt_params.end_date, timeframe=timeframe
    )

    # 初始化回测引擎并设置资金、佣金与固定手数。
    cerebro = bt.Cerebro()
    cerebro.adddata(data)
    cerebro.broker.setcash(bt_params.start_cash)
    cerebro.broker.setcommission(commission=bt_params.commission_fee)
    cerebro.addsizer(bt.sizers.FixedSize, stake=bt_params.stake)

    cerebro.addanalyzer(btanalyzers.TimeReturn, _name="period_returns", timeframe=timeframe)
    if with_history:
        cerebro.addanalyzer(_PortfolioHistory, _name='portfolio_history')

    # 策略名称来自配置和表单，需要在运行时解析到具体策略类。
    try:
        strategy_cli = getattr(import_module("src.strategy"), f"{strategy.name}Strategy")
        cerebro.optstrategy(strategy_cli, **strategy.params)
    except (ImportError, AttributeError) as e:
        logger.error(f"策略导入失败: {e}")
        raise ValueError(f"无法找到策略: {strategy.name}Strategy")

    # 固定单进程执行，避免 Streamlit 缓存环境下的多进程序列化问题。
    back = cerebro.run(maxcpus=1)

    rows = []
    for result, in back:
        returns = list(result.analyzers.period_returns.get_analysis().values())
        params = {name: result.params._getkwargs()[name] for name in strategy.params}
        rows.append(_metric_row(params, returns, periods_per_year))
    results = pd.DataFrame(rows, columns=[*strategy.params, *BACKTRADER_METRIC_COLUMNS, *SCORE_COLUMNS])
    if not with_history:
        return results
    ranked = results.sort_values(['score', 'return'], ascending=False)
    if ranked.empty:
        return ranked, pd.DataFrame()
    values = back[ranked.index[0]][0].analyzers.portfolio_history.get_analysis()
    history = pd.DataFrame.from_dict(values, orient='index', columns=['value', 'close', 'position'])
    return ranked, history.rename_axis('date').reset_index()


def _metric_row(params, returns, periods_per_year):
    evaluation = evaluate_returns(returns, periods_per_year)
    metrics = evaluation.metrics
    annual, drawdown = metrics['annual_return'], metrics['max_drawdown']
    return params | {
        'return': annual * 100 if annual is not None else None,
        'total_return': metrics['total_return'],
        'dd': abs(drawdown) * 100 if drawdown is not None else None,
        'sharpe': metrics['sharpe'], 'calmar': metrics['calmar'],
        'annual_volatility': metrics['annual_volatility'],
    } | evaluation.scoring | {'score_version': SCORE_VERSION}
