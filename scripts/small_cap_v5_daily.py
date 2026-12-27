"""Small Cap V5 双引擎组合 V5_Blend50_QE(S1+S4) 每日自动化执行与对账 CLI。

支持命令：
  migrate    一次性把历史 ``small_cap_v05_blend50`` 命名对齐到 ``small_cap_v5_blend50``（幂等）
  prepare    盘前一键增量同步全市场日频/指数/日经数据并生成当日目标权重（08:30）
  sync       仅增量同步数据至 T-1 收盘并校验完整性
  signal     仅基于本地已同步数据生成当日目标权重
  plan       只读初始化 100 万模拟钱包并基于 QMT 行情输出调仓计划预览（绝不下单）
  execute    执行当日目标调仓（需显式 --enable-orders；先卖后买 + 自动报价刷新续跑）
  resume     盘中幂等续跑当日调仓（使用 execute 的执行逻辑及 JSON 格式）
  cleanup    盘尾同步并按需撤销未成交挂单（14:50，防止未决订单阻塞次日推进）
  reconcile  收盘后估值对账并更新当日净值归档，或用 --order-evidence 导入已核验的柜台凭证
  holdings   只读列出 QMT 物理账户中不属于当前 Small Cap V5 策略的持仓
  status     只读查看本地钱包、持仓、委托与最新信号状态

安全边界：
  - 默认硬绑定模拟账户 99021736 与策略 ID small_cap_v5_blend50，资金起点 1,000,000 元。
  - execute 与 cleanup --cancel-unfilled 必须显式传入 --enable-orders；不修改服务端开关。
  - 所有写操作使用文件互斥锁，避免定时器重叠冲突。
"""

from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
from datetime import datetime
import fcntl
import hashlib
import json
import logging
import os
from pathlib import Path
from subprocess import CalledProcessError, SubprocessError, run as run_command
import sys
import time
from typing import Iterator

import pandas as pd

if __package__ in (None, ""):
	sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.atomic_file import atomic_file
from src.broker_contracts import BrokerEvent
from src.datahub.config import resolve_tushare_token
from src.datahub.resource_lifecycle import close_resources
from src.execution_targets import iso_day
from src.trading.nav import nav_fields
from src.trading.portfolio import PortfolioLedger, UnresolvedRollover
from src.trading.replay import read_targets
from src.trading.targets import target_weights
from src.utils.datahub_client import DataHubClient
from src.utils.logs import get_service_logger, service_log_session
from src.utils.small_cap_live import (
	DEFAULT_LEDGER_PATH,
	DEFAULT_SIM_ACCOUNT_ID,
	DEFAULT_SIM_CAPITAL,
	DEFAULT_STATE_DIR,
	DEFAULT_TRADING_CONFIG,
	SHANGHAI,
	STRATEGY_ID,
	cleanup_v5_unfilled_orders,
	create_v5_trading_context,
	open_daily_trading_context,
	execute_v5_rebalance_session,
	export_v5_run_snapshot,
	migrate_legacy_strategy_identity,
	pending_legacy_strategy_ids,
	prepare_v5_daily_pipeline,
	resolve_exchange_trade_dates,
	run_v5_live_quotes,
	sync_v5_daily_data,
)

NOTIFICATION_PHASES = {
	"prepare": "盘前准备",
	"execute": "开盘调仓",
	"resume": "盘中续跑",
	"cleanup": "盘尾清理",
	"reconcile": "盘后对账",
}

DEFAULT_LOG_DIR = Path(__file__).resolve().parents[1] / "logs" / "small_cap"
_SERVICE_LOGGER = get_service_logger("small_cap")


def _dump(payload: dict) -> None:
	text = json.dumps(payload, ensure_ascii=False, indent=2, default=str)
	print(text, flush=True)
	_SERVICE_LOGGER.info("输出报告:\n%s", text)


