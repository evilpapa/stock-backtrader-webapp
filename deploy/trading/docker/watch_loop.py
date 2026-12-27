"""Run the redacted-summary watcher without importing the trading service."""
from contextlib import redirect_stdout
import io
import json
from pathlib import Path
import time

from scripts import trading_watch


if __name__ == "__main__":
    while True:
        with redirect_stdout(io.StringIO()) as output:
            code = trading_watch.main([
                "--summary", "/public/sim.json", "--environment", "sim",
                "--account-alias", "paper-main", "--state", "/watch/state.json",
                "--notifier", "/app/deploy/trading/docker/record_alert.py", "--max-age-seconds", "30",
            ])
        if code:
            raise SystemExit(code)
        if json.loads(output.getvalue())["delivered"]:
            print(output.getvalue().strip(), flush=True)
        Path("/tmp/heartbeat").touch()
        time.sleep(5)
