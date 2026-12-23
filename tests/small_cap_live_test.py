from __future__ import annotations

from contextlib import closing
from datetime import datetime
import json
from pathlib import Path
import shlex
import sqlite3
import tempfile
from types import SimpleNamespace
import unittest
from zoneinfo import ZoneInfo

import numpy as np
import pandas as pd
import pytest

from scripts import small_cap_v5_daily as daily
from src.broker_contracts import BrokerEvent, OrderRequest
from src.datahub.clock_sync import ClockGuard, ClockSkewError
from src.datahub.providers.qmt_trading import QmtTradingProvider
from src.execution_targets import TargetPortfolio
from src.strategy.small_cap import SmallCapParams
from src.strategy_catalog import APP_STRATEGIES, STRATEGIES
from src.trading.execution import ExecutionEngine
from src.trading.models import Quote
from src.trading.paper import PaperBroker
from src.trading.portfolio import PortfolioLedger
from src.trading.replay import read_targets
from src.utils.small_cap_fundamentals import SmallCapV5FundamentalData
from src.utils.small_cap_live import (
	LEGACY_STRATEGY_IDS,
	STRATEGY_ID,
	cleanup_v5_unfilled_orders,
	execute_v5_rebalance_session,
	generate_v5_blend50_daily_signal,
	migrate_legacy_strategy_identity,
	pending_legacy_strategy_ids,
	write_v5_signal_artifacts,
)
from src.utils.small_cap_panel import SmallCapV3MarketData
from tests.trading_execution_test import FakeTrader

SHANGHAI = ZoneInfo("Asia/Shanghai")


@pytest.fixture(autouse=True)
def desktop_notifications(monkeypatch):
	calls = []
	monkeypatch.setattr(daily, "run_command", lambda command, **kwargs: calls.append(command))
	return calls


def test_reconcile_timer_refreshes_simulation_and_skips_closed_days(monkeypatch, tmp_path, capsys):
	units = Path(__file__).resolve().parents[1] / "deploy" / "systemd" / "small-cap-v5"
	timer = (units / "small-cap-v5-reconcile.timer").read_text().splitlines()
	assert "OnCalendar=Mon..Fri *-*-* 15:10:00 Asia/Shanghai" in timer
	assert "OnCalendar=*-*-* 16:00:00 Asia/Shanghai" in timer
	assert "Unit=small-cap-v5-reconcile.service" in timer
	service = (units / "small-cap-v5-reconcile.service").read_text().splitlines()
	husky = (units.parent / "attack-husky/attack-husky-reconcile.service").read_text().splitlines()
	for line in service + husky:
		if line.startswith(("After=", "Requires=", "Wants=")):
			assert "market-data-minute-archive.service" not in line
	assert "After=network-online.target small-cap-v5-reconcile.service" in husky
	husky_timer = (units.parent / "attack-husky/attack-husky-reconcile.timer").read_text().splitlines()
	assert "OnCalendar=Mon..Fri *-*-* 15:15:00 Asia/Shanghai" in husky_timer
	assert "OnCalendar=Mon..Fri *-*-* 16:05:00 Asia/Shanghai" in husky_timer
	[command] = [line.removeprefix("ExecStart=") for line in service if line.startswith("ExecStart=")]
	_, script, *argv = shlex.split(command)
	assert Path(script).name == "small_cap_v5_daily.py"
	args = daily.parse_args(argv)
	assert args.command == "reconcile" and not args.enable_orders and not args.skip_calendar_check
	assert args.account == daily.DEFAULT_SIM_ACCOUNT_ID and args.strategy == STRATEGY_ID
	monkeypatch.setattr(daily, "_check_is_trading_day", lambda day: (False, None, day))
	monkeypatch.setattr(daily, "create_v5_trading_context", lambda **_: pytest.fail("休市日不应连接模拟盘"))
	assert daily.main([*argv, "--state-dir", str(tmp_path), "--ledger", str(tmp_path / "ledger.sqlite"),
	                   "--trade-date", "2026-12-12"]) == 0
	assert json.loads(capsys.readouterr().out)["status"] == "non_trading_day"
	assert not (tmp_path / "daily_nav_log.csv").exists()


@pytest.mark.parametrize("failures", [1, 3])
def test_reconcile_connection_timeout(monkeypatch, tmp_path, desktop_notifications, failures):
	attempts = []
	waits = []

	def connect(**kwargs):
		assert not kwargs["enable_orders"]
		attempts.append(kwargs)
		if len(attempts) <= failures:
			raise TimeoutError("ping")
		ledger = PortfolioLedger(kwargs["ledger_path"])
		broker = QmtTradingProvider("test", trader=FakeTrader(), enable_orders=False)
		return ledger, broker, None, ExecutionEngine(ledger, broker, STRATEGY_ID)

	monkeypatch.setattr(daily, "create_v5_trading_context", connect)
	monkeypatch.setattr(daily.time, "sleep", waits.append)
	argv = ["reconcile", "--account", "test", "--capital", "10000", "--trade-date", "2026-12-22",
	        "--skip-calendar-check", "--ledger", str(tmp_path / "ledger.sqlite"), "--state-dir", str(tmp_path)]
	nav = tmp_path / "daily_nav_log.csv"
	if failures == 1:
		assert daily.main(argv) == 0
		assert len(attempts) == 2 and waits == [10]
		assert pd.read_csv(nav)["trade_date"].tolist() == ["2026-12-22"]
		outcome = "对账完成，净值已归档"
	else:
		with pytest.raises(TimeoutError, match="ping"):
			daily.main(argv)
		assert len(attempts) == 3 and waits == [10, 20]
		assert not nav.exists()
		outcome = "对账超时，详情见日志"
	[notice] = desktop_notifications
	assert notice[-8:-6] == ["Small Cap V5 · 盘后对账", f"2026-12-22  {outcome}"]