def _holdings_report(ledger: PortfolioLedger, broker, strategy_id: str) -> dict:
	snapshot = broker.snapshot()
	holdings = ledger.non_strategy_holdings(broker.account_id, strategy_id, snapshot)
	return {
		"account_id": broker.account_id,
		"strategy_id": strategy_id,
		"non_strategy_holdings_count": len(holdings),
		"non_strategy_holdings": holdings,
		"reconciliation": ledger.reconciliation(broker.account_id, snapshot),
	}


def _notify_stage(phase: str, trade_day: str, outcome: str, exit_code: int) -> None:
	try:
		run_command(
			[
				"busctl", "--user", "--timeout=3s", "--", "call",
				"org.freedesktop.Notifications", "/org/freedesktop/Notifications",
				"org.freedesktop.Notifications", "Notify", "susssasa{sv}i",
				"Small Cap V5", "0", "dialog-warning" if exit_code else "dialog-information",
				f"Small Cap V5 · {phase}", f"{trade_day}  {outcome}",
				"0", "1", "urgency", "y", "2" if exit_code else "1", "-1",
			],
			check=True, capture_output=True, text=True, timeout=4,
		)
	except (OSError, SubprocessError) as exc:
		detail = exc.stderr.strip() if isinstance(exc, CalledProcessError) and exc.stderr else type(exc).__name__
		message = f"Small Cap V5 {phase}桌面通知发送失败：{detail}"
		_SERVICE_LOGGER.warning("%s", message)
		print(message, file=sys.stderr, flush=True)


@contextmanager
def _exclusive_lock(lock_path: Path) -> Iterator[None]:
	lock_path.parent.mkdir(parents=True, exist_ok=True)
	handle = lock_path.open("a+", encoding="utf-8")
	try:
		fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
	except BlockingIOError as exc:
		handle.close()
		raise RuntimeError(f"已有另一个 small_cap_v5_daily 进程正在运行（锁文件: {lock_path}）") from exc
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


def _load_today_targets(
	state_dir: Path, trade_day: str, strategy_id: str, *, expected_signal_day: str | None = None,
) -> tuple[str, dict[str, float], Path]:
	day_tag = trade_day.replace("-", "")
	day_path = state_dir / f"targets_{day_tag}.csv"
	path = day_path if day_path.exists() else (state_dir / "targets_latest.csv")
	if not path.exists():
		raise FileNotFoundError(f"未找到 {trade_day} 的目标文件: {day_path}")
	frame = read_targets(path)
	if "strategy_id" in frame and set(frame["strategy_id"]) != {strategy_id}:
		raise ValueError(f"目标文件 strategy_id 与 {strategy_id} 不一致")
	group = frame[frame["trade_date"].eq(trade_day)]
	if group.empty:
		raise ValueError(f"目标文件 {path} 不包含当日 {trade_day} 的调仓计划")
	signal_day = str(group["signal_date"].iloc[0])
	if expected_signal_day is not None and signal_day != expected_signal_day:
		raise ValueError(f"目标文件信号日期 {signal_day} 与上一交易日 {expected_signal_day} 不一致")
	return signal_day, target_weights(group), path


def _append_daily_nav_log(state_dir: Path, row: dict) -> Path:
	log_path = state_dir / "daily_nav_log.csv"
	if log_path.exists():
		existing = pd.read_csv(log_path, dtype={"trade_date": str, "account_id": str})
		existing = existing[existing["trade_date"] != str(row["trade_date"])]
		merged = pd.concat([existing, pd.DataFrame([row])], ignore_index=True)
	else:
		merged = pd.DataFrame([row])
	merged = merged.sort_values("trade_date").reset_index(drop=True)
	with atomic_file(log_path) as staged:
		merged.to_csv(staged, index=False, encoding="utf-8-sig")
	return log_path


