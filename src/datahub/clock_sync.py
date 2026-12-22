"""本机与 QMT(Windows) 侧系统时钟偏差的下单前检测与纠正。

为什么要看这个：bridge 收到委托时用本机 ``_sent_at``（取本机 ``time.time()``）做两件事——
``0 < sent_at <= server_now + 1`` 才算“新鲜的时间戳”，以及算出请求还能剩多少排队预算
（``submitted_at + timeout - now``）。本机时钟比 Windows 快 1s 以上，委托会被以
"check client version and clock" 直接拒收；比 Windows 慢太多，请求刚进队列就过期
（``RequestExpired``）。两种都是“本机没来得及下单”，看起来像柜台问题。

所以委托前先测时差，必要时先校时，仍然不达标就明确拒发——而不是发出一笔注定失败的委托。

测量口径：Windows 侧 ``ping`` 返回的 ``server_time`` 是 ``datetime.now()``，经
``to_jsonable`` 序列化成 ``%Y-%m-%d %H:%M:%S``，既没有时区也没有亚秒。因此
- 它按 ``BIGQMT_SERVER_TZ``（默认 Asia/Shanghai）解释成 epoch；
- 取整误差最多 1s，估计值按 +0.5s 归中，同时保留保守区间（``lower``/``upper``）供日志判断，
  只有保守区间整体越界才算真超差，避免抖动误伤。
"""
from __future__ import annotations

import math
import os
import subprocess
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from src.broker_contracts import OrderDisabled

SERVER_TZ_ENV = "BIGQMT_SERVER_TZ"
TOLERANCE_ENV = "BIGQMT_CLOCK_TOLERANCE"
ENABLE_ENV = "BIGQMT_CLOCK_CHECK"
DEFAULT_SERVER_TZ = "Asia/Shanghai"
DEFAULT_TOLERANCE = 1.0
# ping 的 server_time 只精确到秒，估计值因此有最多 1s 的取整误差。
QUANTIZATION = 1.0
# |偏差| 超过这个量级就不是时钟漂移，而是时区/环境配错，校时不可能修好。
ENVIRONMENT_HINT = 300.0
RESYNC_COMMANDS = (
    ("sudo", "-n", "systemctl", "restart", "systemd-timesyncd"),
    ("sudo", "-n", "chronyc", "makestep"),
)


class ClockSkewError(OrderDisabled):
    """本机与 QMT 侧时差未能在下单前纠正：明确拒发，不留待柜台拒收。"""


@dataclass(frozen=True)
class ClockReading:
    """一次时差测量。``offset`` 为 本机 - QMT 侧（秒），正值表示本机更快。"""

    offset: float
    lower: float
    upper: float
    rtt: float
    server_time: str

    def as_dict(self) -> dict:
        return {"offset_seconds": round(self.offset, 3), "optimistic_seconds": round(self.upper, 3),
                "conservative_seconds": round(self.lower, 3), "round_trip_ms": round(self.rtt * 1000, 1),
                "server_time": self.server_time}


def server_timezone() -> ZoneInfo:
    return ZoneInfo(os.getenv(SERVER_TZ_ENV, "").strip() or DEFAULT_SERVER_TZ)


def tolerance_seconds() -> float:
    raw = os.getenv(TOLERANCE_ENV, "").strip()
    if not raw:
        return DEFAULT_TOLERANCE
    try:
        value = float(raw)
    except ValueError as exc:
        raise ValueError(f"{TOLERANCE_ENV} 不是数字: {raw!r}") from exc
    return value if math.isfinite(value) and value > 0 else DEFAULT_TOLERANCE


def guard_enabled() -> bool:
    return os.getenv(ENABLE_ENV, "1").strip().lower() not in {"0", "false", "no", "off"}


def parse_server_time(ping_result, tz: ZoneInfo | None = None) -> tuple[float, str]:
    """把 ping 应答里的 ``server_time`` 解释成 epoch 秒，返回 (epoch, 原始文本)。"""
    value = ping_result.get("server_time") if isinstance(ping_result, dict) else ping_result
    if value is None:
        raise ValueError("ping 应答缺少 server_time")
    if isinstance(value, datetime):
        moment = value if value.tzinfo is not None else value.replace(tzinfo=tz or server_timezone())
        return moment.timestamp(), value.isoformat(sep=" ")
    if isinstance(value, bool):
        raise ValueError("server_time 不是时间")
    if isinstance(value, (int, float)):
        if not math.isfinite(value):
            raise ValueError("server_time 不是有限数字")
        return float(value) / (1000.0 if abs(value) > 1e11 else 1.0), str(value)
    text = str(value).strip()
    try:
        moment = datetime.fromisoformat(text)
    except ValueError as exc:
        raise ValueError(f"无法解析 server_time: {text!r}") from exc
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=tz or server_timezone())
    return moment.timestamp(), text