@pytest.mark.parametrize(
	("status", "outcome"),
	[("ready", "当日目标权重已生成"), ("non_trading_day", "非交易日，已跳过")],
)
def test_prepare_notifies_outcome(status, outcome, monkeypatch, tmp_path, capsys, desktop_notifications):
	day = "2026-12-10"
	payload = {"status": status, "trade_date": day}
	monkeypatch.setattr(daily, "prepare_v5_daily_pipeline", lambda **_: payload)
	assert daily.main(["prepare", "--trade-date", day, "--state-dir", str(tmp_path),
	                   "--ledger", str(tmp_path / "ledger.sqlite")]) == 0
	assert json.loads(capsys.readouterr().out) == {"command": "prepare", **payload}
	[notice] = desktop_notifications
	assert notice[-8:-6] == ["Small Cap V5 · 盘前准备", f"{day}  {outcome}"]
	assert notice[-2] == "1"


def test_notification_transport_failure_preserves_stage_error(monkeypatch, tmp_path, capsys):
	def fail_to_prepare(**_):
		raise ValueError("模拟数据异常")

	def fail_to_notify(*args, **kwargs):
		raise FileNotFoundError("busctl")

	monkeypatch.setattr(daily, "prepare_v5_daily_pipeline", fail_to_prepare)
	monkeypatch.setattr(daily, "run_command", fail_to_notify)
	with pytest.raises(ValueError, match="模拟数据异常"):
		daily.main(["prepare", "--trade-date", "2026-12-10", "--state-dir", str(tmp_path),
		            "--ledger", str(tmp_path / "ledger.sqlite")])
	assert "盘前准备桌面通知发送失败" in capsys.readouterr().err


def test_small_cap_systemd_services_configure_log_dir_and_cli_records_logs(monkeypatch, tmp_path, capsys):
	units = Path(__file__).resolve().parents[1] / "deploy" / "systemd" / "small-cap-v5"
	expected_env = "Environment=SERVICE_LOG_DIR=/data1/stock-backtrader-webapp/logs/small_cap"
	for stage in daily.NOTIFICATION_PHASES:
		lines = (units / f"small-cap-v5-{stage}.service").read_text(encoding="utf-8").splitlines()
		assert expected_env in lines

	log_dir = tmp_path / "logs" / "small_cap"
	monkeypatch.setenv("SERVICE_LOG_DIR", str(log_dir))
	monkeypatch.setattr(daily, "prepare_v5_daily_pipeline", lambda **_: {"status": "ready", "trade_date": "2026-12-21"})
	assert daily.main(["prepare", "--trade-date", "2026-12-21", "--state-dir", str(tmp_path),
	                   "--ledger", str(tmp_path / "ledger.sqlite")]) == 0
	assert json.loads(capsys.readouterr().out)["status"] == "ready"

	def fail_notify(*args, **kwargs):
		raise FileNotFoundError("busctl")

	monkeypatch.setattr(daily, "run_command", fail_notify)
	monkeypatch.setattr(daily, "prepare_v5_daily_pipeline", lambda **_: (_ for _ in ()).throw(RuntimeError("模拟失败")))
	with pytest.raises(RuntimeError, match="模拟失败"):
		daily.main(["prepare", "--trade-date", "2026-12-21", "--state-dir", str(tmp_path),
		            "--ledger", str(tmp_path / "ledger.sqlite")])

	log_files = list(log_dir.glob("????-??-??.log"))
	assert len(log_files) == 1
	text = log_files[0].read_text(encoding="utf-8")
	assert "small_cap[prepare] | 启动阶段 prepare" in text
	assert '"status": "ready"' in text
	assert "small_cap[prepare] | 阶段结束 prepare" in text
	assert "RuntimeError: 模拟失败" in text
	assert "Small Cap V5 盘前准备桌面通知发送失败" in text


def _build_synthetic_v5_market(
	*,
	n_days: int = 80,
	n_stocks: int = 16,
	start: str = "2025-10-01",
	perturb_after: pd.Timestamp | None = None,
) -> SmallCapV3MarketData:
	rng = np.random.default_rng(42)
	dates = pd.bdate_range(start, periods=n_days)
	cols = pd.Index([f"60{i:04d}.SH" for i in range(n_stocks)])
	rets = rng.normal(0.0005, 0.015, size=(n_days, n_stocks))
	close = pd.DataFrame(10.0 * np.cumprod(1.0 + rets, axis=0), index=dates, columns=cols)
	open_p = close.shift(1).fillna(close.iloc[0]) * (1.0 + rng.normal(0.0, 0.002, size=(n_days, n_stocks)))
	high = pd.DataFrame(np.maximum(close.to_numpy(), open_p.to_numpy()) * 1.02, index=dates, columns=cols)
	low = pd.DataFrame(np.minimum(close.to_numpy(), open_p.to_numpy()) * 0.98, index=dates, columns=cols)
	pre_close = close.shift(1).fillna(close.iloc[0])
	pct_chg = (close / pre_close - 1.0) * 100.0
	vol = pd.DataFrame(rng.uniform(2e6, 5e6, size=(n_days, n_stocks)), index=dates, columns=cols)
	amount = close * vol / 1000.0
	mv = pd.DataFrame(rng.uniform(12.0, 50.0, size=(n_days, n_stocks)), index=dates, columns=cols)
	is_st = pd.DataFrame(False, index=dates, columns=cols)
	list_dates = pd.Series(pd.Timestamp("2020-01-01"), index=cols)
	main_net = pd.DataFrame(rng.normal(200.0, 800.0, size=(n_days, n_stocks)), index=dates, columns=cols)

	zz1000 = pd.Series(6000.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, size=n_days)), index=dates)
	hs300 = pd.Series(3800.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.008, size=n_days)), index=dates)
	zz2000 = pd.Series(2200.0 * np.cumprod(1.0 + rng.normal(0.0006, 0.011, size=n_days)), index=dates)
	nikkei = pd.Series(1.5 * np.cumprod(1.0 + rng.normal(0.0002, 0.008, size=n_days)), index=dates)

	prof = pd.DataFrame(rng.uniform(2e7, 2e8, size=(n_days, n_stocks)), index=dates, columns=cols)
	fcf = pd.DataFrame(rng.uniform(1e7, 1e8, size=(n_days, n_stocks)), index=dates, columns=cols)
	roe_m = pd.DataFrame(rng.uniform(0.05, 0.15, size=(n_days, n_stocks)), index=dates, columns=cols)
	roe_s = pd.DataFrame(rng.uniform(0.01, 0.05, size=(n_days, n_stocks)), index=dates, columns=cols)
	eq = pd.DataFrame(rng.uniform(-0.02, 0.08, size=(n_days, n_stocks)), index=dates, columns=cols)
	pe = pd.DataFrame(rng.uniform(10.0, 40.0, size=(n_days, n_stocks)), index=dates, columns=cols)
	dv = pd.DataFrame(rng.uniform(0.5, 4.0, size=(n_days, n_stocks)), index=dates, columns=cols)
	ind_names = ["机械", "化工", "电子", "医药", "银行", "有色金属"]
	ind = pd.DataFrame(
		np.tile([ind_names[i % len(ind_names)] for i in range(n_stocks)], (n_days, 1)),
		index=dates,
		columns=cols,
	)
	div_idx = pd.Series(5000.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.006, size=n_days)), index=dates)

	if perturb_after is not None:
		mask = dates > perturb_after
		close.loc[mask] *= 3.5
		high.loc[mask] *= 3.5
		low.loc[mask] *= 3.5
		pct_chg.loc[mask] = 9.0
		mv.loc[mask] *= 4.0
		pe.loc[mask] *= 5.0
		dv.loc[mask] = 0.0
		fcf.loc[mask] = -9e8
		zz1000.loc[mask] *= 0.3
		nikkei.loc[mask] *= 0.2

	fund = SmallCapV5FundamentalData(
		profit_ttm=prof,
		fcf_ttm=fcf,
		roe_ttm=roe_m,
		roe_12q_mean=roe_m,
		roe_12q_std=roe_s,
		earnings_quality=eq,
		pe_ttm=pe,
		dv_ttm=dv,
		industry=ind,
		dividend_index=div_idx,
		metadata={"source": "synthetic"},
	)
	return SmallCapV3MarketData(
		close=close,
		high=high,
		low=low,
		pre_close=pre_close,
		pct_chg=pct_chg,
		vol=vol,
		amount=amount,
		total_mv_yi=mv,
		is_st=is_st,
		list_dates=list_dates,
		zz1000=zz1000,
		hs300=hs300,
		nikkei=nikkei,
		open_price=open_p,
		main_net=main_net,
		zz2000=zz2000,
		fundamentals=fund,
		data_sources={"source": "synthetic"},
	)


