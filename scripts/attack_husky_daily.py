"""Attack Husky R17-21 低回撤均衡版 (K5_ens20_pos345) 每日自动化模拟执行与对账 CLI。

支持命令：
  prepare    盘前校验日历、增量同步全市场日频至 T-1 收盘、校验 17 个冻结 2026 模型并生成当日候选池（08:35）
  auction    09:20–09:24:57 采集集合竞价路径与 54s/57s 快照，09:24:57 评分并按半仓上限并发下竞价买单，
             09:25 后与 09:30:05 两次同步并撤销全部未成交买单，持久化成交批次到 lots.json（09:19:30）
  sell       09:31–10:00 采集分钟路径，10:00 运行 sell10_2026.txt，按 ml_sell_t2late 因果涨停锁仓/炸板即卖
             状态机在 10:01–14:50 逐分钟分批提交卖单（09:30:30）
  cleanup    14:53 盘尾同步并按需撤销未成交挂单
  reconcile  盘后估值对账、更新当日净值归档 daily_nav_log.csv，或导入已核验柜台凭证（15:15 / 16:05）
  plan       只读预览当日盘前/竞价候选与账户状态（绝不下单）
  holdings   只读列出物理账户中不属于当前 Attack Husky 策略的持仓
  status     只读查看本地钱包、持仓、批次、委托与最新净值状态

安全边界：
  - 默认硬绑定模拟账户 99021736、策略 ID attack_husky_k5_ens20_pos345、初始基准资金 1,000,000 元、
    新开仓截止日 2026-12-31（到期后自动跳过新开买单，仍继续执行持仓卖出与盘后对账）。
  - auction / sell / cleanup --cancel-unfilled 必须显式传入 --enable-orders 才派发委托；不修改服务端开关。
  - 所有写操作使用独立文件互斥锁，避免定时任务重叠。
"""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime, time as dt_time
import fcntl
import hashlib
import json
from pathlib import Path
from subprocess import CalledProcessError, SubprocessError, run as run_command
import sys
import time as time_mod
from typing import Any, Iterator

import numpy as np
import pandas as pd

if __package__ in (None, ""):
	sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.atomic_file import atomic_file
from src.broker_contracts import BrokerEvent
from src.datahub.config import resolve_tushare_token
from src.datahub.models import DataRequest
from src.datahub.resource_lifecycle import close_resources
from src.datahub.ticker import TickerMapper
from src.execution_targets import iso_day
from src.trading.market import live_quotes
from src.trading.portfolio import PortfolioLedger, UnresolvedRollover
from src.utils.attack_husky_live import (
	AuctionCollector,
	CausalLockStateMachine,
	DEFAULT_CACHE_DIR,
	DEFAULT_LEDGER_PATH,
	DEFAULT_MAX_BUY_DATE,
	DEFAULT_MODEL_YEAR,
	DEFAULT_RAW_DATA_DIR,
	DEFAULT_SIM_ACCOUNT_ID,
	DEFAULT_SIM_CAPITAL,
	DEFAULT_STATE_DIR,
	DEFAULT_TRADING_CONFIG,
	MinuteBarCollector,
	SHANGHAI,
	STRATEGY_ID,
	VARIANT_NAME,
	build_sell10_features,
	cleanup_v5_unfilled_orders,
	compute_sell_limit_price,
	create_attack_husky_trading_context,
	enrich_lots_for_sell_day,
	execute_auction_buy_orders,
	export_v5_run_snapshot,
	fetch_batched_realtime_ticks,
	load_frozen_models,
	load_lots_state,
	load_premarket_candidates,
	load_prev_nav,
	load_t0_shortlist_symbols,
	minute_index_from_clock,
	ml_sell_t2late_base_target,
	plan_auction_buy_orders,
	plan_sell_slice_quantity,
	prepare_attack_husky_daily_pipeline,
	save_auction_outputs,
	save_lots_state,
	score_k5_ens20_pos345_candidates,
	sell_slice_client_id,
	sync_filled_lots,
)
from src.utils.commission import ChinaStockCommission
from src.utils.datahub_client import DataHubClient
from src.utils.small_cap_live import resolve_exchange_trade_dates, run_v5_live_quotes

NOTIFICATION_PHASES = {
	"prepare": "盘前准备",
	"auction": "竞价买入",
	"sell": "盘中卖出",
	"cleanup": "盘尾清理",
	"reconcile": "盘后对账",
}

ENTRY_MODEL_KEYS: tuple[str, ...] = (
	"volume", "drift", "liquidity", "day", "night", "downside",
	"payoff", "loss", "jump80",
	"deep_ret", "deep_ret_abs", "deep_sweet_ret", "deep_jump2", "deep_jump3", "deep_drift", "deep_q80",
)


def _dump(payload: dict[str, Any]) -> None:
	print(json.dumps(payload, ensure_ascii=False, indent=2, default=str), flush=True)


def _notify_stage(phase: str, trade_day: str, outcome: str, exit_code: int) -> None:
	try:
		run_command(
			[
				"busctl", "--user", "--timeout=3s", "--", "call",
				"org.freedesktop.Notifications", "/org/freedesktop/Notifications",
				"org.freedesktop.Notifications", "Notify", "susssasa{sv}i",
				"Attack Husky", "0", "dialog-warning" if exit_code else "dialog-information",
				f"Attack Husky · {phase}", f"{trade_day}  {outcome}",
				"0", "1", "urgency", "y", "2" if exit_code else "1", "-1",
			],
			check=True, capture_output=True, text=True, timeout=4,
		)
	except (OSError, SubprocessError) as exc:
		detail = exc.stderr.strip() if isinstance(exc, CalledProcessError) and exc.stderr else type(exc).__name__
		print(f"Attack Husky {phase}桌面通知发送失败：{detail}", file=sys.stderr, flush=True)


