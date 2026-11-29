from itertools import product

from src.strategy import MaCrossStrategy

from .base_test import StrategyTest, run_back_trader


class MaCrossStrategyTest(StrategyTest):
	"""双均线交叉策略测试。"""

	def test_ma(self):
		"""验证双均线交叉策略可在快慢线参数组合下完成回测。"""
		fast_lengths = range(1, 11, 5)
		slow_lengths = range(25, 35, 5)
		result = run_back_trader(
			self.cerebro,
			MaCrossStrategy,
			fast_length=fast_lengths,
			slow_length=slow_lengths,
		)

		self.assertCountEqual(zip(result["fast_length"], result["slow_length"]), product(fast_lengths, slow_lengths))
		self.assertFalse(result[["return", "dd"]].isna().any().any())
		self.assertTrue(result["dd"].gt(0).any())