class _StickyOpenBroker(PaperBroker):
	"""模拟挂单受理后暂未成交、仅在 cancel() 时撤成终态的券商。"""

	def poll(self):
		result = list(self.events)
		self.events.clear()
		return result


class SmallCapV5LiveAutomationTest(unittest.TestCase):
	def test_strategy_catalog_registers_small_cap_v5_blend50(self) -> None:
		self.assertIn(STRATEGY_ID, STRATEGIES)
		self.assertEqual(STRATEGIES[STRATEGY_ID].kind, "targets")
		self.assertNotIn("small_cap_v5_blend50", APP_STRATEGIES)

	def test_v5_live_signal_is_strictly_causal_under_future_perturbation(self) -> None:
		base = _build_synthetic_v5_market(n_days=80, n_stocks=16)
		sig_ts = base.close.index[55]
		trd_ts = base.close.index[56]
		pert = _build_synthetic_v5_market(n_days=80, n_stocks=16, perturb_after=sig_ts)

		p_s1 = SmallCapParams(
			tranche_count=5,
			stock_num=6,
			pool_num=12,
			turnover_top_n=4,
			avoid_months=(1, 4),
			panic_dd_days=20,
			value_w=0.25,
			industry_max_pct=0.35,
		)
		p_s4 = SmallCapParams(
			tranche_count=5,
			stock_num=6,
			pool_num=12,
			market_guard=False,
			turnover_guard=False,
			drawdown_guard=False,
			nikkei_guard=False,
			avoid_months=(),
			panic_enabled=False,
			micro_timing_enabled=True,
			micro_timing_off_pos=0.0,
			micro_bottom_bypass_ramp=True,
			value_w=0.25,
			industry_max_pct=0.35,
		)
		r1 = generate_v5_blend50_daily_signal(
			base,
			signal_date=sig_ts,
			trade_date=trd_ts,
			launch_date=base.close.index[45],
			warmup_start=base.close.index[25],
			params_s1=p_s1,
			params_s4=p_s4,
			micro_size=10,
			micro_min_listed_days=10,
		)
		r2 = generate_v5_blend50_daily_signal(
			pert,
			signal_date=sig_ts,
			trade_date=trd_ts,
			launch_date=base.close.index[45],
			warmup_start=base.close.index[25],
			params_s1=p_s1,
			params_s4=p_s4,
			micro_size=10,
			micro_min_listed_days=10,
		)
		self.assertEqual(r1.target_weights, r2.target_weights)
		self.assertEqual(r1.selected_top30, r2.selected_top30)
		self.assertAlmostEqual(r1.sleeve_weight_s1, r2.sleeve_weight_s1, places=10)
		self.assertAlmostEqual(r1.blended_exposure, r2.blended_exposure, places=10)
		self.assertLessEqual(sum(r1.target_weights.values()), 1.0 + 1e-8)

	def test_v5_live_signal_qe_quarter_reset_and_artifact_roundtrip(self) -> None:
		data = _build_synthetic_v5_market(n_days=75, n_stocks=14, start="2025-10-01")
		# 找 2025-12 最后一个交易日 -> 2026-01 第一个交易日（跨季边界）
		q4_dates = [d for d in data.close.index if d.year == 2025 and d.month == 12]
		q1_dates = [d for d in data.close.index if d.year == 2026 and d.month == 1]
		self.assertTrue(q4_dates and q1_dates)
		sig_ts = q4_dates[-1]
		trd_ts = q1_dates[0]

		p_s1 = SmallCapParams(
			tranche_count=5, stock_num=5, pool_num=10, turnover_top_n=4,
			avoid_months=(1, 4), panic_dd_days=20, value_w=0.25, industry_max_pct=0.40,
		)
		p_s4 = SmallCapParams(
			tranche_count=5, stock_num=5, pool_num=10,
			market_guard=False, turnover_guard=False, drawdown_guard=False, nikkei_guard=False,
			avoid_months=(), panic_enabled=False,
			micro_timing_enabled=True, micro_timing_off_pos=0.0, micro_bottom_bypass_ramp=True,
			value_w=0.25, industry_max_pct=0.40,
		)
		res = generate_v5_blend50_daily_signal(
			data,
			signal_date=sig_ts,
			trade_date=trd_ts,
			launch_date=data.close.index[35],
			warmup_start=data.close.index[25],
			params_s1=p_s1,
			params_s4=p_s4,
			micro_size=10,
			micro_min_listed_days=10,
		)
		# 跨季首日必须重置虚拟权重回 50/50，且 1 月份 S1 必须受 avoid_months 约束压到 0
		self.assertTrue(res.quarter_rebalanced)
		self.assertAlmostEqual(res.sleeve_weight_s1, 0.50, places=8)
		self.assertAlmostEqual(res.sleeve_weight_s4, 0.50, places=8)
		self.assertEqual(res.exposure_s1, 0.0)
		self.assertLessEqual(res.blended_exposure, 0.50 + 1e-8)

		with tempfile.TemporaryDirectory() as tmp:
			paths = write_v5_signal_artifacts(res, Path(tmp))
			loaded = read_targets(paths["targets_latest"])
			self.assertEqual(set(loaded["strategy_id"]), {STRATEGY_ID})
			self.assertEqual(loaded["signal_date"].iloc[0], sig_ts.strftime("%Y-%m-%d"))
			self.assertEqual(loaded["trade_date"].iloc[0], trd_ts.strftime("%Y-%m-%d"))

	def test_v5_live_signal_fails_closed_on_stale_data(self) -> None:
		data = _build_synthetic_v5_market(n_days=60, n_stocks=12)
		future_sig = data.close.index[-1] + pd.Timedelta(days=3)
		future_trd = future_sig + pd.Timedelta(days=1)
		with self.assertRaises(ValueError):
			generate_v5_blend50_daily_signal(data, signal_date=future_sig, trade_date=future_trd)

	def test_execute_session_refreshes_stale_quote_without_duplicate_orders(self) -> None:
		with tempfile.TemporaryDirectory() as tmp:
			ledger = PortfolioLedger(Path(tmp) / "portfolios.sqlite")
			broker = PaperBroker("99021736")
			ledger.create_portfolio("99021736", STRATEGY_ID, 1_000_000.0, "2026-12-07")
			engine = ExecutionEngine(ledger, broker, STRATEGY_ID)
			now = datetime(2026, 12, 7, 9, 31, tzinfo=SHANGHAI)
			try:
				orig_rebalance = engine.rebalance
				calls = {"n": 0}

				def flaky_rebalance(*args, **kwargs):
					calls["n"] += 1
					if calls["n"] == 1:
						raise ValueError("stale/unverified live quote: 600000.SH")
					return orig_rebalance(*args, **kwargs)

				engine.rebalance = flaky_rebalance  # type: ignore[method-assign]
				q = Quote("600000.SH", 10.0, now, "xtquant", upper_limit=11.0, lower_limit=9.0)
				res, _ = execute_v5_rebalance_session(
					engine,
					lambda syms, ts: {s: q for s in syms},
					weights={"600000.SH": 0.20},
					signal_date="2026-12-04",
					trade_date="2026-12-07",
					seconds=10.0,
					interval=0.1,
					now_fn=lambda: now,
					sleep_fn=lambda _: None,
				)
				self.assertEqual(res["stale_quote_refreshes"], 1)
				self.assertEqual(res["status"], "completed")
				self.assertEqual(len(ledger.orders("99021736", STRATEGY_ID)), 1)
			finally:
				engine.close()
				ledger.close()

	def test_cleanup_cancels_unfilled_orders_and_unblocks_next_day(self) -> None:
		with tempfile.TemporaryDirectory() as tmp:
			ledger = PortfolioLedger(Path(tmp) / "portfolios.sqlite")
			broker = _StickyOpenBroker("99021736")
			ledger.create_portfolio("99021736", STRATEGY_ID, 1_000_000.0, "2026-12-07")
			engine = ExecutionEngine(ledger, broker, STRATEGY_ID)
			now = datetime(2026, 12, 7, 9, 31, tzinfo=SHANGHAI)
			try:
				q = Quote("600000.SH", 10.0, now, "xtquant", upper_limit=11.0, lower_limit=9.0)
				res = engine.rebalance({"600000.SH": 0.10}, {"600000.SH": q}, signal_date="2026-12-04", trade_date="2026-12-07", now=now)
				self.assertEqual(res["status"], "pending")
				self.assertEqual(len(ledger.unresolved("99021736", STRATEGY_ID)), 1)

				clean = cleanup_v5_unfilled_orders(
					engine, cancel_unfilled=True, seconds=2.0, interval=0.1, sleep_fn=lambda _: None
				)
				self.assertEqual(clean["initial_unresolved"], 1)
				self.assertEqual(len(clean["canceled_client_ids"]), 1)
				self.assertEqual(clean["remaining_unresolved"], 0)
				# 撤单结算后次日推进不得再被未决订单阻塞
				ledger.advance_day("99021736", STRATEGY_ID, "2026-12-08")
				self.assertEqual(ledger.wallet("99021736", STRATEGY_ID)["day"], "2026-12-08")
			finally:
				engine.close()
				ledger.close()


