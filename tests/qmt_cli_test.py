import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from time import time

import pytest


REPO = Path(__file__).resolve().parents[1]
QMT_CLI = Path("src/datahub/providers/qmt_cli.py")


def write_file(path: Path, contents: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(contents, encoding="utf-8")


def copy_cli(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REPO / source, destination)


def run_cli(work_dir: Path, entry: Path, *args: str, **environment: str) -> subprocess.CompletedProcess[str]:
    env = {key: value for key, value in os.environ.items() if not key.startswith(("BIGQMT_", "PYTHON"))}
    env.update(environment, PYTHONIOENCODING="utf-8")
    return subprocess.run(
        [sys.executable, "-S", str(entry), *args],
        cwd=work_dir,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=10,
        check=False,
    )


@pytest.mark.parametrize("layout", ["root", "script", "standalone"])
def test_qmt_cli_preserves_help_and_client_discovery(tmp_path: Path, layout: str):
    checkout = tmp_path / "checkout"
    root_cli = checkout / "qmt.py"
    cli = checkout / QMT_CLI
    copy_cli(Path("qmt.py"), root_cli)
    copy_cli(QMT_CLI, cli)
    if layout == "standalone":
        entry = tmp_path / "standalone" / "qmt.py"
        copy_cli(QMT_CLI, entry)
        client_source = tmp_path / "installed-client"
        env = {"PYTHONPATH": str(client_source)}
    else:
        entry = root_cli if layout == "root" else cli
        client_source = checkout / "src"
        env = {}

    help_result = run_cli(tmp_path, entry, "--help")
    assert help_result.returncode == 0, help_result.stderr
    assert help_result.stdout.startswith("usage: qmt.py")
    assert "snapshot" in help_result.stdout

    package = client_source / "bigqmt_signal_trader"
    write_file(package / "__init__.py", "")
    write_file(
        package / "xtquant_compat.py",
        "from types import SimpleNamespace\n"
        "from bigqmt_signal_trader_local_config import TRANSPORT\n"
        "def configure(): pass\n"
        "def StockAccount(account_id, account_type): return account_id\n"
        "def call(method, params): return {'method': method, 'transport': TRANSPORT}\n"
        "xt_trader = SimpleNamespace(client=SimpleNamespace(account_id='fake-account', call=call))\n"
        "xtdata = None\n",
    )
    config_dir = tmp_path / "deployment" / "python"
    write_file(config_dir / "bigqmt_signal_trader_local_config.py", "TRANSPORT = 'fake-config'\n")
    write_file(
        config_dir / "bigqmt_signal_trader" / "__init__.py",
        "raise RuntimeError('deployment SDK must not shadow the selected SDK')\n",
    )
    env["BIGQMT_QMT_PYTHON_DIR"] = str(config_dir)

    result = run_cli(tmp_path, entry, "ping", **env)
    assert result.returncode == 0, result.stdout + result.stderr
    payload = json.loads(result.stdout)
    assert payload["ok"] is True
    assert payload["data"]["result"] == {"method": "ping", "transport": "fake-config"}


@pytest.mark.parametrize("host_tz", ["UTC0", "CST6", "CST-8"])
def test_qmt_cli_time_conversions_use_china_standard_time(tmp_path: Path, host_tz: str):
    entry = tmp_path / "qmt.py"
    copy_cli(QMT_CLI, entry)
    timestamp = 1735662600000  # 2024-12-31 16:30 UTC, 2025-01-01 00:30 in China
    before = time()

    for args, expected in [
        (("dt2timetag", "20250101003000"), timestamp),
        (("dt2timetag", "2024-12-31 10:30:00-0600", "%Y-%m-%d %H:%M:%S%z"), timestamp),
        (("timetag2dt", str(timestamp)), "20250101 00:30:00"),
        (("timetag2dt", str(timestamp), "%Y-%m-%d %H:%M %z"), "2025-01-01 00:30 +0800"),
    ]:
        result = run_cli(tmp_path, entry, *args, TZ=host_tz)
        assert result.returncode == 0, result.stdout + result.stderr
        payload = json.loads(result.stdout)
        assert payload["ok"] is True
        assert payload["data"]["result"] == expected
        stamp = datetime.fromisoformat(payload["ts"])
        assert stamp.utcoffset() == timedelta(hours=8)
        assert before - 1 <= stamp.timestamp() <= time()

    invalid = run_cli(tmp_path, entry, "dt2timetag", "not-a-date", TZ=host_tz)
    assert invalid.returncode == 1, invalid.stdout + invalid.stderr
    error = json.loads(invalid.stdout)
    assert error["ok"] is False
    assert error["code"] == "PARAM_ERROR"
    assert datetime.fromisoformat(error["ts"]).utcoffset() == timedelta(hours=8)


def test_root_qmt_cli_executes_the_script_with_original_arguments(tmp_path: Path):
    checkout = tmp_path / "checkout"
    root_cli = checkout / "qmt.py"
    copy_cli(Path("qmt.py"), root_cli)
    write_file(
        checkout / QMT_CLI,
        "import sys\n"
        "print(repr(sys.argv[1:]))\n"
        "raise SystemExit(17)\n",
    )

    result = run_cli(tmp_path, root_cli, "sentinel", "--value", "with spaces")

    assert result.returncode == 17
    assert result.stdout.strip() == "['sentinel', '--value', 'with spaces']"


def test_qmt_parser_help_does_not_load_the_optional_library(tmp_path: Path):
    parser_dir = tmp_path / "broken-parser"
    write_file(parser_dir / "qmt_parser" / "__init__.py", 'raise RuntimeError("parser must stay unloaded")\n')
    entry = REPO / "scripts" / "qmt_parser_cli.py"
    for args in [("--help",), ("datadir", "--help")]:
        result = run_cli(tmp_path, entry, *args, QMTPARSER_PYTHON=str(parser_dir))
        assert result.returncode == 0, result.stderr
        assert "datadir" in result.stdout
