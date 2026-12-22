"""Attack Husky R17-21 (K5_ens20_pos345) 模拟实盘服务、执行引擎扩展与 CLI 离线测试。"""

from __future__ import annotations

from datetime import datetime
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import call, patch

import numpy as np
import pandas as pd
import pytest

from scripts import attack_husky_daily
from src.broker_contracts import BrokerEvent, OrderRequest
from src.datahub.duckdb_frames import write_frame
from src.datahub.models import DataKind, DataResult
from src.trading.execution import ExecutionEngine
from src.trading.market import live_quotes
from src.trading.models import Quote
from src.trading.paper import PaperBroker
from src.trading.portfolio import PortfolioLedger
from src.utils.attack_husky_live import (
	AuctionCollector,
	CausalLockStateMachine,
	DEFAULT_CACHE_DIR,
	DEFAULT_SIM_ACCOUNT_ID,
	DEFAULT_SIM_CAPITAL,
	MinuteBarCollector,
	SELL10_FEATURES,
	SHANGHAI,
	STRATEGY_ID,
	auction_buy_client_id,
	build_sell10_features,
	compute_sell_limit_price,
	enrich_lots_for_sell_day,
	execute_auction_buy_orders,
	load_attack_husky_daily_profit,
	minute_index_from_clock,
	ml_sell_t2late_base_target,
	parse_realtime_auction_ticks,
	plan_auction_buy_orders,
	plan_sell_slice_quantity,
	score_k5_ens20_pos345_candidates,
	sell_slice_client_id,
	sync_filled_lots,
	verify_frozen_models,
)


@pytest.fixture(autouse=True)
def desktop_notifications(monkeypatch, tmp_path):
	"""所有 CLI 测试均隔离桌面通知与服务日志，包括预期的失败分支。"""
	calls = []
	monkeypatch.setenv("SERVICE_LOG_DIR", str(tmp_path / "logs"))
	monkeypatch.setattr(attack_husky_daily, "run_command", lambda command, **kwargs: calls.append(command))
	return calls


class _ConstBooster:
	"""确定性测试桩：按标的返回预置得分字典，否则返回常数。"""

	def __init__(self, default: float = 0.0, by_code: dict[str, float] | None = None) -> None:
		self.default = default
		self.by_code = by_code or {}

	def predict(self, matrix: pd.DataFrame, **_kwargs) -> np.ndarray:
		return np.full(len(matrix), self.default, dtype=float)


class _RowFuncBooster:
	"""按特征值决定预测值的轻量测试桩。"""

	def __init__(self, fn) -> None:
		self.fn = fn

	def predict(self, matrix: pd.DataFrame) -> np.ndarray:
		return np.asarray([float(self.fn(row)) for _, row in matrix.iterrows()], dtype=float)


class _StubLiveBroker:
	"""支持集合竞价与多单并发测试的纯内存模拟 live 券商。"""

	def __init__(
		self,
		account_id: str = DEFAULT_SIM_ACCOUNT_ID,
		cash: float = DEFAULT_SIM_CAPITAL,
		*,
		requires_fresh_quotes: bool = True,
	) -> None:
		self.account_id = account_id
		self.cash = cash
		self.requires_fresh_quotes = requires_fresh_quotes
		self.positions: dict[str, int] = {}
		self._events: list[BrokerEvent] = []
		self._seq = 0
		self.submitted: list[OrderRequest] = []

	def start(self, _callback) -> None:
		return None

	def stop(self) -> None:
		return None

	def submit(self, order: OrderRequest) -> str:
		self._seq += 1
		self.submitted.append(order)
		bid = f"B{self._seq:04d}"
		ev = BrokerEvent(
			"order",
			account_id=order.account_id,
			client_id=order.client_id,
			broker_id=bid,
			symbol=order.symbol,
			side=order.side,
			status="submitted",
			quantity=order.quantity,
			price=order.limit_price,
			timestamp=datetime(2026, 12, 18, 9, 24, 57, tzinfo=SHANGHAI),
		)
		self._events.append(ev)
		return bid

	def cancel(self, broker_id: str, client_id: str, symbol: str, side: str) -> BrokerEvent:
		ev = BrokerEvent(
			"order",
			account_id=self.account_id,
			client_id=client_id,
			broker_id=broker_id,
			symbol=symbol,
			side=side,
			status="canceled",
			timestamp=datetime(2026, 12, 18, 9, 25, 16, tzinfo=SHANGHAI),
		)
		self._events.append(ev)
		return ev

	def poll(self) -> list[BrokerEvent]:
		return list(self._events)

	def snapshot(self) -> dict:
		return {"account_id": self.account_id, "cash": self.cash, "positions": dict(self.positions)}

	def close(self) -> None:
		return None