def _import_order_evidence(args: argparse.Namespace) -> dict:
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
	return {"command": "reconcile", "mode": "verified_order_evidence", "trade_date": row["trade_date"],
	        "client_ref": hashlib.sha256(row["client_id"].encode()).hexdigest()[:10],
	        "status": row["status"], "filled": row["filled"]}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
	parser = argparse.ArgumentParser(description="Small Cap V5_Blend50_QE 每日自动化模拟/交易执行 CLI")
	parser.add_argument(
		"command",
		choices=("migrate", "prepare", "sync", "signal", "plan", "execute", "resume", "cleanup", "reconcile", "holdings", "status"),
		help="运行阶段命令",
	)
	parser.add_argument("--account", default=DEFAULT_SIM_ACCOUNT_ID, help="显式绑定的 QMT 模拟/交易账户 ID")
	parser.add_argument("--strategy", default=STRATEGY_ID, help="公共账本策略 ID")
	parser.add_argument("--capital", type=float, default=DEFAULT_SIM_CAPITAL, help="首次建账策略初始资金预算（默认 100 万）")
	parser.add_argument("--ledger", type=Path, default=DEFAULT_LEDGER_PATH, help="共享 SQLite 持仓账本路径")
	parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE_DIR, help="信号、运行快照与日志目录")
	parser.add_argument("--log-dir", type=Path, default=None, help="服务运行日志目录（默认读取 SERVICE_LOG_DIR 或 logs/small_cap）")
	parser.add_argument("--datahub-config", type=Path, default=DEFAULT_TRADING_CONFIG, help="执行行情 DataHub 配置")
	parser.add_argument("--trade-date", default=None, help="目标交易日 YYYY-MM-DD（默认北京时间今日）")
	parser.add_argument("--launch-date", default=None, help="模拟盘起点日期 YYYY-MM-DD（用于 50/50 季调起点）")
	parser.add_argument("--enable-orders", action="store_true", help="显式允许向 QMT 发送委托/撤单（不改服务端开关）")
	parser.add_argument("--cancel-unfilled", action="store_true", help="cleanup 阶段撤销当日未成交挂单")
	parser.add_argument("--seconds", type=float, default=600.0, help="execute/cleanup 持续监听推进时长（秒）")
	parser.add_argument("--interval", type=float, default=5.0, help="轮询间隔（秒）")
	parser.add_argument("--skip-calendar-check", action="store_true", help="跳过 Tushare 日历校验（仅调试用）")
	parser.add_argument("--order-evidence", type=Path, help="reconcile 模式导入已核验的柜台终态和完整成交凭证")
	args = parser.parse_args(argv)
	if args.order_evidence and (args.command != "reconcile" or args.enable_orders):
		parser.error("--order-evidence 仅用于不启用委托的 reconcile")
	return args


def _resolve_log_dir(args: argparse.Namespace) -> Path | None:
	if args.log_dir is not None:
		return args.log_dir
	env_dir = os.environ.get("SERVICE_LOG_DIR", "").strip()
	if env_dir:
		return Path(env_dir)
	return DEFAULT_LOG_DIR if args.state_dir == DEFAULT_STATE_DIR else None


