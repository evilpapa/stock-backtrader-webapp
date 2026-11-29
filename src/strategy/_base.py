from typing import Optional

import backtrader as bt

from src.execution_targets import export_backtrader_targets
from src.risk.mixin import RiskControlMixin
from src.risk.report import format_risk_summary
from src.utils.logs import logger


class BaseStrategy(RiskControlMixin, bt.Strategy):
	"""所有 Backtrader 策略共享的基础策略。

	通过 :class:`~src.risk.RiskControlMixin` 统一接入风控：子类只要定义
	``next``（或 ``next_open``），风控就会在策略逻辑之前自动执行，无需在
	策略内部书写任何风控代码。``risk_config`` 传入 :class:`~src.risk.RiskConfig`
	或同结构字典即可启用，缺省为关闭。
	"""

	_name = "base"
	# ``params`` 是 Backtrader 的参数注册接口，不能改为私有名称。
	params = (
		("print_log", False),  # 是否输出策略运行日志
		("risk_config", None),  # 风控参数（RiskConfig 或字典），None 表示关闭风控
	)

	def __init__(self):
		"""初始化订单、成交价格、手续费和风控状态。"""
		super().__init__()
		self.bar_executed = None
		self.buy_comm = None
		self.buy_price = None
		self.order = None
		self.pending_orders: dict[int, bt.OrderBase] = {}
		self.bought = False
		self.rebalance_counter = 0
		self._init_risk_control()

	def log(self, txt: str, dt: Optional[bt.datetime.date] = None, do_print: bool = False) -> None:
		"""按策略配置输出带交易日期的日志。"""
		if self.p.print_log or do_print:
			dt = dt or self.datas[0].datetime.date(0)
			logger.info("%s, %s" % (dt.isoformat(), txt))

	def _next_open(self):
		"""标记开盘决策上下文，导出时使用上一交易日信号和当前开盘价。"""
		self._execution_in_open = True
		try:
			return super()._next_open()
		finally:
			self._execution_in_open = False

	def _oncepost_open(self):
		"""Backtrader 向量化模式下的开盘决策上下文。"""
		self._execution_in_open = True
		try:
			return super()._oncepost_open()
		finally:
			self._execution_in_open = False

	def _track_order(self, order: bt.OrderBase | None) -> bt.OrderBase | None:
		"""登记订单，防止策略在订单进入终态前重复提交调仓请求。"""
		if order is not None:
			self._record_order_intent(order)
			self.order = order
			self.pending_orders[order.ref] = order
		return order

	def _record_order_intent(self, order: bt.OrderBase) -> None:
		"""在提交时记录目标持仓，保留决策时的价格、净值及信号日。"""
		if not hasattr(self, "execution_order_history"):
			self.execution_order_history = {}
			self._execution_order_refs = set()
		if order.ref in self._execution_order_refs:
			return
		self._execution_order_refs.add(order.ref)
		in_open = getattr(self, "_execution_in_open", False)
		day = self.datas[0].datetime.date(-1 if in_open else 0).isoformat()
		if day not in self.execution_order_history:
			self.execution_order_history[day] = {
				"equity": float(self.broker.getvalue()),
				"sizes": {data._name: float(self.getposition(data).size) for data in self.datas},
				"prices": {data._name: float(data.open[0] if in_open else data.close[0]) for data in self.datas},
			}
		self.execution_order_history[day]["sizes"][order.data._name] += float(order.created.size)

	def export_execution_targets(self, calendar, output_path, *, strategy_id=None, symbol_map=None):
		"""按真实交易日历导出本策略的下一交易日目标，供公共交易模块执行。"""
		return export_backtrader_targets(self, calendar, output_path,
			strategy_id=strategy_id, symbol_map=symbol_map)

	def _has_pending_orders(self) -> bool:
		"""返回当前是否仍有等待经纪商处理的订单。"""
		return bool(self.pending_orders)

	def notify_order(self, order: bt.OrderBase) -> None:
		"""处理订单生命周期通知，并记录成交价、手续费和订单状态。"""
		if order.status in [order.Submitted, order.Accepted, order.Partial]:
			# 订单已提交或已被经纪商接受，等待后续成交结果。
			return

		# 订单完成时记录成交信息；现金不足等情况可能导致订单被拒绝。
		if order.status in [order.Completed]:
			if order.isbuy():
				self.log(
					"BUY EXECUTED, Price: %.2f, Cost: %.2f, Comm %.2f"
					% (order.executed.price, order.executed.value, order.executed.comm)
				)

				self.buy_price = order.executed.price
				self.buy_comm = order.executed.comm
			else:  # 卖单成交
				self.log(
					"SELL EXECUTED, Price: %.2f, Cost: %.2f, Comm %.2f"
					% (order.executed.price, order.executed.value, order.executed.comm)
				)

			self.bar_executed = len(self)

		elif order.status in [order.Canceled, order.Margin, order.Rejected, order.Expired]:
			self.log("Order Canceled/Margin/Rejected")

		# 当前订单已进入终态，仅清理对应订单，不能误清理其他数据源的挂单。
		self.pending_orders.pop(order.ref, None)
		if self.order is not None and order.ref == self.order.ref:
			self.order = None

	def notify_trade(self, trade: bt.Trade) -> None:
		"""在交易闭合后记录毛利润和扣费后净利润。"""
		if not trade.isclosed:
			return

		self.log("OPERATION PROFIT, GROSS %.2f, NET %.2f" % (trade.pnl, trade.pnlcomm))

	def next(self) -> None:
		"""每根 K 线推进时的默认空实现，子类按策略逻辑覆盖。"""
		pass

	def stop(self) -> None:
		"""回测结束时输出策略参数、期末资产和风控摘要。"""
		params = [
			f"{k}_{v}"
			for k, v in self.p._getkwargs().items()
			if k not in {"print_log", "risk_config"}
		]
		self.log(
			"(%s %s) Ending Value %.2f" % (self._name, " ".join(params), self.broker.getvalue()),
			do_print=True,
		)
		self.log(format_risk_summary(self), do_print=True)