def _make_premarket_and_ticks() -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame]:
	"""构造包含 6 只主池股 + 2 只深低开股（1 只确认、1 只未确认）的盘前候选与竞价快照。"""
	codes = [
		"000001.SZ", "000002.SZ", "000003.SZ", "000004.SZ", "000005.SZ", "688001.SH",
		"300001.SZ", "300002.SZ",
	]
	pre_rows = []
	for i, code in enumerate(codes):
		is_deep = code.startswith("300")
		pre_rows.append({
			"date": pd.Timestamp("2026-12-18"),
			"ts_code": code,
			"active": True, "u1": True, "u2": False, "u3": False, "rotation": False,
			"r1": -0.04, "r3": -0.05, "r5": -0.02, "r10": 0.05, "r20": 0.10, "r60": 0.15,
			"excess": -0.01, "dd": -0.06, "volatility": 0.02 + i * 0.005, "peak": 0.08,
			"upper": 0.2, "turn": 5.0, "turn20": 4.0, "activity": 0.9, "cap": 0.5,
			"price": 10.0, "amount": 100000.0, "body": -0.02, "lower": 0.1, "range": 0.04,
			"relative_volume": 1.2, "amplitude": 0.04, "gap_yesterday": 0.0,
			"large_flow": 0.05, "net_flow": 0.03, "flow5": 0.02, "observations": 90.0,
			"shrink": 0.8, "surge": 2.0, "vol_yday": 1.1, "amount20": 80000.0,
			"free_cap": 500000.0, "pe": 25.0, "turn_f": 6.0, "turn_rank": 0.7,
			"preceding_peak": 0.07, "prev_gap": 0.0, "limit_count": 1.0,
			"market": 0.01, "breadth": 0.55,
			"board20": code.startswith(("300", "688")),
			"star": code.startswith("688"),
			"hits": 1,
			"old_pool": not is_deep,
			"pool": True,
			"prior_matched_54": 500000.0,
			"prior_matched_57": 600000.0,
		})
	premarket = pd.DataFrame(pre_rows)

	# 构造竞价 ticks（09:23:55 base、09:24:30、09:24:51 path、09:24:54、09:24:57）
	collector = AuctionCollector("2026-12-18")
	times = [92003000, 92355000, 92430000, 92451000, 92454000, 92457000]
	for t_i, md_time in enumerate(times):
		tick_rows = []
		for i, code in enumerate(codes):
			pre_close = 10.0
			if code == "300001.SZ":
				# 确认深低开：gap=-0.045, slope > 0, imbalance > 0
				px = round(9.45 + t_i * 0.02, 2)
				b2, a2 = 500.0, 100.0
			elif code == "300002.SZ":
				# 未确认深低开：slope < 0, imbalance < 0
				px = round(9.65 - t_i * 0.02, 2)
				b2, a2 = 50.0, 500.0
			else:
				# 主池标的：gap 在 -0.01..+0.01 区间
				px = round(9.95 + i * 0.02 + t_i * 0.005, 2)
				b2, a2 = 300.0 + (6 - i) * 50.0, 100.0
			hi = 12.0 if code.startswith(("300", "688")) else 11.0
			lo = 8.0 if code.startswith(("300", "688")) else 9.0
			tick_rows.append({
				"ts_code": code, "md_time": md_time, "last": px, "bid1": px, "ask1": px,
				"bid_size1": 1000.0 + t_i * 100.0, "ask_size1": 1000.0 + t_i * 100.0,
				"bid_size2": b2, "ask_size2": a2, "pre_close": pre_close, "min": lo, "max": hi,
			})
		collector.ingest(pd.DataFrame(tick_rows))
	frozen, path_df = collector.build_snapshots()
	return premarket, frozen, path_df


