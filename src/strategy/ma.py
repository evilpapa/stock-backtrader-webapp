from math import fsum

import backtrader as bt
import numpy as np

from ._base import BaseStrategy


class MaStrategy(BaseStrategy):
	"""单均线择时策略：收盘价上穿均线买入，下穿均线卖出。"""

	_name = "Ma"
	params = (
		("maperiod", 15),  # 简单移动平均线周期
		("print_log", False),  # 是否输出策略运行日志
	)

	def __init__(self) -> None:
		"""初始化收盘价引用、订单状态和简单移动均线指标。"""
		super().__init__()
		# 保存主数据源收盘价引用，便于在逐根推进时读取当前价格。
		self.data_closes = self.datas[0].close

		# 添加简单移动平均线指标。
		self.sma = bt.indicators.SMA(self.datas[0], period=self.p.maperiod)

	@staticmethod
	def signals(close, average):
		return close > average, close < average

	@classmethod
	def daily_position(cls, close: np.ndarray, window: int) -> np.ndarray:
		"""收盘决策次日生效；均线附近按 Backtrader 的 fsum 顺序裁决平局。"""
		windows = np.lib.stride_tricks.sliding_window_view(close, window)
		average = windows.mean(axis=1)
		current = close[window - 1:]
		near = np.abs(current - average) <= average * (4 * window * np.finfo(float).eps)
		for index in np.flatnonzero(near):
			average[index] = fsum(windows[index]) / window
		buy, sell = cls.signals(current, average)
		latest = np.maximum.accumulate(np.where(buy | sell, np.arange(len(buy)), 0))
		position = np.zeros(len(close), dtype=bool)
		position[window:] = buy[latest[:-1]]
		return position

	def next(self) -> None:
		"""按收盘价与均线的相对位置生成买卖信号。"""
		# 记录当前收盘价，便于调试或回测日志追踪。
		self.log(f"Close, {self.data_closes[0]:.2f}")

		# 已有挂单时等待订单完成，避免重复提交。
		if self.order:
			return

		# 空仓时等待收盘价站上均线；持仓时等待收盘价跌破均线。
		buy, sell = self.signals(self.data_closes[0], self.sma[0])
		if not self.position and buy:
			self.log(f"BUY CREATE, {self.data_closes[0]:.2f}")
			self._track_order(self.buy(data=self.datas[0]))
		elif self.position and sell:
			self.log(f"SELL CREATE, {self.data_closes[0]:.2f}")
			self._track_order(self.close(data=self.datas[0]))
