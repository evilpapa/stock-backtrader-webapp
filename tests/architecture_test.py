import ast
import hashlib
import re
import sys
import tempfile
from collections import defaultdict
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


def test_index_timing_calculation_is_independent_and_shared():
    engine = SOURCE_ROOT / "index_timing.py"
    assert {
        name for name in _imports(engine) if name.split(".")[0] not in sys.stdlib_module_names | {"numpy", "pandas"}
    } == {"src.strategy_evaluation.evaluate_returns"}

    shared = {"src.index_timing.build_signals", "src.index_timing.backtest_period", "src.index_timing.summarize"}
    for consumer in (
        SOURCE_ROOT.parent / "examples" / "index_timing_replication.py",
        SOURCE_ROOT / "utils" / "research_strategy_backtest.py",
    ):
        assert shared <= _imports(consumer)


def test_financial_announcement_cutoff_is_shared_by_normalizer_and_repositories():
    storage = SOURCE_ROOT / "datahub" / "storage.py"
    normalizer = SOURCE_ROOT / "datahub" / "normalizer.py"
    assert ".normalizer.filter_financial_as_of" in _imports(storage)
    consumers = {
        normalizer: {"Normalizer": "_normalize_financial"},
        storage: {"DuckDBRepository": "query", "SQLiteRepository": "query"},
    }
    for path, methods in consumers.items():
        classes = {
            node.name: node for node in ast.parse(path.read_text(encoding="utf-8")).body
            if isinstance(node, ast.ClassDef)
        }
        for class_name, method_name in methods.items():
            function = next(
                node for node in classes[class_name].body
                if isinstance(node, ast.FunctionDef) and node.name == method_name
            )
            assert any(
                isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                and node.func.id == "filter_financial_as_of"
                for node in ast.walk(function)
            ), function.name


def test_persisted_backtest_pages_share_session_result_ownership():
    consumers = {
        SOURCE_ROOT.parent / "app.py": {"render_etf_momentum_page", "render_rotation_page", "render_turtle_page"},
        SOURCE_ROOT / "frames" / "strategy_pages.py": {
            "render_small_cap_page", "render_mysterious_spiral_page", "render_sector_rotation_dual_page",
            "render_free_cash_flow_page", "render_micro_cap_timing_page", "render_turnover_stability_page",
            "render_intraday_all_factor_page", "render_attack_husky_page", "render_cycle_agnostic_page",
        },
    }
    for path, names in consumers.items():
        assert "src.frames.backtest_result.render_backtest_result" in _imports(path)
        functions = {node.name: node for node in ast.parse(path.read_text(encoding="utf-8")).body if isinstance(node, ast.FunctionDef)}
        for name in names:
            calls = {node.func.id for node in ast.walk(functions[name]) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)}
            assert "render_backtest_result" in calls, name
            assert not {call for call in calls if call.startswith("load_") and call.endswith("_results") and "account" not in call}, name


def test_session_backtest_result_owner_does_not_load_business_services():
    owner = SOURCE_ROOT / "frames" / "backtest_result.py"
    assert {name for name in _imports(owner) if name.split(".")[0] not in sys.stdlib_module_names | {"streamlit"}} == {"src.utils.logs.logger"}


def test_intraday_page_binds_saved_result_loading_to_the_selected_directory():
    module = SOURCE_ROOT / "frames" / "strategy_pages.py"
    page = next(
        node for node in ast.parse(module.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef) and node.name == "render_intraday_all_factor_page"
    )
    calls = [node for node in ast.walk(page) if isinstance(node, ast.Call)]
    result_calls = [node for node in calls if isinstance(node.func, ast.Name) and node.func.id == "render_backtest_result"]
    assert len(result_calls) == 1
    owner_call = result_calls[0]
    assert isinstance(owner_call.args[0], ast.Constant) and owner_call.args[0].value == "intraday_result"
    loader = owner_call.args[1]
    assert isinstance(loader, ast.Call) and isinstance(loader.func, ast.Name) and loader.func.id == "partial"
    assert [argument.id for argument in loader.args if isinstance(argument, ast.Name)] == [
        "load_intraday_all_factor_results", "selected_dir",
    ]
    assert any(keyword.arg == "result" for keyword in owner_call.keywords)