@contextmanager
def _exclusive_lock(lock_path: Path) -> Iterator[None]:
	lock_path.parent.mkdir(parents=True, exist_ok=True)
	handle = lock_path.open("a+", encoding="utf-8")
	try:
		fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
	except BlockingIOError as exc:
		handle.close()
		raise RuntimeError(f"已有另一个 attack_husky_daily 进程正在运行（锁文件: {lock_path}）") from exc
	try:
		yield
	finally:
		try:
			fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
		finally:
			handle.close()


def _check_is_trading_day(target_day: str) -> tuple[bool, str | None, str]:
	token = resolve_tushare_token(dotenv_path=Path(".env"))
	if not token:
		raise ValueError("缺少 TUSHARE_TOKEN，无法校验交易所日历")
	with closing(DataHubClient(token=token)) as client:
		return resolve_exchange_trade_dates(client, target_day)


def _append_daily_nav_log(state_dir: Path, row: dict[str, Any]) -> Path:
	log_path = state_dir / "daily_nav_log.csv"
	if log_path.exists():
		existing = pd.read_csv(log_path, dtype={"trade_date": str})
		existing = existing[existing["trade_date"] != str(row["trade_date"])]
		merged = pd.concat([existing, pd.DataFrame([row])], ignore_index=True)
	else:
		merged = pd.DataFrame([row])
	merged = merged.sort_values("trade_date").reset_index(drop=True)
	with atomic_file(log_path) as staged:
		merged.to_csv(staged, index=False, encoding="utf-8-sig")
	return log_path


def _holdings_report(ledger: PortfolioLedger, broker: Any, strategy_id: str) -> dict[str, Any]:
	snapshot = broker.snapshot()
	holdings = ledger.non_strategy_holdings(broker.account_id, strategy_id, snapshot)
	return {
		"account_id": broker.account_id,
		"strategy_id": strategy_id,
		"non_strategy_holdings_count": len(holdings),
		"non_strategy_holdings": holdings,
		"reconciliation": ledger.reconciliation(broker.account_id, snapshot),
	}


def _import_order_evidence(args: argparse.Namespace) -> dict[str, Any]:
	if not args.ledger.is_file():
		raise FileNotFoundError("导入柜台凭证需要现有账本")
	content = args.order_evidence.read_bytes()
	evidence = json.loads(content)
	if (evidence["account_id"], evidence["strategy_id"]) != (args.account, args.strategy):
		raise ValueError("柜台凭证的账户或策略与当前参数不一致")
	source_ref = evidence["source_ref"]
	if not isinstance(source_ref, str) or not source_ref.strip():
		raise ValueError("必须提供已核验的柜台来源编号")
	trade_day = iso_day(evidence["trade_date"])
	identity = {
		"account_id": args.account,
		"client_id": evidence["client_id"],
		"broker_id": evidence["broker_id"],
		"symbol": evidence["symbol"],
		"side": evidence["side"],
	}
	if any(not isinstance(value, str) or value != value.strip() for value in identity.values()):
		raise ValueError("柜台凭证的身份字段必须使用原始字符串")
	not_dispatched = evidence.get("not_dispatched", False)
	if type(not_dispatched) is not bool:
		raise ValueError("not_dispatched 必须为布尔值")
	evidence_kind = "verified_non_dispatch" if not_dispatched else "verified_settlement"
	settlement = BrokerEvent(
		evidence_kind, timestamp=datetime.fromisoformat(trade_day).replace(tzinfo=SHANGHAI),
		status=evidence["status"], filled_quantity=evidence["reported"],
		detail=f"verified counter evidence: {source_ref.strip()}, sha256={hashlib.sha256(content).hexdigest()}", **identity,
	)
	fills = []
	for item in evidence["fills"]:
		timestamp = datetime.fromisoformat(item["timestamp"])
		if timestamp.utcoffset() is None:
			raise ValueError("柜台成交时间必须含时区")
		trade_id = item["trade_id"]
		if not isinstance(trade_id, str) or not trade_id or trade_id != trade_id.strip():
			raise ValueError("柜台成交编号必须使用原始字符串")
		fills.append(BrokerEvent(
			"trade", timestamp=timestamp.astimezone(SHANGHAI), trade_id=trade_id,
			quantity=item["quantity"], price=item["price"], **identity,
		))
	with closing(PortfolioLedger(args.ledger)) as ledger:
		row = ledger.reconcile_terminal_order(args.strategy, settlement, fills)
	return {
		"command": "reconcile",
		"mode": "verified_order_evidence",
		"trade_date": row["trade_date"],
		"client_ref": hashlib.sha256(row["client_id"].encode()).hexdigest()[:10],
		"status": row["status"],
		"filled": row["filled"],
	}


def _write_blocked_rollover(run_dir: Path, command: str, target_day: str, exc: UnresolvedRollover) -> dict[str, Any]:
	report = {
		"command": command,
		"status": "blocked_unresolved_rollover",
		"checked_at": datetime.now(SHANGHAI).isoformat(),
		"trade_date": target_day,
		"wallet_day": exc.wallet_day,
		"unresolved": [
			{
				"client_ref": hashlib.sha256(row["client_id"].encode()).hexdigest()[:10],
				"trade_date": row["trade_date"],
				"status": row["status"],
				"has_broker_id": bool(row["broker_id"]),
				"reported": row["reported"],
				"filled": row["filled"],
			}
			for row in exc.orders
		],
	}
	run_dir.mkdir(parents=True, exist_ok=True)
	with atomic_file(run_dir / "blocked_rollover.json") as staged:
		staged.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
	return report