def test_execute_session_reconciles_late_sell_fills_and_resumes_fixed_batch(tmp_path):
	now = datetime(2026, 12, 10, 9, 31, tzinfo=SHANGHAI)
	day, signal_day = "2026-12-10", "2026-12-09"
	sells = {"000001.SZ", "000002.SZ"}
	buy = "000003.SZ"
	trader = FakeTrader()
	trader.asset.cash = 10_000.0
	positions = {symbol: 100 for symbol in sells}
	orders, trades = [], []
	trader.query_stock_orders = lambda *_, **__: list(orders)
	trader.query_stock_trades = lambda *_, **__: list(trades)
	trader.query_stock_positions = lambda *_: [
		SimpleNamespace(account_id="test", stock_code=symbol, volume=quantity,
		                can_use_volume=quantity if symbol in sells else 0)
		for symbol, quantity in positions.items()
	]

	def submit(account, symbol, side, quantity, _, price, strategy, client_id):
		broker_id = str(len(orders) + 100)
		fields = dict(account_id=account.account_id, stock_code=symbol, order_type=side,
		              order_sysid=broker_id, order_remark=client_id, traded_volume=quantity)
		orders.append(SimpleNamespace(**fields, order_status=56, order_time=now.timestamp()))
		trades.append(SimpleNamespace(**fields, traded_price=price, traded_time=now.timestamp(), trade_id=broker_id))
		if side == 24:
			del positions[symbol]
			trader.asset.cash += quantity * price - 5
		else:
			positions[symbol] = quantity
			trader.asset.cash -= quantity * price + 5
		return {"order_sys_id": broker_id}

	trader.order_stock_result = submit
	broker = QmtTradingProvider("test", trader=trader, enable_orders=True, clock=lambda: now)
	with closing(PortfolioLedger(tmp_path / "ledger.sqlite")) as ledger:
		ledger.create_portfolio("test", STRATEGY_ID, 10_000, signal_day)
		for symbol in sells:
			ledger.seed_position("test", STRATEGY_ID, symbol, 100, 100, 10)
		with closing(ExecutionEngine(ledger, broker, STRATEGY_ID)) as engine:
			def quotes(symbols, timestamp):
				return {s: Quote(s, 10, timestamp, "xtquant", upper_limit=11, lower_limit=9) for s in symbols}

			args = dict(weights={buy: 0.2}, signal_date=signal_day, trade_date=day, now_fn=lambda: now)
			first, _ = execute_v5_rebalance_session(engine, quotes, **args, seconds=5, sleep_fn=lambda _: None)
			assert first["reconciliation_retries"] == 1
			assert first["status"] == "completed"
			assert ledger.reconciliation("test", broker.snapshot())["ok"]
			assert [order.order_type for order in orders] == [24, 24, 23]
			assert len(ledger.read_activity()[0].rows) == 3

		with closing(ExecutionEngine(ledger, broker, STRATEGY_ID)) as resumed:
			result, marks = execute_v5_rebalance_session(resumed, quotes, **args, seconds=0)
			assert result["status"] == "completed"
			assert result["batch_id"] == first["batch_id"]
			assert set(marks) == {buy}
			assert len(orders) == 3


