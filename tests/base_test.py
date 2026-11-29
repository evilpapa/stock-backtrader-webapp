import unittest

import backtrader as bt
import backtrader.analyzers as btanalyzers
import numpy as np
import pandas as pd

from src.strategy._base import BaseStrategy
from src.utils.commission import ChinaStockCommission


class StrategyTest(unittest.TestCase):
	"""策略测试基类"""

	def setUp(self):
		"""用包含多轮涨跌的模拟日线设置回测环境。"""
		dates = pd.bdate_range("2024-01-02", periods=120)
		close = 100.0 + 10.0 * np.sin(np.arange(len(dates)) * 2.0 * np.pi / 30)
		bars = pd.DataFrame(
			{"open": close, "high": close + 1.0, "low": close - 1.0, "close": close, "volume": 10_000},
			index=dates,
		)

		self.cerebro = cerebro = bt.Cerebro()
		cerebro.adddata(bt.feeds.PandasData(dataname=bars))
		cerebro.broker.setcash(1000000)
		cerebro.broker.addcommissioninfo(ChinaStockCommission())
		cerebro.addsizer(bt.sizers.FixedSize, stake=100)

		cerebro.addanalyzer(btanalyzers.SharpeRatio, _name="sharpe")
		cerebro.addanalyzer(btanalyzers.DrawDown, _name="drawdown")
		cerebro.addanalyzer(btanalyzers.Returns, _name="returns")


def run_back_trader(cerebro: bt.Cerebro, strategy: type[BaseStrategy], **kwargs) -> pd.DataFrame:
	"""运行回测

	参数:
		cerebro: 回测引擎
		strategy: 策略类
		**kwargs: 策略参数

	返回:
		回测结果数据表
	"""
	# 添加优化策略
	cerebro.optstrategy(strategy, **kwargs)

	# 运行回测
	back = cerebro.run(maxcpus=1)

	# 处理回测结果
	par_list = []
	for x in back:
		# 收集策略参数
		par = []
		for param in kwargs.keys():
			par.append(x[0].params._getkwargs()[param])

		# 添加性能指标
		par.extend(
			[
				x[0].analyzers.returns.get_analysis()["rnorm100"],
				x[0].analyzers.drawdown.get_analysis()["max"]["drawdown"],
				x[0].analyzers.sharpe.get_analysis()["sharperatio"],
			]
		)
		par_list.append(par)

	# 创建结果数据框
	columns = list(kwargs.keys())
	columns.extend(["return", "dd", "sharpe"])
	par_df = pd.DataFrame(par_list, columns=columns)
	return par_df
