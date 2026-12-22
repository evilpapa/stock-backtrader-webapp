import os
import unittest
from datetime import datetime
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from src.broker_contracts import OrderDisabled, OrderRequest
from src.datahub.clock_sync import (ClockGuard, ClockSkewError, describe_skew, measure_offset,
                                    parse_server_time, resync_local_clock)
from src.datahub.providers.qmt_trading import QmtTradingProvider

TZ = ZoneInfo("Asia/Shanghai")
# bridge 的 to_jsonable 把 server_time 格式化成 %Y-%m-%d %H:%M:%S：没有时区，也没有亚秒。
SERVER = "2026-12-11 09:31:00"
SERVER_EPOCH = datetime(2026, 12, 11, 9, 31, 0, tzinfo=TZ).timestamp()
SYMBOL = "600000.SH"


class LocalClock:
    """可步进的本机时钟：``ahead`` 是本机相对 QMT 侧的领先秒数。"""

    def __init__(self, ahead=0.0):
        self.ahead = ahead
        self.ticks = 0.0

    def wall(self):
        return SERVER_EPOCH + self.ahead

    def monotonic(self):
        self.ticks += 0.01
        return self.ticks


def ping_api(server_time=SERVER, counter=None):
    def call(*args, **kwargs):
        if counter is not None:
            counter.append(args)
        return {"pong": True, "server_time": server_time}
    return call


def measure(ahead, samples=3):
    clock = LocalClock(ahead)
    reading = measure_offset(ping_api(), samples=samples, tz=TZ,
                             clock=clock.wall, monotonic=clock.monotonic)
    return reading


class ClockMeasurementTest(unittest.TestCase):
    def test_server_time_is_read_in_the_windows_timezone(self):
        self.assertEqual(parse_server_time({"server_time": SERVER}, TZ)[0], SERVER_EPOCH)
        self.assertEqual(parse_server_time({"server_time": datetime(2026, 12, 11, 9, 31, 0, tzinfo=TZ)}, TZ)[0],
                         SERVER_EPOCH)
        self.assertEqual(parse_server_time({"server_time": int(SERVER_EPOCH * 1000)}, TZ)[0], SERVER_EPOCH)

    def test_missing_or_broken_server_time_is_an_error_not_a_zero(self):
        for response in ({"pong": True}, {"server_time": "not a time"}, {"server_time": True}):
            with self.assertRaises(ValueError):
                parse_server_time(response, TZ)

    def test_midpoint_estimate_of_local_ahead_and_behind(self):
        # server_time 只有秒精度：估计值是保守区间的中点，区间宽度正好 1s。
        ahead = measure(3.4)
        self.assertAlmostEqual(ahead.lower, 2.4, delta=0.02)
        self.assertAlmostEqual(ahead.upper, 3.4, delta=0.02)
        self.assertAlmostEqual(ahead.offset, 2.9, delta=0.02)
        self.assertIn("快", describe_skew(ahead, 1.0, TZ))
        self.assertIn("慢", describe_skew(measure(-3.4), 1.0, TZ))

    def test_truncated_server_time_keeps_sub_second_skew_below_the_threshold(self):
        # 0.9s 的偏差在校验阈值内，不能因为 server_time 被截断到秒就误报。
        self.assertIsNone(describe_skew(measure(0.9), 1.0, TZ))
        self.assertIsNotNone(describe_skew(measure(1.5), 1.0, TZ))

    def test_hour_scale_offset_points_at_the_timezone_setting(self):
        self.assertIn("BIGQMT_SERVER_TZ", describe_skew(measure(8 * 3600), 1.0, TZ))

    def test_unmeasurable_ping_is_not_reported_as_aligned(self):
        def broken():
            raise RuntimeError("VK rpc 超时")
        with self.assertRaises(RuntimeError):
            measure_offset(broken, tz=TZ)


class ClockGuardTest(unittest.TestCase):
    def build(self, ahead, *, fix=None, correction="sudo -n systemctl restart systemd-timesyncd",
              counter=None, settle=0.0):
        clock = LocalClock(ahead)
        sleeps = []

        def resync():
            if fix is not None:
                fix(clock)
            return correction

        guard = ClockGuard(ping_api(counter=counter), tolerance=1.0, tz=TZ, resync=resync, settle=settle,
                           clock=clock.wall, monotonic=clock.monotonic, sleep=sleeps.append)
        return guard, clock, sleeps

    def test_corrects_the_local_clock_and_rechecks(self):
        guard, clock, sleeps = self.build(5.0, fix=lambda c: setattr(c, "ahead", 0.0), settle=2.0)
        reading = guard.check()
        self.assertEqual(sleeps, [2.0])
        self.assertEqual(guard.correction, "sudo -n systemctl restart systemd-timesyncd")
        self.assertAlmostEqual(reading.offset, -0.5, delta=0.02)

    def test_refuses_when_the_correction_did_not_help(self):
        guard, _, _ = self.build(5.0)
        with self.assertRaises(ClockSkewError) as raised:
            guard.check()
        self.assertIn("拒发", str(raised.exception))
        self.assertIsInstance(raised.exception, OrderDisabled)

    def test_refuses_when_no_correction_is_available(self):
        clock = LocalClock(5.0)
        guard = ClockGuard(ping_api(), tolerance=1.0, tz=TZ, resync=None,
                           clock=clock.wall, monotonic=clock.monotonic, sleep=lambda _: None)
        with self.assertRaisesRegex(ClockSkewError, "未启用校时"):
            guard.check()

    def test_failed_correction_command_refuses_with_its_reason(self):
        def resync():
            raise RuntimeError("本机校时失败：sudo: a password is required")
        clock = LocalClock(5.0)
        guard = ClockGuard(ping_api(), tolerance=1.0, tz=TZ, resync=resync,
                           clock=clock.wall, monotonic=clock.monotonic, sleep=lambda _: None)
        with self.assertRaisesRegex(ClockSkewError, "password is required"):
            guard.check()

    def test_broken_ping_does_not_block_dispatch(self):
        def broken():
            raise RuntimeError("VK rpc 超时")
        clock = LocalClock(0.0)
        guard = ClockGuard(broken, tolerance=1.0, tz=TZ, clock=clock.wall, monotonic=clock.monotonic)
        self.assertIsNone(guard.check())
        self.assertIn("时差检测失败", guard.last_error)

    def test_repeated_orders_do_not_ping_on_every_dispatch(self):
        calls = []
        guard, _, _ = self.build(0.0, counter=calls)
        guard.check()
        guard.check(correct=False)
        self.assertEqual(len(calls), 3)  # 一次测量 3 个采样，第二次走缓存
        guard.check(force=True, correct=False)
        self.assertEqual(len(calls), 6)