def test_auction_collector_and_realtime_tick_parsing() -> None:
	ticks_df = pd.DataFrame([
		{"symbol": "000001.SZ", "datetime": datetime(2026, 12, 18, 9, 24, 57, tzinfo=SHANGHAI), "close": 0.0, "pre_close": 10.0},
		{"symbol": "000002.SZ", "datetime": datetime(2026, 12, 18, 9, 24, 57, tzinfo=SHANGHAI), "close": 0.0, "pre_close": 10.0},
	])
	ticks_df.attrs["execution_state"] = {
		"000001.SZ": {
			"security_status": 12, "bid_prices": [9.80], "ask_prices": [9.80],
			"bid_vols": [1200, 300], "ask_vols": [1200, 100], "last_price": 0.0, "last_close": 10.0,
		},
		# bid1 != ask1 应被 AuctionCollector 过滤
		"000002.SZ": {
			"security_status": 12, "bid_prices": [9.80], "ask_prices": [9.85],
			"bid_vols": [1200, 0], "ask_vols": [1200, 0], "last_price": 9.80, "last_close": 10.0,
		},
	}
	parsed = parse_realtime_auction_ticks(ticks_df)
	assert len(parsed) == 2
	assert parsed.loc[parsed["ts_code"] == "000001.SZ", "last"].iloc[0] == pytest.approx(9.80)

	collector = AuctionCollector("2026-12-18")
	ingested = collector.ingest(parsed)
	assert ingested == 1
	frozen, _ = collector.build_snapshots()
	assert list(frozen["ts_code"]) == ["000001.SZ"]
	assert frozen["last57"].iloc[0] == pytest.approx(9.80)


def test_score_k5_ens20_pos345_deep_replacement_and_tiered_limits() -> None:
	premarket, frozen, path_df = _make_premarket_and_ticks()

	# 让 300001.SZ（确认深低开）的 deep_ret 与 payoff 显著高于主池第 5 名
	models = {
		"volume": _RowFuncBooster(lambda r: -r["volatility"]),  # 波动越低分越高，排序 000001..000005, 688001
		"drift": _ConstBooster(0.01),
		"liquidity": _ConstBooster(0.1),
		"day": _ConstBooster(0.02),
		"night": _ConstBooster(0.01),
		"downside": _ConstBooster(0.05),
		"payoff": _RowFuncBooster(lambda r: 0.04 if r["gap"] < -0.03 else 0.01),
		"loss": _ConstBooster(0.05),
		"jump80": _ConstBooster(0.01),
		"deep_ret": _ConstBooster(0.06),
		"deep_ret_abs": _ConstBooster(0.06),
		"deep_sweet_ret": _ConstBooster(0.05),
		"deep_jump2": _ConstBooster(0.1),
		"deep_jump3": _ConstBooster(0.05),
		"deep_drift": _ConstBooster(0.01),
		"deep_q80": _ConstBooster(0.02),
	}

	picks, shortlist = score_k5_ens20_pos345_candidates(premarket, frozen, path_df, models)
	assert len(picks) == 5
	# 第 5 名应被确认深低开 300001.SZ 替补（未确认 300002.SZ 不得入选）
	slot5 = picks.loc[picks["position"] == 5].iloc[0]
	assert slot5["ts_code"] == "300001.SZ"
	assert bool(slot5["is_deep"]) is True
	assert "300002.SZ" not in set(picks["ts_code"])
	# 深低开使用 ind20 (indicative * 1.020) 限价
	expected_ind20 = np.floor(slot5["indicative"] * 1.020 * 100.0 + 1e-7) / 100.0
	assert slot5["limit"] == pytest.approx(min(slot5["wide_limit"], expected_ind20), abs=1e-6)

	# 主池第 1–2 名用 pred_price * 1.015，第 3–4 名收紧至 pred_price * 1.010
	slot1 = picks.loc[picks["position"] == 1].iloc[0]
	slot3 = picks.loc[picks["position"] == 3].iloc[0]
	assert slot1["limit"] <= np.floor(slot1["pred_price"] * 1.015 * 100.0 + 1e-7) / 100.0 + 1e-6
	assert slot3["limit"] <= np.floor(slot3["pred_price"] * 1.010 * 100.0 + 1e-7) / 100.0 + 1e-6
	# 逆波动配权单票上限 34%
	assert (picks["budget_fraction"] <= 0.34 + 1e-9).all()
	assert not shortlist.empty

	# 当深低开优势不足 +0.005 时，保留主池前 5 名不替补
	models_low = dict(models)
	models_low["deep_ret"] = _ConstBooster(0.005)
	models_low["payoff"] = _ConstBooster(0.01)
	picks_no_rep, _ = score_k5_ens20_pos345_candidates(premarket, frozen, path_df, models_low)
	assert not picks_no_rep["is_deep"].any()