def _sleep_until(target_clock: dt_time, *, now_fn=lambda: datetime.now(SHANGHAI), sleep_fn=time_mod.sleep) -> None:
	while True:
		now = now_fn().astimezone(SHANGHAI)
		target_dt = now.replace(
			hour=target_clock.hour, minute=target_clock.minute, second=target_clock.second, microsecond=0
		)
		remaining = (target_dt - now).total_seconds()
		if remaining <= 0:
			return
		sleep_fn(min(remaining, 1.0))


def _commission_fee_fn(notional: float) -> float:
	comm = ChinaStockCommission()
	return float(comm.order_fee(notional)) if hasattr(comm, "order_fee") else max(5.0, abs(notional) * 0.0000854)


def _extract_bid1_map(service: Any, symbols: list[str]) -> dict[str, float]:
	if not symbols:
		return {}
	ticks = service.get_realtime(DataRequest(symbols=tuple(symbols), frequency="tick", adjust="none"), use_cache=False)
	exec_state = ticks.attrs.get("execution_state", {}) if ticks is not None else {}
	out: dict[str, float] = {}
	for sym in symbols:
		code = TickerMapper.normalize(sym)
		bids = list(exec_state.get(code, {}).get("bid_prices") or [])
		if bids and bids[0] is not None and float(bids[0]) > 0:
			out[code] = float(bids[0])
	return out