def test_execute_reports_persistent_reconciliation_failure_without_dispatch(monkeypatch, tmp_path):
	day, signal_day = "2026-12-10", "2026-12-09"
	now = datetime(2026, 12, 10, 9, 31, tzinfo=SHANGHAI)
	symbol = "000001.SZ"
	ledger_path = tmp_path / "ledger.sqlite"
	with closing(PortfolioLedger(ledger_path)) as ledger:
		ledger.create_portfolio("test", STRATEGY_ID, 10_000, signal_day)
		ledger.seed_position("test", STRATEGY_ID, symbol, 100, 100, 10)
	TargetPortfolio(STRATEGY_ID, signal_day, day, {symbol: 0.5}).to_frame().to_csv(
		tmp_path / "targets_20261210.csv", index=False,
	)
	trader = FakeTrader()  # No position and no fill at the broker.

	def context(**kwargs):
		ledger = PortfolioLedger(kwargs["ledger_path"])
		broker = QmtTradingProvider("test", trader=trader, enable_orders=True)
		return ledger, broker, None, ExecutionEngine(ledger, broker, STRATEGY_ID)

	monkeypatch.setattr(daily, "create_v5_trading_context", context)
	monkeypatch.setattr(daily, "run_v5_live_quotes", lambda *_: {
		symbol: Quote(symbol, 10, now, "xtquant", upper_limit=11, lower_limit=9),
	})
	monkeypatch.setattr(daily, "execute_v5_rebalance_session",
	                    lambda *args, **kwargs: execute_v5_rebalance_session(*args, **kwargs, now_fn=lambda: now))
	assert daily.main(["execute", "--account", "test", "--ledger", str(ledger_path), "--state-dir", str(tmp_path),
	                   "--capital", "10000", "--trade-date", day, "--enable-orders", "--skip-calendar-check",
	                   "--seconds", "0"]) == 4
	report = json.loads((tmp_path / "runs/20261210/account.json").read_text())["report"]["rebalance_result"]
	assert report["status"] == "blocked_reconciliation"
	assert report["reconciliation"]["position_shortages"] == {symbol: 100}
	assert not any(method == "submit" for method, _ in trader.calls)