def test_plan_auction_buy_orders_half_nav_and_star_lot() -> None:
	picks = pd.DataFrame([
		{"ts_code": "000001.SZ", "position": 1, "is_deep": False, "limit": 10.0, "budget_fraction": 0.34, "indicative": 9.9},
		{"ts_code": "688001.SH", "position": 2, "is_deep": False, "limit": 50.0, "budget_fraction": 0.34, "indicative": 49.5},
		{"ts_code": "300001.SZ", "position": 3, "is_deep": True, "limit": 20.0, "budget_fraction": 0.32, "indicative": 19.6},
	])
	fee_fn = lambda notional: max(5.0, abs(notional) * 0.0000854)
	planned = plan_auction_buy_orders(
		picks, trade_date="2026-12-18", prev_nav=1_000_000.0, available_cash=900_000.0, fee_fn=fee_fn,
	)
	assert len(planned) == 3
	# 总预算严格 <= prev_nav / 2 = 500,000
	assert sum(p.allocated_cash for p in planned) <= 500_000.0 + 1e-6
	# 科创板 688001.SH 满足 >= 200 股且为百股倍数
	star_order = next(p for p in planned if p.symbol == "688001.SH")
	assert star_order.quantity >= 200 and star_order.quantity % 100 == 0
	assert star_order.client_id == auction_buy_client_id("2026-12-18", 2, "688001.SH")
	assert sell_slice_client_id("2026-12-18", 3, "688001.SH") == "ah20261218s03688001"