class ResyncCommandTest(unittest.TestCase):
    def test_falls_back_to_chronyc_and_reports_when_nothing_works(self):
        seen = []

        def run(command, **kwargs):
            seen.append(command)
            return SimpleNamespace(returncode=0 if command[:3] == ["sudo", "-n", "chronyc"] else 1,
                                   stdout="", stderr="Unit systemd-timesyncd.service not found.")

        self.assertEqual(resync_local_clock(run=run), "sudo -n chronyc makestep")
        self.assertEqual(len(seen), 2)

        def always_fail(command, **kwargs):
            return SimpleNamespace(returncode=1, stdout="", stderr="no")

        with self.assertRaisesRegex(RuntimeError, "本机校时失败"):
            resync_local_clock(run=always_fail)


class PingTrader:
    def __init__(self, server_time=SERVER):
        self.client = SimpleNamespace(account_id="test", call=ping_api(server_time))
        self.calls = []

    def order_stock_result(self, *args):
        self.calls.append(args)
        return {"order_sys_id": "0000123"}

    def cancel_order_stock_sysid(self, *args):
        self.calls.append(args)
        return 0


class DispatchClockGateTest(unittest.TestCase):
    order = OrderRequest("abc", "test", "alpha", "b", SYMBOL, "buy", 100, 10., "2026-12-11")

    def build(self, ahead, *, correction=None):
        trader = PingTrader()
        clock = LocalClock(ahead)

        def resync():
            if correction is not None:
                correction(clock)
            return "sudo -n systemctl restart systemd-timesyncd"

        guard = ClockGuard(lambda: trader.client.call("ping"), tolerance=1.0, tz=TZ, resync=resync, settle=0.0,
                           clock=clock.wall, monotonic=clock.monotonic, sleep=lambda _: None)
        return QmtTradingProvider("test", trader=trader, enable_orders=True, time_guard=guard), trader

    def test_uncorrectable_skew_refuses_before_dispatch(self):
        provider, trader = self.build(5.0)
        with self.assertRaises(ClockSkewError):
            provider.submit(self.order)
        self.assertEqual(trader.calls, [])

    def test_failed_warmup_skew_is_not_cached_for_subsequent_submit(self):
        provider, trader = self.build(5.0)
        with self.assertRaises(ClockSkewError):
            provider.clock_skew(force=True, correct=True)
        # 17s 后仍在 60s TTL 内，但失败结果绝不能被缓存放行
        with self.assertRaises(ClockSkewError):
            provider.submit(self.order)
        self.assertEqual(trader.calls, [])

    def test_corrected_skew_lets_the_order_through(self):
        provider, trader = self.build(5.0, correction=lambda c: setattr(c, "ahead", 0.0))
        self.assertEqual(provider.submit(self.order), "0000123")
        self.assertEqual(len(trader.calls), 1)

    def test_cancel_is_gated_the_same_way(self):
        provider, trader = self.build(5.0)
        with self.assertRaises(ClockSkewError):
            provider.cancel(self.order, "0000123")
        self.assertEqual(trader.calls, [])

    def test_environment_switch_can_disable_the_gate(self):
        provider, trader = self.build(5.0)
        previous = os.environ.get("BIGQMT_CLOCK_CHECK")
        os.environ["BIGQMT_CLOCK_CHECK"] = "0"
        try:
            self.assertEqual(provider.submit(self.order), "0000123")
        finally:
            if previous is None:
                os.environ.pop("BIGQMT_CLOCK_CHECK")
            else:
                os.environ["BIGQMT_CLOCK_CHECK"] = previous
        self.assertEqual(len(trader.calls), 1)

    def test_adapter_without_a_pingable_bridge_still_dispatches(self):
        trader = PingTrader()
        trader.client.call = lambda *args, **kwargs: {"ok": True}  # 像单测里的假 adapter
        provider = QmtTradingProvider("test", trader=trader, enable_orders=True)
        self.assertEqual(provider.submit(self.order), "0000123")
        self.assertIn("时差检测失败", provider.time_guard.last_error)


if __name__ == "__main__":
    unittest.main()