def test_holdings_lists_positions_outside_current_strategy(monkeypatch, tmp_path, capsys):
	symbol = "000001.SZ"
	other = "600000.SH"
	ledger_path = tmp_path / "ledger.sqlite"
	with closing(PortfolioLedger(ledger_path)) as ledger:
		ledger.create_portfolio("test", STRATEGY_ID, 100_000, "2026-12-11")
		ledger.seed_position("test", STRATEGY_ID, symbol, 100, 100, 9)
		ledger.create_portfolio("test", "other_strategy", 100_000, "2026-12-11")
		ledger.seed_position("test", "other_strategy", other, 100, 100, 19)
	trader = FakeTrader()
	trader.query_stock_positions = lambda *_: [
		SimpleNamespace(
			account_id="test", stock_code=symbol, stock_name="平安银行",
			volume=300, can_use_volume=240, cost_price=8, price=10, market_value=3000,
		),
		SimpleNamespace(
			account_id="test", stock_code=other, stock_name="浦发银行",
			volume=200, can_use_volume=150, cost_price=20, price=22, market_value=4400,
		),
	]

	def context(*, account_id, strategy_id, ledger_path, datahub_config, enable_orders):
		ledger = PortfolioLedger(ledger_path)
		broker = QmtTradingProvider(account_id, trader=trader, enable_orders=enable_orders)
		return ledger, broker, None, ExecutionEngine(ledger, broker, strategy_id)

	monkeypatch.setattr(daily, "create_v5_trading_context", context)
	monkeypatch.setattr(daily, "_check_is_trading_day", lambda _: pytest.fail("holdings required a trading day"))

	assert daily.main([
		"holdings", "--account", "test", "--state-dir", str(tmp_path), "--ledger", str(ledger_path),
	]) == 0
	report = json.loads(capsys.readouterr().out)
	assert report["mode"] == "read_only_no_dispatch"
	assert report["non_strategy_holdings_count"] == 2
	assert [row["symbol"] for row in report["non_strategy_holdings"]] == [other, symbol]
	assert report["non_strategy_holdings"][1]["strategy_quantity"] == 100
	assert report["non_strategy_holdings"][1]["outside_quantity"] == 200
	assert report["non_strategy_holdings"][1]["outside_market_value"] == 2000
	assert report["reconciliation"]["unallocated_positions"] == {symbol: 200, other: 100}
	assert not any(method in {"submit", "cancel"} for method, _ in trader.calls)

	day, signal_day = "2026-12-14", "2026-12-11"
	TargetPortfolio(STRATEGY_ID, signal_day, day, {symbol: 0.1}).to_frame().to_csv(
		tmp_path / "targets_20261214.csv", index=False,
	)
	now = datetime(2026, 12, 14, 9, 31, tzinfo=SHANGHAI)
	monkeypatch.setattr(daily, "_check_is_trading_day", lambda _: (True, signal_day, day))
	monkeypatch.setattr(daily, "run_v5_live_quotes", lambda *_: {
		symbol: Quote(symbol, 10, now, "xtquant", upper_limit=11, lower_limit=9),
	})

	assert daily.main([
		"plan", "--account", "test", "--state-dir", str(tmp_path), "--ledger", str(ledger_path),
		"--trade-date", day, "--capital", "100000", "--skip-calendar-check",
	]) == 0
	plan_report = json.loads((tmp_path / "runs/20261214/plan.json").read_text())
	assert plan_report["non_strategy_holdings_count"] == 2
	assert plan_report["non_strategy_holdings"] == report["non_strategy_holdings"]


def test_execute_refuses_to_dispatch_when_the_local_clock_drifts_from_the_bridge(
		monkeypatch, tmp_path, desktop_notifications):
	day, signal_day = "2026-12-10", "2026-12-09"
	now = datetime(2026, 12, 10, 9, 31, tzinfo=SHANGHAI)
	symbol = "000001.SZ"
	ledger_path = tmp_path / "ledger.sqlite"
	with closing(PortfolioLedger(ledger_path)) as ledger:
		ledger.create_portfolio("test", STRATEGY_ID, 10_000, signal_day)
		ledger.seed_position("test", STRATEGY_ID, symbol, 100, 100, 10)
	TargetPortfolio(STRATEGY_ID, signal_day, day, {symbol: 0.5}).to_frame().to_csv(
		tmp_path / "targets_20261210.csv", index=False,
	)
	trader = FakeTrader()
	# 本机与 bridge 侧相差接近 16 小时：不校时就不该发出任何委托。
	trader.client.call = lambda *args, **kwargs: {"pong": True, "server_time": "2000-01-01 00:00:00"}

	def context(**kwargs):
		ledger = PortfolioLedger(kwargs["ledger_path"])
		broker = QmtTradingProvider(
			"test", trader=trader, enable_orders=True,
			time_guard=ClockGuard(lambda: trader.client.call("ping"), tz=SHANGHAI, resync=None),
		)
		return ledger, broker, None, ExecutionEngine(ledger, broker, STRATEGY_ID)

	monkeypatch.setattr(daily, "create_v5_trading_context", context)
	monkeypatch.setattr(daily, "run_v5_live_quotes", lambda *_: {
		symbol: Quote(symbol, 10, now, "xtquant", upper_limit=11, lower_limit=9),
	})
	with pytest.raises(ClockSkewError, match="本机时钟比 QMT"):
		daily.main(["execute", "--account", "test", "--ledger", str(ledger_path), "--state-dir", str(tmp_path),
		            "--capital", "10000", "--trade-date", day, "--enable-orders", "--skip-calendar-check",
		            "--seconds", "0"])
	assert not any(method == "submit" for method, _ in trader.calls)
	assert desktop_notifications  # 阶段失败已通知