def test_call_auction_live_quotes_and_concurrent_execution(tmp_path: Path) -> None:
	# 1. 验证 live_quotes(allow_call_auction=True) 接受 openInt=12 且回退 bid1
	now = datetime(2026, 12, 18, 9, 24, 57, tzinfo=SHANGHAI)

	class _FakeService:
		def __init__(self, close_price: float) -> None:
			self.close_price = close_price

		def get_trade_calendar(self, _req, use_cache: bool = False) -> pd.DataFrame:
			return pd.DataFrame([{"trade_date": "2026-12-18", "is_open": 1}])

		def get_realtime(self, _req, use_cache: bool = False) -> pd.DataFrame:
			df = pd.DataFrame([{
				"symbol": "000001.SZ", "datetime": now, "close": self.close_price, "pre_close": 10.0,
			}])
			df.attrs["source"] = "xtquant"
			df.attrs["execution_state"] = {
				"000001.SZ": {
					"security_status": 12, "status_field": "openInt",
					"bid_prices": [10.05], "ask_prices": [10.05],
					"bid_vols": [800], "ask_vols": [800], "last_price": self.close_price, "last_close": 10.0,
				}
			}
			return df

		def query(self, kind: DataKind, _req, use_cache: bool = False) -> pd.DataFrame:
			assert kind == DataKind.INSTRUMENT
			df = pd.DataFrame([{
				"symbol": "000001.SZ", "InstrumentStatus": 0, "IsTrading": True,
				"UpStopPrice": 11.0, "DownStopPrice": 9.0, "PriceTick": 0.01,
			}])
			df.attrs["source"] = "xtquant"
			return df

	q_default = live_quotes(_FakeService(10.05), {"000001.SZ"}, now=now, allow_call_auction=False)
	assert q_default["000001.SZ"].tradable is False

	# 集合竞价 lastPrice=0 时自动回退 bid1==ask1 且接受 openInt=12
	q_auction = live_quotes(_FakeService(0.0), {"000001.SZ"}, now=now, allow_call_auction=True)
	assert q_auction["000001.SZ"].tradable is True
	assert q_auction["000001.SZ"].price == pytest.approx(10.05)

	# 2. 验证 ExecutionEngine.submit_order 的集合竞价与同日多股并发护栏
	ledger = PortfolioLedger(tmp_path / "ledger.sqlite")
	ledger.create_portfolio(DEFAULT_SIM_ACCOUNT_ID, STRATEGY_ID, 1_000_000.0, "2026-12-18")
	broker = _StubLiveBroker(requires_fresh_quotes=True)
	engine = ExecutionEngine(ledger, broker, STRATEGY_ID)

	quotes = {
		"000001.SZ": Quote("000001.SZ", 10.05, now, "xtquant", upper_limit=11.0, lower_limit=9.0, tradable=True),
		"000002.SZ": Quote("000002.SZ", 20.00, now, "xtquant", upper_limit=22.0, lower_limit=18.0, tradable=True),
	}
	# 未启用 allow_call_auction 时拒绝 09:24:57 下单
	with pytest.raises(ValueError, match="outside continuous trading session"):
		engine.submit_order(
			client_id="c0", symbol="000001.SZ", side="buy", quantity=1000,
			limit_price=10.10, quote=quotes["000001.SZ"], now=now,
		)

	# 启用 allow_call_auction + allow_concurrent_same_day 可并发提交两只不同标的买单
	o1 = engine.submit_order(
		client_id="ah20261218b1000001", symbol="000001.SZ", side="buy", quantity=1000,
		limit_price=10.10, quote=quotes["000001.SZ"],
		now=now, allow_call_auction=True, allow_concurrent_same_day=True,
	)
	o2 = engine.submit_order(
		client_id="ah20261218b2000002", symbol="000002.SZ", side="buy", quantity=1000,
		limit_price=20.10, quote=quotes["000002.SZ"],
		now=now, allow_call_auction=True, allow_concurrent_same_day=True,
	)
	assert o1["status"] == "submitted" and o2["status"] == "submitted"

	# 同一 (symbol, side) 仍有未结在途单时，即使 allow_concurrent_same_day=True 也必须拒绝
	with pytest.raises(RuntimeError, match="blocking unresolved"):
		engine.submit_order(
			client_id="ah20261218b3000001", symbol="000001.SZ", side="buy", quantity=500,
			limit_price=10.10, quote=quotes["000001.SZ"],
			now=now, allow_call_auction=True, allow_concurrent_same_day=True,
		)
	ledger.close()


