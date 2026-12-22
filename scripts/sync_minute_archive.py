"""盘后 15:40 1 分钟 K 线批量下载、qmt-parser 本地解析、校验补数与 Parquet 落盘入口。"""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date, datetime
import os
from pathlib import Path
import time
from typing import Any

from scripts.attack_husky_daily import _exclusive_lock
from src.datahub.bootstrap import create_service
from src.datahub.models import DataRequest
from src.utils.logs import service_log_session
from src.utils.qmt_minute_archive import (
    DEFAULT_MINUTE_OUTPUT_DIR,
    DEFAULT_QMT_ARCHIVE_CONFIG,
    DEFAULT_QMT_DATADIR,
    SHANGHAI,
    sync_minute_archive_day,
)

DEFAULT_LOG_DIR = Path(__file__).resolve().parents[1] / "logs" / "market_data"
DEFAULT_LOCK_PATH = Path("data/trading/.market_data_minute_archive.lock")


def now() -> datetime:
    return datetime.now(SHANGHAI)


def is_open_trade_day(service: Any, day: date) -> bool:
    tag = day.strftime("%Y%m%d")
    cal = service.get_trade_calendar(
        DataRequest(start=tag, end=tag, exchange="SH"),
        use_cache=False,
    )
    if cal is None or cal.empty:
        return False
    dates = set(cal.loc[cal["is_open"].eq(1), "trade_date"].astype(str).str.replace("-", "").str[:8])
    return tag in dates


def _resolve_log_dir() -> Path:
    env_dir = os.environ.get("SERVICE_LOG_DIR", "").strip()
    return Path(env_dir) if env_dir else DEFAULT_LOG_DIR


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", default="", help="交易日期 YYYY-MM-DD（默认今日北京时间）")
    parser.add_argument("--datadir", type=Path, default=DEFAULT_QMT_DATADIR, help="本地 QMT datadir 根目录")
    parser.add_argument("--output-dir", type=Path, default=DEFAULT_MINUTE_OUTPUT_DIR, help="1m Parquet 根目录")
    parser.add_argument("--config", type=Path, default=DEFAULT_QMT_ARCHIVE_CONFIG, help="DataHub 配置文件")
    parser.add_argument("--chunk-size", type=int, default=50, help="批量下载单批股票数")
    parser.add_argument("--repair-rounds", type=int, default=2, help="缺失标的自动补下载轮次")
    parser.add_argument("--skip-calendar-check", action="store_true")
    parser.add_argument("--overwrite", action="store_true")
    args = parser.parse_args(argv)

    # 盘后归档直接用 qmt-parser 读服务端 datadir，关闭 bigqmt-adapter 客户端本地缓存
    # 以跳过 download_history_data2 的重复全量 RPC 拉取与缓存写盘，避免阻塞 RPC 队列。
    os.environ.setdefault("BIGQMT_LOCAL_CACHE_ENABLED", "0")

    target_day = date.fromisoformat(args.date.strip()) if args.date.strip() else now().date()
    started = time.monotonic()

    with service_log_session(_resolve_log_dir(), "market_data", "minute_archive") as log:
        log.info(
            "启动盘后 1m 归档 | trade_date=%s pid=%d datadir=%s output_dir=%s",
            target_day,
            os.getpid(),
            args.datadir,
            args.output_dir,
        )
        try:
            with (
                _exclusive_lock(DEFAULT_LOCK_PATH, wait_seconds=30),
                closing(create_service(config_path=args.config)) as service,
            ):
                if not args.skip_calendar_check and not is_open_trade_day(service, target_day):
                    outcome = "非交易日"
                    print(target_day.isoformat(), "minute_archive", outcome, flush=True)
                    log.info("盘后 1m 归档结束 | trade_date=%s outcome=%s", target_day, outcome)
                    return 0
                result = sync_minute_archive_day(
                    service,
                    target_day,
                    datadir=args.datadir,
                    output_dir=args.output_dir,
                    download_chunk_size=args.chunk_size,
                    max_repair_rounds=args.repair_rounds,
                    overwrite=args.overwrite,
                    log=log,
                )
        except Exception:
            log.exception("盘后 1m 归档异常 | trade_date=%s elapsed=%.2fs", target_day, time.monotonic() - started)
            raise
        elapsed = time.monotonic() - started
        if result["status"] == "skipped":
            outcome = result["reason"]
        else:
            outcome = (
                f"1m 已落盘 活跃 {result['active_symbols']} 只 / {result['rows']} 行"
                f"（零成交 {result['inactive_symbols']} 只，dat补数 {result['repaired_via_dat']}，"
                f"rpc补数 {result['repaired_via_rpc']}）"
            )
        print(target_day.isoformat(), "minute_archive", outcome, flush=True)
        log.info(
            "盘后 1m 归档结束 | trade_date=%s status=%s outcome=%s elapsed=%.2fs",
            target_day,
            result.get("status"),
            outcome,
            elapsed,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
