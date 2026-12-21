"""Big QMT 客户端 valkey 与运行期关键显式依赖的回归保护。

bigqmt-adapter 0.8.1 起已移除可选 ``[valkey]`` extra 并改为显式 ``valkey`` 依赖，
本项目也在 ``pyproject.toml`` 中显式声明 ``bigqmt-adapter``、``valkey``、``lightgbm``
与 ``qmt-parser``。这里同时做静态锁文件校验与运行期类解析，不连接任何桥接服务。
"""

import tomllib
from pathlib import Path

import pytest


REPOSITORY_ROOT = Path(__file__).resolve().parents[1]


def _read_toml(path: Path) -> dict:
    return tomllib.loads(path.read_text(encoding="utf-8"))


def test_project_dependencies_declare_explicit_bigqmt_and_runtime_packages():
    dependencies = _read_toml(REPOSITORY_ROOT / "pyproject.toml")["project"]["dependencies"]

    assert "bigqmt-adapter" in dependencies
    assert not any("bigqmt-adapter[valkey]" in item for item in dependencies)
    assert any(item.startswith("valkey") for item in dependencies)
    assert any(item.startswith("lightgbm") for item in dependencies)
    assert any(item.startswith("qmt-parser") for item in dependencies)


def test_lock_file_resolves_explicit_valkey_without_extra():
    lock = _read_toml(REPOSITORY_ROOT / "uv.lock")
    packages = {package["name"]: package for package in lock["package"]}

    project_dependencies = packages["stock-backtrader-webapp"]["dependencies"]
    assert {"name": "bigqmt-adapter"} in project_dependencies
    assert {"name": "valkey"} in project_dependencies
    assert any(dep.get("name") == "lightgbm" for dep in project_dependencies)
    assert any(dep.get("name") == "qmt-parser" for dep in project_dependencies)
    assert {"name": "bigqmt-adapter", "extra": ["valkey"]} not in project_dependencies

    bigqmt_pkg = packages["bigqmt-adapter"]
    assert {"name": "valkey"} in bigqmt_pkg.get("dependencies", [])
    assert "valkey" not in bigqmt_pkg.get("optional-dependencies", {})
    assert "valkey" in packages


def test_vk_client_class_resolves_with_installed_valkey():
    try:
        from bigqmt_signal_trader.adapters.vk_common import vk_client_class
    except ModuleNotFoundError as exc:
        if (exc.name or "").split(".", 1)[0] == "bigqmt_signal_trader":
            pytest.skip("bigqmt-adapter 未安装在本环境，跳过运行期解析断言")
        raise

    client_class = vk_client_class()

    assert client_class.__name__ == "Valkey"
    assert client_class.__module__.split(".", 1)[0] == "valkey"