def test_sell10_features_and_causal_lock_state_machine(tmp_path: Path) -> None:
	# 1. MinuteBarCollector: 模拟 QMT 累计量（手）与累计额（元）换算为股
	collector = MinuteBarCollector()
	for m in range(30):
		px = 10.0 + m * 0.02
		df = pd.DataFrame([
			{"symbol": "000001.SZ", "close": px, "open": 10.0, "pre_close": 9.8, "volume": (m + 1) * 100.0, "amount": (m + 1) * 100.0 * 100.0 * px},
			{"symbol": "000002.SZ", "close": 20.0, "open": 20.0, "pre_close": 19.8, "volume": (m + 1) * 50.0, "amount": (m + 1) * 50.0 * 100.0 * 20.0},
		])
		collector.ingest_realtime(m, df)
	bars = collector.build_30m_frames()
	assert len(bars["000001.SZ"]) == 30
	assert bars["000001.SZ"]["vol"].iloc[0] == pytest.approx(10_000.0)  # 100 手 -> 10,000 股

	feat = build_sell10_features(
		bars,
		collector.daily_ref,
		{"000001.SZ": {"t0_day_ret": 0.02, "t0_drift": 0.005, "t0_gap": -0.01, "t0_vol": 0.03, "t0_payoff": 0.02, "t0_loss": 0.05, "t0_log_matched": 15.0}},
		target_symbols=["000001.SZ"],
	)
	assert list(feat.columns) == list(SELL10_FEATURES)
	assert len(feat) == 1
	assert feat["t0_day_ret"].iloc[0] == pytest.approx(0.02)

	# 2. ml_sell_t2late_base_target 与零股末段清仓
	base_t1 = ml_sell_t2late_base_target(
		550, symbol="000001.SZ", hold_day=1, open_price=10.1, pre_close=10.0, price_1000=10.2, vwap30=10.15, forecast=0.002,
	)
	assert base_t1[-1] == 550
	assert base_t1[119 + 94] == 550

	base_t2 = ml_sell_t2late_base_target(
		500, symbol="000001.SZ", hold_day=2, open_price=10.5, pre_close=10.0, price_1000=10.5, vwap30=10.5,
	)
	assert base_t2[30] == 0 and base_t2[119] == 500

	# 3. CausalLockStateMachine：封板锁仓 -> 炸板后 t+2 全部出清
	sm = CausalLockStateMachine(symbol="000001.SZ", qty=1000, hold_day=1, pre_close=10.0, base_target=base_t2)
	assert sm.step(40, 11.0) == 0  # 涨停封板不新增卖出
	assert sm.touched_lu is True
	assert sm.step(45, 10.85) < 1000  # 45 炸板 (< 10.90)，设定 break_min=47
	assert sm.broken is True and sm.break_min == 47
	assert sm.step(47, 10.80) == 1000  # t+2 触发全清

	# T+3 强制沿基准出清，即使触涨停也不锁仓
	sm_t3 = CausalLockStateMachine(symbol="000001.SZ", qty=500, hold_day=3, pre_close=10.0, base_target=base_t2)
	assert sm_t3.step(119, 11.0) == 500

	# 4. 分片数量与限价工具
	assert plan_sell_slice_quantity(350, 0, 550) == 300
	assert plan_sell_slice_quantity(550, 500, 50) == 50  # 零股末笔允许清仓
	q = Quote("000001.SZ", 10.0, datetime(2026, 12, 18, 10, 30, tzinfo=SHANGHAI), "xtquant", upper_limit=11.0, lower_limit=9.0)
	assert compute_sell_limit_price(q, bid1=9.98) == 9.98
	assert compute_sell_limit_price(q, bid1=None) == 9.99

	# 5. minute_index_from_clock 边界
	assert minute_index_from_clock(datetime(2026, 12, 18, 9, 31, tzinfo=SHANGHAI)) == 0
	assert minute_index_from_clock(datetime(2026, 12, 18, 11, 29, tzinfo=SHANGHAI)) == 118
	assert minute_index_from_clock(datetime(2026, 12, 18, 13, 1, tzinfo=SHANGHAI)) == 119
	assert minute_index_from_clock(datetime(2026, 12, 18, 14, 50, tzinfo=SHANGHAI)) == 228
	assert minute_index_from_clock(datetime(2026, 12, 18, 12, 0, tzinfo=SHANGHAI)) is None

	# 6. enrich_lots_for_sell_day：计算 hold_days 与 t0_day_ret，并清理已清仓批次
	raw_dir = tmp_path / "raw_data"
	write_frame(raw_dir / "raw" / "daily" / "20261216.duckdb", pd.DataFrame([{"ts_code": "000001.SZ", "close": 10.50}]))
	write_frame(raw_dir / "raw" / "daily" / "20261217.duckdb", pd.DataFrame([{"ts_code": "000001.SZ", "close": 10.80}]))
	lots = [
		{"ts_code": "000001.SZ", "entry_date": "2026-12-16", "entry_price": 10.00, "qty": 1000, "hold_days": 0},
		{"ts_code": "000002.SZ", "entry_date": "2026-12-16", "entry_price": 20.00, "qty": 500, "hold_days": 0},
	]
	enriched = enrich_lots_for_sell_day(
		lots,
		trade_date="2026-12-18",
		signal_date="2026-12-17",
		ledger_positions={"000001.SZ": {"quantity": 1000, "sellable": 1000}},
		raw_data_dir=raw_dir,
	)
	assert len(enriched) == 1
	assert enriched[0]["hold_days"] == 2
	assert enriched[0]["t0_day_ret"] == pytest.approx(0.05)