def _run_auction(
	args: argparse.Namespace,
	target_day: str,
	run_dir: Path,
	ledger: PortfolioLedger,
	broker: Any,
	service: Any,
	engine: Any,
) -> tuple[int, str]:
	max_buy = (args.max_buy_date or "").strip()
	if max_buy and max_buy.lower() not in {"none", "off", "unlimited"} and target_day > iso_day(max_buy):
		report = {
			"command": "auction",
			"status": "buy_window_ended",
			"trade_date": target_day,
			"max_buy_date": iso_day(max_buy),
			"message": "已超过新开仓截止日，跳过竞价买入（仍保留持仓卖出与盘后对账）",
		}
		_dump(report)
		return 0, f"已过买单截止日({iso_day(max_buy)})，跳过开仓"

	day_tag = target_day.replace("-", "")
	premarket_path = args.state_dir / f"premarket_{day_tag}.duckdb"
	if not premarket_path.exists():
		prep = prepare_attack_husky_daily_pipeline(
			trade_date=target_day,
			state_dir=args.state_dir,
			raw_data_dir=args.raw_data_dir,
			cache_dir=args.cache_dir,
			skip_sync=bool(args.skip_calendar_check),
			model_year=args.model_year,
		)
		if prep.get("status") == "non_trading_day":
			_dump({"command": "auction", **prep})
			return 0, "非交易日，已跳过"

	premarket = load_premarket_candidates(args.state_dir, target_day)
	if premarket.empty:
		_dump({"command": "auction", "status": "empty_premarket", "trade_date": target_day})
		return 0, "盘前候选为空，跳过竞价买入"

	# 在 09:20 之前预加载全部 16 个买入端 LightGBM 模型，保证 09:24:57 推理毫秒级完成
	models = load_frozen_models(cache_dir=args.cache_dir, year=args.model_year, keys=ENTRY_MODEL_KEYS)
	symbols = sorted({TickerMapper.normalize(str(c)) for c in premarket["ts_code"].dropna()})

	if args.enable_orders:
		ledger.create_portfolio(broker.account_id, args.strategy, args.capital, target_day)
		try:
			ledger.advance_day(broker.account_id, args.strategy, target_day)
		except UnresolvedRollover as exc:
			report = _write_blocked_rollover(run_dir, "auction", target_day, exc)
			_dump(report)
			return 3, "历史委托未结，竞价买入已阻断"

	collector = AuctionCollector(target_day)
	polls = 0
	if args.single_pass:
		ticks = fetch_batched_realtime_ticks(service, symbols, batch_size=args.batch_size)
		collector.ingest(ticks)
		polls = 1
	else:
		_sleep_until(dt_time(9, 20, 0))
		cutoff_dt = datetime.now(SHANGHAI).replace(hour=9, minute=24, second=57, microsecond=0)
		while True:
			loop_start = time_mod.monotonic()
			ticks = fetch_batched_realtime_ticks(service, symbols, batch_size=args.batch_size)
			collector.ingest(ticks)
			polls += 1
			now_sh = datetime.now(SHANGHAI)
			if now_sh >= cutoff_dt:
				break
			elapsed = time_mod.monotonic() - loop_start
			remaining = (cutoff_dt - now_sh).total_seconds()
			wait = min(max(0.2, args.poll_interval - elapsed), max(0.0, remaining))
			if wait > 0:
				time_mod.sleep(wait)

	frozen, path_df = collector.build_snapshots()
	picks, shortlist = score_k5_ens20_pos345_candidates(premarket, frozen, path_df, models)
	saved = save_auction_outputs(
		args.state_dir, target_day, frozen=frozen, path_df=path_df, picks=picks, shortlist=shortlist,
	)

	prev_nav = load_prev_nav(args.state_dir, default_capital=args.capital)
	if args.enable_orders:
		avail_cash = float(ledger.available_cash(broker.account_id, args.strategy))
	else:
		try:
			avail_cash = float(ledger.available_cash(broker.account_id, args.strategy))
		except (KeyError, ValueError):
			avail_cash = float(args.capital)

	planned = plan_auction_buy_orders(
		picks,
		trade_date=target_day,
		prev_nav=prev_nav,
		available_cash=avail_cash,
		fee_fn=_commission_fee_fn,
	)

	if not args.enable_orders:
		preview = {
			"command": "auction",
			"mode": "dry_run_no_dispatch",
			"trade_date": target_day,
			"variant": VARIANT_NAME,
			"polls": polls,
			"candidate_count": len(symbols),
			"picks_count": len(picks),
			"planned_count": len(planned),
			"prev_nav": prev_nav,
			"available_cash": avail_cash,
			"artifacts": saved,
			"planned_orders": [
				{
					"client_id": p.client_id, "symbol": p.symbol, "position": p.position,
					"is_deep": p.is_deep, "quantity": p.quantity, "limit_price": p.limit_price,
					"budget_fraction": round(p.budget_fraction, 6), "allocated_cash": p.allocated_cash,
				}
				for p in planned
			],
		}
		run_dir.mkdir(parents=True, exist_ok=True)
		with atomic_file(run_dir / "auction_preview.json") as staged:
			staged.write_text(json.dumps(preview, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
		_dump(preview)
		return 0, f"竞价试算完成（规划 {len(planned)} 笔，未派单）"

	if not planned:
		_dump({
			"command": "auction", "status": "no_planned_orders", "trade_date": target_day,
			"polls": polls, "picks_count": len(picks), "artifacts": saved,
		})
		return 0, "当日无合格竞价买单"

	now_submit = datetime.now(SHANGHAI)
	pick_symbols = {p.symbol for p in planned}
	quotes = live_quotes(service, pick_symbols, now=now_submit, allow_call_auction=True)
	submitted = execute_auction_buy_orders(engine, planned, quotes, now=now_submit, allow_call_auction=True)

	# 09:25 撮合完成后立即同步并撤销全部未成交残单；09:30:05 复查确保无挂单漏入连续竞价
	if not args.single_pass:
		_sleep_until(dt_time(9, 25, 15))
	clean_925 = cleanup_v5_unfilled_orders(engine, cancel_unfilled=True, seconds=20.0, interval=2.0)
	if not args.single_pass:
		_sleep_until(dt_time(9, 30, 5))
	clean_930 = cleanup_v5_unfilled_orders(engine, cancel_unfilled=True, seconds=15.0, interval=2.0)

	lots = sync_filled_lots(engine, planned, trade_date=target_day, state_dir=args.state_dir)
	summary = export_v5_run_snapshot(
		run_dir,
		engine,
		quotes,
		extra_report={
			"phase": "auction",
			"trade_date": target_day,
			"variant": VARIANT_NAME,
			"polls": polls,
			"artifacts": saved,
			"submitted": submitted,
			"cleanup_0925": clean_925,
			"cleanup_0930": clean_930,
			"active_lots_count": len(lots),
		},
	)
	_dump({
		"command": "auction",
		"trade_date": target_day,
		"planned_count": len(planned),
		"submitted_count": len(submitted),
		"cleanup_0930": clean_930,
		"account_summary": summary,
	})
	if not summary["reconciliation_ok"]:
		return 4, "竞价买入后账户对账失败"
	if summary["unresolved_count"]:
		return 3, f"竞价后仍有 {summary['unresolved_count']} 笔未决买单"
	return 0, f"竞价买入完成（提交 {len(submitted)} 笔，已撤残单）"


def _run_sell(
	args: argparse.Namespace,
	target_day: str,
	signal_day: str | None,
	run_dir: Path,
	ledger: PortfolioLedger,
	broker: Any,
	service: Any,
	engine: Any,
) -> tuple[int, str]:
	ledger.create_portfolio(broker.account_id, args.strategy, args.capital, target_day)
	try:
		ledger.advance_day(broker.account_id, args.strategy, target_day)
	except UnresolvedRollover as exc:
		report = _write_blocked_rollover(run_dir, "sell", target_day, exc)
		_dump(report)
		return 3, "历史委托未结，盘中卖出已阻断"

	positions = ledger.positions(broker.account_id, args.strategy)
	sellable_syms = sorted(sym for sym, pos in positions.items() if int(pos.get("sellable", 0)) > 0)
	if not sellable_syms:
		_dump({"command": "sell", "status": "no_sellable_positions", "trade_date": target_day})
		return 0, "当前无可卖持仓，已跳过"

	eff_signal = signal_day or target_day
	lots = enrich_lots_for_sell_day(
		load_lots_state(args.state_dir),
		trade_date=target_day,
		signal_date=eff_signal,
		ledger_positions=positions,
		raw_data_dir=args.raw_data_dir,
	)
	lot_by_sym: dict[str, dict[str, Any]] = {}
	for lot in lots:
		sym = TickerMapper.normalize(str(lot.get("ts_code") or lot.get("symbol")))
		prev = lot_by_sym.get(sym)
		# 同股多批取最早入场批次（最大 hold_days）以保证 T+3 强制出清
		if prev is None or int(lot.get("hold_days", 1)) > int(prev.get("hold_days", 1)):
			lot_by_sym[sym] = lot
	for sym in sellable_syms:
		if sym not in lot_by_sym:
			lot_by_sym[sym] = {"ts_code": sym, "entry_date": eff_signal, "hold_days": 1}
	save_lots_state(lots, state_dir=args.state_dir)

	sell_models = load_frozen_models(cache_dir=args.cache_dir, year=args.model_year, keys=("sell10",))
	sell10_booster = sell_models["sell10"]
	shortlist_syms = load_t0_shortlist_symbols(args.state_dir, eff_signal)
	watch_syms = sorted(set(sellable_syms) | set(shortlist_syms))

	# 阶段 1：09:31–10:00 采集 30 根分钟 bar（供 sell10 特征与市场宽度计算）
	bar_collector = MinuteBarCollector()
	if args.single_pass:
		ticks = service.get_realtime(DataRequest(symbols=tuple(watch_syms), frequency="tick", adjust="none"), use_cache=False)
		for m in range(30):
			bar_collector.ingest_realtime(m, ticks)
	else:
		last_min = -1
		while True:
			now_sh = datetime.now(SHANGHAI)
			m_idx = minute_index_from_clock(now_sh)
			if now_sh.time() >= dt_time(10, 0, 5):
				if last_min < 29:
					ticks = service.get_realtime(DataRequest(symbols=tuple(watch_syms), frequency="tick", adjust="none"), use_cache=False)
					bar_collector.ingest_realtime(29, ticks)
				break
			if m_idx is not None and 0 <= m_idx < 30 and m_idx != last_min:
				ticks = service.get_realtime(DataRequest(symbols=tuple(watch_syms), frequency="tick", adjust="none"), use_cache=False)
				bar_collector.ingest_realtime(m_idx, ticks)
				last_min = m_idx
			time_mod.sleep(2.0)

	bars_30m = bar_collector.build_30m_frames()
	feat_df = build_sell10_features(
		bars_30m,
		bar_collector.daily_ref,
		lot_by_sym,
		target_symbols=sellable_syms,
	)
	forecasts: dict[str, float] = {}
	if not feat_df.empty:
		cols = list(sell10_booster.feature_name()) if hasattr(sell10_booster, "feature_name") else list(feat_df.columns)
		preds = np.asarray(sell10_booster.predict(feat_df.reindex(columns=cols)), dtype=float)
		forecasts = {sym: float(val) for sym, val in zip(feat_df.index, preds, strict=True)}

	# 阶段 2：为每只可卖标的初始化 ml_sell_t2late 因果涨停锁仓/炸板即卖状态机
	machines: dict[str, CausalLockStateMachine] = {}
	for sym in sellable_syms:
		qty = int(positions[sym]["sellable"])
		hold_day = max(1, int(lot_by_sym[sym].get("hold_days", 1)))
		open_px, pre_close = bar_collector.daily_ref.get(sym, (0.0, 0.0))
		df30 = bars_30m.get(sym)
		if df30 is not None and not df30.empty:
			p1000 = float(df30["close"].iloc[-1])
			v_sum = float(df30["vol"].sum())
			a_sum = float(df30["amount"].sum())
			vwap30 = a_sum / v_sum if v_sum > 0 else p1000
		else:
			p1000, vwap30 = open_px, open_px
		if pre_close <= 0:
			q_init = run_v5_live_quotes(service, {sym}, datetime.now(SHANGHAI)).get(sym)
			if q_init is not None:
				pre_close = float(q_init.price)
				open_px = open_px or pre_close
				p1000 = p1000 or pre_close
				vwap30 = vwap30 or pre_close
		base_target = ml_sell_t2late_base_target(
			qty,
			symbol=sym,
			hold_day=hold_day,
			open_price=open_px,
			pre_close=pre_close,
			price_1000=p1000,
			vwap30=vwap30,
			forecast=forecasts.get(sym),
		)
		machine = CausalLockStateMachine(
			symbol=sym,
			qty=qty,
			hold_day=hold_day,
			pre_close=pre_close,
			base_target=base_target,
		)
		# 先补齐 09:31..10:00 的状态机状态（检测早盘是否触板或炸板）
		if df30 is not None and not df30.empty:
			for m_i, px in enumerate(df30["close"].iloc[:30].to_numpy(dtype=float)):
				machine.step(m_i, float(px))
		machines[sym] = machine

	if not args.enable_orders:
		preview = {
			"command": "sell",
			"mode": "dry_run_no_dispatch",
			"trade_date": target_day,
			"sellable_symbols": sellable_syms,
			"forecasts": forecasts,
			"schedules": {
				sym: {
					"qty": m.qty,
					"hold_day": m.hold_day,
					"am_target": int(m.base_target[118]),
					"pm_end_target": int(m.base_target[-1]),
					"touched_lu_1000": m.touched_lu,
					"broken_1000": m.broken,
				}
				for sym, m in machines.items()
			},
		}
		run_dir.mkdir(parents=True, exist_ok=True)
		with atomic_file(run_dir / "sell_preview.json") as staged:
			staged.write_text(json.dumps(preview, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
		_dump(preview)
		return 0, f"卖出计划试算完成（{len(machines)} 只持仓，未派单）"

	# 阶段 3：10:01–14:50 逐分钟推进状态机并分片下单
	slice_seq: dict[str, int] = {sym: 0 for sym in sellable_syms}
	submitted_events: list[dict[str, Any]] = []
	last_quotes: dict[str, Any] = {}
	last_step_min = -1

	while True:
		now_sh = datetime.now(SHANGHAI)
		engine.sync()
		cur_positions = ledger.positions(broker.account_id, args.strategy)
		remaining_syms = [
			sym for sym in sellable_syms if int(cur_positions.get(sym, {}).get("sellable", 0)) > 0
		]
		if not remaining_syms:
			break
		if not args.single_pass and now_sh.time() >= dt_time(14, 50, 0):
			break
		m_idx = 228 if args.single_pass else minute_index_from_clock(now_sh)
		if m_idx is None or m_idx < 30 or m_idx == last_step_min:
			if args.single_pass:
				break
			time_mod.sleep(2.0)
			continue
		last_step_min = m_idx

		quotes = live_quotes(service, set(remaining_syms), now=now_sh, allow_call_auction=False)
		last_quotes.update(quotes)
		bid1_map = _extract_bid1_map(service, remaining_syms)
		day_orders = [
			o for o in ledger.orders(broker.account_id, args.strategy)
			if o.get("trade_date") == target_day and o.get("side") == "sell"
		]

		for sym in remaining_syms:
			quote = quotes.get(sym)
			if quote is None or not quote.tradable:
				continue
			machine = machines[sym]
			target_cum = machine.step(m_idx, float(quote.price))

			sym_orders = [o for o in day_orders if o.get("symbol") == sym]
			open_orders = [o for o in sym_orders if o.get("status") in {"submitted", "partial"}]
			filled_today = sum(int(o.get("filled", 0)) for o in sym_orders)
			open_qty = sum(max(0, int(o.get("quantity", 0)) - int(o.get("filled", 0))) for o in open_orders)
			rem_sellable = int(cur_positions.get(sym, {}).get("sellable", 0))

			# 若前一片卖单滞留未成交且目标继续增加或进入炸板急卖，则先撤旧单再重发
			if open_orders and target_cum > filled_today + open_qty:
				for oo in open_orders:
					try:
						engine.cancel(oo["client_id"], now=now_sh)
					except Exception as exc:
						submitted_events.append({"symbol": sym, "action": "cancel_error", "detail": str(exc)})
				continue
			if open_orders:
				continue

			slice_qty = plan_sell_slice_quantity(target_cum, filled_today, rem_sellable)
			if slice_qty <= 0:
				continue
			slice_seq[sym] += 1
			cid = sell_slice_client_id(target_day, slice_seq[sym], sym)
			lim_px = compute_sell_limit_price(quote, bid1=bid1_map.get(sym))
			try:
				res = engine.submit_order(
					client_id=cid,
					symbol=sym,
					side="sell",
					quantity=slice_qty,
					limit_price=lim_px,
					quote=quote,
					now=now_sh,
					allow_concurrent_same_day=True,
				)
				submitted_events.append({"minute": m_idx, "symbol": sym, "qty": slice_qty, "limit": lim_px, "order": res})
			except Exception as exc:
				submitted_events.append({"minute": m_idx, "symbol": sym, "qty": slice_qty, "status": "error", "detail": str(exc)})

		if args.single_pass:
			break
		time_mod.sleep(2.0)

	# 14:50 撤未成残单并更新 lots.json
	clean_res = cleanup_v5_unfilled_orders(engine, cancel_unfilled=True, seconds=20.0, interval=2.0)
	final_positions = ledger.positions(broker.account_id, args.strategy)
	pruned_lots = enrich_lots_for_sell_day(
		load_lots_state(args.state_dir),
		trade_date=target_day,
		signal_date=eff_signal,
		ledger_positions=final_positions,
		raw_data_dir=args.raw_data_dir,
	)
	save_lots_state(pruned_lots, state_dir=args.state_dir)

	summary = export_v5_run_snapshot(
		run_dir,
		engine,
		last_quotes,
		extra_report={
			"phase": "sell",
			"trade_date": target_day,
			"forecasts": forecasts,
			"submitted_slices_count": len(submitted_events),
			"submitted_slices": submitted_events,
			"cleanup": clean_res,
			"remaining_lots": len(pruned_lots),
		},
	)
	_dump({
		"command": "sell",
		"trade_date": target_day,
		"submitted_slices_count": len(submitted_events),
		"cleanup": clean_res,
		"account_summary": summary,
	})
	if not summary["reconciliation_ok"]:
		return 4, "卖出后账户对账失败"
	if summary["unresolved_count"]:
		return 3, f"卖出后仍有 {summary['unresolved_count']} 笔未决委托"
	return 0, f"盘中卖出完成（分片 {len(submitted_events)} 笔）"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
	parser = argparse.ArgumentParser(description="Attack Husky K5_ens20_pos345 每日自动化模拟/交易执行 CLI")
	parser.add_argument(
		"command",
		choices=("prepare", "auction", "sell", "cleanup", "reconcile", "plan", "holdings", "status"),
		help="运行阶段命令",
	)
	parser.add_argument("--account", default=DEFAULT_SIM_ACCOUNT_ID, help="显式绑定的 QMT 模拟/交易账户 ID")
	parser.add_argument("--strategy", default=STRATEGY_ID, help="公共账本策略 ID")
	parser.add_argument("--capital", type=float, default=DEFAULT_SIM_CAPITAL, help="策略基准初始资金（默认 100 万）")
	parser.add_argument("--max-buy-date", default=DEFAULT_MAX_BUY_DATE, help="允许竞价新开仓的截止日 YYYY-MM-DD（默认 2026-12-31；设 none 关闭）")
	parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER_PATH, help="共享 SQLite 持仓账本路径")
	parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="策略状态、竞价快照与净值日志目录")
	parser.add_argument("--raw-data-dir", type=Path, default=DEFAULT_RAW_DATA_DIR, help="共享全市场日频 DuckDB 缓存目录")
	parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR, help="Attack Husky 冻结模型与竞价历史目录")
	parser.add_argument("--model-year", type=int, default=DEFAULT_MODEL_YEAR, help="冻结 LightGBM 模型年份（默认 2026）")
	parser.add_argument("--datahub-config", type=Path, default=DEFAULT_TRADING_CONFIG, help="执行行情 DataHub 配置")
	parser.add_argument("--trade-date", default=None, help="目标交易日 YYYY-MM-DD（默认北京时间今日）")
	parser.add_argument("--enable-orders", action="store_true", help="显式允许向 QMT 发送委托/撤单（不改服务端开关）")
	parser.add_argument("--cancel-unfilled", action="store_true", help="cleanup 阶段撤销当日未成交挂单")
	parser.add_argument("--seconds", type=float, default=120.0, help="cleanup 持续同步撤单时长（秒）")
	parser.add_argument("--interval", type=float, default=5.0, help="cleanup 轮询间隔（秒）")
	parser.add_argument("--poll-interval", type=float, default=2.5, help="auction 实时竞价轮询间隔（秒）")
	parser.add_argument("--batch-size", type=int, default=400, help="实时行情单批拉取标的数")
	parser.add_argument("--single-pass", action="store_true", help="跳过时钟等待并仅执行单轮采集/评分（仅调试或测试用）")
	parser.add_argument("--skip-calendar-check", action="store_true", help="跳过 Tushare 日历校验（仅调试用）")
	parser.add_argument("--order-evidence", type=Path, help="reconcile 模式导入已核验的柜台终态和完整成交凭证")
	args = parser.parse_args(argv)
	if args.order_evidence and (args.command != "reconcile" or args.enable_orders):
		parser.error("--order-evidence 仅用于不启用委托的 reconcile")
	return args


def main(argv: list[str] | None = None) -> int:
	args = parse_args(argv)
	phase = NOTIFICATION_PHASES.get(args.command)
	target_day = datetime.now(SHANGHAI).date().isoformat()
	try:
		if args.trade_date:
			target_day = iso_day(args.trade_date)
		exit_code, outcome = _run_daily(args, target_day)
	except (Exception, SystemExit):
		if phase:
			_notify_stage(phase, target_day, "运行失败，详情见日志", 1)
		raise
	if phase:
		_notify_stage(phase, target_day, outcome, exit_code)
	return exit_code


def _run_daily(args: argparse.Namespace, target_day: str) -> tuple[int, str]:
	day_tag = target_day.replace("-", "")
	run_dir = args.state_dir / "runs" / day_tag

	if args.command == "status":
		wallet = positions = orders = unresolved = None
		if args.ledger.exists():
			with closing(PortfolioLedger(args.ledger, read_only=True)) as ledger:
				try:
					wallet = ledger.wallet(args.account, args.strategy)
					positions = ledger.positions(args.account, args.strategy)
					orders = ledger.orders(args.account, args.strategy)
					unresolved = ledger.unresolved(args.account, args.strategy)
				except (KeyError, ValueError):
					wallet = None
		premarket_meta_path = args.state_dir / f"premarket_{day_tag}.json"
		premarket_meta = json.loads(premarket_meta_path.read_text(encoding="utf-8")) if premarket_meta_path.is_file() else None
		lots = load_lots_state(args.state_dir)
		_dump({
			"command": "status",
			"variant": VARIANT_NAME,
			"account": args.account,
			"strategy": args.strategy,
			"capital": args.capital,
			"max_buy_date": args.max_buy_date,
			"premarket": premarket_meta,
			"lots_count": len(lots),
			"lots": lots,
			"wallet": wallet,
			"positions_count": len(positions) if positions else 0,
			"positions": positions or {},
			"orders_count": len(orders) if orders else 0,
			"unresolved_count": len(unresolved) if unresolved else 0,
			"unresolved": unresolved or [],
		})
		return 0, "状态已读取"

	if args.command == "cleanup" and args.cancel_unfilled and not args.enable_orders:
		raise SystemExit("拒绝撤单：cleanup --cancel-unfilled 必须显式传入 --enable-orders")

	with _exclusive_lock(args.state_dir / ".lock"):
		if args.order_evidence:
			_dump(_import_order_evidence(args))
			return 0, "柜台凭证已导入"

		if args.command == "prepare":
			res = prepare_attack_husky_daily_pipeline(
				trade_date=target_day,
				state_dir=args.state_dir,
				raw_data_dir=args.raw_data_dir,
				cache_dir=args.cache_dir,
				skip_sync=bool(args.skip_calendar_check),
				model_year=args.model_year,
			)
			_dump({"command": "prepare", **res})
			return 0, "非交易日，已跳过" if res["status"] == "non_trading_day" else f"盘前候选已生成({res['candidate_count']}只)"

		if args.command == "holdings":
			ledger, broker, service, engine = create_attack_husky_trading_context(
				account_id=args.account,
				strategy_id=args.strategy,
				ledger_path=args.ledger,
				datahub_config=args.datahub_config,
				enable_orders=False,
			)
			try:
				engine.sync()
				report = _holdings_report(ledger, broker, args.strategy)
				report["command"] = "holdings"
				report["mode"] = "read_only_no_dispatch"
				report["fetched_at"] = datetime.now(SHANGHAI).isoformat()
				_dump(report)
				return 0, "策略之外持仓已读取"
			finally:
				close_resources([r for r in (engine or broker, ledger, service) if r is not None])

		if args.command == "plan":
			picks_path = args.state_dir / f"picks_{day_tag}.csv"
			picks_df = pd.read_csv(picks_path) if picks_path.is_file() and picks_path.stat().st_size > 0 else pd.DataFrame()
			premarket_path = args.state_dir / f"premarket_{day_tag}.json"
			premarket_meta = json.loads(premarket_path.read_text(encoding="utf-8")) if premarket_path.is_file() else None
			prev_nav = load_prev_nav(args.state_dir, default_capital=args.capital)
			planned = plan_auction_buy_orders(
				picks_df,
				trade_date=target_day,
				prev_nav=prev_nav,
				available_cash=prev_nav,
				fee_fn=_commission_fee_fn,
			) if not picks_df.empty else []
			_dump({
				"command": "plan",
				"mode": "plan_only_no_dispatch",
				"variant": VARIANT_NAME,
				"account": args.account,
				"strategy": args.strategy,
				"trade_date": target_day,
				"max_buy_date": args.max_buy_date,
				"prev_nav": prev_nav,
				"half_nav_budget": round(prev_nav / 2.0, 2),
				"premarket": premarket_meta,
				"picks_path": str(picks_path) if picks_path.is_file() else None,
				"planned_count": len(planned),
				"planned_orders": [
					{
						"client_id": p.client_id, "symbol": p.symbol, "position": p.position,
						"is_deep": p.is_deep, "quantity": p.quantity, "limit_price": p.limit_price,
						"allocated_cash": p.allocated_cash,
					}
					for p in planned
				],
			})
			return 0, "计划预览已生成"

		expected_signal_day = None
		if not args.skip_calendar_check:
			is_open, expected_signal_day, trade_day = _check_is_trading_day(target_day)
			if not is_open:
				_dump({"command": args.command, "status": "non_trading_day", "trade_date": trade_day})
				return 0, "非交易日，已跳过"

		ledger, broker, service, engine = create_attack_husky_trading_context(
			account_id=args.account,
			strategy_id=args.strategy,
			ledger_path=args.ledger,
			datahub_config=args.datahub_config,
			enable_orders=bool(args.enable_orders),
		)
		try:
			engine.sync()
			if args.enable_orders and args.command in {"auction", "sell", "cleanup"}:
				clock_check = getattr(broker, "clock_skew", None)
				if clock_check:
					clock_check(correct=True)

			if args.command == "auction":
				return _run_auction(args, target_day, run_dir, ledger, broker, service, engine)

			if args.command == "sell":
				return _run_sell(args, target_day, expected_signal_day, run_dir, ledger, broker, service, engine)

			if args.command == "cleanup":
				ledger.create_portfolio(broker.account_id, args.strategy, args.capital, target_day)
				clean_res = cleanup_v5_unfilled_orders(
					engine,
					cancel_unfilled=bool(args.cancel_unfilled),
					seconds=args.seconds,
					interval=args.interval,
				)
				held = ledger.positions(broker.account_id, args.strategy)
				quotes = run_v5_live_quotes(service, set(held), datetime.now(SHANGHAI)) if held else {}
				summary = export_v5_run_snapshot(
					run_dir, engine, quotes, extra_report={"phase": "cleanup", "cleanup": clean_res}
				)
				_dump({"command": "cleanup", "cleanup": clean_res, "account_summary": summary})
				if not summary["reconciliation_ok"]:
					return 4, "账户对账失败，详情见日志"
				if clean_res["remaining_unresolved"]:
					return 3, f"仍有 {clean_res['remaining_unresolved']} 笔未决委托"
				return 0, "清理完成，委托均已结案"

			if args.command == "reconcile":
				ledger.create_portfolio(broker.account_id, args.strategy, args.capital, target_day)
				held = ledger.positions(broker.account_id, args.strategy)
				quotes = run_v5_live_quotes(service, set(held), datetime.now(SHANGHAI)) if held else {}
				summary = export_v5_run_snapshot(
					run_dir, engine, quotes, extra_report={"phase": "reconcile", "trade_date": target_day}
				)
				wallet = ledger.wallet(broker.account_id, args.strategy)
				init_cash = float(wallet["initial_cash"])
				equity = float(summary["equity"])
				nav_row = {
					"trade_date": target_day,
					"account_id": broker.account_id,
					"strategy_id": args.strategy,
					"cash": round(float(summary["cash"]), 2),
					"market_value": round(equity - float(summary["cash"]), 2),
					"equity": round(equity, 2),
					"nav": round(equity / init_cash, 6) if init_cash > 0 else 1.0,
					"positions_count": int(summary["positions_count"]),
					"unresolved_count": int(summary["unresolved_count"]),
					"reconciliation_ok": bool(summary["reconciliation_ok"]),
					"updated_at": datetime.now(SHANGHAI).isoformat(),
				}
				log_path = _append_daily_nav_log(args.state_dir, nav_row)
				# 按收盘后实际持仓同步清理已结清批次
				pruned = enrich_lots_for_sell_day(
					load_lots_state(args.state_dir),
					trade_date=target_day,
					signal_date=expected_signal_day or target_day,
					ledger_positions=held,
					raw_data_dir=args.raw_data_dir,
				)
				save_lots_state(pruned, state_dir=args.state_dir)
				_dump({"command": "reconcile", "nav_row": nav_row, "nav_log": str(log_path), "account_summary": summary})
				if not summary["reconciliation_ok"]:
					return 4, "账户对账失败，详情见日志"
				if summary["unresolved_count"]:
					return 3, f"仍有 {summary['unresolved_count']} 笔未决委托"
				return 0, "对账完成，净值已归档"
		finally:
			close_resources([r for r in (engine or broker, ledger, service) if r is not None])
	return 0, "完成"


if __name__ == "__main__":
	raise SystemExit(main())
