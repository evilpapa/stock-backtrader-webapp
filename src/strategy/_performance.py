"""Compatibility API for the original daily performance calculator."""

import empyrical as ep

from src.strategy_evaluation import drawdown_from_returns, sortino_ratio, win_rate


class PerformanceCalculator:
	"""Keep the public daily metrics and Empyrical threshold conventions."""

	@staticmethod
	def annualized_return(returns):
		return ep.annual_return(returns)

	@staticmethod
	def annualized_volatility(returns):
		return ep.annual_volatility(returns)

	@staticmethod
	def sharpe_ratio(returns, risk_free=0.0):
		return ep.sharpe_ratio(returns, risk_free=risk_free)

	@staticmethod
	def max_drawdown(returns):
		return ep.max_drawdown(returns)

	@staticmethod
	def calmar_ratio(returns):
		annual_return = PerformanceCalculator.annualized_return(returns)
		max_drawdown = abs(PerformanceCalculator.max_drawdown(returns))
		return annual_return / max_drawdown if max_drawdown != 0 else 0

	@staticmethod
	def sortino_ratio(returns, required_return=0.0):
		return sortino_ratio(returns, required_return=required_return)

	win_rate = staticmethod(win_rate)
	calc_drawdown = staticmethod(drawdown_from_returns)