def test_load_attack_husky_daily_profit_and_cli_guards(tmp_path: Path, capsys, desktop_notifications) -> None:
	state_dir = tmp_path / "state"
	state_dir.mkdir(parents=True)
	assert load_attack_husky_daily_profit(state_dir).empty

	log_df = pd.DataFrame([
		{
			"trade_date": "2026-12-18", "account_id": DEFAULT_SIM_ACCOUNT_ID, "strategy_id": STRATEGY_ID,
			"cash": 500000.0, "market_value": 512000.0, "equity": 1012000.0, "nav": 1.012,
			"positions_count": 5, "unresolved_count": 0, "reconciliation_ok": True,
			"updated_at": "2026-12-18T15:15:00+08:00",
		},
		{
			"trade_date": "2026-12-21", "account_id": DEFAULT_SIM_ACCOUNT_ID, "strategy_id": STRATEGY_ID,
			"cash": 600000.0, "market_value": 405000.0, "equity": 1005000.0, "nav": 1.005,
			"positions_count": 3, "unresolved_count": 0, "reconciliation_ok": True,
			"updated_at": "2026-12-21T15:15:00+08:00",
		},
	])
	log_df.to_csv(state_dir / "daily_nav_log.csv", index=False)
	profit = load_attack_husky_daily_profit(state_dir)
	assert len(profit) == 2
	assert profit["profit"].tolist() == [12000.0, -7000.0]
	assert profit["total_profit"].tolist() == [12000.0, 5000.0]
	assert profit["period"].tolist() == ["自启动", "单日"]
	assert profit["status"].tolist() == ["已对账", "已对账"]

	# CLI status 只读执行
	ledger_path = tmp_path / "portfolios.sqlite"
	rc = attack_husky_daily.main([
		"status", "--ledger", str(ledger_path), "--state-dir", str(state_dir),
	])
	assert rc == 0
	out = json.loads(capsys.readouterr().out)
	assert out["strategy"] == STRATEGY_ID
	assert out["max_buy_date"] == "2026-12-31"

	# CLI cleanup --cancel-unfilled 未传 --enable-orders 必须拒绝
	with pytest.raises(SystemExit, match="拒绝撤单"):
		attack_husky_daily.main([
			"cleanup", "--cancel-unfilled", "--ledger", str(ledger_path), "--state-dir", str(state_dir),
		])
	[notice] = desktop_notifications
	assert notice[-8] == "Attack Husky · 盘尾清理" and notice[-2] == "2"

	# CLI auction 超过 --max-buy-date 2026-12-31 优雅跳过（不触发下单）
	fake_ledger = PortfolioLedger(ledger_path)
	fake_broker = _StubLiveBroker(requires_fresh_quotes=False)
	fake_engine = ExecutionEngine(fake_ledger, fake_broker, STRATEGY_ID)
	with (
		patch.object(attack_husky_daily, "create_attack_husky_trading_context", return_value=(fake_ledger, fake_broker, None, fake_engine)),
		patch.object(attack_husky_daily, "_notify_stage"),
	):
		rc_end = attack_husky_daily.main([
			"auction", "--trade-date", "2027-01-04", "--max-buy-date", "2026-12-31",
			"--skip-calendar-check", "--ledger", str(ledger_path), "--state-dir", str(state_dir),
		])
	assert rc_end == 0
	end_out = json.loads(capsys.readouterr().out)
	assert end_out["status"] == "buy_window_ended"

	# CLI reconcile 写 daily_nav_log.csv
	fake_ledger2 = PortfolioLedger(ledger_path)
	fake_broker2 = _StubLiveBroker(cash=1_000_000.0, requires_fresh_quotes=False)
	fake_engine2 = ExecutionEngine(fake_ledger2, fake_broker2, STRATEGY_ID)
	with (
		patch.object(attack_husky_daily, "create_attack_husky_trading_context", return_value=(fake_ledger2, fake_broker2, None, fake_engine2)),
		patch.object(attack_husky_daily, "_notify_stage"),
	):
		rc_rec = attack_husky_daily.main([
			"reconcile", "--trade-date", "2026-12-22", "--skip-calendar-check",
			"--ledger", str(ledger_path), "--state-dir", str(state_dir),
		])
	assert rc_rec == 0
	rec_out = json.loads(capsys.readouterr().out)
	assert rec_out["nav_row"]["equity"] == pytest.approx(1_000_000.0)
	assert rec_out["nav_row"]["reconciliation_ok"] is True