def test_research_runners_do_not_reload_published_results():
    module = SOURCE_ROOT / "utils" / "research_strategy_backtest.py"
    functions = {
        node.name: node
        for node in ast.parse(module.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef)
    }
    loaders = {
        "load_free_cash_flow_results", "load_micro_cap_timing_results", "load_turnover_stability_results",
        "load_intraday_all_factor_results",
    }
    for runner in (
        "run_free_cash_flow_backtest", "run_micro_cap_timing_backtest", "run_turnover_stability_backtest",
        "run_intraday_all_factor_backtest",
    ):
        pending = [runner]
        visited = set()
        while pending:
            name = pending.pop()
            if name in visited:
                continue
            visited.add(name)
            calls = {
                node.func.id
                for node in ast.walk(functions[name])
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
            }
            assert not calls & loaders, (runner, name, calls & loaders)
            pending.extend(calls & functions.keys() - visited)


def test_research_result_assembly_does_not_access_archives():
    module = SOURCE_ROOT / "utils" / "research_strategy_backtest.py"
    functions = {
        node.name: node
        for node in ast.parse(module.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef)
    }
    pending = [
        "_free_cash_flow_frames", "_micro_cap_timing_frames", "_turnover_stability_frames",
        "_intraday_all_factor_frames",
    ]
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        calls = [node.func for node in ast.walk(functions[name]) if isinstance(node, ast.Call)]
        names = {function.id for function in calls if isinstance(function, ast.Name)}
        attributes = {function.attr for function in calls if isinstance(function, ast.Attribute)}
        assert "_read_csv_safe" not in names, name
        assert not {called for called in names if called.startswith("load_")}, name
        assert not attributes & {"read_csv", "to_csv", "read_text", "write_text", "open", "exists"}, name
        pending.extend(names & functions.keys() - visited)


def test_intraday_calculation_does_not_publish_result_archives():
    module = SOURCE_ROOT / "utils" / "intraday_all_factor_backtest.py"
    functions = {
        node.name: node
        for node in ast.parse(module.read_text(encoding="utf-8")).body
        if isinstance(node, ast.FunctionDef)
    }
    pending = ["calculate_intraday_backtest"]
    visited = set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        calls = [node.func for node in ast.walk(functions[name]) if isinstance(node, ast.Call)]
        names = {function.id for function in calls if isinstance(function, ast.Name)}
        attributes = {function.attr for function in calls if isinstance(function, ast.Attribute)}
        assert not names & {"write_frame", "write_intraday_backtest_results"}, name
        assert not attributes & {"to_csv", "write_text", "mkdir"}, name
        pending.extend(names & functions.keys() - visited)


def test_backtest_archive_writers_use_atomic_file_batch():
    writers = {
        SOURCE_ROOT / "utils" / "backtest_common.py": {"save_results"},
        SOURCE_ROOT / "utils" / "intraday_all_factor_backtest.py": {"write_intraday_backtest_results"},
        SOURCE_ROOT / "utils" / "turnover_stability_backtest.py": {"write_turnover_stability_results"},
        SOURCE_ROOT / "utils" / "research_strategy_backtest.py": {
            "run_sector_rotation_dual_backtest", "run_free_cash_flow_backtest", "_export_micro_cap_timing_result",
        },
        SOURCE_ROOT / "utils" / "turtle_backtest.py": {"save_outputs"},
        SOURCE_ROOT / "utils" / "small_cap_backtest.py": {"run_small_cap_page_backtest"},
        SOURCE_ROOT / "utils" / "mysterious_spiral_backtest.py": {"run_mysterious_spiral_backtest"},
        SOURCE_ROOT / "utils" / "cycle_agnostic_backtest.py": {
            "run_cycle_agnostic_backtest", "run_cycle_agnostic_ablation",
        },
        SOURCE_ROOT / "trading" / "replay.py": {"run_replay"},
    }
    for path, names in writers.items():
        tree = ast.parse(path.read_text(encoding="utf-8"))
        assert "src.atomic_file.atomic_file_batch" in _imports(path), path
        functions = {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}
        for name in names:
            calls = [node.func for node in ast.walk(functions[name]) if isinstance(node, ast.Call)]
            assert any(isinstance(fn, ast.Name) and fn.id == "atomic_file_batch" for fn in calls), (path, name)


def test_target_exporters_use_atomic_file_publish():
    exporters = (
        (SOURCE_ROOT / "execution_targets.py", "write_targets"),
        (SOURCE_ROOT / "trading" / "strategies.py", "write_native_weights"),
    )
    for path, fn_name in exporters:
        tree = ast.parse(path.read_text(encoding="utf-8"))
        fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == fn_name)
        calls = [node.func for node in ast.walk(fn) if isinstance(node, ast.Call)]
        assert any(isinstance(callee, ast.Name) and callee.id == "atomic_file" for callee in calls), (path, fn_name)


