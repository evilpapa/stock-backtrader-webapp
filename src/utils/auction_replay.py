"""Attack Husky 集合竞价全链路仿真回放引擎。

基于每日已录制的真实全市场集合竞价 CSV（``/data3/stock_data/stk_open_auction/YYYYMM/YYYYMMDD.csv``），
在完全隔离的临时沙盒账本与模拟撮合器中驱动生产函数 ``scripts.attack_husky_daily._run_auction``，
完整验证：
  - 盘前候选与冻结 LightGBM 模型加载（M1 17 模型 / M2 26 模型 + m2.prepare）；
  - 全推流启动与盘前合约元数据预加载（含同日跨策略共享缓存命中与 RPC 次数统计）；
  - 09:20:00–09:24:57 流式采集、09:24:40 时钟预热、09:24:51.5 路径封口、09:24:54.5 提前推理；
  - 09:24:57 锁仓评分、_quotes_from_frozen 合约校验、plan_auction_buy_orders 预算分配；
  - ExecutionEngine.submit_order_batch 批量报单、09:25 真实开盘价撮合、09:25/09:30 撤残单与对账落盘；
  - 支持单策略（milestone-1 / milestone-2）或同账户双策略联合回放（both），绝不触碰生产账本与真实 QMT 委托。
"""

from __future__ import annotations

from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from datetime import time as dt_time
import json
import math
from pathlib import Path
import shutil
import tempfile
import threading
import time as time_mod
from typing import Any, Callable
from unittest.mock import patch

import pandas as pd

from src.broker_contracts import BrokerEvent, OrderRequest
from src.datahub.models import DataKind
from src.datahub.providers.xtquant import XtQuantProvider
from src.datahub.router import DataRouter, RoutePolicy
from src.datahub.service import MarketDataService
from src.datahub.ticker import TickerMapper, TickerMappingError
from src.trading.execution import ExecutionEngine
from src.trading.portfolio import PortfolioLedger
from src.utils import attack_husky_live as live
from src.utils.attack_husky_live import (
    DEFAULT_CACHE_DIR,
    DEFAULT_RAW_DATA_DIR,
    DEFAULT_SIM_ACCOUNT_ID,
    DEFAULT_SIM_CAPITAL,
    MILESTONE_2_STATE_DIR,
    MILESTONE_2_STRATEGY_ID,
    MILESTONE_1_STRATEGY_ID,
    PAPER_STATE_DIR,
    SHANGHAI,
)
DEFAULT_AUCTION_OUTPUT_DIR = Path("/data3/stock_data/stk_open_auction")

# 实测 Big QMT 单次 get_instrument_detail RPC 平均耗时约 95ms，用于估算真实盘前耗时。
ESTIMATED_INSTRUMENT_RPC_SECONDS = 0.095
AUCTION_CRITICAL_BUDGET_MS = 3000.0
DEFAULT_REPLAY_COMMISSION_RATE = 0.0000854
DEFAULT_REPLAY_MIN_FEE = 5.0


def find_auction_csv(trade_date: str | None = None, auction_dir: Path = DEFAULT_AUCTION_OUTPUT_DIR) -> tuple[str, Path]:
    """解析目标交易日对应的竞价录制 CSV；未指定日期时取最新一份。"""
    root = Path(auction_dir)
    if trade_date:
        iso = pd.Timestamp(trade_date).date().isoformat()
        tag = iso.replace("-", "")
        path = root / tag[:6] / f"{tag}.csv"
        if not path.is_file():
            raise FileNotFoundError(f"未找到 {iso} 的竞价录制文件: {path}")
        return iso, path
    candidates = sorted(p for p in root.glob("*/*.csv") if p.stem.isdigit() and len(p.stem) == 8)
    if not candidates:
        raise FileNotFoundError(f"目录 {root} 下未找到任何 YYYYMMDD.csv 竞价录制文件")
    latest = candidates[-1]
    tag = latest.stem
    iso = f"{tag[:4]}-{tag[4:6]}-{tag[6:8]}"
    return iso, latest