def test_reconcile_retries_connection_before_single_archive(tmp_path):
	ledger = PortfolioLedger(tmp_path / "portfolios.sqlite")
	broker = _StubLiveBroker(cash=1_000_000.0, requires_fresh_quotes=False)
	engine = ExecutionEngine(ledger, broker, STRATEGY_ID)
	with (
		patch.object(attack_husky_daily, "create_attack_husky_trading_context",
			side_effect=[TimeoutError("ping"), (ledger, broker, None, engine)]) as connect,
		patch.object(attack_husky_daily.time_mod, "sleep") as sleep,
		patch.object(attack_husky_daily, "_notify_stage") as notify,
		patch.object(attack_husky_daily, "_append_daily_nav_log", wraps=attack_husky_daily._append_daily_nav_log) as archive,
	):
		assert attack_husky_daily.main([
			"reconcile", "--skip-calendar-check", "--trade-date", "2026-12-22", "--state-dir", str(tmp_path),
		]) == 0
	assert connect.call_count == 2
	sleep.assert_called_once_with(10)
	archive.assert_called_once()
	notify.assert_called_once_with("盘后对账", "2026-12-22", "对账完成，净值已归档", 0)


@pytest.mark.parametrize(("command", "error", "waits"), [
	("reconcile", TimeoutError("ping"), [10, 20]),
	("reconcile", ValueError("configuration"), []),
	("auction", TimeoutError("ping"), []),
])
def test_trading_context_failure_notifies_once(tmp_path, command, error, waits):
	with (
		patch.object(attack_husky_daily, "create_attack_husky_trading_context", side_effect=error) as connect,
		patch.object(attack_husky_daily.time_mod, "sleep") as sleep,
		patch.object(attack_husky_daily, "_notify_stage") as notify,
		pytest.raises(type(error)),
	):
		attack_husky_daily.main([command, "--skip-calendar-check", "--state-dir", str(tmp_path)])
	assert connect.call_count == len(waits) + 1
	assert sleep.call_args_list == [call(delay) for delay in waits]
	notify.assert_called_once()
	assert notify.call_args.args[-1] == 1
	assert not (tmp_path / "daily_nav_log.csv").exists()


def test_verify_frozen_models_local_archive() -> None:
	if not (DEFAULT_CACHE_DIR / "volume" / "models" / "2026" / "q1.txt").is_file():
		pytest.skip("本地未包含 Attack Husky 冻结模型目录")
	paths = verify_frozen_models(DEFAULT_CACHE_DIR, 2026)
	assert len(paths) == 17