def main(argv: list[str] | None = None) -> int:
	args = parse_args(argv)
	stage = args.command
	phase = NOTIFICATION_PHASES.get(stage)
	if args.command == "resume":
		args.command = "execute"
	target_day = datetime.now(SHANGHAI).date().isoformat()
	started = time.monotonic()
	with service_log_session(_resolve_log_dir(args), "small_cap", stage) as log:
		log.info(
			"启动阶段 %s | trade_date=%s pid=%d account=%s strategy=%s state_dir=%s enable_orders=%s",
			stage,
			args.trade_date or target_day,
			os.getpid(),
			args.account,
			args.strategy,
			args.state_dir,
			bool(args.enable_orders),
		)
		try:
			if args.trade_date:
				target_day = iso_day(args.trade_date)
			exit_code, outcome = _run_daily(args, target_day)
		except SystemExit as exc:
			elapsed = time.monotonic() - started
			if exc.code not in (None, 0):
				log.error("阶段退出 %s | trade_date=%s code=%r elapsed=%.2fs", stage, target_day, exc.code, elapsed)
			if phase:
				_notify_stage(phase, target_day, "运行失败，详情见日志", 1)
			raise
		except Exception as exc:
			elapsed = time.monotonic() - started
			log.exception("阶段异常 %s | trade_date=%s elapsed=%.2fs", stage, target_day, elapsed)
			if phase:
				message = "对账超时，详情见日志" if stage == "reconcile" and isinstance(exc, TimeoutError) else "运行失败，详情见日志"
				_notify_stage(phase, target_day, message, 1)
			raise
		elapsed = time.monotonic() - started
		level = logging.INFO if exit_code == 0 else logging.WARNING
		log.log(
			level,
			"阶段结束 %s | trade_date=%s exit_code=%d outcome=%s elapsed=%.2fs",
			stage,
			target_day,
			exit_code,
			outcome,
			elapsed,
		)
		if phase:
			_notify_stage(phase, target_day, outcome, exit_code)
		return exit_code


