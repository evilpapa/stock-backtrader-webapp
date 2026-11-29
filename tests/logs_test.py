import subprocess
import sys
from pathlib import Path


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
