import ast
import sys
from collections.abc import Iterable
from pathlib import Path


SOURCE_ROOT = Path(__file__).resolve().parents[1] / "src"


def _imports(module_path: Path) -> set[str]:
    imports = set()
    for node in ast.walk(ast.parse(module_path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imports.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            prefix = "." * node.level
            if node.module:
                prefix += f"{node.module}."
            imports.update(f"{prefix}{alias.name}" for alias in node.names)
    return imports


def _layer_imports(layer: str, modules: Iterable[Path]) -> set[tuple[str, str]]:
    return {
        (module.relative_to(SOURCE_ROOT.parent).as_posix(), name)
        for module in modules
        for name in _imports(module)
        if name.removeprefix("src.").lstrip(".").split(".", 1)[0] == layer
    }


def test_strategy_evaluation_is_independent_of_application_layers():
    module_path = SOURCE_ROOT / "strategy_evaluation.py"
    imports = {name.split(".")[0] or "." for name in _imports(module_path)}

    assert imports <= sys.stdlib_module_names | {"empyrical", "numpy", "pandas"}


def test_backtest_workflows_use_evaluation_instead_of_legacy_calculator():
    allowed = {SOURCE_ROOT / "strategy" / "__init__.py"}
    assert not {
        (path.relative_to(SOURCE_ROOT).as_posix(), name)
        for path in SOURCE_ROOT.rglob("*.py")
        if path not in allowed
        for name in _imports(path)
        if name.rsplit(".", 1)[-1] == "PerformanceCalculator"
    }


def test_shared_backtest_does_not_import_presentation():
    forbidden = {"examples", "matplotlib", "streamlit"}
    assert not {
        (module, name)
        for module in ("backtest_common.py", "processing.py")
        for name in _imports(SOURCE_ROOT / "utils" / module)
        if name.split(".")[0] in forbidden
    }


def test_strategy_targets_do_not_depend_on_trading_runtime():
    targets = SOURCE_ROOT / "execution_targets.py"
    assert not _layer_imports("trading", [targets, *(SOURCE_ROOT / "strategy").rglob("*.py")])
    assert not _layer_imports("strategy", [targets])


def test_datahub_broker_adapters_do_not_depend_on_trading_runtime():
    contracts = SOURCE_ROOT / "broker_contracts.py"
    assert {name.split(".")[0] for name in _imports(contracts)} <= sys.stdlib_module_names

    assert not _layer_imports("trading", (SOURCE_ROOT / "datahub").rglob("*.py"))


def test_application_and_research_import_market_sdks_only_through_adapters():
    repo = SOURCE_ROOT.parent
    providers = SOURCE_ROOT / "datahub" / "providers"
    modules = [repo / "app.py", *SOURCE_ROOT.rglob("*.py")]
    modules.extend((repo / "examples").rglob("*.py"))
    modules.extend((repo / "scripts").rglob("*.py"))
    sdk_packages = {"bigqmt_signal_trader", "tushare", "xtquant"}

    assert not {
        (module.relative_to(repo).as_posix(), name)
        for module in modules
        if not module.is_relative_to(providers)
        for name in _imports(module)
        if name.split(".")[0] in sdk_packages
    }


def test_application_does_not_import_examples():
    app = SOURCE_ROOT.parent / "app.py"
    assert not _layer_imports("examples", [app, *SOURCE_ROOT.rglob("*.py")])


def test_streamlit_pages_use_supported_width_parameter():
    app = SOURCE_ROOT.parent / "app.py"
    modules = [app, *(SOURCE_ROOT / "frames").rglob("*.py")]
    violations = {
        (module.relative_to(SOURCE_ROOT.parent).as_posix(), keyword.lineno)
        for module in modules
        for keyword in ast.walk(ast.parse(module.read_text(encoding="utf-8")))
        if isinstance(keyword, ast.keyword) and keyword.arg == "use_container_width"
    }
    assert not violations