def measure_offset(ping, *, samples: int = 3, tz: ZoneInfo | None = None,
                   clock=time.time, monotonic=time.monotonic) -> ClockReading:
    """多测几次、取往返最短的一次，估计 本机 - QMT 侧 的时差。

    ``server_time`` 只有秒精度，真实值落在 [server_time, server_time + 1)，所以
    本机相对它的偏差落在 (mid - server - 1, mid - server]：``lower``/``upper`` 就是这个区间。
    """
    best = None
    last_error = None
    for _ in range(max(1, int(samples))):
        started = monotonic()
        sent = clock()
        result = ping()
        rtt = monotonic() - started
        try:
            server, text = parse_server_time(result, tz)
        except ValueError as exc:
            last_error = exc
            continue
        middle = sent + rtt / 2
        candidate = ClockReading(middle - server - QUANTIZATION / 2, middle - server - QUANTIZATION,
                                 middle - server, rtt, text)
        if best is None or candidate.rtt < best.rtt:
            best = candidate
    if best is None:
        raise ValueError(last_error or "ping 未返回可用的 server_time")
    return best


def describe_skew(reading: ClockReading, tolerance: float, tz: ZoneInfo | None = None) -> str | None:
    """超差返回一句可直接进日志/告警的中文说明，未超差返回 None。"""
    if reading.upper <= tolerance and reading.lower >= -tolerance:
        return None
    direction = "快" if reading.offset > 0 else "慢"
    detail = (f"本机时钟比 QMT(Windows) 侧{direction} {abs(reading.offset):.2f}s"
              f"（允许 {tolerance:.2f}s，往返 {reading.rtt * 1000:.0f}ms，"
              f"QMT 侧 {reading.server_time}）")
    if abs(reading.offset) > ENVIRONMENT_HINT:
        detail += f"；偏差远超时钟漂移量级，请检查 {SERVER_TZ_ENV}（当前 {tz or server_timezone()}）与时区/环境配置"
    return detail


def resync_local_clock(*, run=subprocess.run) -> str:
    """让本机 NTP 立即步进一次时钟；返回执行成功的命令。全部失败时抛 RuntimeError。"""
    errors = []
    for command in RESYNC_COMMANDS:
        try:
            completed = run(list(command), capture_output=True, text=True, timeout=30, check=False)
        except (OSError, subprocess.SubprocessError) as exc:
            errors.append(f"{' '.join(command)}: {exc}")
            continue
        if completed.returncode == 0:
            return " ".join(command)
        errors.append(f"{' '.join(command)}: "
                      f"{(completed.stderr or completed.stdout or '').strip() or completed.returncode}")
    raise RuntimeError("本机校时失败：" + "；".join(errors))


class ClockGuard:
    """委托前的时差闸门：测得超差先校时，复测仍超差就抛 ``ClockSkewError``。

    测不到时差（ping 失败、应答里没有 server_time）不拦单：连通性问题由
    ``QmtTradingProvider.start()``/``health()`` 判定，这里只对“量到的偏差”负责。
    """

    def __init__(self, ping, *, tolerance: float | None = None, tz: ZoneInfo | None = None,
                 resync=None, settle: float = 2.0, ttl: float = 60.0, samples: int = 3,
                 clock=time.time, monotonic=time.monotonic, sleep=time.sleep):
        self.ping = ping
        self.tolerance = tolerance
        self.tz = tz
        self.resync = resync
        self.settle = settle
        self.ttl = ttl
        self.samples = samples
        self.clock = clock
        self.monotonic = monotonic
        self.sleep = sleep
        self.reading: ClockReading | None = None
        self.correction: str | None = None
        self.last_error: str | None = None
        self._checked_at: float | None = None

    def _measure(self) -> ClockReading:
        return measure_offset(self.ping, samples=self.samples, tz=self.tz or server_timezone(),
                              clock=self.clock, monotonic=self.monotonic)

    def check(self, *, force: bool = False, correct: bool = True) -> ClockReading | None:
        tolerance = self.tolerance if self.tolerance is not None else tolerance_seconds()
        now = self.monotonic()
        if not force and self._checked_at is not None and now - self._checked_at < self.ttl:
            return self.reading
        try:
            reading = self._measure()
        except Exception as exc:  # 量不到就不拦；连通性另有判定
            self.last_error = f"时差检测失败：{exc}"
            self.reading = None
            self._checked_at = self.monotonic()
            return None
        self.last_error = None
        problem = describe_skew(reading, tolerance, self.tz)
        if problem is not None and correct:
            if self.resync is None:
                self.reading, self._checked_at = reading, None
                raise ClockSkewError(f"{problem}；未启用校时")
            try:
                self.correction = self.resync()
            except RuntimeError as exc:
                self.correction = None
                self.reading, self._checked_at = reading, None
                raise ClockSkewError(f"{problem}；{exc}") from exc
            if self.settle:
                self.sleep(self.settle)
            reading = self._measure()  # 校时后复测，必要时允许由改正后的读数放行
            problem = describe_skew(reading, tolerance, self.tz)
        if problem is not None:
            self.reading, self._checked_at = reading, None
            raise ClockSkewError(f"{problem}；已执行校时（{self.correction or '未执行'}）后仍超差，拒发本次委托")
        self.reading, self._checked_at = reading, self.monotonic()
        return reading