def test_industry_asof_has_single_canonical_implementation():
    from src.utils import free_cash_flow_data, turnover_stability_backtest

    assert turnover_stability_backtest.industry_asof is free_cash_flow_data.industry_asof
    assert not (SOURCE_ROOT / "utils" / "tushare_client.py").exists()
    assert not (SOURCE_ROOT / "utils" / "colors.py").exists()


def test_drifting_weight_backtest_and_daily_table_loader_are_canonical():
    weights_module = SOURCE_ROOT / "strategy" / "_weights.py"
    assert {name.split(".")[0] for name in _imports(weights_module)} <= sys.stdlib_module_names | {"numpy", "pandas"}
    for rel in ("strategy/free_cash_flow.py", "strategy/turnover_stability.py"):
        assert "._weights.backtest_weights" in _imports(SOURCE_ROOT / rel), rel
    ts_bt = SOURCE_ROOT / "utils" / "turnover_stability_backtest.py"
    assert "src.utils.free_cash_flow_data.load_daily_table" in _imports(ts_bt)
    defined_fns = {
        node.name for node in ast.parse(ts_bt.read_text(encoding="utf-8")).body if isinstance(node, ast.FunctionDef)
    }
    assert "_load_daily_table" not in defined_fns


def test_datahub_default_route_policies_have_single_source_of_truth():
    import yaml

    from src.datahub.models import DataKind
    from src.datahub.router import DataRouter

    assert set(DataRouter.DEFAULT_POLICIES) == set(DataKind)
    raw = yaml.safe_load((SOURCE_ROOT / "datahub" / "config" / "datahub.yaml").read_text(encoding="utf-8"))
    assert raw.get("inherit_default_routes") is True
    assert len(raw.get("routing", {})) < len(DataKind)
    for rel in ("datahub/config.py", "datahub/router.py"):
        tree = ast.parse((SOURCE_ROOT / rel).read_text(encoding="utf-8"))
        attrs = {node.func.attr for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)}
        assert "from_mapping" in attrs, rel


def test_strategy_catalog_is_independent_of_strategy_and_interface_runtimes():
    imports = {name.split(".")[0] for name in _imports(SOURCE_ROOT / "strategy_catalog.py")}
    assert imports <= sys.stdlib_module_names


def test_backtrader_bar_conversion_is_independent_of_application_layers():
    imports = {name.split(".")[0] for name in _imports(SOURCE_ROOT / "backtest_ohlcv.py")}
    assert imports <= sys.stdlib_module_names | {"pandas"}


def test_resource_cleanup_is_independent_of_datahub_and_application_layers():
    imports = {name.split(".")[0] for name in _imports(SOURCE_ROOT / "datahub" / "resource_lifecycle.py")}
    assert imports <= sys.stdlib_module_names


