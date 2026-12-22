"""全天候多资产策略，收盘生成信号，下一交易日开盘估值和交易。"""

from __future__ import annotations

import backtrader as bt
import numpy as np
import pandas as pd

from ._base import BaseStrategy
from .cycle_agnostic_core import (
	DEFAULT_BUCKET_MAP,
	AllocationResult,
	_aggregate,
	_finite,
	_positive_int,
	compute_cycle_agnostic_allocation,
	evaluate_drift_trigger,
	plan_open_rebalance_orders,
)


class CycleAgnosticStrategy(BaseStrategy):
	"""通过 cheat_on_open 执行静态、逆波动、风险预算或 HRP 配置。"""

	_name = "cycle_agnostic"
	params = (
		("asset_buckets", None),  # 数据源名称到风险桶的映射，默认按 ETF 代码识别
		("allocator", "risk_budget"),  # 配置器：fixed、inv_vol、risk_budget、hrp
		("cov_method", "ledoit_wolf_cc"),  # 日协方差：sample、ewma、ledoit_wolf_cc
		("lookback_days", 126),  # 收益率回看交易日数
		("ewma_halflife", 42),  # 指数加权半衰期
		("cash_bucket", "cash"),  # 现金或货币基金桶名
		("cash_reserve", 0.10),  # 动态配置最低现金比例
		("static_bucket_weights", None),  # 静态配置或样本不足时的先验桶权重
		("risk_budgets", None),  # 各风险桶的相对风险预算
		("bucket_bounds", None),  # 各风险桶的权重上下限
		("intra_bucket_weights", None),  # 桶内标的相对权重
		("vol_floor", 0.02),  # 定权时的年化波动率下限
		("target_vol", 0.07),  # 目标年化波动率，None 或非正数关闭
		("trend_ma_window", 0),  # 趋势均线窗口，0 关闭
		("trend_buckets", ("growth_equity", "commodities")),  # 应用趋势降波的桶
		("trend_scale", 0.5),  # 跌破均线时的权重乘数
		("rebalance_mode", "monthly_target_plus_band"),  # 漂移带、定期或定期更新目标并检查漂移带
		("band", 0.40),  # 相对漂移幅度
		("trigger_scope", "bucket"),  # 按桶或单个资产检查漂移
		("rebalance_interval_days", 21),  # 固定间隔交易日数
		("use_month_start", True),  # 按每月首个交易日更新目标
		("vol_breach_override", True),  # 波动骤升时允许立即降险
		("vol_override_delta", 0.10),  # 保护性降险所需的缩放降幅
		("lot_size", 100),  # 每手份数
		("commission_rate", 0.0000854),  # 预估交易佣金率
		("min_commission", 5.0),  # 单笔最低佣金
		("slippage_rate", 0.0),  # 单边滑点缓冲
		("min_trade_value", 0.0),  # 最小调仓金额
	)

	def __init__(self) -> None:
		super().__init__()
		p = self.p
		self._feeds = {data._name or f"data{i}": data for i, data in enumerate(self.datas)}
		mapping = DEFAULT_BUCKET_MAP if p.asset_buckets is None else p.asset_buckets
		if len(self._feeds) != len(self.datas) or not isinstance(mapping, dict) or self._feeds.keys() - mapping.keys():
			raise ValueError("asset_buckets 必须覆盖所有数据源且名称唯一")
		self.asset_buckets = {name: mapping[name] for name in self._feeds}
		if p.rebalance_mode not in ("band", "periodic", "monthly_target_plus_band"):
			raise ValueError(f"未知 rebalance_mode: {p.rebalance_mode}")
		if not _positive_int(p.rebalance_interval_days):
			raise ValueError("rebalance_interval_days 必须为正整数")
		if not isinstance(p.use_month_start, bool) or not isinstance(p.vol_breach_override, bool):
			raise ValueError("use_month_start 和 vol_breach_override 必须为布尔值")
		if not _finite(p.vol_override_delta) or not 0 <= p.vol_override_delta <= 1:
			raise ValueError("vol_override_delta 必须在 [0, 1] 内")
		self._allocation_params = {
			key: getattr(p, key) for key in (
				"allocator", "cov_method", "lookback_days", "ewma_halflife", "cash_bucket", "cash_reserve",
				"static_bucket_weights", "risk_budgets", "bucket_bounds", "intra_bucket_weights", "vol_floor",
				"target_vol", "trend_ma_window", "trend_buckets", "trend_scale",
			)
		}
		self._order_params = {
			key: getattr(p, key) for key in (
				"lot_size", "commission_rate", "min_commission", "slippage_rate", "min_trade_value",
			)
		}
		# 共用纯函数的参数校验，初始化时即拒绝非法配置。
		compute_cycle_agnostic_allocation(pd.DataFrame(), self.asset_buckets, **self._allocation_params)
		evaluate_drift_trigger({}, {}, self.asset_buckets, band=p.band, trigger_scope=p.trigger_scope)
		plan_open_rebalance_orders(0.0, {}, {}, {}, **self._order_params)
		self._target: AllocationResult | None = None
		self._last_update_bar = 0
		self._last_update_month = None
		self._last_trade_scale = 1.0
		self.rebalance_history: list[dict] = []
		self.trade_log: list[dict] = []
		self.daily_diagnostics: list[dict] = []
		self.first_trade_date: str | None = None

	def _allocation(self) -> AllocationResult:
		# get 的右端点为 ago（含），取 lookback_days 个收益需再多一个收盘价。
		window = max(self.p.lookback_days + 1, self.p.trend_ma_window)
		count = min(window, min(len(feed) - 1 for feed in self.datas))
		prices = pd.DataFrame({name: feed.close.get(ago=-1, size=count) for name, feed in self._feeds.items()})
		return compute_cycle_agnostic_allocation(prices, self.asset_buckets, **self._allocation_params)

	def next_open(self) -> None:
		"""只以已完成前收判定漂移，整手交易按当日开盘价估值。"""
		if self._has_pending_orders() or any(len(data) < 2 for data in self.datas):
			return
		today = self.datas[0].datetime.date(0)
		signal = self.datas[0].datetime.date(-1)
		if any(data.datetime.date(0) != today or data.datetime.date(-1) != signal for data in self.datas):
			return
		prices = {name: float(data.open[0]) for name, data in self._feeds.items()}
		sizes = {name: self.getposition(data).size for name, data in self._feeds.items()}
		values = {name: sizes[name] * float(data.close[-1]) for name, data in self._feeds.items()}
		cash = float(self.broker.getcash())
		equity = cash + sum(values.values())
		if not np.isfinite(equity) or equity <= 0 or any(not np.isfinite(p) or p <= 0 for p in prices.values()):
			return
		actual = {name: value / equity for name, value in values.items()}
		candidate = self._allocation()
		month = (today.year, today.month)
		if self.p.use_month_start:
			due = month != self._last_update_month
		else:
			due = len(self) - self._last_update_bar >= self.p.rebalance_interval_days
		previous = self._target
		override = self.p.vol_breach_override and self._last_trade_scale - candidate.vol_scale > self.p.vol_override_delta
		if previous is None or due or self.p.rebalance_mode == "band":
			self._last_update_month = month
			self._last_update_bar = len(self)
			self._target = candidate
		elif override:
			self._target = candidate
		adjusted = self.apply_risk_weights(self._target.asset_weights)
		target = {name: adjusted.get(name, 0.0) for name in self._feeds}
		drift = evaluate_drift_trigger(actual, target, self.asset_buckets, band=self.p.band, trigger_scope=self.p.trigger_scope)
		reason = None
		if previous is None:
			reason = "initial"
		elif override:
			reason = "vol_override"
		elif self.p.rebalance_mode == "periodic":
			if due:
				reason = "periodic"
		elif drift.triggered:
			shifted = due and previous.asset_weights != self._target.asset_weights
			reason = "target_shift" if shifted and self.p.rebalance_mode == "monthly_target_plus_band" else "band"

		date = today.isoformat()
		self.daily_diagnostics.append({
			"date": date, "open_equity": cash + sum(sizes[name] * prices[name] for name in self._feeds),
			"vol_scale": candidate.vol_scale, "expected_annual_vol": candidate.expected_annual_vol,
			"rebalanced": False,
		})
		if reason is None:
			return
		plan = plan_open_rebalance_orders(cash, sizes, prices, target, **self._order_params)
		for name, shares in plan.sell_shares.items():
			self._track_order(self.sell(data=self._feeds[name], size=shares, price=prices[name], exectype=bt.Order.Market))
		for name, shares in plan.buy_shares.items():
			self._track_order(self.buy(data=self._feeds[name], size=shares, price=prices[name], exectype=bt.Order.Market))
		if not self._has_pending_orders():
			return
		self._last_trade_scale = self._target.vol_scale
		self.daily_diagnostics[-1]["rebalanced"] = True
		self.rebalance_history.append({
			"date": date, "signal_date": signal.isoformat(), "execution_date": date, "reason": reason,
			"trigger_scope": self.p.trigger_scope, "breached_items": list(drift.breached_items),
			"target_weights_by_name": target, "bucket_weights": _aggregate(target, self.asset_buckets),
			"risk_contributions": self._target.risk_contributions, "expected_annual_vol": self._target.expected_annual_vol,
			"vol_scale": self._target.vol_scale, "buy_cash_scale": plan.buy_cash_scale,
		})

	def notify_order(self, order: bt.Order) -> None:
		"""记录实际成交与首次建仓日。"""
		super().notify_order(order)
		if order.status != order.Completed:
			return
		date = bt.num2date(order.executed.dt).date().isoformat()
		if self.first_trade_date is None and order.isbuy():
			self.first_trade_date = date
		self.trade_log.append({
			"date": date, "symbol": self._risk_name(order.data), "action": "BUY" if order.isbuy() else "SELL",
			"price": float(order.executed.price), "size": int(order.executed.size),
			"value": float(order.executed.value), "commission": float(order.executed.comm),
		})