def test_daily_cli_recovers_the_original_qmt_order_without_strategy_name(monkeypatch, tmp_path, desktop_notifications):
	now = datetime(2026, 12, 7, 13, tzinfo=SHANGHAI)
	trade_day, signal_day = "2026-12-07", "2026-12-04"
	symbol = "600000.SH"
	ledger_path = tmp_path / "portfolios.sqlite"
	target_path = tmp_path / "targets_20261207.csv"
	targets = TargetPortfolio(STRATEGY_ID, signal_day, trade_day, {symbol: 0.01}).to_frame()
	trader = FakeTrader()
	trader.asset.cash = 1_000_000.0
	trader.order_stock_result = lambda *args: trader.calls.append(("submit", args)) or {"message": "UNCONFIRMED"}
	quote = Quote(symbol, 10.0, now, "xtquant", upper_limit=11.0, lower_limit=9.0)
	context_calls = []

	def context(*, account_id, strategy_id, ledger_path, datahub_config, enable_orders):
		context_calls.append(enable_orders)
		ledger = PortfolioLedger(ledger_path)
		broker = QmtTradingProvider(account_id, trader=trader, enable_orders=enable_orders, clock=lambda: now)
		return ledger, broker, None, ExecutionEngine(ledger, broker, strategy_id)

	def run(command, *flags):
		return daily.main([command, "--account", "test", "--trade-date", trade_day,
		                  "--state-dir", str(tmp_path), "--ledger", str(ledger_path), "--seconds", "0", *flags])

	monkeypatch.setattr(daily, "create_v5_trading_context", context)
	monkeypatch.setattr(daily, "_check_is_trading_day", lambda date: (True, signal_day, date))
	monkeypatch.setattr(daily, "run_v5_live_quotes", lambda *_: {symbol: quote})
	monkeypatch.setattr(daily, "execute_v5_rebalance_session",
	                    lambda *args, **kwargs: execute_v5_rebalance_session(*args, **kwargs, now_fn=lambda: now))

	targets.assign(signal_date="2026-12-03").to_csv(target_path, index=False)
	with pytest.raises(ValueError, match="上一交易日"):
		run("execute", "--enable-orders")
	assert context_calls == []

	targets.to_csv(target_path, index=False)
	assert run("plan") == 0
	assert run("execute", "--enable-orders") == 3
	assert run("resume", "--enable-orders") == 3
	assert run("cleanup", "--cancel-unfilled", "--enable-orders") == 3
	assert run("reconcile") == 3
	with closing(PortfolioLedger(ledger_path, read_only=True)) as ledger:
		[order] = ledger.unresolved("test", STRATEGY_ID)
	assert order["status"] == "unknown"
	assert "UNCONFIRMED" in order["detail"]
	[submit] = [args for name, args in trader.calls if name == "submit"]
	assert submit[-2:] == (STRATEGY_ID, order["client_id"])
	assert not any(name == "cancel" for name, _ in trader.calls)

	fill = dict(account_id="test", stock_code=symbol, order_type=23, order_sysid="0000123",
	            order_remark=order["client_id"], traded_volume=order["quantity"], strategy_name="")
	trader.query_stock_orders = lambda *args, **kwargs: [
		SimpleNamespace(**fill, order_status=56, order_time=now.timestamp())]
	trader.query_stock_trades = lambda *args, **kwargs: [
		SimpleNamespace(**fill, trade_id="fake-fill", traded_time=now.timestamp(), traded_price=10.0)]
	trader.query_stock_positions = lambda *args: [
		SimpleNamespace(account_id="test", stock_code=symbol, volume=order["quantity"], can_use_volume=0)]
	trader.asset.cash -= order["quantity"] * 10.0

	assert run("reconcile") == 0
	assert run("status") == 0
	assert [(notice[-8], notice[-2]) for notice in desktop_notifications] == [
		("Small Cap V5 · 开盘调仓", "2"),  # Rejected stale targets.
		("Small Cap V5 · 开盘调仓", "2"),
		("Small Cap V5 · 盘中续跑", "2"),
		("Small Cap V5 · 盘尾清理", "2"),
		("Small Cap V5 · 盘后对账", "2"),
		("Small Cap V5 · 盘后对账", "1"),
	]
	with closing(PortfolioLedger(ledger_path, read_only=True)) as ledger:
		assert not ledger.unresolved("test", STRATEGY_ID)
		assert ledger.order(order["client_id"])["broker_id"] == "0000123"
		assert ledger.positions("test", STRATEGY_ID)[symbol]["quantity"] == order["quantity"]
		assert len(ledger.read_activity()[0].rows) == 1
	assert pd.read_csv(tmp_path / "daily_nav_log.csv")["unresolved_count"].tolist() == [0]


def test_prior_day_rollover_requires_verified_counter_evidence(monkeypatch, tmp_path):
	ledger_path = tmp_path / "ledger.sqlite"
	old_day, today = "2026-12-07", "2026-12-08"
	symbol = "600000.SH"
	with closing(PortfolioLedger(ledger_path)) as ledger:
		ledger.create_portfolio("test", STRATEGY_ID, 1_000_000, old_day)
		ledger.reserve(OrderRequest("originalRemark", "test", STRATEGY_ID, "batch", symbol, "buy", 300, 10, old_day))
		ledger.update_status("originalRemark", "unknown")
	TargetPortfolio(STRATEGY_ID, old_day, today, {symbol: 0.1}).to_frame().to_csv(
		tmp_path / "targets_20261208.csv", index=False,
	)
	trader = FakeTrader()
	monkeypatch.setattr(daily, "_check_is_trading_day", lambda _: (True, old_day, today))
	clock = datetime.fromisoformat(today + "T09:31:00+08:00")
	quote = Quote(symbol, 10, clock, "xtquant", upper_limit=11, lower_limit=9)
	monkeypatch.setattr(daily, "run_v5_live_quotes", lambda *_: {symbol: quote})
	monkeypatch.setattr(daily, "execute_v5_rebalance_session",
	                    lambda *args, **kwargs: execute_v5_rebalance_session(*args, **kwargs, now_fn=lambda: clock))

	def context(*, account_id, strategy_id, ledger_path, datahub_config, enable_orders):
		ledger = PortfolioLedger(ledger_path)
		broker = QmtTradingProvider(account_id, trader=trader, enable_orders=enable_orders)
		return ledger, broker, None, ExecutionEngine(ledger, broker, strategy_id)

	monkeypatch.setattr(daily, "create_v5_trading_context", context)
	common = ["--account", "test", "--state-dir", str(tmp_path), "--ledger", str(ledger_path)]
	execute = ["execute", *common, "--trade-date", today, "--enable-orders", "--seconds", "0"]
	assert daily.main(execute) == 3
	report = json.loads((tmp_path / "runs/20261208/blocked_rollover.json").read_text())
	assert report["status"] == "blocked_unresolved_rollover"
	assert report["wallet_day"] == old_day
	assert report["unresolved"][0]["has_broker_id"] is False
	assert not any(method in {"submit", "cancel"} for method, _ in trader.calls)

	evidence = {
		"account_id": "test", "strategy_id": STRATEGY_ID, "trade_date": old_day, "symbol": symbol, "side": "buy",
		"client_id": "originalRemark", "broker_id": "0000456", "status": "canceled", "reported": 200,
		"source_ref": "synthetic-counter-export",
		"fills": [
			{"trade_id": "one", "timestamp": old_day + "T10:00:00+08:00", "quantity": 100, "price": 10},
			{"trade_id": "two", "timestamp": old_day + "T10:03:00+08:00", "quantity": 100, "price": 11},
		],
	}
	path = tmp_path / "evidence.json"
	args = ["reconcile", *common, "--order-evidence", str(path)]
	path.write_text(json.dumps(evidence))
	with pytest.raises(ValueError, match="fill violates limit price"):
		daily.main(args)
	with closing(PortfolioLedger(ledger_path)) as ledger:
		assert ledger.order("originalRemark")["filled"] == 0
		assert ledger.order("originalRemark")["status"] == "unknown"
		assert ledger.positions("test", STRATEGY_ID) == {}

	evidence["fills"][1]["price"] = 9.9
	path.write_text(json.dumps(evidence))
	assert daily.main(args) == 0
	assert daily.main(args) == 0
	with closing(PortfolioLedger(ledger_path)) as ledger:
		assert not ledger.unresolved("test", STRATEGY_ID)
		assert ledger.positions("test", STRATEGY_ID)[symbol]["quantity"] == 200
		assert len(ledger.read_activity()[0].rows) == 2
		trader.asset.cash = ledger.wallet("test", STRATEGY_ID)["cash"]
	trader.query_stock_positions = lambda *_: [
		SimpleNamespace(account_id="test", stock_code=symbol, volume=200, can_use_volume=200),
	]
	assert daily.main(execute) == 3  # The Fake has acknowledged the fresh order, with no fill yet.
	[submit] = [args for name, args in trader.calls if name == "submit"]
	assert submit[-1] != "originalRemark"
	with closing(PortfolioLedger(ledger_path)) as ledger:
		assert ledger.wallet("test", STRATEGY_ID)["day"] == today
		assert ledger.order(submit[-1])["status"] == "submitted"
	assert daily.main(args) == 0