def test_backtest_workflows_use_evaluation_instead_of_legacy_calculator():
    for deleted in (
        "strategy/_performance.py",
        "datahub/minute_batch_repository.py",
        "trading/qmt_paper.py",
    ):
        assert not (SOURCE_ROOT / deleted).exists(), deleted
    assert not {
        (path.relative_to(SOURCE_ROOT).as_posix(), name)
        for path in SOURCE_ROOT.rglob("*.py")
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


def test_liquidation_workflow_uses_journal_instead_of_direct_sqlite_access():
    workflow = SOURCE_ROOT / "trading" / "liquidation.py"
    assert not {
        name for name in _imports(workflow)
        if name.split(".")[0] == "sqlite3"
        or name.rsplit(".", 1)[-1] in {"asset_read_transaction", "asset_write_transaction", "latest_account_snapshot"}
    }


def test_asset_qmt_configuration_owns_its_environment_keys():
    config = SOURCE_ROOT / "asset_qmt_config.py"
    assert {name.split(".")[0] for name in _imports(config)} <= sys.stdlib_module_names
    assert not {
        (path.relative_to(SOURCE_ROOT.parent).as_posix(), node.value)
        for path in [SOURCE_ROOT.parent / "app.py", *SOURCE_ROOT.rglob("*.py")]
        if path != config
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value.startswith("ASSET_QMT_TEST_")
    }


def test_trading_consumers_do_not_access_the_portfolio_ledger_connection():
    assert not {
        (name, node.lineno)
        for name in ("replay.py", "strategy_management.py")
        for node in ast.walk(ast.parse((SOURCE_ROOT / "trading" / name).read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr in {"db", "_db", "read_sql_query"}
    }


def test_application_and_research_import_market_sdks_only_through_adapters():
    repo = SOURCE_ROOT.parent
    providers = SOURCE_ROOT / "datahub" / "providers"
    modules = [repo / "app.py", repo / "qmt.py", *SOURCE_ROOT.rglob("*.py")]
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


def test_dual_pool_consumers_use_shared_loader_policy():
    repo = SOURCE_ROOT.parent
    consumers = (
        (repo / "examples" / "sector_rotation_dual.py", "main"),
        (repo / "scripts" / "sector_rotation_dual_weekly.py", "main"),
        (SOURCE_ROOT / "utils" / "research_strategy_backtest.py", "run_sector_rotation_dual_backtest"),
    )
    for path, function_name in consumers:
        function = next(
            node for node in ast.parse(path.read_text(encoding="utf-8")).body
            if isinstance(node, ast.FunctionDef) and node.name == function_name
        )
        calls = [
            node.func.attr for node in ast.walk(function)
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        ]
        assert calls.count("load_pool") == 1, path
        assert "build_pool" not in calls, path


def test_repository_only_services_are_assembled_at_the_datahub_boundary():
    repo = SOURCE_ROOT.parent
    consumers = (
        "scripts/build_local_minute_factors.py", "scripts/build_auction_factor_history.py",
        "scripts/refresh_intraday_factors.py", "scripts/audit_intraday_refresh.py",
        "examples/auction_history_research.py", "src/trading/replay.py", "src/utils/intraday_all_factor_backtest.py",
    )
    for name in consumers:
        assert not _repository_runtime_references(repo / name), name
    modules = [*SOURCE_ROOT.rglob("*.py"), *(repo / "scripts").rglob("*.py"), *(repo / "examples").rglob("*.py")]
    violations = []
    for module in modules:
        if module == SOURCE_ROOT / "datahub" / "bootstrap.py":
            continue
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Name) or node.func.id != "MarketDataService" or not node.args:
                continue
            router = node.args[0]
            if (isinstance(router, ast.Call) and isinstance(router.func, ast.Name) and router.func.id == "DataRouter"
                    and router.args and isinstance(router.args[0], ast.Dict) and not router.args[0].keys):
                violations.append((module.relative_to(repo).as_posix(), node.lineno))
    assert not violations


def _repository_runtime_references(module_path: Path) -> set[str]:
    return {
        name for name in _imports(module_path)
        if name.rsplit(".", 1)[-1] in {"MarketDataService", "DataRouter"}
        or name.startswith(("src.datahub.service", "src.datahub.router"))
    } | {
        node.attr for node in ast.walk(ast.parse(module_path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Attribute) and node.attr in {"MarketDataService", "DataRouter"}
    }


def test_repository_consumer_guard_rejects_aliases_keyword_and_indirect_construction():
    sources = (
        "from src.datahub import MarketDataService, DataRouter\nMarketDataService(router=DataRouter({}))",
        "from src.datahub import MarketDataService, DataRouter\nrouter = DataRouter({})\nMarketDataService(router)",
        "from src.datahub import MarketDataService as Service, DataRouter as Router\nService(Router({}))",
        "import src.datahub.service as runtime\nruntime.MarketDataService(router)",
        "import src.datahub as hub\nfactory = hub.MarketDataService\nfactory(router)",
    )
    with tempfile.TemporaryDirectory() as directory:
        path = Path(directory) / "consumer.py"
        for source in sources:
            path.write_text(source, encoding="utf-8")
            assert _repository_runtime_references(path), source
        path.write_text("from src.datahub import create_repository_service\ncreate_repository_service(repository)")
        assert not _repository_runtime_references(path)


def test_risk_package_is_independent_of_application_layers():
    allowed = sys.stdlib_module_names | {"", "backtrader", "pandas"}
    violations = {
        (module.relative_to(SOURCE_ROOT.parent).as_posix(), name)
        for module in (SOURCE_ROOT / "risk").rglob("*.py")
        for name in _imports(module)
        if name.startswith("..") or name.split(".")[0] not in allowed
    }
    assert not violations


def test_research_fetchers_use_shared_tushare_token_resolver():
    repo = SOURCE_ROOT.parent
    consumers = (
        SOURCE_ROOT / "utils" / "turnover_stability_backtest.py",
        repo / "examples" / "free_cash_flow.py",
        repo / "scripts" / "fetch_micro_cap_data.py",
        repo / "scripts" / "fetch_free_cash_flow_data.py",
    )
    for path in consumers:
        assert "src.datahub.config.resolve_tushare_token" in _imports(path), path
        tree = ast.parse(path.read_text(encoding="utf-8"))
        direct_env_reads = [
            node.lineno
            for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and node.value == "TUSHARE_TOKEN"
        ]
        assert not direct_env_reads, (path, direct_env_reads)


def test_sqlite_with_blocks_in_src_close_connections():
    violations = []
    for module in SOURCE_ROOT.rglob("*.py"):
        tree = ast.parse(module.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if not isinstance(node, ast.With):
                continue
            for item in node.items:
                expr = item.context_expr
                if (
                    isinstance(expr, ast.Call)
                    and isinstance(expr.func, ast.Attribute)
                    and isinstance(expr.func.value, ast.Name)
                    and expr.func.value.id == "sqlite3"
                    and expr.func.attr == "connect"
                ):
                    violations.append((module.relative_to(SOURCE_ROOT.parent).as_posix(), node.lineno))
    assert not violations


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


def _active_doc_markdown_files(repo: Path) -> list[Path]:
    docs = [repo / name for name in ("README.md", "AGENTS.md") if (repo / name).exists()]
    docs_root = repo / "docs"
    if docs_root.exists():
        for path in sorted(docs_root.rglob("*.md")):
            if "archive" not in path.relative_to(docs_root).parts:
                docs.append(path)
    return docs


def test_markdown_docs_have_valid_links_and_repo_paths():
    repo = SOURCE_ROOT.parent
    fence_re = re.compile(r"```.*?```", re.DOTALL)
    md_link_re = re.compile(r"\[[^\]]*\]\(([^)#]+?)(?:#[^)]*)?\)")
    backtick_path_re = re.compile(r"`((?:docs|src|scripts|tests|deploy)/[A-Za-z0-9_./-]+)`")

    absolute_uris = []
    broken_links = []
    broken_paths = []
    for doc in _active_doc_markdown_files(repo):
        rel_doc = doc.relative_to(repo).as_posix()
        prose = fence_re.sub("", doc.read_text(encoding="utf-8"))
        for match in md_link_re.finditer(prose):
            target = match.group(1).strip()
            if not target or target.startswith(("http://", "https://", "mailto:", "#")):
                continue
            if target.startswith("file://"):
                absolute_uris.append((rel_doc, target))
                continue
            if not (doc.parent / target).exists() and not (repo / target).exists():
                broken_links.append((rel_doc, target))
        for match in backtick_path_re.finditer(prose):
            target = match.group(1).strip().rstrip(".,;:")
            if any(ch in target for ch in "*<>{}"):
                continue
            if not (repo / target).exists():
                broken_paths.append((rel_doc, target))

    assert not absolute_uris, absolute_uris
    assert not broken_links, broken_links
    assert not broken_paths, broken_paths


def test_docs_have_no_duplicate_text_or_data_files():
    repo = SOURCE_ROOT.parent
    docs_root = repo / "docs"
    checked_suffixes = {".md", ".html", ".json", ".txt", ".csv"}
    by_digest: dict[str, list[str]] = defaultdict(list)
    for path in sorted(docs_root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in checked_suffixes:
            continue
        if "archive" in path.relative_to(docs_root).parts:
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        by_digest[digest].append(path.relative_to(repo).as_posix())

    duplicates = [paths for paths in by_digest.values() if len(paths) > 1]
    assert not duplicates, duplicates


def test_production_and_active_scripts_do_not_import_archived_scripts():
    repo = SOURCE_ROOT.parent
    archive_root = repo / "scripts" / "archive"
    modules = [
        repo / "app.py",
        *(SOURCE_ROOT.rglob("*.py")),
        *((repo / "deploy").rglob("*.py")),
        *(path for path in (repo / "scripts").rglob("*.py") if not path.is_relative_to(archive_root)),
    ]
    violations = {
        (module.relative_to(repo).as_posix(), name)
        for module in modules
        for name in _imports(module)
        if name == "scripts.archive" or name.startswith("scripts.archive.")
    }
    assert not violations, violations