def _md_time_to_epoch_ms(day: str, md_time: int) -> int:
    hh = md_time // 10_000_000
    mm = (md_time // 100_000) % 100
    ss = (md_time // 1_000) % 100
    ms = md_time % 1_000
    dt = datetime.fromisoformat(day).replace(hour=hh, minute=mm, second=ss, microsecond=ms * 1000, tzinfo=SHANGHAI)
    return int(dt.timestamp() * 1000)


@dataclass
class AuctionReplayFeed:
    trade_date: str
    csv_path: Path
    push_batches: list[tuple[int, dict[str, dict[str, Any]]]]
    instrument_meta: dict[str, dict[str, Any]]
    open_prices: dict[str, float]
    last57_ticks: dict[str, dict[str, Any]]
    total_rows: int
    symbol_count: int


def load_auction_replay_feed(csv_path: Path, target_day: str) -> AuctionReplayFeed:
    """从已落盘竞价 CSV 构造与 Big QMT 全推口径一致的仿真回放数据源。"""
    day = pd.Timestamp(target_day).date().isoformat()
    expected_md_date = int(day.replace("-", ""))
    df = pd.read_csv(csv_path)
    if df.empty:
        raise ValueError(f"竞价 CSV 为空: {csv_path}")
    if "md_date" in df.columns:
        df = df[df["md_date"].astype("int64") == expected_md_date]
    if df.empty:
        raise ValueError(f"竞价 CSV 不包含目标日期 {day}: {csv_path}")

    df = df.copy()
    codes: list[str] = []
    for raw in df["security_id"].astype(str):
        try:
            codes.append(TickerMapper.normalize(raw))
        except TickerMappingError:
            codes.append("")
    df["ts_code"] = codes
    df = df[df["ts_code"] != ""]

    # 1. 提取开盘撮合终值（open > 0，用于 09:25 真实开盘价仿真撮合）
    open_rows = df[pd.to_numeric(df["open"], errors="coerce").fillna(0.0) > 0.0]
    open_prices: dict[str, float] = {}
    if not open_rows.empty:
        for code, px in zip(
            open_rows["ts_code"].tolist(),
            pd.to_numeric(open_rows["open"], errors="coerce").tolist(),
            strict=True,
        ):
            if math.isfinite(px) and px > 0:
                open_prices[code] = float(px)

    # 2. 提取静态合约控制（模拟 Big QMT 真实特性：IsTrading=False，依赖实时 openInt=12）
    instrument_meta: dict[str, dict[str, Any]] = {}
    latest_per_sym = df.drop_duplicates("ts_code", keep="last")
    for row in latest_per_sym.itertuples(index=False):
        code = row.ts_code
        lo = float(getattr(row, "min", 0.0) or 0.0)
        hi = float(getattr(row, "max", 0.0) or 0.0)
        pre_close = float(getattr(row, "pre_close", 0.0) or 0.0)
        if not (math.isfinite(lo) and math.isfinite(hi) and lo > 0 and hi >= lo) and pre_close > 0:
            mult = 0.30 if code.endswith(".BJ") else (0.20 if code.startswith(("688", "689", "30")) else 0.10)
            hi = math.floor(pre_close * (1.0 + mult) * 100 + 0.500001) / 100.0
            lo = math.floor(pre_close * (1.0 - mult) * 100 + 0.500001) / 100.0
        if lo > 0 and hi >= lo:
            instrument_meta[code] = {
                "UpStopPrice": hi,
                "DownStopPrice": lo,
                "PriceTick": 0.01,
                "IsTrading": False,  # 与大 QMT 真实返回一致，验证 openInt=12 识别路径
                "PreClose": pre_close,
            }

    # 3. 构造 09:20:00–09:24:57 按时间片递增的全推载荷批次
    stream_df = df[(df["md_time"] >= 92000000) & (df["md_time"] <= 92457000)].sort_values("md_time", kind="mergesort")
    epoch_cache: dict[int, int] = {}
    batches: list[tuple[int, dict[str, dict[str, Any]]]] = []
    last57_ticks: dict[str, dict[str, Any]] = {}

    # 一次性拆列避免逐行 getattr 开销
    md_times = stream_df["md_time"].astype("int64").tolist()
    sym_list = stream_df["ts_code"].tolist()
    min_list = pd.to_numeric(stream_df["min"], errors="coerce").fillna(0.0).tolist()
    max_list = pd.to_numeric(stream_df["max"], errors="coerce").fillna(0.0).tolist()
    pc_list = pd.to_numeric(stream_df["pre_close"], errors="coerce").fillna(0.0).tolist()
    last_list = pd.to_numeric(stream_df["last"], errors="coerce").fillna(0.0).tolist()
    open_list = pd.to_numeric(stream_df["open"], errors="coerce").fillna(0.0).tolist()
    b1_list = pd.to_numeric(stream_df["bid1"], errors="coerce").fillna(0.0).tolist()
    b2_list = pd.to_numeric(stream_df["bid2"], errors="coerce").fillna(0.0).tolist()
    bs1_list = pd.to_numeric(stream_df["bid_size1"], errors="coerce").fillna(0.0).tolist()
    bs2_list = pd.to_numeric(stream_df["bid_size2"], errors="coerce").fillna(0.0).tolist()
    a1_list = pd.to_numeric(stream_df["ask1"], errors="coerce").fillna(0.0).tolist()
    a2_list = pd.to_numeric(stream_df["ask2"], errors="coerce").fillna(0.0).tolist()
    as1_list = pd.to_numeric(stream_df["ask_size1"], errors="coerce").fillna(0.0).tolist()
    as2_list = pd.to_numeric(stream_df["ask_size2"], errors="coerce").fillna(0.0).tolist()

    cur_md = -1
    cur_payload: dict[str, dict[str, Any]] = {}
    for i in range(len(md_times)):
        mt = md_times[i]
        if mt != cur_md:
            if cur_payload:
                batches.append((cur_md, cur_payload))
            cur_md = mt
            cur_payload = {}
        ts_ms = epoch_cache.get(mt)
        if ts_ms is None:
            ts_ms = _md_time_to_epoch_ms(day, mt)
            epoch_cache[mt] = ts_ms
        sym = sym_list[i]
        tick = {
            "time": ts_ms,
            "lastPrice": float(last_list[i]),
            "open": float(open_list[i]),
            "lastClose": float(pc_list[i]),
            "lowerLimit": float(min_list[i]),
            "upperLimit": float(max_list[i]),
            "bidPrice": [float(b1_list[i]), float(b2_list[i]), 0.0, 0.0, 0.0],
            "askPrice": [float(a1_list[i]), float(a2_list[i]), 0.0, 0.0, 0.0],
            "bidVol": [float(bs1_list[i]), float(bs2_list[i]), 0.0, 0.0, 0.0],
            "askVol": [float(as1_list[i]), float(as2_list[i]), 0.0, 0.0, 0.0],
            "openInt": 12,
            "stockStatus": 3,
        }
        cur_payload[sym] = tick
        last57_ticks[sym] = tick
    if cur_payload:
        batches.append((cur_md, cur_payload))

    return AuctionReplayFeed(
        trade_date=day,
        csv_path=Path(csv_path),
        push_batches=batches,
        instrument_meta=instrument_meta,
        open_prices=open_prices,
        last57_ticks=last57_ticks,
        total_rows=len(stream_df),
        symbol_count=int(df["ts_code"].nunique()),
    )


class ReplayClock:
    """可控仿真时钟：按集合竞价阶段推进虚拟时间，同时按时间点自动注入 CSV 全推批次。"""

    def __init__(self, trade_date: str, *, start_time: dt_time = dt_time(9, 19, 30)) -> None:
        self.trade_date = trade_date
        base = datetime.fromisoformat(trade_date)
        self._now = base.replace(
            hour=start_time.hour,
            minute=start_time.minute,
            second=start_time.second,
            microsecond=start_time.microsecond,
            tzinfo=SHANGHAI,
        )
        self._milestones: list[dt_time] = [
            dt_time(9, 20, 0),
            dt_time(9, 24, 40, 100_000),
            dt_time(9, 24, 51, 600_000),
            dt_time(9, 24, 54, 600_000),
            dt_time(9, 24, 57, 50_000),
        ]
        self._milestone_idx = 0
        self._hooks: list[Callable[[datetime], None]] = []

    def add_hook(self, hook: Callable[[datetime], None]) -> None:
        self._hooks.append(hook)

    def now(self, tz=None) -> datetime:
        return self._now if tz is None else self._now.astimezone(tz)

    def advance_to(self, target: dt_time) -> datetime:
        candidate = self._now.replace(
            hour=target.hour,
            minute=target.minute,
            second=target.second,
            microsecond=target.microsecond,
        )
        if candidate > self._now:
            self._now = candidate
            for hook in list(self._hooks):
                hook(self._now)
        return self._now

    def step_sleep(self, _seconds: float) -> None:
        if self._milestone_idx < len(self._milestones):
            nxt = self._milestones[self._milestone_idx]
            self._milestone_idx += 1
            self.advance_to(nxt)


class ReplayWholeQuoteApi:
    """仿 BigQmtXtData 接口：按虚拟时钟节拍向注册回调推送 CSV 竞价全推，并统计精确 RPC 次数。"""

    def __init__(
        self,
        feed: AuctionReplayFeed,
        clock: ReplayClock,
        *,
        simulated_rpc_delay_s: float = 0.0,
    ) -> None:
        self.feed = feed
        self.clock = clock
        self.simulated_rpc_delay_s = max(0.0, float(simulated_rpc_delay_s))
        self.calendar_calls = 0
        self.instrument_detail_calls = 0
        self.full_tick_calls = 0
        self.subscribe_calls = 0
        self.pushed_batches = 0
        self.pushed_ticks = 0
        self.stream_push_seconds = 0.0
        self._callbacks: dict[int, Callable[[dict[str, Any]], None]] = {}
        self._next_seq = 1
        self._cursor = 0
        self.clock.add_hook(self._on_clock_advance)

    def _on_clock_advance(self, now: datetime) -> None:
        if not self._callbacks:
            return
        md_now = now.hour * 10_000_000 + now.minute * 100_000 + now.second * 1_000 + now.microsecond // 1_000
        t0 = time_mod.perf_counter()
        while self._cursor < len(self.feed.push_batches):
            mt, payload = self.feed.push_batches[self._cursor]
            if mt > md_now:
                break
            for cb in list(self._callbacks.values()):
                cb(payload)
            self.pushed_batches += 1
            self.pushed_ticks += len(payload)
            self._cursor += 1
        self.stream_push_seconds += time_mod.perf_counter() - t0

    def get_trading_calendar(self, market: str, start_time: str = "", end_time: str = "") -> list[str]:
        self.calendar_calls += 1
        return [self.feed.trade_date.replace("-", "")]

    def get_instrument_detail(self, stock_code: str) -> dict[str, Any]:
        self.instrument_detail_calls += 1
        if self.simulated_rpc_delay_s > 0:
            time_mod.sleep(self.simulated_rpc_delay_s)
        sym = TickerMapper.normalize(stock_code)
        return dict(self.feed.instrument_meta.get(sym, {}))

    def get_full_tick(self, code_list: list[str], **kwargs: Any) -> dict[str, dict[str, Any]]:
        self.full_tick_calls += 1
        out: dict[str, dict[str, Any]] = {}
        for code in code_list:
            if code in {"SH", "SZ", "BJ"}:
                for sym, tick in self.feed.last57_ticks.items():
                    if sym.endswith(f".{code}"):
                        out[sym] = dict(tick)
            else:
                sym = TickerMapper.normalize(code)
                if sym in self.feed.last57_ticks:
                    out[sym] = dict(self.feed.last57_ticks[sym])
        return out

    def subscribe_whole_quote(self, code_list: Any, callback: Callable[[dict[str, Any]], None] | None = None) -> int:
        self.subscribe_calls += 1
        seq = self._next_seq
        self._next_seq += 1
        if callback is not None:
            self._callbacks[seq] = callback
            self._on_clock_advance(self.clock.now())
        return seq

    def unsubscribe_quote(self, seq: int) -> None:
        self._callbacks.pop(seq, None)


def build_replay_market_service(api: ReplayWholeQuoteApi) -> MarketDataService:
    provider = XtQuantProvider(api)
    return MarketDataService(
        DataRouter(
            {"xtquant": provider},
            {
                "realtime": RoutePolicy(("xtquant",), retries=0),
                "trade_calendar": RoutePolicy(("xtquant",), retries=0),
                "instrument": RoutePolicy(("xtquant",), retries=0),
            },
        )
    )


@dataclass
class _SimOrder:
    request: OrderRequest
    broker_id: str
    status: str = "submitted"
    filled: int = 0
    fill_price: float = 0.0
    trade_id: str = ""
    submitted_at: datetime | None = None
    settled: bool = False


class ReplayAuctionBroker:
    """隔离的集合竞价仿真柜台：按真实 CSV 09:25 开盘价撮合限价买单，绝不连接真实 QMT。"""

    requires_fresh_quotes = True

    def __init__(
        self,
        account_id: str,
        open_prices: dict[str, float],
        clock: ReplayClock,
        *,
        initial_cash: float = 5_000_000.0,
        commission_rate: float = DEFAULT_REPLAY_COMMISSION_RATE,
        min_fee: float = DEFAULT_REPLAY_MIN_FEE,
    ) -> None:
        self.account_id = account_id
        self.open_prices = dict(open_prices)
        self.clock = clock
        self.cash = float(initial_cash)
        self.commission_rate = float(commission_rate)
        self.min_fee = float(min_fee)
        self._lock = threading.Lock()
        self._orders: dict[str, _SimOrder] = {}
        self._positions: dict[str, dict[str, Any]] = {}
        self._next_broker_id = 1001
        self._callbacks: list[Callable[[BrokerEvent], None]] = []
        self.clock_skew_calls = 0

    def _fee(self, amount: float) -> float:
        return round(max(amount * self.commission_rate, self.min_fee), 2) if amount > 0 else 0.0

    def clock_skew(self, force: bool = False, correct: bool = False) -> float:
        self.clock_skew_calls += 1
        return 0.0

    def start(self, callback: Callable[[BrokerEvent], None]) -> None:
        with self._lock:
            self._callbacks.append(callback)

    def stop(self) -> None:
        pass

    def close(self) -> None:
        pass

    def _settle_if_after_open(self) -> None:
        if self.clock.now().time() < dt_time(9, 25, 0):
            return
        for item in self._orders.values():
            if item.settled or item.status != "submitted":
                continue
            req = item.request
            open_px = self.open_prices.get(req.symbol, 0.0)
            if req.side == "buy" and open_px > 0 and req.limit_price >= open_px - 1e-8:
                item.status = "filled"
                item.filled = req.quantity
                item.fill_price = float(open_px)
                item.trade_id = f"SIMT{item.broker_id}"
                item.settled = True
                notional = item.filled * item.fill_price
                self.cash -= notional + self._fee(notional)
                pos = self._positions.setdefault(
                    req.symbol,
                    {"symbol": req.symbol, "name": "", "quantity": 0, "sellable": 0, "cost_price": item.fill_price, "price": item.fill_price, "market_value": 0.0},
                )
                pos["quantity"] += item.filled
                pos["price"] = item.fill_price
                pos["market_value"] = round(pos["quantity"] * item.fill_price, 2)

    def submit(self, order: OrderRequest, *, wait_settlement: bool = True) -> str:
        with self._lock:
            broker_id = str(self._next_broker_id)
            self._next_broker_id += 1
            self._orders[order.client_id] = _SimOrder(
                request=order,
                broker_id=broker_id,
                submitted_at=self.clock.now(),
            )
            # 模拟大 QMT wait_settlement=False 异步受理行为：返回空串，待 poll() 回填合同号
            return broker_id if wait_settlement else ""

    def cancel(self, order: OrderRequest, broker_id: str) -> None:
        with self._lock:
            self._settle_if_after_open()
            item = self._orders.get(order.client_id)
            if item is not None and item.status == "submitted":
                item.status = "canceled"
                item.settled = True

    def poll(self) -> list[BrokerEvent]:
        with self._lock:
            self._settle_if_after_open()
            now = self.clock.now()
            events: list[BrokerEvent] = []
            for item in self._orders.values():
                req = item.request
                events.append(
                    BrokerEvent(
                        kind="order",
                        account_id=self.account_id,
                        timestamp=item.submitted_at or now,
                        client_id=req.client_id,
                        broker_id=item.broker_id,
                        symbol=req.symbol,
                        side=req.side,
                        status=item.status,
                        quantity=req.quantity,
                        filled_quantity=item.filled,
                    )
                )
                if item.status == "filled" and item.filled > 0:
                    events.append(
                        BrokerEvent(
                            kind="trade",
                            account_id=self.account_id,
                            timestamp=now,
                            client_id=req.client_id,
                            broker_id=item.broker_id,
                            symbol=req.symbol,
                            side=req.side,
                            status="filled",
                            quantity=item.filled,
                            price=item.fill_price,
                            trade_id=item.trade_id,
                            filled_quantity=item.filled,
                        )
                    )
            return events

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            self._settle_if_after_open()
            now = self.clock.now()
            order_rows = []
            frozen = 0.0
            for item in self._orders.values():
                req = item.request
                if item.status == "submitted" and req.side == "buy":
                    frozen += req.quantity * req.limit_price + self._fee(req.quantity * req.limit_price)
                order_rows.append(
                    {
                        "status": item.status,
                        "event": BrokerEvent(
                            kind="order",
                            account_id=self.account_id,
                            timestamp=item.submitted_at or now,
                            client_id=req.client_id,
                            broker_id=item.broker_id,
                            symbol=req.symbol,
                            side=req.side,
                            status=item.status,
                            quantity=req.quantity,
                            filled_quantity=item.filled,
                        ),
                    }
                )
            return {
                "account_id": self.account_id,
                "cash": round(max(self.cash - frozen, 0.0), 2),
                "frozen_cash": round(frozen, 2),
                "positions": [dict(p) for p in self._positions.values()],
                "orders": order_rows,
            }


def _copy_premarket_into_sandbox(source_state_dir: Path, sandbox_state_dir: Path, target_day: str) -> str:
    tag = target_day.replace("-", "")
    src_db = source_state_dir / f"premarket_{tag}.duckdb"
    src_meta = source_state_dir / f"premarket_{tag}.json"
    if not src_db.is_file() or not src_meta.is_file():
        raise FileNotFoundError(
            f"缺少盘前候选文件 {src_db} 或 {src_meta}；请先为 {target_day} 运行 prepare 或选择已有盘前文件的交易日"
        )
    sandbox_state_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(src_db, sandbox_state_dir / src_db.name)
    shutil.copy2(src_meta, sandbox_state_dir / src_meta.name)
    meta = json.loads(src_meta.read_text(encoding="utf-8"))
    signal_day = str(meta.get("signal_date") or "").strip()
    if not signal_day:
        raise ValueError(f"{src_meta} 缺少 signal_date")
    return signal_day


def _source_state_dir_for_variant(variant: str) -> Path:
    if variant == "milestone-2":
        return MILESTONE_2_STATE_DIR
    if variant == "milestone-1":
        return PAPER_STATE_DIR
    return live.DEFAULT_STATE_DIR


def _strategy_id_for_variant(variant: str) -> str:
    if variant == "milestone-2":
        return MILESTONE_2_STRATEGY_ID
    if variant == "milestone-1":
        return MILESTONE_1_STRATEGY_ID
    return live.STRATEGY_ID


@contextmanager
def _patched_replay_clock(daily_mod: Any, clock: ReplayClock):
    from src.trading import execution as execution_mod
    from src.utils import small_cap_live

    class _ReplayDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return clock.now(tz)

    def _replay_sleep_until(target: dt_time, *, poll: float = 0.05) -> None:
        clock.advance_to(target)

    with ExitStack() as stack:
        stack.enter_context(patch.object(daily_mod, "datetime", _ReplayDatetime))
        stack.enter_context(patch.object(live, "datetime", _ReplayDatetime))
        stack.enter_context(patch.object(execution_mod, "datetime", _ReplayDatetime))
        stack.enter_context(patch.object(small_cap_live, "datetime", _ReplayDatetime))
        stack.enter_context(patch.object(daily_mod, "_sleep_until", _replay_sleep_until))
        stack.enter_context(patch.object(daily_mod.time_mod, "sleep", clock.step_sleep))
        yield


def run_single_variant_auction_replay(
    *,
    variant: str,
    trade_date: str | None = None,
    csv_path: Path | None = None,
    auction_dir: Path = DEFAULT_AUCTION_OUTPUT_DIR,
    source_state_dir: Path | None = None,
    raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    capital: float = DEFAULT_SIM_CAPITAL,
    account_id: str = DEFAULT_SIM_ACCOUNT_ID,
    sandbox_root: Path | None = None,
    ledger: PortfolioLedger | None = None,
    broker: ReplayAuctionBroker | None = None,
    feed: AuctionReplayFeed | None = None,
    simulated_rpc_delay_s: float = 0.0,
) -> dict[str, Any]:
    """在隔离沙盒中运行指定版本的完整 `_run_auction()` 仿真回放。"""
    from scripts import attack_husky_daily as daily

    if feed is None:
        resolved_day, resolved_csv = (
            (pd.Timestamp(trade_date).date().isoformat(), Path(csv_path))
            if (trade_date and csv_path)
            else find_auction_csv(trade_date, auction_dir=auction_dir)
        )
        feed = load_auction_replay_feed(resolved_csv, resolved_day)
    target_day = feed.trade_date
    src_state = source_state_dir or _source_state_dir_for_variant(variant)

    owns_sandbox = sandbox_root is None
    tmp_ctx = tempfile.TemporaryDirectory(prefix=f"husky_replay_{variant}_") if owns_sandbox else None
    root = Path(tmp_ctx.name) if tmp_ctx is not None else Path(sandbox_root)  # type: ignore[arg-type]
    root.mkdir(parents=True, exist_ok=True)
    owns_ledger = ledger is None

    try:
        strategy_id = _strategy_id_for_variant(variant)
        state_dir = root / strategy_id
        signal_day = _copy_premarket_into_sandbox(src_state, state_dir, target_day)
        run_dir = state_dir / "runs" / target_day.replace("-", "")
        ledger_path = root / "portfolios.sqlite"
        active_ledger = ledger if ledger is not None else PortfolioLedger(ledger_path)

        clock = ReplayClock(target_day, start_time=dt_time(9, 18, 30) if variant == "milestone-2" else dt_time(9, 19, 30))
        api = ReplayWholeQuoteApi(feed, clock, simulated_rpc_delay_s=simulated_rpc_delay_s)
        service = build_replay_market_service(api)
        active_broker = broker if broker is not None else ReplayAuctionBroker(
            account_id, feed.open_prices, clock, initial_cash=max(capital * 3.0, 3_000_000.0)
        )
        if broker is not None:
            broker.clock = clock
        engine = ExecutionEngine(active_ledger, active_broker, strategy_id)

        # 精确打点测量 09:24:57 关键路径（freeze -> score -> dispatch）墙钟耗时
        timings: dict[str, float] = {}
        orig_dispatch = daily._auction_dispatch

        def _timed_dispatch(*args: Any, **kwargs: Any):
            t0 = time_mod.perf_counter()
            try:
                return orig_dispatch(*args, **kwargs)
            finally:
                timings["dispatch_ms"] = round((time_mod.perf_counter() - t0) * 1000.0, 2)

        orig_preload = daily._preload_auction_exchange_controls

        def _timed_preload(*args: Any, **kwargs: Any):
            t0 = time_mod.perf_counter()
            timings["preload_requested_symbols"] = len(args[1]) if len(args) > 1 else 0
            try:
                return orig_preload(*args, **kwargs)
            finally:
                timings["preload_wall_ms"] = round((time_mod.perf_counter() - t0) * 1000.0, 2)

        args = daily.parse_args(
            [
                "auction",
                "--variant",
                variant,
                "--account",
                account_id,
                "--capital",
                str(capital),
                "--raw-data-dir",
                str(raw_data_dir),
                "--cache-dir",
                str(cache_dir),
                "--max-buy-date",
                "none",
                "--enable-orders",
            ]
        )
        args.state_dir = state_dir
        args.ledger = ledger_path

        t_total_start = time_mod.perf_counter()
        with (
            _patched_replay_clock(daily, clock),
            patch.object(daily, "_dump", lambda *_a, **_k: None),
            patch.object(daily, "_auction_dispatch", _timed_dispatch),
            patch.object(daily, "_preload_auction_exchange_controls", _timed_preload),
        ):
            exit_code, outcome = daily._run_auction(
                args, target_day, run_dir, active_ledger, active_broker, service, engine, signal_day
            )
        total_wall_ms = round((time_mod.perf_counter() - t_total_start) * 1000.0, 2)

        orders = [
            dict(r)
            for r in active_ledger.orders(account_id, strategy_id)
            if r["trade_date"] == target_day and r["side"] == "buy"
        ]
        filled_orders = [r for r in orders if r["status"] == "filled"]
        lots_path = state_dir / "lots.json"
        lots = json.loads(lots_path.read_text(encoding="utf-8")) if lots_path.is_file() else []
        account_json_path = run_dir / "account.json"
        account_summary = json.loads(account_json_path.read_text(encoding="utf-8")) if account_json_path.is_file() else {}

        est_preload_s = round(api.instrument_detail_calls * ESTIMATED_INSTRUMENT_RPC_SECONDS, 2)
        dispatch_ms = float(timings.get("dispatch_ms", 0.0))
        report = {
            "variant": variant,
            "strategy_id": strategy_id,
            "trade_date": target_day,
            "signal_date": signal_day,
            "csv_path": str(feed.csv_path),
            "exit_code": exit_code,
            "outcome": outcome,
            "passed": bool(
                exit_code == 0
                and account_summary.get("reconciliation_ok") is True
                and int(account_summary.get("unresolved_count", -1)) == 0
                and dispatch_ms < AUCTION_CRITICAL_BUDGET_MS
            ),
            "rpc_stats": {
                "calendar_calls": api.calendar_calls,
                "instrument_detail_calls": api.instrument_detail_calls,
                "full_tick_fallback_calls": api.full_tick_calls,
                "subscribe_calls": api.subscribe_calls,
                "preload_requested_symbols": int(timings.get("preload_requested_symbols", 0)),
                "estimated_live_preload_s": est_preload_s,
            },
            "stream_stats": {
                "pushed_batches": api.pushed_batches,
                "pushed_ticks": api.pushed_ticks,
                "stream_push_ms": round(api.stream_push_seconds * 1000.0, 2),
                "clock_skew_calls": active_broker.clock_skew_calls,
            },
            "timings": {
                "preload_wall_ms": float(timings.get("preload_wall_ms", 0.0)),
                "dispatch_ms": dispatch_ms,
                "total_wall_ms": total_wall_ms,
            },
            "execution": {
                "planned_orders": len(orders),
                "filled_orders": len(filled_orders),
                "filled_notional": round(sum(float(r["notional"]) for r in filled_orders), 2),
                "total_fee": round(sum(float(r["fee"]) for r in filled_orders), 2),
                "lots_count": len(lots),
                "reconciliation_ok": account_summary.get("reconciliation_ok"),
                "unresolved_count": account_summary.get("unresolved_count"),
                "orders": [
                    {
                        "client_id": r["client_id"],
                        "symbol": r["symbol"],
                        "quantity": r["quantity"],
                        "limit_price": r["limit_price"],
                        "status": r["status"],
                        "filled": r["filled"],
                        "fill_price": round(float(r["notional"]) / float(r["filled"]), 4) if r["filled"] else 0.0,
                        "notional": round(float(r["notional"]), 2),
                        "fee": round(float(r["fee"]), 2),
                    }
                    for r in orders
                ],
            },
            "sandbox_dir": None if owns_sandbox else str(state_dir),
        }
        if owns_ledger:
            active_ledger.close()
        return report
    finally:
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def run_auction_replay(
    *,
    variants: tuple[str, ...] = ("milestone-2", "milestone-1"),
    trade_date: str | None = None,
    csv_path: Path | None = None,
    auction_dir: Path = DEFAULT_AUCTION_OUTPUT_DIR,
    raw_data_dir: Path = DEFAULT_RAW_DATA_DIR,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    capital: float = DEFAULT_SIM_CAPITAL,
    account_id: str = DEFAULT_SIM_ACCOUNT_ID,
    output_dir: Path | None = None,
    simulated_rpc_delay_s: float = 0.0,
) -> dict[str, Any]:
    """运行单策略或同账户双策略（共享账本 + 共享合约元数据缓存）集合竞价仿真回放。"""
    resolved_day, resolved_csv = (
        (pd.Timestamp(trade_date).date().isoformat(), Path(csv_path))
        if (trade_date and csv_path)
        else find_auction_csv(trade_date, auction_dir=auction_dir)
    )
    t_load = time_mod.perf_counter()
    feed = load_auction_replay_feed(resolved_csv, resolved_day)
    feed_load_ms = round((time_mod.perf_counter() - t_load) * 1000.0, 2)

    tmp_ctx = tempfile.TemporaryDirectory(prefix="husky_auction_replay_") if output_dir is None else None
    sandbox_root = Path(tmp_ctx.name) if tmp_ctx is not None else Path(output_dir)  # type: ignore[arg-type]
    sandbox_root.mkdir(parents=True, exist_ok=True)
    shared_ledger = PortfolioLedger(sandbox_root / "portfolios.sqlite")
    # 共享账户模拟柜台：支持验证 M2 + M1 同账户共享资金、共享缓存与独立 ah2/ah 委托隔离
    shared_clock = ReplayClock(feed.trade_date)
    shared_broker = ReplayAuctionBroker(
        account_id,
        feed.open_prices,
        shared_clock,
        initial_cash=max(capital * (len(variants) + 2), 5_000_000.0),
    )

    results: list[dict[str, Any]] = []
    try:
        for variant in variants:
            res = run_single_variant_auction_replay(
                variant=variant,
                raw_data_dir=raw_data_dir,
                cache_dir=cache_dir,
                capital=capital,
                account_id=account_id,
                sandbox_root=sandbox_root,
                ledger=shared_ledger,
                broker=shared_broker,
                feed=feed,
                simulated_rpc_delay_s=simulated_rpc_delay_s,
            )
            results.append(res)
    finally:
        shared_ledger.close()
        if tmp_ctx is not None:
            tmp_ctx.cleanup()

    all_client_ids = [o["client_id"] for r in results for o in r["execution"]["orders"]]
    client_id_unique = len(all_client_ids) == len(set(all_client_ids))
    total_instrument_rpcs = sum(r["rpc_stats"]["instrument_detail_calls"] for r in results)
    overall_passed = bool(results) and all(r["passed"] for r in results) and client_id_unique

    return {
        "trade_date": feed.trade_date,
        "csv_path": str(feed.csv_path),
        "csv_stream_rows": feed.total_rows,
        "csv_symbols": feed.symbol_count,
        "feed_load_ms": feed_load_ms,
        "variants": list(variants),
        "passed": overall_passed,
        "client_id_unique": client_id_unique,
        "total_instrument_detail_rpcs": total_instrument_rpcs,
        "estimated_combined_preload_s": round(total_instrument_rpcs * ESTIMATED_INSTRUMENT_RPC_SECONDS, 2),
        "sandbox_dir": None if output_dir is None else str(sandbox_root),
        "results": results,
    }
