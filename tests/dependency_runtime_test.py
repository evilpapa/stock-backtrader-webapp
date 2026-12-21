"""运行环境与关键显式依赖防回归测试（防止缺少 valkey/lightgbm/qmt-parser 再次导致定时任务崩溃）。"""

from __future__ import annotations

import importlib.metadata
import re
import subprocess
import sys
import tomllib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]


def _version_tuple(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in re.findall(r"\d+", version)[:3])


def test_pyproject_declares_explicit_runtime_dependencies_without_valkey_extra():
    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = list(pyproject["project"]["dependencies"])
    joined = "\n".join(deps)
    assert "bigqmt-adapter[valkey]" not in joined
    names = {re.split(r"[<>=!~;\[\s]", item, maxsplit=1)[0].lower() for item in deps}
    assert {"bigqmt-adapter", "valkey", "lightgbm", "qmt-parser"} <= names


def test_bigqmt_adapter_081_requires_valkey_explicitly_without_extra():
    dist = importlib.metadata.distribution("bigqmt-adapter")
    assert _version_tuple(dist.version) >= (0, 8, 1), f"unexpected version: {dist.version}"
    requires = list(dist.requires or [])
    assert any(
        re.match(r"^valkey\b", req.lower()) and "extra ==" not in req.lower()
        for req in requires
    ), f"bigqmt-adapter missing unconditional valkey requirement: {requires}"
    assert not any('extra == "valkey"' in req.lower() for req in requires)


def test_venv_no_sync_imports_vk_lightgbm_and_qmt_parser():
    code = (
        "import lightgbm, qmt_parser, valkey; "
        "from bigqmt_signal_trader.adapters.vk_common import vk_client_class; "
        "from bigqmt_signal_trader.xtquant_compat import xtdata; "
        "assert vk_client_class() is valkey.Valkey; "
        "assert callable(getattr(xtdata, 'subscribe_whole_quote', None)); "
        "assert callable(getattr(xtdata, 'download_history_data2', None)); "
        "print('OK')"
    )
    proc = subprocess.run(
        ["uv", "run", "--no-sync", "python", "-c", code],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert "OK" in proc.stdout


def test_all_systemd_services_use_no_sync_and_existing_modules():
    service_files = sorted((REPO_ROOT / "deploy" / "systemd").rglob("*.service"))
    assert service_files
    for path in service_files:
        text = path.read_text(encoding="utf-8")
        assert "bigqmt-adapter[valkey]" not in text
        exec_lines = [line for line in text.splitlines() if line.startswith("ExecStart=")]
        assert len(exec_lines) == 1, path
        cmd = exec_lines[0]
        assert (
            "uv run --no-sync python" in cmd or "/.venv/bin/python " in cmd
        ), f"{path}: {cmd}"
        assert "--with " not in cmd, f"{path} should rely on synced .venv deps, not --with: {cmd}"
        match = re.search(r"-m\s+([A-Za-z0-9_.]+)", cmd)
        if match:
            module_path = REPO_ROOT / Path(*match.group(1).split(".")).with_suffix(".py")
            assert module_path.is_file(), f"{path} references missing module {module_path}"


def test_python_executable_matches_project_venv():
    assert Path(sys.prefix).resolve() == (REPO_ROOT / ".venv").resolve()