def test_verified_no_fill_rejection_clears_reservation_without_contract(monkeypatch, tmp_path):
	day = "2026-12-07"
	ledger_path = tmp_path / "portfolios.sqlite"
	with closing(PortfolioLedger(ledger_path)) as ledger:
		ledger.create_portfolio("test", STRATEGY_ID, 10_000, day)
		ledger.reserve(OrderRequest("originalRemark", "test", STRATEGY_ID, "batch", "600000.SH", "buy", 100, 10, day))
		ledger.update_status("originalRemark", "unknown")
		assert ledger.available_cash("test", STRATEGY_ID) < 10_000
	monkeypatch.setattr(daily, "create_v5_trading_context", lambda **_: pytest.fail("evidence import connected to QMT"))
	path = tmp_path / "evidence.json"
	path.write_text(json.dumps({
		"account_id": "test", "strategy_id": STRATEGY_ID, "trade_date": day, "symbol": "600000.SH", "side": "buy",
		"client_id": "originalRemark", "broker_id": "", "status": "rejected", "reported": 0, "fills": [],
		"source_ref": "synthetic-rejection-record",
	}))
	assert daily.main(["reconcile", "--account", "test", "--state-dir", str(tmp_path), "--ledger", str(ledger_path),
	                   "--order-evidence", str(path)]) == 0
	with closing(PortfolioLedger(ledger_path)) as ledger:
		assert ledger.order("originalRemark")["status"] == "rejected"
		assert ledger.available_cash("test", STRATEGY_ID) == 10_000
		assert not ledger.unresolved("test", STRATEGY_ID)


def test_legacy_small5_strategy_identity_migrates_idempotently(tmp_path):
	legacy = LEGACY_STRATEGY_IDS[0]
	assert legacy != STRATEGY_ID
	day = "2026-12-07"
	ledger_path = tmp_path / "portfolios.sqlite"
	with closing(PortfolioLedger(ledger_path)) as ledger:
		ledger.create_portfolio("test", legacy, 10_000, day)
	with closing(sqlite3.connect(ledger_path)) as connection, connection:
		connection.execute(
			"INSERT INTO positions (account, strategy, symbol, quantity, sellable, cost) VALUES (?,?,?,?,?,?)",
			("test", legacy, "600000.SH", 100, 0, 10.0),
		)
	assert pending_legacy_strategy_ids(account_id="test", ledger_path=ledger_path) == [legacy]

	state_dir = tmp_path / "state"
	state_dir.mkdir()
	state_path = state_dir / "state.json"
	state_path.write_text(json.dumps({"strategy_id": legacy, "launch_date": day}), encoding="utf-8")

	report = migrate_legacy_strategy_identity(
		account_id="test", ledger_path=ledger_path, state_dir=state_dir,
	)
	assert report["state_json"] == "migrated"
	assert report["ledger_rows"]["wallets"] == 1
	assert json.loads(state_path.read_text(encoding="utf-8"))["strategy_id"] == STRATEGY_ID
	assert pending_legacy_strategy_ids(account_id="test", ledger_path=ledger_path) == []
	with closing(PortfolioLedger(ledger_path)) as ledger:
		assert ledger.wallet("test", STRATEGY_ID)["cash"] == 10_000
		assert ledger.positions("test", STRATEGY_ID)["600000.SH"]["quantity"] == 100

	again = migrate_legacy_strategy_identity(
		account_id="test", ledger_path=ledger_path, state_dir=state_dir,
	)
	assert again["ledger_rows"] == {}
	assert again["state_json"] == "already_current"


def test_cli_refuses_ledger_phases_until_legacy_identity_is_migrated(tmp_path, monkeypatch):
	legacy = LEGACY_STRATEGY_IDS[0]
	ledger_path = tmp_path / "portfolios.sqlite"
	with closing(PortfolioLedger(ledger_path)) as ledger:
		ledger.create_portfolio("test", legacy, 10_000, "2026-12-07")
	monkeypatch.setattr(daily, "create_v5_trading_context", lambda **_: pytest.fail("plan connected to QMT"))
	with pytest.raises(SystemExit, match="migrate"):
		daily.main(["plan", "--account", "test", "--state-dir", str(tmp_path), "--ledger", str(ledger_path),
		            "--skip-calendar-check"])
	assert daily.main(["migrate", "--account", "test", "--state-dir", str(tmp_path),
	                   "--ledger", str(ledger_path)]) == 0
	assert pending_legacy_strategy_ids(account_id="test", ledger_path=ledger_path) == []


if __name__ == "__main__":
	unittest.main()
