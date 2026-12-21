from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime
import logging
from pathlib import Path
from typing import Iterator
from zoneinfo import ZoneInfo

from loguru import logger

SHANGHAI = ZoneInfo("Asia/Shanghai")

# 按天轮转日志并保留最近 7 天，供 Streamlit 和回测流程统一记录。
logger.add(
    Path.cwd() / "logs" / "{time:YYYY-MM-DD}.log",
    rotation="00:00",
    retention="7 days",
    level="INFO",
    encoding="utf-8",
    delay=True,
)


class _ServiceFormatter(logging.Formatter):
    def __init__(self, service_name: str, stage: str) -> None:
        super().__init__()
        self._prefix = f"{service_name}[{stage}]"
        self._service_logger_name = f"service.{service_name}"

    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        dt = datetime.fromtimestamp(record.created, tz=SHANGHAI)
        if datefmt:
            return dt.strftime(datefmt)
        return f"{dt.strftime('%Y-%m-%d %H:%M:%S')}.{int(record.msecs):03d}"

    def format(self, record: logging.LogRecord) -> str:
        timestamp = self.formatTime(record)
        message = record.getMessage()
        if record.exc_info and not record.exc_text:
            record.exc_text = self.formatException(record.exc_info)
        if record.exc_text:
            message = f"{message}\n{record.exc_text}"
        if record.stack_info:
            message = f"{message}\n{self.formatStack(record.stack_info)}"
        if record.name == self._service_logger_name:
            return f"{timestamp} | {record.levelname:<8} | {self._prefix} | {message}"
        return f"{timestamp} | {record.levelname:<8} | {self._prefix} | {record.name} | {message}"


class _ServiceOrWarningFilter(logging.Filter):
    def __init__(self, service_logger_name: str) -> None:
        super().__init__()
        self._service_logger_name = service_logger_name

    def filter(self, record: logging.LogRecord) -> bool:
        return record.name == self._service_logger_name or record.levelno >= logging.WARNING


def get_service_logger(service_name: str) -> logging.Logger:
    """获取独立策略服务日志器（未开启文件会话时静默且不向上传播）。"""
    service_logger = logging.getLogger(f"service.{service_name}")
    service_logger.setLevel(logging.INFO)
    service_logger.propagate = False
    if not service_logger.handlers:
        service_logger.addHandler(logging.NullHandler())
    return service_logger


@contextmanager
def service_log_session(
    log_dir: Path | str | None,
    service_name: str,
    stage: str,
    *,
    now: datetime | None = None,
) -> Iterator[logging.Logger]:
    """为定时/模拟盘服务阶段挂载按北京日期归档的文件日志并捕获根日志警告与错误。"""
    service_logger = get_service_logger(service_name)
    if log_dir is None:
        yield service_logger
        return

    target_dir = Path(log_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    current = now.astimezone(SHANGHAI) if now is not None else datetime.now(SHANGHAI)
    log_path = target_dir / f"{current.strftime('%Y-%m-%d')}.log"

    handler = logging.FileHandler(log_path, mode="a", encoding="utf-8")
    handler.setLevel(logging.INFO)
    handler.setFormatter(_ServiceFormatter(service_name, stage))
    handler.addFilter(_ServiceOrWarningFilter(service_logger.name))

    root_logger = logging.getLogger()
    service_logger.addHandler(handler)
    root_logger.addHandler(handler)
    try:
        yield service_logger
    finally:
        service_logger.removeHandler(handler)
        root_logger.removeHandler(handler)
        handler.close()
