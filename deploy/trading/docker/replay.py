"""D06 synthetic fixture and paper-only auction, inside a networkless container."""
import json
import os
import platform
import sys
from contextlib import closing
from datetime import datetime
from importlib import import_module
from importlib.metadata import version
from pathlib import Path
from time import perf_counter
from zoneinfo import ZoneInfo

import lightgbm as lgb
import numpy as np

from scripts.trading_preflight import platform_checks
from src.trading import ExecutionEngine, PaperBroker, PortfolioLedger, Quote

TOP_K = 5
CAPITAL = 1_000_000
NOW = datetime(2026, 11, 16, 9, 24, tzinfo=ZoneInfo("Asia/Shanghai"))


def dependencies():
    packages = {"bigqmt-adapter": "bigqmt_signal_trader", "qmt-parser": "qmt_parser"}
    for name in ("lightgbm", "numpy", "pandas", "duckdb", "pyarrow", "valkey", "pykx"):
        packages[name] = name
    for module in packages.values():
        # QEMU without binfmt cannot exec another ARM interpreter. PyArrow already loaded above.
        if module == "pykx" and os.environ.get("D06_QEMU"):
            os.environ["PYKX_LOAD_PYARROW_UNSAFE"] = "true"
        import_module(module)
    return {name: version(name) for name in packages}


def make_fixture():
    rng = np.random.default_rng(42)
    x = rng.standard_normal((400, 8))
    y = x @ [1.2, -0.8, 0.5, 0.9, -1.1, 0.3, -0.4, 0.7] + 0.1 * rng.standard_normal(400)
    model = lgb.train({
        "objective": "regression", "learning_rate": 0.1, "num_leaves": 7,
        "max_depth": 3, "min_data_in_leaf": 10, "num_threads": 1, "seed": 42,
        "deterministic": True, "force_col_wise": True, "verbosity": -1,
    }, lgb.Dataset(x, label=y), num_boost_round=25)
    return {
        "model": model.model_to_string(),
        "features": rng.standard_normal((12, 8)).tolist(),
        "prices": {f"{i:06d}.SZ": round(float(rng.uniform(10, 80)), 2) for i in range(1, 13)},
    }


def replay(fixture):
    model = lgb.Booster(model_str=fixture["model"])
    quotes = {code: Quote(code, p, NOW, "mock") for code, p in fixture["prices"].items()}
    broker = PaperBroker("d06")
    with closing(PortfolioLedger(Path("/tmp/d06.sqlite"))) as ledger:
        ledger.create_portfolio("d06", "synthetic", CAPITAL, NOW.date().isoformat())
        with closing(ExecutionEngine(ledger, broker, "synthetic")) as engine:
            start = perf_counter()
            preds = model.predict(np.array(fixture["features"]), num_threads=1)
            scores = dict(zip(quotes, preds.tolist(), strict=True))
            ranking = sorted(scores, key=lambda code: (-scores[code], code))
            top = ranking[:TOP_K]
            raw = np.exp([scores[c] - scores[top[0]] for c in top])
            weights = dict(zip(top, (raw / raw.sum()).tolist(), strict=True))
            orders = [{
                "client_id": f"d06{i}", "symbol": code, "side": "buy",
                "limit_price": quotes[code].price,
                "quantity": quotes[code].buy_quantity(CAPITAL * weights[code] / quotes[code].price),
            } for i, code in enumerate(top)]
            before_submit = perf_counter()
            engine.submit_order_batch(orders, quotes, now=NOW, allow_call_auction=True)
            end = perf_counter()
            engine.sync()
            if not all(engine.order_status(o["client_id"])["success"] for o in orders):
                raise RuntimeError("paper fills incomplete")
            sent = [vars(request) for request in broker.requests.values()]
            if len(sent) != TOP_K:
                raise RuntimeError("unexpected paper order count")
    return {
        "scores": scores, "ranking": ranking, "boundary": ranking[TOP_K - 1:TOP_K + 1],
        "weights": weights, "orders": sent,
        "predict_ms": (before_submit - start) * 1000, "batch_ms": (end - before_submit) * 1000,
    }


if __name__ == "__main__":
    meta = {"arch": platform.machine(), "python": platform.python_version(),
            "platform_checks": platform_checks(), "versions": dependencies()}
    if sys.argv[1] == "amd64":
        fixture = make_fixture()
        meta["fixture"] = fixture
    else:
        fixture = json.loads(Path("/input.json").read_text())["fixture"]
    print(json.dumps({**meta, **replay(fixture)}, allow_nan=False))
