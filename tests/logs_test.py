from datetime import datetime, timezone
import logging
import subprocess
import sys
from pathlib import Path

from src.utils.logs import service_log_session


def test_file_sink_starts_on_first_retained_message(tmp_path):
    repo = Path(__file__).resolve().parents[1]
    script = """
from pathlib import Path
import os
import sys

sys.path.insert(0, sys.argv[1])
from src.utils import run_backtrader
from src.utils.logs import logger

root = Path.cwd()
assert not (root / "logs").exists()
logger.debug("below disk log threshold")
assert not (root / "logs").exists()

other = root / "other"
other.mkdir()
os.chdir(other)
logger.info("first retained message")
logs = list((root / "logs").glob("????-??-??.log"))
assert len(logs) == 1
text = logs[0].read_text(encoding="utf-8")
assert text.count("first retained message") == 1
assert "below disk log threshold" not in text
assert not (other / "logs").exists()
"""
    subprocess.run([sys.executable, "-c", script, str(repo)], cwd=tmp_path, check=True)


def test_service_log_session_writes_shanghai_daily_file_and_cleans_up_handlers(tmp_path):
    log_dir = tmp_path / "logs" / "small_cap"
    utc_late = datetime(2026, 12, 20, 16, 30, tzinfo=timezone.utc)  # 2026-12-21 00:30+08:00
    root_logger = logging.getLogger()
    before_root = len(root_logger.handlers)

    with service_log_session(log_dir, "small_cap", "prepare", now=utc_late) as log:
        log.info("stage started")
        logging.getLogger("noisy.router").info("should be ignored")
        logging.getLogger("src.datahub.realtime").warning("realtime reconnect warning")
        try:
            raise RuntimeError("boom")
        except RuntimeError:
            log.exception("stage failed")

    assert len(root_logger.handlers) == before_root
    log_file = log_dir / "2026-12-21.log"
    assert log_file.is_file()
    content = log_file.read_text(encoding="utf-8")
    assert "| INFO     | small_cap[prepare] | stage started" in content
    assert "should be ignored" not in content
    assert "| WARNING  | small_cap[prepare] | src.datahub.realtime | realtime reconnect warning" in content
    assert "| ERROR    | small_cap[prepare] | stage failed" in content
    assert "RuntimeError: boom" in content

    # After exiting the context, subsequent logs must not append to the closed file.
    logging.getLogger("service.small_cap").info("after close")
    assert "after close" not in log_file.read_text(encoding="utf-8")