def _run_daily(args: argparse.Namespace, target_day: str, *, context_factory=None) -> tuple[int, str]:
	day_tag = target_day.replace("-", "")
	run_dir = args.state_dir / "runs" / day_tag

	if args.command == "status":
		state_file = args.state_dir / "state.json"
		state_info = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else None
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
		_dump(
			{
				"command": "status",
				"account": args.account,
				"strategy": args.strategy,
				"state": state_info,
				"wallet": wallet,
				"positions_count": len(positions) if positions else 0,
				"positions": positions or {},
				"orders_count": len(orders) if orders else 0,
				"unresolved_count": len(unresolved) if unresolved else 0,
				"unresolved": unresolved or [],
			}
		)
		return 0, "状态已读取"

	if args.command == "execute" and not args.enable_orders:
		raise SystemExit("拒绝执行：execute 必须显式传入 --enable-orders（或改用 plan 预览）")
	if args.command == "cleanup" and args.cancel_unfilled and not args.enable_orders:
		raise SystemExit("拒绝撤单：cleanup --cancel-unfilled 必须显式传入 --enable-orders")

	if args.command == "migrate":
		_dump({"command": "migrate", **migrate_legacy_strategy_identity(
			account_id=args.account, strategy_id=args.strategy,
			ledger_path=args.ledger, state_dir=args.state_dir,
		)})
		return 0, "迁移完成"

	# 失败关闭：账本仍持有历史命名（Small5 / V05 时期）且新策略 ID 尚无钱包时，
	# 绝不以空仓重建账本，必须显式执行 ``migrate``。
	pending = pending_legacy_strategy_ids(
		account_id=args.account, strategy_id=args.strategy, ledger_path=args.ledger,
	)
	if pending and args.command in {"plan", "execute", "cleanup", "reconcile", "holdings"}:
		raise SystemExit(
			f"拒绝执行：账本中仍存在历史策略 ID {pending}，新策略 ID 为 {args.strategy!r}。"
			"请先运行 `migrate` 子命令完成身份迁移（幂等）。"
		)

	with _exclusive_lock(args.state_dir / ".lock"):
		if start_guard := getattr(args, "start_guard", None):
			start_guard()
		if args.order_evidence:
			_dump(_import_order_evidence(args))
			return 0, "柜台凭证已导入"

		if args.command == "holdings":
			ledger, broker, service, engine = create_v5_trading_context(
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

		if args.command == "sync":
			is_open, signal_day, trade_day = _check_is_trading_day(target_day)
			if not is_open or signal_day is None:
				_dump({"command": "sync", "status": "non_trading_day", "trade_date": trade_day})
				return 0, "非交易日，已跳过"
			info = sync_v5_daily_data(signal_day)
			_dump({"command": "sync", "status": "ok", "trade_date": trade_day, **info})
			return 0, "同步完成"

		if args.command in {"prepare", "signal"}:
			res = prepare_v5_daily_pipeline(
				trade_date=target_day,
				state_dir=args.state_dir,
				skip_sync=(args.command == "signal"),
				launch_date=args.launch_date,
				strategy_id=args.strategy,
			)
			_dump({"command": args.command, **res})
			return 0, "非交易日，已跳过" if res["status"] == "non_trading_day" else "当日目标权重已生成"

		# 以下均为需要 QMT 联通的阶段：先校验是否交易日（非交易日优雅退出 0）
		expected_signal_day = None
		if not args.skip_calendar_check:
			is_open, expected_signal_day, trade_day = _check_is_trading_day(target_day)
			if not is_open:
				_dump({"command": args.command, "status": "non_trading_day", "trade_date": trade_day})
				return 0, "非交易日，已跳过"

		if args.command == "execute":
			# 若盘前 prepare 未提前生成当日目标，则先自动补齐 sync + signal
			published = getattr(args, "published", None)
			input_dir = published.data if published else args.state_dir
			day_targets_file = input_dir / f"targets_{day_tag}.csv"
			if published and (expected_signal_day != published.signal_date or not day_targets_file.is_file()):
				raise ValueError("published targets unavailable or calendar mismatch")
			if not day_targets_file.exists():
				prep = prepare_v5_daily_pipeline(
					trade_date=target_day,
					state_dir=args.state_dir,
					skip_sync=False,
					launch_date=args.launch_date,
					strategy_id=args.strategy,
				)
				if prep.get("status") == "non_trading_day":
					_dump({"command": "execute", **prep})
					return 0, "非交易日，已跳过"
			signal_day, weights, target_path = _load_today_targets(
				input_dir, target_day, args.strategy, expected_signal_day=expected_signal_day,
			)

		ledger, broker, service, engine = open_daily_trading_context(
			context_factory if context_factory is not None else create_v5_trading_context,
			command=args.command,
			logger=_SERVICE_LOGGER,
			account_id=args.account,
			strategy_id=args.strategy,
			ledger_path=args.ledger,
			datahub_config=args.datahub_config,
			enable_orders=bool(args.enable_orders),
		)
		try:
			engine.sync()
			if args.enable_orders and args.command in {"execute", "cleanup"}:
				# 委托前先对齐本机与 QMT(Windows) 侧时钟：相差 1s 以上，bridge 会拒收
				# 委托（check client version and clock）或让请求在队列里直接过期。
				# 校不回来时这里直接失败，而不是发出一批注定被拒的委托。
				clock_check = getattr(broker, "clock_skew", None)
				if clock_check:
					clock_check(correct=True)
			if start_guard is not None:
				start_guard()
			if args.command == "plan":
				signal_day, weights, target_path = _load_today_targets(
					args.state_dir, target_day, args.strategy, expected_signal_day=expected_signal_day,
				)
				ledger.create_portfolio(broker.account_id, args.strategy, args.capital, target_day)
				held = ledger.positions(broker.account_id, args.strategy)
				symbols = set(weights) | set(held)
				quotes = run_v5_live_quotes(service, symbols, datetime.now(SHANGHAI))
				snapshot = engine.snapshot(quotes) if set(held) <= set(quotes) else {"equity": ledger.wallet(broker.account_id, args.strategy)["cash"]}
				planned = []
				for sym in sorted(symbols):
					q = quotes[sym]
					desired = q.buy_quantity(snapshot["equity"] * weights.get(sym, 0.0) / q.price)
					planned.append(
						{
							"symbol": sym,
							"current_quantity": held.get(sym, {}).get("quantity", 0),
							"target_quantity": desired,
							"price": q.price,
							"target_weight": round(weights.get(sym, 0.0), 6),
							"tradable": q.tradable,
							"quote_time": q.timestamp.isoformat(),
						}
					)
				holding_report = _holdings_report(ledger, broker, args.strategy)
				report = {
					"command": "plan",
					"mode": "plan_only_no_dispatch",
					"account_id": broker.account_id,
					"strategy_id": args.strategy,
					"signal_date": signal_day,
					"trade_date": target_day,
					"targets_path": str(target_path),
					"planning_equity": snapshot["equity"],
					"target_weight_sum": round(sum(weights.values()), 6),
					"planned_count": len(planned),
					"non_strategy_holdings_count": holding_report["non_strategy_holdings_count"],
					"non_strategy_holdings": holding_report["non_strategy_holdings"],
					"reconciliation": holding_report["reconciliation"],
					"planned_positions": planned,
				}
				run_dir.mkdir(parents=True, exist_ok=True)
				with atomic_file(run_dir / "plan.json") as staged:
					staged.write_text(json.dumps(report, ensure_ascii=False, indent=2, default=str) + "\n", encoding="utf-8")
				_dump({k: v for k, v in report.items() if k != "planned_positions"} | {"sample_planned_top5": planned[:5]})
				return 0, "计划预览已生成"

			if args.command == "execute":
				ledger.create_portfolio(broker.account_id, args.strategy, args.capital, target_day)
				try:
					exec_result, last_quotes = execute_v5_rebalance_session(
						engine,
						lambda syms, ts: run_v5_live_quotes(service, syms, ts),
						weights=weights,
						signal_date=signal_day,
						trade_date=target_day,
						seconds=args.seconds,
						interval=args.interval,
					)
				except UnresolvedRollover as exc:
					report = {
						"command": "execute", "status": "blocked_unresolved_rollover",
						"checked_at": datetime.now(SHANGHAI).isoformat(),
						"trade_date": target_day, "wallet_day": exc.wallet_day,
						"unresolved": [
							{"client_ref": hashlib.sha256(row["client_id"].encode()).hexdigest()[:10],
							 "trade_date": row["trade_date"], "status": row["status"],
							 "has_broker_id": bool(row["broker_id"]), "reported": row["reported"], "filled": row["filled"]}
							for row in exc.orders
						],
					}
					run_dir.mkdir(parents=True, exist_ok=True)
					with atomic_file(run_dir / "blocked_rollover.json") as staged:
						staged.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
					_dump(report)
					return 3, "历史委托未结，调仓已阻断"
				summary = export_v5_run_snapshot(
					run_dir,
					engine,
					last_quotes,
					extra_report={
						"phase": "execute",
						"signal_date": signal_day,
						"trade_date": target_day,
						"targets_path": str(target_path),
						"rebalance_result": exec_result,
					},
				)
				_dump({"command": "execute", "rebalance": exec_result, "account_summary": summary})
				status = exec_result["status"]
				if status == "blocked_reconciliation" or not summary["reconciliation_ok"]:
					return 4, "账户对账失败，详情见日志"
				if status == "rejected":
					return 2, "调仓委托被拒绝"
				if status == "incomplete":
					return 2, "调仓存在未完成订单"
				if status == "completed":
					return 0, "调仓完成"
				if status == "completed_with_deviation":
					return 0, "调仓完成，实际数量与计划有偏差"
				return 3, "调仓仍有未决结果"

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
					"updated_at": datetime.now(SHANGHAI).isoformat(),
				}
				log_path = _append_daily_nav_log(args.state_dir, nav_row)
				_dump({"command": "reconcile", "nav_row": nav_row, "nav_log": str(log_path), "account_summary": summary})
				if not summary["reconciliation_ok"]:
					return 4, "账户对账失败，详情见日志"
				if summary["unresolved_count"]:
					return 3, f"仍有 {summary['unresolved_count']} 笔未决委托"
				return 0, "对账完成，净值已归档"
		finally:
			if context_factory is None:  # Injected instances own their context via ExitStack.
				close_resources([r for r in (engine or broker, ledger, service) if r is not None])
	return 0, "完成"


if __name__ == "__main__":
	raise SystemExit(main())
