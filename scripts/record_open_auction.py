"""每日 09:14–09:26 全市场集合竞价全推录制并原子落盘为标准 CSV。

复用 ``WholeQuoteAuctionStream``（与 Attack Husky 共享同一套 QMT 全推订阅组合），
落盘路径为 ``/data3/stock_data/stk_open_auction/YYYYMM/YYYYMMDD.csv``，
落盘后通过 ``AuctionTickRepository`` 回读校验。
"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime
from datetime import time as clock
import logging
import os
from pathlib import Path
import time
from typing import Any

from scripts.attack_husky_daily import _exclusive_lock
from src.datahub.auction_tick_repository import DEFAULT_AUCTION_DIR, AuctionTickRepository
from src.datahub.bootstrap import create_service
from src.datahub.models import DataKind, DataRequest
from src.utils import attack_husky_live as live
from src.utils.auction_whole_quote import (
    DEFAULT_WHOLE_MARKETS,
    SHANGHAI,
    WholeQuoteAuctionStream,
    write_auction_csv,
)
from src.utils.logs import service_log_session

DEFAULT_LOG_DIR = Path(__file__).resolve().parents[1] / "logs" / "market_data"
DEFAULT_LOCK_PATH = Path("data/trading/.market_data_open_auction.lock")
_LOGGER = logging.getLogger(__name__)


def now() -> datetime:
    return datetime.now(SHANGHAI)


def _parse_clock(text: str) -> clock:
    parts = [int(p) for p in text.strip().split(":")]
    if len(parts) == 2:
        return clock(parts[0], parts[1])
    if len(parts) == 3:
        return clock(parts[0], parts[1], parts[2])
    raise ValueError(f"无效时间格式: {text!r}（需要 HH:MM 或 HH:MM:SS）")


def is_open_trade_day(service: Any, day: str) -> bool:
    tag = day.replace("-", "")[:8]
    cal = service.get_trade_calendar(
        DataRequest(start=tag, end=tag, exchange="SH"),
        use_cache=False,
    )
    if cal is None or cal.empty:
        return False
    dates = set(cal.loc[cal["is_open"].eq(1), "trade_date"].astype(str).str.replace("-", "").str[:8])
    return tag in dates


def _existing_archive_valid(output_dir: Path, day: str) -> bool:
    tag = day.replace("-", "")[:8]
    repo = AuctionTickRepository(root=output_dir, storage="csv")
    if not repo.csv_path(tag).is_file():
        return False
    try:
        result = repo.query(
            DataKind.TICK,
            DataRequest(symbols=(), start=tag, end=tag, frequency="tick", adjust="none"),
        )
    except Exception:
        return False
    if result is None or result.data.empty:
        return False
    md_time = result.data["md_time"]
    has_cutoff = bool(md_time.between(92442000, 92457000).any())
    has_open = bool(((md_time >= 92500000) & (result.data["open"] > 0)).any())
    return has_cutoff or has_open


def record_open_auction(
    service: Any,
    day: str,
    *,
    output_dir: Path = DEFAULT_AUCTION_DIR,
    supplement_time: clock = clock(9, 25, 20),
    end_time: clock = clock(9, 26, 0),
    skip_calendar_check: bool = False,
    overwrite: bool = False,
    poll_interval: float = 0.2,
) -> dict[str, Any]:
    if not skip_calendar_check and not is_open_trade_day(service, day):
        return {"status": "closed", "outcome": "非交易日"}
    if not overwrite and _existing_archive_valid(output_dir, day):
        tag = day.replace("-", "")[:8]
        return {
            "status": "skipped",
            "path": str(AuctionTickRepository(root=output_dir, storage="csv").csv_path(tag)),
            "outcome": "已有有效竞价归档，跳过",
        }
    supplemented = False
    supplement_error: Exception | None = None
    with WholeQuoteAuctionStream(
        service,
        target_date=day,
        markets=DEFAULT_WHOLE_MARKETS,
        min_md_time=91500000,
        max_md_time=92605000,
    ) as stream:
        while now().time() < end_time:
            if not supplemented and now().time() >= supplement_time:
                try:
                    stream.supplement_snapshot(types=("stock",), timeout_seconds=30.0)
                    supplement_error = None
                except Exception as exc:  # noqa: BLE001 - 记日志并在结束前再次兜底校验覆盖度
                    supplement_error = exc
                    _LOGGER.warning("09:25 竞价兜底快照拉取失败 | trade_date=%s error=%s", day, exc)
                supplemented = True
            time.sleep(poll_interval)
        if not supplemented or supplement_error is not None:
            try:
                stream.supplement_snapshot(types=("stock",), timeout_seconds=30.0)
                supplement_error = None
            except Exception as exc:  # noqa: BLE001
                supplement_error = exc
                _LOGGER.warning("结束前竞价兜底快照拉取失败 | trade_date=%s error=%s", day, exc)
        frame = stream.collector.to_dataframe(min_md_time=91500000, max_md_time=92605000)
        stats = stream.collector.stats
    has_cutoff = bool(not frame.empty and frame["md_time"].between(92442000, 92457000).any())
    has_open = bool(not frame.empty and ((frame["md_time"] >= 92500000) & (frame["open"] > 0)).any())
    if not (has_cutoff or has_open):
        detail = f"（兜底快照错误: {supplement_error}）" if supplement_error is not None else ""
        raise ValueError(f"{day} 集合竞价采集不完整：缺少 09:24:42–09:24:57 关键窗口与 09:25 开盘终值，拒绝发布{detail}")
    if supplement_error is not None and not has_open:
        raise ValueError(f"{day} 集合竞价缺少 09:25 开盘终值且兜底快照失败: {supplement_error}")
    tag = day.replace("-", "")[:8]
    output_path = AuctionTickRepository(root=output_dir, storage="csv").csv_path(tag)
    summary = write_auction_csv(frame, output_path, day)
    return {
        "status": "published",
        **summary,
        **stats,
        "outcome": f"集合竞价已落盘 {summary['symbols']} 只 / {summary['rows']} 行（开盘终值 {summary['symbols_open']} 只）",
    }


def _resolve_log_dir() -> Path:
    env_dir = os.environ.get("SERVICE_LOG_DIR", "").strip()
    return Path(env_dir) if env_dir else DEFAULT_LOG_DIR


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default="", help="交易日期 YYYY-MM-DD（默认今日北京时间）")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_AUCTION_DIR)
    parser.add_argument("--config", type=Path, default=live.DEFAULT_TRADING_CONFIG)
    parser.add_argument("--supplement-time", default="09:25:20", help="09:25 后兜底快照时间")
    parser.add_argument("--end-time", default="09:26:00", help="自动停止录制并落盘时间")
    parser.add_argument("--skip-calendar-check", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)

    day = args.date.strip() or now().date().isoformat()
    supplement_time = _parse_clock(args.supplement_time)
    end_time = _parse_clock(args.end_time)
    started = time.monotonic()

    with service_log_session(_resolve_log_dir(), "market_data", "open_auction") as log:
        log.info(
            "启动集合竞价全推录制 | trade_date=%s pid=%d output_dir=%s end_time=%s",
            day,
            os.getpid(),
            args.output_dir,
            end_time,
        )
        try:
            with (
                _exclusive_lock(DEFAULT_LOCK_PATH, wait_seconds=10),
                closing(create_service(config_path=args.config)) as service,
            ):
                result = record_open_auction(
                    service,
                    day,
                    output_dir=args.output_dir,
                    supplement_time=supplement_time,
                    end_time=end_time,
                    skip_calendar_check=args.skip_calendar_check,
                    overwrite=args.overwrite,
                )
        except Exception:
            log.exception("集合竞价全推录制异常 | trade_date=%s elapsed=%.2fs", day, time.monotonic() - started)
            raise
        elapsed = time.monotonic() - started
        outcome = result.get("outcome", result.get("status", "ok"))
        print(day, "open_auction", outcome, flush=True)
        log.info(
            "集合竞价全推录制结束 | trade_date=%s status=%s outcome=%s elapsed=%.2fs",
            day,
            result.get("status"),
            outcome,
            elapsed,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
