from src.strategy import MaStrategy

from .base_test import StrategyTest, run_back_trader


class MaStrategyTest(StrategyTest):
	"""均线策略测试。"""

	def test_ma(self):
		"""验证均线策略可在参数优化范围内完成回测。"""
		periods = range(3, 31)
		result = run_back_trader(self.cerebro, MaStrategy, maperiod=periods)

		self.assertCountEqual(result["maperiod"], periods)
		self.assertFalse(result[["return", "dd"]].isna().any().any())
		self.assertTrue(result["dd"].gt(0).any())
