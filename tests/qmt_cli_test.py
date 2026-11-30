import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest


REPO = Path(__file__).resolve().parents[1]
SKILL_CLI = Path(".agents/skills/xtquant-big-convert/scripts/qmt.py")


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


@pytest.mark.parametrize("layout", ["root", "skill_in_repo", "standalone_skill"])
def test_qmt_cli_preserves_help_and_client_discovery(tmp_path: Path, layout: str):
    checkout = tmp_path / "checkout"
    root_cli = checkout / "qmt.py"
    skill_cli = checkout / SKILL_CLI
    copy_cli(Path("qmt.py"), root_cli)
    copy_cli(SKILL_CLI, skill_cli)
    if layout == "standalone_skill":
        entry = tmp_path / "installed-skill" / "scripts" / "qmt.py"
        copy_cli(SKILL_CLI, entry)
        client_source = tmp_path / "installed-client"
        env = {"PYTHONPATH": str(client_source)}
    else:
        entry = root_cli if layout == "root" else skill_cli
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


def test_root_qmt_cli_executes_the_skill_script_with_original_arguments(tmp_path: Path):
    checkout = tmp_path / "checkout"
    root_cli = checkout / "qmt.py"
    copy_cli(Path("qmt.py"), root_cli)
    write_file(
        checkout / SKILL_CLI,
        "import sys\n"
        "print(repr(sys.argv[1:]))\n"
        "raise SystemExit(17)\n",
    )

    result = run_cli(tmp_path, root_cli, "sentinel", "--value", "with spaces")

    assert result.returncode == 17
    assert result.stdout.strip() == "['sentinel', '--value', 'with spaces']"
