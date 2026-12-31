"""Attack Husky R22 低回撤均衡版 (K5_ens20_pos345) 每日自动化模拟执行与对账 CLI。

支持命令：
  prepare    盘前校验日历、增量同步全市场日频至 T-1 收盘、按版本及交易年校验模型并生成当日候选池（08:35）
  auction    09:20–09:24:57 采集集合竞价路径与 54s/57s 快照，09:24:57 评分并按半仓上限逐笔限时申报，
             09:25 后与 09:30:05 两次同步并撤销全部未成交买单，持久化成交批次到 lots.json（09:19:30）
  sell       09:31–10:00 采集分钟路径，10:00 运行当年 sell10 模型，按 ml_sell_t2late 因果涨停锁仓/炸板即卖
             状态机自开盘逐分钟处理炸板和计划卖出（09:30:30）
  cleanup    14:53 盘尾同步并按需撤销未成交挂单
  reconcile  盘后估值对账、更新当日净值归档 daily_nav_log.csv，或导入已核验柜台凭证（15:15 / 16:05）
  plan       只读预览当日盘前/竞价候选与账户状态（绝不下单）
  holdings   只读列出物理账户中不属于当前 Attack Husky 策略的持仓
  status     只读查看本地钱包、持仓、批次、委托与最新净值状态

安全边界：
  - 默认硬绑定模拟账户 99021736、策略 ID attack_husky_k5_ens20_pos345、初始基准资金 1,000,000 元、
    R22 新开仓截止日为 2026-12-31。milestone-1 和 milestone-2 按交易日切换年度模型，
    默认可开仓至 2027-12-30，年末最后一个交易日只处理旧仓。
  - auction / sell / cleanup --cancel-unfilled 必须显式传入 --enable-orders 才派发委托；不修改服务端开关。
  - 所有写操作使用独立文件互斥锁，避免定时任务重叠。
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import math
import os
import sys
import time as time_mod
from collections.abc import Iterator
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime
from datetime import time as dt_time
from pathlib import Path
from subprocess import CalledProcessError, SubprocessError
from subprocess import run as run_command
from typing import Any

import numpy as np
import pandas as pd

if __package__ in (None, ""):
	sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.atomic_file import atomic_file
from src.broker_contracts import BrokerEvent
from src.datahub.config import resolve_tushare_token
from src.datahub.duckdb_frames import read_frame
from src.datahub.models import DataKind, DataRequest
from src.datahub.resource_lifecycle import close_resources
from src.datahub.ticker import TickerMapper
from src.execution_targets import iso_day
from src.trading.market import live_quotes, stock_lot
from src.trading.models import Quote
from src.trading.nav import nav_fields
from src.trading.portfolio import AccountExecutionBusy, PortfolioLedger, UnresolvedRollover
from src.utils.attack_husky_live import (
	DEFAULT_CACHE_DIR,
	DEFAULT_LEDGER_PATH,
	DEFAULT_MAX_BUY_DATE,
	DEFAULT_MODEL_YEAR,
	DEFAULT_RAW_DATA_DIR,
	DEFAULT_SIM_ACCOUNT_ID,
	DEFAULT_SIM_CAPITAL,
	DEFAULT_STATE_DIR,
	DEFAULT_TRADING_CONFIG,
	HUSKY_MARKETS,
	HUSKY_SUFFIXES,
	MILESTONE_1_STRATEGY_ID,
	MILESTONE_2_STATE_DIR,
	MILESTONE_2_STRATEGY_ID,
	PAPER_STATE_DIR,
	SHADOW_V2_VOL50_STATE_DIR,
	SHANGHAI,
	STRATEGY_ID,
	VARIANT_NAME,
	AuctionCollector,
	CausalLockStateMachine,
	MinuteBarCollector,
	build_sell10_features,
	cleanup_v5_unfilled_orders,
	compute_sell_limit_price,
	create_attack_husky_trading_context,
	enrich_lots_for_sell_day,
	execute_auction_buy_orders,
	export_v5_run_snapshot,
	fetch_batched_realtime_ticks,
	husky_universe,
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
	prepare_early_cutoff_panel,
	release_fee_batched_target,
	save_auction_outputs,
	save_lots_state,
	score_k5_ens20_pos345_candidates,
	score_milestone_1_candidates,
	sell_slice_client_id,
	sync_filled_lots,
)
from src.utils.auction_whole_quote import StreamingAuctionCollector, WholeQuoteAuctionStream
from src.utils.commission import ChinaStockCommission
from src.utils.datahub_client import DataHubClient
from src.utils.logs import get_service_logger, service_log_session
from src.utils.small_cap_live import open_daily_trading_context, resolve_exchange_trade_dates, run_v5_live_quotes

DEFAULT_LOG_DIR = Path(__file__).resolve().parents[1] / "logs" / "attack_husky"
MILESTONE_MAX_BUY_DATE = "2027-12-30"
_SERVICE_LOGGER = get_service_logger("attack_husky")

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
		message = f"Attack Husky {phase}桌面通知发送失败：{detail}"
		get_service_logger("attack_husky").warning("%s", message)
		print(message, file=sys.stderr, flush=True)


@contextmanager
def _exclusive_lock(lock_path: Path, wait_seconds: float = 0) -> Iterator[None]:
	lock_path.parent.mkdir(parents=True, exist_ok=True)
	handle = lock_path.open("a+", encoding="utf-8")
	deadline = time_mod.monotonic() + wait_seconds
	while True:
		try:
			fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
			break
		except BlockingIOError as exc:
			if time_mod.monotonic() >= deadline:
				handle.close()
				raise RuntimeError(f"已有另一个 attack_husky_daily 进程正在运行（锁文件: {lock_path}）") from exc
			time_mod.sleep(0.2)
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
		existing = pd.read_csv(log_path, dtype={"trade_date": str, "account_id": str})
		identical = existing.trade_date.eq(row["trade_date"]) & existing.account_id.eq(row["account_id"]) & existing.strategy_id.eq(row["strategy_id"])
		existing = existing.loc[~identical]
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


def _resolve_shadow_state_dir(base_state_dir: Path) -> Path:
	return (
		SHADOW_V2_VOL50_STATE_DIR
		if Path(base_state_dir).resolve() == PAPER_STATE_DIR.resolve()
		else Path(base_state_dir) / ".shadow_v2_vol50"
	)


def _load_daily_models(args: argparse.Namespace, target_day: str, keys: tuple[str, ...]) -> dict[str, Any]:
	"""Load the verified model vintage for each strategy and trading year."""
	if getattr(args, "variant", "") == "milestone-2":
		from scripts import attack_husky_milestone_2 as m2

		return m2.load_models(target_day, keys)
	if getattr(args, "variant", "") == "milestone-1" and pd.Timestamp(target_day).year != DEFAULT_MODEL_YEAR:
		from scripts import attack_husky_rollover as rollover

		return rollover.load_models(args.state_dir, target_day, keys)
	return load_frozen_models(cache_dir=args.cache_dir, year=args.model_year, keys=keys)


def _milestone_buy_blocked_reason(args: argparse.Namespace, target_day: str) -> str | None:
	"""Enforce both milestones’ year-end entry halt and annual model readiness."""
	if getattr(args, "variant", "") not in {"milestone-1", "milestone-2"}:
		return None
	from scripts import attack_husky_rollover as rollover

	if target_day in {rollover.LAST_LABEL, rollover.LAST_SESSION}:
		return f"年末交易日({target_day})仅处理旧仓，禁止新开仓"
	model_root = PAPER_STATE_DIR if args.variant == "milestone-2" else args.state_dir
	if pd.Timestamp(target_day).year == rollover.YEAR and not rollover.active(model_root, target_day):
		return f"2027 年度模型包未就绪或不在可开仓期({target_day})，跳过开仓"
	if (
		args.variant == "milestone-2"
		and pd.Timestamp(target_day).year == rollover.YEAR
		and not (args.state_dir / "models" / str(rollover.YEAR) / "manifest.json").is_file()
	):
		return "milestone-2 年度扩展模型包未就绪，跳过开仓"
	return None


def _hook_shadow_prepare(args: argparse.Namespace, target_day: str) -> None:
	"""Run post-lock shadow 2027 training/catch-up; fully fault-isolated from main prepare."""
	if getattr(args, "variant", "") != "milestone-1" or target_day < "2027-01-04":
		return
	try:
		from scripts import attack_husky_shadow as shadow

		token = resolve_tushare_token(dotenv_path=Path(".env"))
		with closing(DataHubClient(token=token)) as client:
			is_open, prev, _ = resolve_exchange_trade_dates(client, target_day)
			if is_open and prev:
				shadow.maybe_prepare(args.state_dir, _resolve_shadow_state_dir(args.state_dir), target_day, prev, client)
	except Exception as exc:  # noqa: BLE001 - shadow failure must never break main pipeline
		_SERVICE_LOGGER.warning("V2_vol50 影子盘前旁路失败（不影响主盘）| day=%s err=%s", target_day, exc)


def _hook_shadow_auction(
	args: argparse.Namespace,
	target_day: str,
	signal_day: str | None,
	premarket: pd.DataFrame,
	frozen: pd.DataFrame,
	path_df: pd.DataFrame,
) -> None:
	"""Run post-lock shadow freeze ONLY for production streaming auction runs (never dry-run or single-pass)."""
	if (
		getattr(args, "variant", "") != "milestone-1"
		or not getattr(args, "enable_orders", False)
		or getattr(args, "single_pass", False)
		or not signal_day
		or target_day < "2027-01-04"
	):
		return
	try:
		from scripts import attack_husky_shadow as shadow

		shadow.maybe_freeze_auction(
			args.state_dir,
			_resolve_shadow_state_dir(args.state_dir),
			target_day,
			signal_day,
			premarket,
			frozen,
			path_df,
			source="daily",
		)
	except Exception as exc:  # noqa: BLE001 - shadow failure must never break main pipeline
		_SERVICE_LOGGER.warning("V2_vol50 影子竞价旁路失败（不影响主盘）| day=%s err=%s", target_day, exc)


def _hook_shadow_reconcile(args: argparse.Namespace, target_day: str, signal_day: str | None) -> None:
	"""Run post-lock 2027 rollover training or shadow settlement; fully fault-isolated from main reconcile."""
	if getattr(args, "variant", "") != "milestone-1" or target_day < "2026-12-31":
		return
	try:
		from scripts import attack_husky_rollover as rollover
		from scripts import attack_husky_shadow as shadow

		token = resolve_tushare_token(dotenv_path=Path(".env"))
		with closing(DataHubClient(token=token)) as client:
			prev = signal_day
			if not prev:
				_, prev, _ = resolve_exchange_trade_dates(client, target_day)
			if target_day == rollover.LAST_LABEL and not (args.state_dir / "models" / str(rollover.YEAR)).exists():
				try:
					rollover.train(args.state_dir, client, target_day)
				except Exception as exc:  # noqa: BLE001
					_SERVICE_LOGGER.warning("milestone-1 2027 主模型年末滚动训练跳过/失败 | day=%s err=%s", target_day, exc)
			if prev:
				shadow.maybe_reconcile(
					args.state_dir,
					_resolve_shadow_state_dir(args.state_dir),
					target_day,
					prev,
					client,
					base_source="sim",
				)
	except Exception as exc:  # noqa: BLE001 - shadow failure must never break main pipeline
		_SERVICE_LOGGER.warning("V2_vol50 影子对账旁路失败（不影响主盘）| day=%s err=%s", target_day, exc)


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


def _accepted(result: dict) -> bool:
	return bool(result.get("accepted")) and result.get("status") not in {"unknown", "rejected"}


def _confirmed_count(engine, events):
	# 核对全部已派单的唯一 client_id（含异步 sending 与曾短暂 unknown 但经 sync 确认为成交/受理的委托），
	# 仅排除未发送的 skipped_* 项，以对账后的终态为准。
	seen: set[str] = set()
	count = 0
	for event in events:
		client_id = event.get("client_id")
		if not client_id or client_id in seen:
			continue
		if str(event.get("status") or "").startswith("skipped_"):
			continue
		seen.add(client_id)
		try:
			latest = engine.order_status(client_id)
		except Exception:  # noqa: BLE001 - 未落库（如发送前即报错）按未受理计
			continue
		if _accepted(latest):
			count += 1
	return count


def _load_exchange_controls_cache(cache_path: Path | None, target_day: str) -> dict[str, dict[str, Any]]:
	if cache_path is None or not cache_path.is_file():
		return {}
	try:
		payload = json.loads(cache_path.read_text(encoding="utf-8"))
	except (OSError, ValueError):
		return {}
	if not isinstance(payload, dict) or payload.get("trade_date") != target_day:
		return {}
	raw = payload.get("meta")
	if not isinstance(raw, dict):
		return {}
	loaded: dict[str, dict[str, Any]] = {}
	for sym, item in raw.items():
		if not isinstance(item, dict):
			continue
		try:
			upper = float(item["upper"])
			lower = float(item["lower"])
			tick = float(item["tick"])
			is_trading = bool(item.get("is_trading", False))
		except (KeyError, TypeError, ValueError):
			continue
		if math.isfinite(upper) and math.isfinite(lower) and math.isfinite(tick) and lower > 0 and upper >= lower and tick > 0:
			loaded[TickerMapper.normalize(str(sym))] = {
				"upper": upper,
				"lower": lower,
				"tick": tick,
				"is_trading": is_trading,
			}
	return loaded


def _save_exchange_controls_cache(
	cache_path: Path | None,
	target_day: str,
	meta_map: dict[str, dict[str, Any]],
) -> None:
	if cache_path is None or not meta_map:
		return
	try:
		cache_path.parent.mkdir(parents=True, exist_ok=True)
		with atomic_file(cache_path) as staged:
			staged.write_text(
				json.dumps({"trade_date": target_day, "meta": meta_map}, ensure_ascii=False, separators=(",", ":")),
				encoding="utf-8",
			)
	except OSError as exc:
		_SERVICE_LOGGER.warning("写入盘前合约元数据缓存失败（不影响当前运行）: %s", exc)


def _preload_auction_exchange_controls(
	service: Any,
	symbols: list[str],
	target_day: str,
	*,
	cache_path: Path | None = None,
	chunk_size: int = 50,
	max_seconds: float | None = None,
) -> tuple[bool, dict[str, dict[str, Any]], dict[str, tuple[float, float]]]:
	"""在 09:24:57 关键路径之前预加载交易所日历与可买标的静态合约控制（支持跨策略当日共享缓存与超时截止）。"""
	calendar_verified = False
	meta_map: dict[str, dict[str, Any]] = {}
	limits_map: dict[str, tuple[float, float]] = {}
	if not symbols or not hasattr(service, "get_trade_calendar") or not hasattr(service, "query"):
		return False, meta_map, limits_map
	started = time_mod.monotonic()
	deadline = None if max_seconds is None else started + max(0.0, float(max_seconds))
	try:
		cal = service.get_trade_calendar(DataRequest(start=target_day, end=target_day, exchange="SH"), use_cache=False)
		if cal is not None and not cal.empty and {"trade_date", "is_open"}.issubset(cal):
			dates = pd.to_datetime(cal["trade_date"]).dt.date.astype(str)
			calendar_verified = bool((dates.eq(target_day) & cal["is_open"].eq(1)).any())
	except Exception as exc:  # noqa: BLE001 - 失败时留空并由 live_quotes 兜底校验
		_SERVICE_LOGGER.warning("盘前预校验交易日历失败（报单时回落 live_quotes）: %s", exc)
	if not calendar_verified:
		return False, meta_map, limits_map

	normalized = sorted({TickerMapper.normalize(str(s)) for s in symbols})
	lock_wait = max(0.0, deadline - time_mod.monotonic()) if deadline is not None else 300.0
	lock_ctx = _exclusive_lock(cache_path.with_suffix(".lock"), wait_seconds=lock_wait) if cache_path is not None else nullcontext()
	cached_all: dict[str, dict[str, Any]] = {}
	fetched_new = 0
	timed_out = False
	try:
		with lock_ctx:
			cached_all = _load_exchange_controls_cache(cache_path, target_day)
			missing = [s for s in normalized if s not in cached_all]
			step = max(1, int(chunk_size))
			for idx in range(0, len(missing), step):
				if deadline is not None and time_mod.monotonic() >= deadline:
					timed_out = True
					break
				chunk = missing[idx : idx + step]
				try:
					details = service.query(
						DataKind.INSTRUMENT,
						DataRequest(symbols=tuple(chunk), frequency="tick", adjust="none"),
						use_cache=False,
					)
				except Exception as exc:  # noqa: BLE001
					_SERVICE_LOGGER.warning("盘前预加载合约元数据失败（报单时回落 live_quotes）: %s", exc)
					break
				if details is None or details.empty or details.attrs.get("source") != "xtquant" or details["symbol"].duplicated().any():
					continue
				for row in details.itertuples(index=False):
					sym = TickerMapper.normalize(str(row.symbol))
					upper = float(getattr(row, "UpStopPrice", 0.0) or 0.0)
					lower = float(getattr(row, "DownStopPrice", 0.0) or 0.0)
					tick = float(getattr(row, "PriceTick", 0.01) or 0.01)
					raw_trading = getattr(row, "IsTrading", True)
					is_trading = False if pd.isna(raw_trading) else bool(raw_trading)
					if math.isfinite(upper) and math.isfinite(lower) and math.isfinite(tick) and lower > 0 and upper >= lower and tick > 0:
						cached_all[sym] = {
							"upper": upper,
							"lower": lower,
							"tick": tick,
							"is_trading": is_trading,
						}
						fetched_new += 1
			if fetched_new > 0:
				_save_exchange_controls_cache(cache_path, target_day, cached_all)
	except RuntimeError:
		timed_out = True
		cached_all = _load_exchange_controls_cache(cache_path, target_day)

	for sym in normalized:
		item = cached_all.get(sym)
		if item is not None:
			meta_map[sym] = dict(item)
			limits_map[sym] = (item["lower"], item["upper"])
	_SERVICE_LOGGER.info(
		"盘前合约元数据预加载完成 | trade_date=%s requested=%d loaded=%d fetched=%d cache_hit=%d timed_out=%s elapsed=%.2fs",
		target_day,
		len(normalized),
		len(meta_map),
		fetched_new,
		max(0, len(meta_map) - fetched_new),
		timed_out,
		time_mod.monotonic() - started,
	)
	return calendar_verified, meta_map, limits_map


def _quotes_from_frozen(
	planned,
	frozen: pd.DataFrame,
	target_day: str,
	now_submit: datetime,
	*,
	instrument_meta: dict[str, dict[str, Any]] | None = None,
	security_statuses: dict[str, int] | None = None,
	calendar_verified: bool = False,
) -> dict[str, Quote]:
	"""结合预加载的交易所合约元数据与 09:24:57 全推快照构造下单 Quote；信息不全则留空回落 live_quotes。"""
	if not calendar_verified or not instrument_meta or frozen is None or frozen.empty or "ts_code" not in frozen:
		return {}
	by_code = frozen.drop_duplicates("ts_code", keep="last").set_index("ts_code")
	quotes: dict[str, Quote] = {}
	day_dt = datetime.fromisoformat(target_day).replace(tzinfo=SHANGHAI)
	statuses = security_statuses or {}
	for item in planned:
		meta = instrument_meta.get(item.symbol)
		if meta is None or item.symbol not in by_code.index:
			continue
		row = by_code.loc[item.symbol]
		price = float(row.get("last57", np.nan))
		md_time_raw = row.get("md_time57", np.nan)
		md_time = int(md_time_raw) if pd.notna(md_time_raw) else 0
		# 绝不伪造交易所时间戳：必须有真实 09:24:42..09:24:57 盘口时间戳
		if not (np.isfinite(price) and price > 0 and 92442000 <= md_time <= 92457000):
			continue
		lo = float(meta["lower"])
		hi = float(meta["upper"])
		tick = float(meta["tick"])
		if not (lo <= price <= hi):
			bound = lo if price < lo else hi
			if not math.isclose(price, bound, rel_tol=0, abs_tol=1e-8):
				continue
			price = bound
		hh = md_time // 10_000_000
		mm = (md_time // 100_000) % 100
		ss = (md_time // 1_000) % 100
		ms = md_time % 1_000
		stamp = day_dt.replace(hour=hh, minute=mm, second=ss, microsecond=ms * 1000)
		sec_status = statuses.get(item.symbol)
		if sec_status is not None:
			tradable = int(sec_status) in {11, 12, 13}
		elif bool(meta["is_trading"]):
			tradable = True
		else:
			# Big QMT 静态合约 IsTrading 对现货常返 False；缺少实时交易阶段(openInt)时不盲目返回
			# tradable=False 屏蔽 live_quotes 兜底，留空由调用方实查盘口阶段。
			continue
		lot, step = stock_lot(item.symbol)
		quotes[item.symbol] = Quote(
			item.symbol,
			round(price, 4),
			stamp,
			"xtquant",
			lot,
			step,
			tick,
			hi,
			lo,
			tradable,
		)
	return quotes


def _wait_for_account(command, *args, wait_seconds=3.0, **kwargs):
	"""AccountExecutionBusy occurs before a command reserves or submits an order."""
	stop = time_mod.monotonic() + wait_seconds
	while True:
		try:
			return command(*args, **kwargs)
		except AccountExecutionBusy:
			if time_mod.monotonic() >= stop:
				raise
			time_mod.sleep(0.02)


def _auction_dispatch(engine, planned, quotes, now):
	deadline = now.replace(hour=9, minute=25, second=0, microsecond=0)
	return _wait_for_account(
		execute_auction_buy_orders, engine, planned, quotes,
		now=now, allow_call_auction=True, wait_settlement=False,
		wait_seconds=max(0.0, (deadline - datetime.now(SHANGHAI)).total_seconds()),
	)


def _run_auction(
	args: argparse.Namespace,
	target_day: str,
	run_dir: Path,
	ledger: PortfolioLedger,
	broker: Any,
	service: Any,
	engine: Any,
	signal_day: str | None = None,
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

	if blocked_reason := _milestone_buy_blocked_reason(args, target_day):
		report = {
			"command": "auction",
			"status": "buy_window_ended",
			"trade_date": target_day,
			"message": blocked_reason,
		}
		_dump(report)
		return 0, blocked_reason

	# 正式实跑若当日已成功冻结，立即幂等返回，严禁覆盖已冻结的生产 picks / shortlist / 凭证
	if args.enable_orders and not args.single_pass:
		existing_marker = run_dir / "auction_frozen.json"
		if existing_marker.is_file():
			try:
				marker_obj = json.loads(existing_marker.read_text(encoding="utf-8"))
				if (
					isinstance(marker_obj, dict)
					and marker_obj.get("trade_date") == target_day
					and marker_obj.get("status") == "ok"
				):
					_dump({
						"command": "auction",
						"status": "already_frozen",
						"trade_date": target_day,
						"marker": marker_obj,
					})
					return 0, "当日竞价已成功冻结，跳过重复运行"
			except (OSError, ValueError):
				pass

	day_tag = target_day.replace("-", "")
	published = getattr(args, "published", None)
	input_dir = published.data if published else args.state_dir
	premarket_path = input_dir / f"premarket_{day_tag}.duckdb"
	meta_path = premarket_path.with_suffix(".json")
	metadata = json.loads(meta_path.read_text()) if meta_path.exists() else {}
	if not premarket_path.exists() or metadata.get("snapshot_version") != 22 or metadata.get("signal_date") != signal_day:
		if published:
			raise ValueError("published premarket unavailable or calendar mismatch")
		verify_2026 = not (getattr(args, "variant", "") in {"milestone-1", "milestone-2"} and pd.Timestamp(target_day).year != DEFAULT_MODEL_YEAR)
		prep = prepare_attack_husky_daily_pipeline(
			trade_date=target_day,
			state_dir=args.state_dir,
			raw_data_dir=args.raw_data_dir,
			cache_dir=args.cache_dir,
			skip_sync=bool(args.skip_calendar_check or metadata.get("signal_date") == signal_day),
			model_year=args.model_year,
			verify_models=verify_2026,
		)
		if prep.get("status") == "non_trading_day":
			_dump({"command": "auction", **prep})
			return 0, "非交易日，已跳过"

	premarket = husky_universe(load_premarket_candidates(input_dir, target_day))
	variant = getattr(args, "variant", "k5_ens20_pos345")
	if premarket.empty:
		_dump({"command": "auction", "status": "empty_premarket", "trade_date": target_day})
		return 0, "盘前候选为空，跳过竞价买入"

	# 09:20 前加载 16 个共用买入模型，milestone-2 另加载 9 个扩展模型。
	models = _load_daily_models(args, target_day, ENTRY_MODEL_KEYS)
	premarket_symbols = {TickerMapper.normalize(str(c)) for c in premarket["ts_code"].dropna()}
	orderable_symbols = set(premarket_symbols)
	stream_symbols = set(premarket_symbols)
	if variant == "milestone-2":
		from scripts import attack_husky_milestone_2 as m2

		context = m2.prepare(args.raw_data_dir, signal_day, target_day)
		if "ts_code" in context.touch:
			orderable_symbols.update(
				TickerMapper.normalize(str(c)) for c in husky_universe(context.touch)["ts_code"].dropna()
			)
		stream_symbols.update(orderable_symbols)
		stream_symbols.update(code for code in context.daily_symbols if code.endswith(HUSKY_SUFFIXES))
	symbols = sorted(stream_symbols)
	preload_symbols = sorted(orderable_symbols)
	# --single-pass 离线补采或无独立全市场录制器时才扩展至全市场；正常全推流只聚焦盘前候选，
	# 全市场 5500+ 只竞价归档由专职 market-data-open-auction.service 单一真源落盘。
	if args.single_pass and signal_day:
		daily = read_frame(args.raw_data_dir / "raw" / "daily" / f"{signal_day.replace('-', '')}.duckdb", columns=["ts_code"])
		daily = husky_universe(daily)
		symbols = sorted(set(daily.loc[daily.ts_code.str.startswith(("00", "30", "60", "688")), "ts_code"]) | stream_symbols)

	if args.enable_orders:
		ledger.create_portfolio(broker.account_id, args.strategy, args.capital, target_day)
		try:
			ledger.advance_day(broker.account_id, args.strategy, target_day)
		except UnresolvedRollover as exc:
			report = _write_blocked_rollover(run_dir, "auction", target_day, exc)
			_dump(report)
			return 3, "历史委托未结，竞价买入已阻断"

	prev_nav = load_prev_nav(
		args.state_dir, args.capital, account=args.account, strategy=args.strategy, signal_day=signal_day,
		require_history=args.enable_orders and bool(ledger.orders(broker.account_id, args.strategy) or ledger.positions(broker.account_id, args.strategy)),
	)
	polls = 0
	stream = None
	streaming_collector: StreamingAuctionCollector | None = None
	precomputed_path: pd.DataFrame | None = None
	precomputed_path_ver = -1
	precomputed_early: pd.DataFrame | None = None
	precomputed_early_ver = -1
	clock_warmup_attempted = False
	clock_warmed = False
	calendar_verified = False
	instrument_meta: dict[str, dict[str, Any]] = {}
	verified_limits: dict[str, tuple[float, float]] = {}
	security_statuses: dict[str, int] = {}
	t_critical_start = time_mod.monotonic()
	try:
		if args.single_pass:
			collector = AuctionCollector(target_day)
			ticks = fetch_batched_realtime_ticks(service, symbols, batch_size=args.batch_size)
			collector.ingest(ticks)
			polls = 1
			t_critical_start = time_mod.monotonic()
			frozen, path_df = collector.build_snapshots()
			t_collect_end = time_mod.monotonic()
			path_reused = False
			early_reused = False
			early_panel = None
		else:
			cutoff_clock = dt_time(9, 24, 57)
			clock_warmup_at = dt_time(9, 24, 40)
			path_prebuild_at = dt_time(9, 24, 51, 500_000)
			early_prebuild_at = dt_time(9, 24, 54, 500_000)
			streaming_collector = StreamingAuctionCollector(
				target_day,
				stream_symbols,
				limits=None,
				min_md_time=92000000,
				max_md_time=92457000,
			)
			stream = WholeQuoteAuctionStream(
				service,
				target_date=target_day,
				markets=HUSKY_MARKETS,
				collector=streaming_collector,
			)
			stream.__enter__()
			if args.enable_orders:
				cache_path = args.state_dir.parent / f".auction_exchange_controls_{target_day}.json"
				calendar_verified, instrument_meta, verified_limits = _preload_auction_exchange_controls(
					service,
					preload_symbols,
					target_day,
					cache_path=cache_path,
					max_seconds=210.0,
				)
				if verified_limits:
					streaming_collector.update_limits(verified_limits)
			if start_guard := getattr(args, "start_guard", None):
				start_guard()
			_sleep_until(dt_time(9, 20, 0))
			while True:
				now_t = datetime.now(SHANGHAI).time()
				if now_t >= cutoff_clock:
					break
				# 09:24:40 预热 ClockGuard（仅成功检测才会缓存 60s TTL）与账本连接，避免首单现做 3 次 ping
				if not clock_warmup_attempted and args.enable_orders and now_t >= clock_warmup_at:
					clock_warmup_attempted = True
					if hasattr(broker, "clock_skew"):
						try:
							broker.clock_skew(force=True, correct=True)
							clock_warmed = True
						except Exception as exc:  # noqa: BLE001 - ClockGuard 不缓存失败，submit() 仍会复测拦截
							_SERVICE_LOGGER.error("盘前时钟预热失败（发单时仍会严格复核）: %s", exc)
					if hasattr(engine, "sync"):
						try:
							engine.sync()
						except Exception as exc:  # noqa: BLE001
							_SERVICE_LOGGER.warning("盘前账本预同步失败（发单时仍复核）: %s", exc)
				# 09:24:51.5 路径窗口封口，单锁原子获取版本戳与 path_df
				if precomputed_path is None and now_t >= path_prebuild_at:
					precomputed_path_ver, precomputed_path = streaming_collector.snapshot_path_with_version()
				# 09:24:54.5 54s 窗口封口，单锁原子获取版本戳与 base+54s 截面，提前完成 early 推理
				if precomputed_early is None and now_t >= early_prebuild_at:
					precomputed_early_ver, frozen_early = streaming_collector.snapshot_early_with_version()
					if not frozen_early.empty:
						precomputed_early = prepare_early_cutoff_panel(premarket, frozen_early, models)
				time_mod.sleep(0.02 if now_t >= early_prebuild_at else 0.05)

			t_critical_start = time_mod.monotonic()
			if streaming_collector.stats["accepted_rows"] == 0 and datetime.now(SHANGHAI).time() < dt_time(9, 25, 0):
				stream.supplement_snapshot(types=("stock",), timeout_seconds=1.0)
			bundle = streaming_collector.extract_freeze_bundle(
				expected_path_version=precomputed_path_ver if precomputed_path is not None else None,
				expected_early_version=precomputed_early_ver if (precomputed_early is not None and not precomputed_early.empty) else None,
			)
			frozen = bundle["frozen"]
			path_reused = bool(bundle["path_reused"])
			path_df = precomputed_path if path_reused else bundle["path_df"]
			early_reused = bool(bundle["early_reused"])
			early_panel = precomputed_early if early_reused else None
			security_statuses = bundle["security_statuses"]
			stats = bundle["stats"]
			polls = int(stats["pushes"])
			t_collect_end = time_mod.monotonic()
			_SERVICE_LOGGER.info(
				"竞价流式采集完成 | trade_date=%s variant=%s pushes=%d raw_events=%d accepted=%d matched=%d extract_ms=%.1f path_reused=%s early_reused=%s clock_warmed=%s",
				target_day,
				getattr(args, "variant", "k5_ens20_pos345"),
				stats["pushes"],
				stats["raw_events"],
				stats["accepted_rows"],
				stats["matched_symbols"],
				(t_collect_end - t_critical_start) * 1000.0,
				path_reused,
				early_reused,
				clock_warmed,
			)

		t_score_start = time_mod.monotonic()
		if args.enable_orders:
			avail_cash = float(ledger.available_cash(broker.account_id, args.strategy))
		else:
			try:
				avail_cash = float(ledger.available_cash(broker.account_id, args.strategy))
			except (KeyError, ValueError):
				avail_cash = float(args.capital)
		score_kwargs = {"precomputed_early": early_panel} if early_panel is not None else {}
		if variant == "milestone-2":
			picks, shortlist = m2.score(context, premarket, frozen, path_df, models, min(avail_cash, prev_nav / 2), **score_kwargs)
		elif variant == "milestone-1":
			picks, shortlist = score_milestone_1_candidates(premarket, frozen, path_df, models, **score_kwargs)
		else:
			picks, shortlist = score_k5_ens20_pos345_candidates(premarket, frozen, path_df, models, **score_kwargs)
		t_score_end = time_mod.monotonic()

		def save_outputs(*, target_override: Path | None = None):
			# 调试试算（非委托模式或 --single-pass）及异常诊断输出隔离到子目录，
			# 严禁覆盖生产 state_dir 下的 picks.csv / shortlist.csv（避免破坏 T+1 卖出广度输入）。
			is_debug_run = (not args.enable_orders) or bool(args.single_pass) or (target_override is not None)
			target_dir = target_override if target_override is not None else ((run_dir / "debug_auction") if is_debug_run else args.state_dir)
			return save_auction_outputs(
				target_dir,
				target_day,
				frozen=frozen,
				path_df=path_df,
				picks=picks,
				shortlist=shortlist,
				write_history=bool(args.single_pass and not is_debug_run),
			)

		planned = plan_auction_buy_orders(
			picks,
			trade_date=target_day,
			prev_nav=prev_nav,
			available_cash=avail_cash,
			fee_fn=_commission_fee_fn,
			prefix="ah2" if variant == "milestone-2" else "ah",
		)

		if not args.enable_orders:
			saved = save_outputs()
			preview = {
				"command": "auction",
				"mode": "dry_run_no_dispatch",
				"trade_date": target_day,
				"variant": variant,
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

		now_submit = datetime.now(SHANGHAI)
		if now_submit.date().isoformat() != target_day or not dt_time(9, 24, 57) <= now_submit.time() < dt_time(9, 25):
			save_outputs(target_override=run_dir / "missed_window_auction")
			return 5, "已错过集合竞价申报窗口"

		if frozen.empty or (not args.single_pass and stats.get("accepted_rows", 0) == 0):
			save_outputs(target_override=run_dir / "no_market_data_auction")
			return 5, "竞价全推与补采均无有效行情，跳过开仓"

		if not planned:
			saved = save_outputs()
			if args.enable_orders and not args.single_pass:
				run_dir.mkdir(parents=True, exist_ok=True)
				with atomic_file(run_dir / "auction_frozen.json") as staged:
					staged.write_text(
						json.dumps({"trade_date": target_day, "status": "ok", "picks_count": len(picks), "planned_count": 0}, indent=2) + "\n",
						encoding="utf-8",
					)
				if isinstance(getattr(args, "_post_lock_hooks", None), list):
					args._post_lock_hooks.append(
						lambda: _hook_shadow_auction(args, target_day, signal_day, premarket, frozen, path_df)
					)
			_dump({
				"command": "auction", "status": "no_planned_orders", "trade_date": target_day,
				"polls": polls, "picks_count": len(picks), "artifacts": saved,
			})
			return 0, "当日无合格竞价买单"
		pick_symbols = {p.symbol for p in planned}
		# 优先复用带预校验合约控制（日历/涨跌停/价差/交易态）的 09:24:57 全推快照构造 Quote（0 RPC），
		# 缺失或未通过合约预校验的标的回落 live_quotes 补齐。
		quotes = _quotes_from_frozen(
			planned,
			frozen,
			target_day,
			now_submit,
			instrument_meta=instrument_meta,
			security_statuses=security_statuses,
			calendar_verified=calendar_verified,
		)
		missing_quote_syms = pick_symbols - set(quotes)
		if missing_quote_syms:
			quotes.update(live_quotes(service, missing_quote_syms, now=now_submit, allow_call_auction=True))
		t_dispatch_start = time_mod.monotonic()
		submitted = _auction_dispatch(engine, planned, quotes, now_submit)
		t_dispatch_end = time_mod.monotonic()
		_SERVICE_LOGGER.info(
			"竞价报单结束 | trade_date=%s planned=%d extract_ms=%.1f score_ms=%.1f dispatch_ms=%.1f total_ms=%.1f finished_at=%s",
			target_day,
			len(planned),
			(t_collect_end - t_critical_start) * 1000.0,
			(t_score_end - t_score_start) * 1000.0,
			(t_dispatch_end - t_dispatch_start) * 1000.0,
			(t_dispatch_end - t_critical_start) * 1000.0,
			datetime.now(SHANGHAI).strftime("%H:%M:%S.%f")[:-3],
		)
	finally:
		if stream is not None:
			try:
				stream.__exit__(None, None, None)
			except Exception as exc:  # noqa: BLE001 - 退订失败绝不可阻断已发委托的盘后撤单与对账
				_SERVICE_LOGGER.warning("集合竞价全推退订失败（不影响后续撤单与对账）: %s", exc)

	# 09:25 撮合完成后立即同步并撤销全部未成交残单；09:30:05 复查确保无挂单漏入连续竞价
	if not args.single_pass:
		_sleep_until(dt_time(9, 25, 15))
	clean_925 = cleanup_v5_unfilled_orders(engine, cancel_unfilled=True, seconds=20.0, interval=2.0)
	if not args.single_pass:
		_sleep_until(dt_time(9, 30, 5))
	clean_930 = cleanup_v5_unfilled_orders(engine, cancel_unfilled=True, seconds=15.0, interval=2.0)

	lots = sync_filled_lots(engine, planned, trade_date=target_day, state_dir=args.state_dir)
	saved = save_outputs()
	accepted = _confirmed_count(engine, submitted)
	summary = export_v5_run_snapshot(
		run_dir,
		engine,
		quotes,
		extra_report={
			"phase": "auction",
			"trade_date": target_day,
			"variant": variant,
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
		"submitted_count": accepted,
		"cleanup_0930": clean_930,
		"account_summary": summary,
	})
	if not summary["reconciliation_ok"]:
		return 4, "竞价买入后账户对账失败"
	if summary["unresolved_count"]:
		return 3, f"竞价后仍有 {summary['unresolved_count']} 笔未决买单"
	if accepted != len(planned) or clean_925["cancel_errors"] or clean_930["cancel_errors"]:
		return 5, f"竞价执行异常（受理 {accepted}/{len(planned)} 笔）"
	if args.enable_orders and not args.single_pass:
		run_dir.mkdir(parents=True, exist_ok=True)
		with atomic_file(run_dir / "auction_frozen.json") as staged:
			staged.write_text(
				json.dumps({"trade_date": target_day, "status": "ok", "picks_count": len(picks), "planned_count": len(planned)}, indent=2) + "\n",
				encoding="utf-8",
			)
		if isinstance(getattr(args, "_post_lock_hooks", None), list):
			args._post_lock_hooks.append(
				lambda: _hook_shadow_auction(args, target_day, signal_day, premarket, frozen, path_df)
			)
	return 0, f"竞价买入完成（受理 {accepted} 笔）"


def _opening_batches(positions, lots, orders, target_day):
	"""Recover the opening quantity once. T0 buys stay frozen even on a restart."""
	batches = {}
	for sym, pos in positions.items():
		if pos["sellable"] <= 0:
			continue
		sold = sum(row["filled"] for row in orders if row["symbol"] == sym)
		remaining = pos["sellable"] + sold
		items = []
		for lot in sorted(lots, key=lambda x: x["entry_date"], reverse=True):
			if lot["ts_code"] != sym or lot["entry_date"] >= target_day or not remaining:
				continue
			qty = min(remaining, lot["qty"])
			items.append(dict(lot, qty=qty))
			remaining -= qty
		if remaining:
			items.append({"ts_code": sym, "qty": remaining, "hold_days": 1})
		batches[sym] = items
	return batches


def _sell_targets(collector, batches, forecasts, minute, *, batch_mode: str = "minute"):
	"""Replay completed bars per entry, including early breaks before the 10:00 prediction."""
	targets = {}
	for sym, items in batches.items():
		history = collector.history(sym)
		if sym not in collector.daily_ref or minute not in history:
			continue
		opening, prior = collector.daily_ref[sym]
		morning = [row for i, row in history.items() if i < 30]
		volume = sum(row[1] for row in morning)
		vwap = sum(row[2] for row in morning) / volume if volume else opening
		last = history.get(29, (opening,))[0]
		board20 = sym.startswith(("30", "688"))
		targets[sym] = 0
		for lot in items:
			if batch_mode == "milestone-2":
				from scripts.attack_husky_milestone_2 import sell_target

				targets[sym] += sell_target(sym, lot, history, minute, opening, prior, vwap, forecasts.get(sym))
				continue
			hold = max(1, lot["hold_days"])
			base = ml_sell_t2late_base_target(
				lot["qty"], symbol=sym, hold_day=hold, open_price=opening, pre_close=prior,
				price_1000=last, vwap30=vwap, forecast=forecasts.get(sym),
			)
			machine = CausalLockStateMachine(sym, lot["qty"], hold, prior, base)
			if batch_mode == "fee":
				target_path = np.zeros(minute + 2, dtype=np.int64)
				closes = np.full(minute + 2, np.nan, dtype=float)
				target_path[0] = int(machine.current_target)
				for i, (price, _, _) in sorted(history.items()):
					if i <= minute:
						closes[i] = float(price)
						machine.step(i, price, next_bar=True)
						target_path[i + 1] = int(machine.current_target)
				batched = release_fee_batched_target(
					target_path,
					int(lot["qty"]),
					open_price=opening,
					pre_close=prior,
					board20=board20,
					closes=closes,
					hold_day=hold,
				)
				targets[sym] += int(batched[minute + 1])
			else:
				for i, (price, _, _) in sorted(history.items()):
					if i <= minute:
						machine.step(i, price, next_bar=True)
				targets[sym] += machine.current_target
	return targets


def _sell_slice(engine, symbol, target, sellable, orders, quote, bid, volume, now):
	rows = [o for o in orders if o["symbol"] == symbol]
	open_rows = [o for o in rows if o["status"] in {"submitted", "partial"}]
	if open_rows:
		# Wait for a confirmed cancellation and fresh balances before replacing a stale slice.
		for row in open_rows:
			_wait_for_account(engine.cancel, row["client_id"])
		return None
	if any(o["status"] in {"cancel_pending", "sending", "unknown"} for o in rows):
		return None
	filled = sum(o["filled"] for o in rows)
	qty = plan_sell_slice_quantity(target, filled, sellable, symbol=symbol, last_volume=volume)
	if not qty:
		return None
	day = now.date().isoformat()
	used = {o["client_id"] for o in rows}
	prefix = "ah2" if getattr(engine, "strategy_id", None) == MILESTONE_2_STRATEGY_ID else "ah"
	seq = len(rows) + 1
	while sell_slice_client_id(day, seq, symbol, prefix=prefix) in used:
		seq += 1
	return _wait_for_account(
		engine.submit_order,
		client_id=sell_slice_client_id(day, seq, symbol, prefix=prefix), symbol=symbol, side="sell", quantity=qty,
		limit_price=compute_sell_limit_price(quote, bid1=bid), quote=quote, now=now,
		allow_concurrent_same_day=True, deadline=now.replace(hour=14, minute=50, second=0, microsecond=0),
	)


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

	def day_orders():
		return [row for row in ledger.orders(broker.account_id, args.strategy)
				if row["trade_date"] == target_day and row["side"] == "sell"]

	orders = day_orders()
	# Retain opening lots until the end of the session. Repeated starts reuse the ledger's fills.
	opening = {sym: dict(pos) for sym, pos in positions.items()}
	for row in orders:
		if row["symbol"] in opening:
			opening[row["symbol"]]["quantity"] += row["filled"]
	eff_signal = signal_day or target_day
	lots = enrich_lots_for_sell_day(
		load_lots_state(args.state_dir), trade_date=target_day, signal_date=eff_signal,
		ledger_positions=opening, raw_data_dir=args.raw_data_dir,
	)
	batches = _opening_batches(positions, lots, orders, target_day)
	model = _load_daily_models(args, target_day, ("sell10",))["sell10"]
	shortlist = load_t0_shortlist_symbols(args.state_dir, eff_signal)
	core_symbols = set()
	if getattr(args, "variant", None) == "milestone-2" and shortlist:
		path = args.state_dir / f"shortlist_{eff_signal.replace('-', '')}.csv"
		short = pd.read_csv(path)
		core_symbols = set(short.loc[short.sell_core.eq(True), "ts_code"])
	watch = sorted(set(sellable_syms) | set(shortlist))
	collector = MinuteBarCollector()
	run_dir.mkdir(parents=True, exist_ok=True)
	checkpoint = run_dir / "sell_bars.json"
	if args.enable_orders:
		collector.restore(checkpoint)
	forecasts = {}
	scored = False
	submitted_events = []
	last_quotes = {}
	latest_targets = {}
	last_step = None
	while True:
		now = datetime.now(SHANGHAI)
		if not args.single_pass and now.time() >= dt_time(14, 50):
			break
		minute = 29 if args.single_pass else minute_index_from_clock(now)
		# The first PM slice executes during 13:00–13:01 against the last completed AM bar.
		if now.hour == 13 and now.minute == 0 and not args.single_pass:
			minute = 118
		if minute is None or (now.hour, minute) == last_step:
			time_mod.sleep(0.5)
			continue
		last_step = (now.hour, minute)
		symbols = watch if minute < 30 else sellable_syms
		ticks = service.get_realtime(DataRequest(symbols=tuple(symbols), frequency="tick", adjust="none"), use_cache=False)
		if args.single_pass:
			for i in range(30):
				collector.ingest_realtime(i, ticks)
		elif not (minute == 118 and now.hour == 13):
			collector.ingest_realtime(minute, ticks, now=now)
		if args.enable_orders:
			collector.save(checkpoint)
		if minute == 118 and now.hour == 11:
			continue
		if minute >= 29 and not scored:
			frames = {sym: frame for sym, frame in collector.build_30m_frames().items()
					if all(i in collector.history(sym) for i in range(30))}
			meta = {sym: items[0] for sym, items in batches.items()}
			features = build_sell10_features(
				frames, collector.daily_ref, meta, target_symbols=sellable_syms, breadth_symbols=shortlist,
			)
			# R37 kept the original pool's sell10 forecast and only extended the breadth for new names.
			if core_symbols and not features.empty:
				core = build_sell10_features(
					frames, collector.daily_ref, meta, target_symbols=sorted(core_symbols.intersection(sellable_syms)),
					breadth_symbols=sorted(core_symbols),
				)
				features.loc[core.index] = core
			if not features.empty:
				values = model.predict(features.reindex(columns=model.feature_name()), num_threads=4)
				forecasts = dict(zip(features.index, map(float, values), strict=True))
			scored = True
		batch_mode = {"milestone-1": "fee", "milestone-2": "milestone-2"}.get(getattr(args, "variant", ""), "minute")
		targets = _sell_targets(collector, batches, forecasts, minute, batch_mode=batch_mode)
		latest_targets.update(targets)
		if not args.enable_orders:
			if minute < 29:
				continue
			preview = {"command": "sell", "mode": "dry_run_no_dispatch", "trade_date": target_day,
					"sellable_symbols": sellable_syms, "forecasts": forecasts, "targets": targets}
			with atomic_file(run_dir / "sell_preview.json") as staged:
				staged.write_text(json.dumps(preview, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
			_dump(preview)
			return 0, f"卖出计划试算完成（{len(targets)} 只持仓）"
		engine.sync()
		current = ledger.positions(broker.account_id, args.strategy)
		orders = day_orders()
		remaining = {sym for sym in batches if current.get(sym, {}).get("sellable", 0) > 0}
		if not remaining:
			break
		active = [sym for sym in sorted(remaining) if targets.get(sym, 0)]
		if not active:
			continue
		quotes = live_quotes(service, set(active), now=now)
		last_quotes.update(quotes)
		bid1 = _extract_bid1_map(service, active)
		for sym in active:
			quote = quotes.get(sym)
			if not quote or not quote.tradable:
				continue
			try:
				result = _sell_slice(engine, sym, targets[sym], current[sym]["sellable"], orders,
					quote, bid1.get(sym), collector.history(sym)[minute][1], datetime.now(SHANGHAI))
				if result is not None:
					submitted_events.append(result)
			except Exception as exc:  # noqa: BLE001 - retain other symbols and report each failed slice
				submitted_events.append({"minute": minute, "symbol": sym, "status": "error", "detail": str(exc)})

	if not args.enable_orders:
		return 5, "已过卖出试算窗口"
	# 14:50 撤未成残单并更新 lots.json
	clean_res = cleanup_v5_unfilled_orders(engine, cancel_unfilled=True, seconds=20.0, interval=2.0)
	accepted = _confirmed_count(engine, submitted_events)
	final_positions = ledger.positions(broker.account_id, args.strategy)
	final_orders = day_orders()
	missed = {}
	for sym in sellable_syms:
		if not final_positions.get(sym, {}).get("sellable", 0):
			continue
		sold = sum(row["filled"] for row in final_orders if row["symbol"] == sym)
		if sym not in latest_targets or latest_targets[sym] > sold:
			missed[sym] = {"target": latest_targets.get(sym), "sold": sold}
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
			"submitted_slices_count": accepted,
			"submitted_slices": submitted_events,
			"cleanup": clean_res,
			"remaining_lots": len(pruned_lots),
			"missed_targets": missed,
		},
	)
	_dump({
		"command": "sell",
		"trade_date": target_day,
		"submitted_slices_count": accepted,
		"cleanup": clean_res,
		"account_summary": summary,
	})
	if not summary["reconciliation_ok"]:
		return 4, "卖出后账户对账失败"
	if summary["unresolved_count"]:
		return 3, f"卖出后仍有 {summary['unresolved_count']} 笔未决委托"
	if missed or accepted != len(submitted_events) or clean_res["cancel_errors"]:
		return 5, f"卖出执行异常（受理 {accepted}/{len(submitted_events)} 笔，未达目标 {len(missed)} 只）"
	return 0, f"盘中卖出完成（受理 {accepted} 笔）"


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
	parser = argparse.ArgumentParser(description="Attack Husky K5_ens20_pos345 每日自动化模拟/交易执行 CLI")
	parser.add_argument(
		"command",
		choices=("prepare", "auction", "sell", "cleanup", "reconcile", "plan", "holdings", "status"),
		help="运行阶段命令",
	)
	parser.add_argument("--account", default=DEFAULT_SIM_ACCOUNT_ID, help="显式绑定的 QMT 模拟/交易账户 ID")
	parser.add_argument("--strategy", default=None, help="公共账本策略 ID（milestone-1 默认 attack_husky_milestone_1，其余默认 R22）")
	parser.add_argument(
		"--variant",
		choices=("k5_ens20_pos345", "milestone-1", "milestone-2"),
		default="k5_ens20_pos345",
		help="策略版本，可选 R22、milestone-1 或 milestone-2（R42 + R44 + R45）",
	)
	parser.add_argument("--capital", type=float, default=DEFAULT_SIM_CAPITAL, help="策略基准初始资金（默认 100 万）")
	parser.add_argument(
		"--max-buy-date",
		default=None,
		help=f"竞价新开仓截止日 YYYY-MM-DD（R22 默认 {DEFAULT_MAX_BUY_DATE}，milestone-1 和 milestone-2 默认 {MILESTONE_MAX_BUY_DATE}，设 none 关闭此截止日限制）",
	)
	parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER_PATH, help="共享 SQLite 持仓账本路径")
	parser.add_argument("--state-dir", type=Path, default=None, help="策略状态、竞价快照与净值日志目录")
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
	if args.variant == "milestone-2":
		args.strategy = args.strategy or MILESTONE_2_STRATEGY_ID
		args.state_dir = args.state_dir or MILESTONE_2_STATE_DIR
	elif args.strategy == MILESTONE_2_STRATEGY_ID or (args.state_dir and args.state_dir.resolve() == MILESTONE_2_STATE_DIR.resolve()):
		parser.error("milestone-2 使用独立策略和目录")
	if args.strategy is None:
		args.strategy = MILESTONE_1_STRATEGY_ID if args.variant == "milestone-1" else STRATEGY_ID
	if args.state_dir is None:
		args.state_dir = PAPER_STATE_DIR if args.variant == "milestone-1" else DEFAULT_STATE_DIR
	if not args.max_buy_date:
		args.max_buy_date = MILESTONE_MAX_BUY_DATE if args.variant in {"milestone-1", "milestone-2"} else DEFAULT_MAX_BUY_DATE
	if args.order_evidence and (args.command != "reconcile" or args.enable_orders):
		parser.error("--order-evidence 仅用于不启用委托的 reconcile")
	return args


def _resolve_log_dir() -> Path:
	env_dir = os.environ.get("SERVICE_LOG_DIR", "").strip()
	return Path(env_dir) if env_dir else DEFAULT_LOG_DIR


def main(argv: list[str] | None = None) -> int:
	args = parse_args(argv)
	phase = NOTIFICATION_PHASES.get(args.command)
	target_day = datetime.now(SHANGHAI).date().isoformat()
	if args.trade_date:
		target_day = iso_day(args.trade_date)
	started = time_mod.monotonic()
	with service_log_session(_resolve_log_dir(), "attack_husky", args.command) as log:
		log.info(
			"启动阶段 %s | trade_date=%s pid=%d variant=%s account=%s strategy=%s state_dir=%s enable_orders=%s",
			args.command,
			target_day,
			os.getpid(),
			args.variant,
			args.account,
			args.strategy,
			args.state_dir,
			args.enable_orders,
		)
		try:
			exit_code, outcome = _run_daily(args, target_day)
		except SystemExit as exc:
			elapsed = time_mod.monotonic() - started
			if exc.code not in (None, 0):
				log.error("阶段退出 %s | trade_date=%s code=%r elapsed=%.2fs", args.command, target_day, exc.code, elapsed)
				if phase:
					_notify_stage(phase, target_day, "运行失败，详情见日志", 1)
			raise
		except Exception as exc:
			elapsed = time_mod.monotonic() - started
			log.exception("阶段异常 %s | trade_date=%s elapsed=%.2fs", args.command, target_day, elapsed)
			if phase:
				message = "运行失败，详情见日志"
				if args.command == "reconcile" and isinstance(exc, TimeoutError):
					message = "对账超时，详情见日志"
				_notify_stage(phase, target_day, message, 1)
			raise
		elapsed = time_mod.monotonic() - started
		log.info(
			"阶段结束 %s | trade_date=%s exit_code=%d outcome=%s elapsed=%.2fs",
			args.command,
			target_day,
			exit_code,
			outcome,
			elapsed,
		)
	if phase:
		_notify_stage(phase, target_day, outcome, exit_code)
	return exit_code


def _run_daily(args: argparse.Namespace, target_day: str, *, context_factory=None) -> tuple[int, str]:
	if getattr(args, "variant", None) == "milestone-2":
		from scripts import attack_husky_milestone_2 as m2

		m2.validate(args, target_day)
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
			"variant": VARIANT_NAME if args.variant == "k5_ens20_pos345" else args.variant,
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

	if args.enable_orders and (args.single_pass or args.skip_calendar_check or target_day != datetime.now(SHANGHAI).date().isoformat()):
		raise SystemExit("委托模式仅支持当日完整交易流程")
	post_lock_hooks: list[Any] = []
	args._post_lock_hooks = post_lock_hooks

	def _run_locked() -> tuple[int, str]:
		if start_guard := getattr(args, "start_guard", None):
			start_guard()
		if args.order_evidence:
			_dump(_import_order_evidence(args))
			return 0, "柜台凭证已导入"

		if args.command == "prepare":
			verify_2026 = not (args.variant in {"milestone-1", "milestone-2"} and pd.Timestamp(target_day).year != DEFAULT_MODEL_YEAR)
			res = prepare_attack_husky_daily_pipeline(
				trade_date=target_day,
				state_dir=args.state_dir,
				raw_data_dir=args.raw_data_dir,
				cache_dir=args.cache_dir,
				skip_sync=bool(args.skip_calendar_check),
				model_year=args.model_year,
				verify_models=verify_2026,
			)
			if res["status"] != "non_trading_day":
				if args.variant == "milestone-2":
					res.update(variant=args.variant, strategy_id=args.strategy)
					if target_day not in {"2026-12-31", "2027-12-31"}:
						models = _load_daily_models(args, target_day, (*ENTRY_MODEL_KEYS, "sell10"))
						context = m2.prepare(args.raw_data_dir, res["signal_date"], target_day)
						res.update(touch_candidates=len(context.touch), models_verified=len(models))
					meta = {k: v for k, v in res.items() if k not in {"sync", "status"}}
					with atomic_file(args.state_dir / f"premarket_{day_tag}.json") as staged:
						staged.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
				elif not verify_2026 and args.variant == "milestone-1":
					from scripts import attack_husky_rollover as rollover

					model_dir = args.state_dir / "models" / str(pd.Timestamp(target_day).year)
					if not model_dir.exists():
						token = resolve_tushare_token(dotenv_path=Path(".env"))
						with closing(DataHubClient(token=token)) as client:
							rollover.train(args.state_dir, client, res["signal_date"])
					rollover.metadata(model_dir)
				post_lock_hooks.append(lambda: _hook_shadow_prepare(args, target_day))
			_dump({"command": "prepare", **res})
			return (
				0,
				"非交易日，已跳过" if res["status"] == "non_trading_day" else f"盘前候选已生成({res['candidate_count']}只)",
			)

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
			prev_nav = load_prev_nav(args.state_dir, args.capital, account=args.account, strategy=args.strategy)
			planned = plan_auction_buy_orders(
				picks_df,
				trade_date=target_day,
				prev_nav=prev_nav,
				available_cash=prev_nav,
				fee_fn=_commission_fee_fn,
				prefix="ah2" if args.variant == "milestone-2" else "ah",
			) if not picks_df.empty else []
			_dump({
				"command": "plan",
				"mode": "plan_only_no_dispatch",
				"variant": VARIANT_NAME if args.variant == "k5_ens20_pos345" else args.variant,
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

		published = getattr(args, "published", None)
		if published and args.command in {"auction", "sell"} and expected_signal_day != published.signal_date:
			raise ValueError("published signal differs from exchange calendar")
		ledger, broker, service, engine = open_daily_trading_context(
			context_factory if context_factory is not None else create_attack_husky_trading_context,
			command=args.command,
			logger=_SERVICE_LOGGER,
			account_id=args.account,
			strategy_id=args.strategy,
			ledger_path=args.ledger,
			datahub_config=args.datahub_config,
			enable_orders=args.enable_orders,
		)
		try:
			engine.sync()
			if args.enable_orders and args.command in {"auction", "sell", "cleanup"}:
				clock_check = getattr(broker, "clock_skew", None)
				if clock_check:
					clock_check(correct=True)
			if start_guard is not None:
				start_guard()

			if args.command == "auction":
				return _run_auction(args, target_day, run_dir, ledger, broker, service, engine, expected_signal_day)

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
				equity = float(summary["equity"])
				buy_day = target_day not in {"2026-12-31", "2027-12-31"}
				frozen_marker = run_dir / "auction_frozen.json"
				auction_ok = False
				if frozen_marker.is_file():
					try:
						marker = json.loads(frozen_marker.read_text(encoding="utf-8"))
						auction_ok = (
							isinstance(marker, dict)
							and marker.get("trade_date") == target_day
							and marker.get("status") == "ok"
						)
					except (OSError, ValueError):
						auction_ok = False
				missed_auction = bool(buy_day and not auction_ok)
				nav_row = {
					"trade_date": target_day,
					"account_id": broker.account_id,
					"strategy_id": args.strategy,
					"cash": round(float(summary["cash"]), 2),
					"market_value": round(equity - float(summary["cash"]), 2),
					**nav_fields(summary),
					"positions_count": int(summary["positions_count"]),
					"unresolved_count": int(summary["unresolved_count"]),
					"reconciliation_ok": bool(summary["reconciliation_ok"]),
					"missed_auction": missed_auction,
					"updated_at": datetime.now(SHANGHAI).isoformat(),
				}
				log_path = _append_daily_nav_log(args.state_dir, nav_row)
				# 按收盘后实际持仓同步清理已结清批次
				if args.raw_data_dir is not None:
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
				post_lock_hooks.append(lambda: _hook_shadow_reconcile(args, target_day, expected_signal_day))
				return 0, "对账完成，净值已归档"
		finally:
			if context_factory is None:  # Injected instances own their context via ExitStack.
				close_resources([r for r in (engine or broker, ledger, service) if r is not None])
		return 0, "完成"

	with _exclusive_lock(args.state_dir / ".lock", wait_seconds=30 if args.command == "sell" else 0):
		outcome = _run_locked()
	if outcome[0] == 0:
		for hook in post_lock_hooks:
			hook()
	return outcome


if __name__ == "__main__":
	raise SystemExit(main())
