"""Offline unit tests for src.trading.comparison_markdown using synthetic data only."""
from __future__ import annotations

import ast
import copy
import math
import sys
from pathlib import Path

import pytest

from src.trading.comparison_markdown import MISSING, render_markdown

MODULE_PATH = Path(__file__).resolve().parents[1] / "src/trading/comparison_markdown.py"


def _full_metrics(**overrides):
    data = {
        "ordered_bps": 9800.0,
        "filled_bps": 9600.0,
        "rounding_bps": 120.0,
        "protected_bps": 50.0,
        "other_gap_bps": 30.0,
        "unfilled_bps": 200.0,
        "fill_rate": 0.9796,
        "slippage_bps": 3.25,
        "fees_bps": 2.40,
        "latency_ms": 115.5,
        "nav": 1.0125,
        "return_bps": 42.5,
    }
    data.update(overrides)
    return data


def _side(role: str, **overrides):
    defaults = {
        "role": role,
        "instance_id": f"{role}-small",
        "release": "v2026.12.23",
        "model_sha256": "a" * 64,
        "parameters_sha256": "b" * 64,
        "data_cutoff": "2026-12-22T15:00:00+08:00",
        "budget": 500000.0,
        "metrics": _full_metrics(),
    }
    defaults.update(overrides)
    return defaults


def _comparison_report(**overrides):
    stable = _side("stable", instance_id="sim-small", budget=500000.0)
    prod = _side(
        "production",
        instance_id="live-small",
        budget=300000.0,
        metrics=_full_metrics(
            ordered_bps=9400.0,
            filled_bps=9100.0,
            rounding_bps=210.0,
            protected_bps=280.0,
            other_gap_bps=110.0,
            unfilled_bps=300.0,
            fill_rate=0.9681,
            slippage_bps=8.75,
            fees_bps=2.55,
            latency_ms=180.0,
            nav=1.0110,
            return_bps=27.5,
        ),
    )
    diffs = {
        "ordered_bps": -400.0,
        "filled_bps": -500.0,
        "rounding_bps": 90.0,
        "protected_bps": 230.0,
        "other_gap_bps": 80.0,
        "unfilled_bps": 100.0,
        "fill_rate": -0.0115,
        "slippage_bps": 5.5,
        "fees_bps": 0.15,
        "latency_ms": 64.5,
        "nav": -0.0015,
        "return_bps": -15.0,
    }
    report = {
        "kind": "comparison",
        "trade_date": "2026-12-23",
        "strategy_id": "small_cap_v5_blend50",
        "sides": [stable, prod],
        "differences": diffs,
        "signals": [
            {
                "symbol": "000001.SZ",
                "observations": [
                    {"rank": 2, "signal": "buy", "target_weight": 0.2},
                    {"rank": 1, "signal": "hold", "target_weight": 0.15},
                ],
            },
            {
                "symbol": "000002.SZ",
                "observations": [
                    {"rank": 3, "signal": "buy", "target_weight": 0.2},
                    {"rank": 3, "signal": "buy", "target_weight": 0.2},
                ],
            },
            {
                "symbol": "000003.SZ",
                "observations": [
                    {"rank": 4, "signal": "sell", "target_weight": 0.0},
                    None,
                ],
            },
            {
                "symbol": "000004.SZ",
                "observations": [
                    None,
                    {"rank": 5, "signal": "none", "target_weight": 0.0},
                ],
            },
        ],
        "shared_account": False,
    }
    report.update(overrides)
    return report


def _candidate_report(**overrides):
    cand = _side(
        "candidate",
        instance_id="candidate-small",
        release="v2026.12.24-rc1",
        model_sha256="c" * 64,
        parameters_sha256="d" * 64,
        budget=200000.0,
        metrics=_full_metrics(slippage_bps=-1.25, return_bps=-10.5, protected_bps=0.0),
    )
    report = {
        "kind": "candidate",
        "trade_date": "2026-12-23",
        "strategy_id": "small_cap_v5_blend50",
        "sides": [cand],
        "differences": None,
        "signals": [
            {
                "symbol": "000001.SZ",
                "observations": [{"rank": 1, "signal": "buy", "target_weight": 0.25}],
            },
            {
                "symbol": "000002.SZ",
                "observations": [None],
            },
        ],
        "shared_account": True,
    }
    report.update(overrides)
    return report


def test_stdlib_only_imports():
    tree = ast.parse(MODULE_PATH.read_text(encoding="utf-8"))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported <= (sys.stdlib_module_names | {"__future__"})


def test_render_comparison_report_content_order_highlights_and_punctuation():
    report = _comparison_report()
    snapshot = copy.deepcopy(report)

    md = render_markdown(report)

    assert report == snapshot
    assert md.endswith("\n")
    assert md.startswith("# 同版本日对照 · small_cap_v5_blend50（2026-12-23）\n")
    assert "正式侧为影子推演，未接入正式委托。" not in md
    assert "：" not in md
    assert "；" not in md
    assert "差值均按正式减稳定计算" in md
    assert "`sim-small`" in md
    assert "`live-small`" in md
    assert f"`{'a' * 64}`" in md
    assert f"`{'b' * 64}`" in md
    assert "发布版本、模型 SHA256、参数 SHA256 与数据时点在双侧一致。" in md

    pos_meta = md.index("## 配对与实例信息")
    pos_signals = md.index("## 信号、排序与目标权重对照")
    pos_exec = md.index("## 执行与净值对照")
    pos_gaps = md.index("## 偏差归因与资金差异")
    assert pos_meta < pos_signals < pos_exec < pos_gaps

    assert "**3 只存在变化**" in md
    assert (
        "| **000001.SZ** | 2 | 1 | 买入 | 持有 | 20.00% | 15.00% | "
        "**排序 2→1（升1位），信号 买入→持有，权重 20.00%→15.00%（-5.00pct）** |"
    ) in md
    assert "| 000002.SZ | 3 | 3 | 买入 | 买入 | 20.00% | 20.00% | 一致 |" in md
    assert "| **000003.SZ** | 4 | — | 卖出 | — | 0.00% | — | **正式缺失（稳定存在）** |" in md
    assert "| **000004.SZ** | — | 5 | — | 无信号 | — | 0.00% | **正式新增（稳定缺失）** |" in md

    assert "| 参考委托 (`ordered_bps`) | 9800.00 | 9400.00 | -400.00 | bps（占预算） |" in md
    assert "| 实际成交 (`filled_bps`) | 9600.00 | 9100.00 | -500.00 | bps（占预算） |" in md
    assert "| 成交率 (`fill_rate`) | 97.96% | 96.81% | -1.15pct | %（差值为 pct） |" in md
    assert "| 执行延迟 (`latency_ms`) | 115.50 | 180.00 | +64.50 | ms | 越低越好 |" in md
    assert "| 执行滑点 (`slippage_bps`) | +3.25 | +8.75 | +5.50 | bps（占参考成交额） | 正为不利，负为有利（越低越好） |" in md
    assert "| 交易费用 (`fees_bps`) | 2.40 | 2.55 | +0.15 | bps（占预算） | 正为成本（越低越好） |" in md
    assert "| 单位净值 (`nav`) | 1.0125 | 1.0110 | -0.0015 | 单位净值 | 按权益与份额计算 |" in md
    assert "| 当日收益 (`return_bps`) | +42.50 | +27.50 | -15.00 | bps | 正为盈利，负为亏损（越高越好） |" in md
    assert "| 整手取整差额 (`rounding_bps`) | 120.00 | 210.00 | +90.00 | bps（占预算） |" in md
    assert "| 人工保护拦截 (`protected_bps`) | 50.00 | 280.00 | +230.00 | bps（占预算） |" in md
    assert "| 其他未委托缺口 (`other_gap_bps`) | 30.00 | 110.00 | +80.00 | bps（占预算） |" in md
    assert "| 已委托未成交 (`unfilled_bps`) | 200.00 | 300.00 | +100.00 | bps（占预算） |" in md
    assert "正式预算减稳定预算为 -200,000.00 元（稳定 500,000.00 元，正式 300,000.00 元）。" in md


def test_shadow_production_banner_at_top_and_extra_fields_allowed():
    report = _comparison_report(
        extra_top="ignored",
        order_details=[{"symbol": "000001.SZ", "status": "filled"}],
    )
    report["sides"][0]["source"] = "sim_ledger"
    report["sides"][0]["extra_side"] = 123
    report["sides"][1]["source"] = "shadow"
    report["sides"][1]["mode"] = "shadow"
    report["sides"][1]["metrics"]["extra_metric"] = 999
    report["differences"]["extra_diff"] = 1.23
    report["signals"][0]["name"] = "平安银行"
    report["signals"][0]["observations"][0]["score"] = 0.91

    md = render_markdown(report)
    lines = md.splitlines()
    assert lines[0] == "# 同版本日对照 · small_cap_v5_blend50（2026-12-23）"
    assert lines[2] == "> **正式侧为影子推演，未接入正式委托。**"
    assert "：" not in md
    assert "；" not in md


def test_render_candidate_report_shared_account_warning_and_no_formal_diff():
    report = _candidate_report(shared_account=True, extra_field="ok")
    report["sides"][0]["source"] = "shadow"
    report["signals"][0]["extra"] = True

    md = render_markdown(report)

    assert md.startswith("# 候选独立日报 · small_cap_v5_blend50（2026-12-23）\n")
    assert "共用模拟账户" in md
    assert "**警示**" in md
    assert "：" not in md
    assert "；" not in md
    assert "`candidate-small`" in md
    assert "`v2026.12.24-rc1`" in md
    assert "| 000001.SZ | 1 | 买入 | 25.00% |" in md
    assert "| 000002.SZ | — | — | — |" in md
    assert "| 执行滑点 (`slippage_bps`) | -1.25 | bps（占参考成交额） | 正为不利，负为有利（越低越好） |" in md
    assert "| 当日收益 (`return_bps`) | -10.50 | bps | 正为盈利，负为亏损（越高越好） |" in md
    assert "| 人工保护拦截 (`protected_bps`) | 0.00 | bps（占预算） |" in md

    assert "差值" not in md
    assert "正式" not in md
    assert "production" not in md


def test_render_candidate_report_isolated_account_omits_shared_warning():
    md = render_markdown(_candidate_report(shared_account=False))
    assert "共用模拟账户" not in md
    assert "差值" not in md
    assert "正式" not in md


def test_missing_values_render_as_em_dash_and_zero_is_not_missing():
    report = _comparison_report()
    report["sides"][0]["model_sha256"] = None
    report["sides"][0]["parameters_sha256"] = ""
    report["sides"][0]["data_cutoff"] = None
    report["sides"][0]["budget"] = None
    report["sides"][1]["budget"] = 0.0
    report["sides"][0]["metrics"] = {k: None for k in _full_metrics()}
    report["sides"][1]["metrics"] = {k: 0.0 for k in _full_metrics()}
    report["sides"][1]["metrics"]["slippage_bps"] = -0.0
    report["differences"] = {k: None for k in _full_metrics()}
    report["differences"]["return_bps"] = -0.0
    report["signals"] = [
        {
            "symbol": "600000.SH",
            "observations": [
                {"rank": None, "signal": "none", "target_weight": None},
                {"rank": None, "signal": "none", "target_weight": 0.0},
            ],
        },
        {
            "symbol": "600001.SH",
            "observations": [None, None],
        },
    ]

    md = render_markdown(report)

    assert f"| 模型 SHA256 | {MISSING} |" in md
    assert f"| 参数 SHA256 | {MISSING} |" in md
    assert f"| 数据时点 | {MISSING} |" in md
    assert f"| 预算（元） | {MISSING} | 0.00 |" in md
    assert f"| 参考委托 (`ordered_bps`) | {MISSING} | 0.00 | {MISSING} |" in md
    assert f"| 成交率 (`fill_rate`) | {MISSING} | 0.00% | {MISSING} |" in md
    assert f"| 单位净值 (`nav`) | {MISSING} | 0.0000 | {MISSING} |" in md
    assert f"| 当日收益 (`return_bps`) | {MISSING} | 0.00 | 0.00 |" in md
    assert "-0.00" not in md
    assert "| **600000.SH** | — | — | 无信号 | 无信号 | — | 0.00% | **权重 —→0.00%** |" in md
    assert "| 600001.SH | — | — | — | — | — | — | 双侧缺失 |" in md
    assert f"正式预算减稳定预算为 {MISSING}（稳定 {MISSING} 元，正式 0.00 元）。" in md


def test_comparison_empty_signals_and_pairing_mismatch_notice():
    report = _comparison_report(signals=[])
    report["sides"][1]["release"] = "v2026.12.24"
    report["sides"][1]["data_cutoff"] = "2026-12-23T09:00:00+08:00"

    md = render_markdown(report)
    assert "本日无信号记录。" in md
    assert "双侧在发布版本、数据时点上不一致。" in md
    assert "：" not in md
    assert "；" not in md


def test_comparison_identical_signals_and_tiny_weight_delta():
    report = _comparison_report(
        signals=[
            {
                "symbol": "000001.SZ",
                "observations": [
                    {"rank": 1, "signal": "buy", "target_weight": 0.2},
                    {"rank": 1, "signal": "buy", "target_weight": 0.2},
                ],
            }
        ]
    )
    md = render_markdown(report)
    assert "双侧排序、信号与目标权重无变化" in md

    report["signals"][0]["observations"][1]["target_weight"] = 0.20001
    md_tiny = render_markdown(report)
    assert "+<0.01pct" in md_tiny

    report["signals"][0]["observations"][0]["rank"] = 1
    report["signals"][0]["observations"][1]["rank"] = 4
    md_drop = render_markdown(report)
    assert "排序 1→4（降3位）" in md_drop


def test_markdown_cell_escaping():
    report = _candidate_report(shared_account=False)
    report["sides"][0]["instance_id"] = "cand|1\nline2"
    report["signals"] = [
        {
            "symbol": "000001|SZ",
            "observations": [{"rank": 1, "signal": "buy", "target_weight": 0.1}],
        }
    ]
    md = render_markdown(report)
    assert "`cand\\|1 line2`" in md
    assert "| 000001\\|SZ | 1 | 买入 | 10.00% |" in md


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (lambda r: r.update(kind="shadow"), "kind"),
        (lambda r: r.update(kind=None), "kind"),
        (lambda r: r["sides"].__setitem__(0, _side("candidate")), "stable.*production"),
        (lambda r: r["sides"].__setitem__(1, _side("candidate")), "stable.*production"),
        (lambda r: r["sides"].append(_side("candidate")), "stable.*production"),
        (lambda r: r["sides"].reverse(), "stable.*production"),
        (lambda r: r["sides"].__setitem__(1, _side("stable")), "stable.*production"),
        (lambda r: r["sides"].pop(), "stable.*production"),
        (lambda r: r.update(differences=None), "differences"),
        (lambda r: r.update(differences=[]), "differences"),
        (lambda r: r.update(shared_account="yes"), "shared_account"),
        (lambda r: r.update(shared_account=1), "shared_account"),
        (lambda r: r["signals"][0]["observations"].pop(), "observations"),
        (lambda r: r["signals"][0]["observations"][0].update(signal="short"), "signal"),
        (lambda r: r["sides"][0]["metrics"].update(nav=True), "nav"),
        (lambda r: r["sides"][0]["metrics"].update(nav=math.nan), "nav"),
        (lambda r: r["sides"][0]["metrics"].update(nav=math.inf), "nav"),
        (lambda r: r["differences"].update(fees_bps=False), "fees_bps"),
        (lambda r: r["sides"][0].update(budget=True), "budget"),
        (lambda r: r["signals"][0]["observations"][0].update(rank=True), "rank"),
        (lambda r: r["signals"][0]["observations"][0].update(target_weight=math.nan), "target_weight"),
    ],
)
def test_comparison_defensive_validation(mutator, match):
    report = _comparison_report()
    mutator(report)
    with pytest.raises(ValueError, match=match):
        render_markdown(report)


@pytest.mark.parametrize(
    ("mutator", "match"),
    [
        (lambda r: r.update(differences={}), "differences"),
        (lambda r: r.update(differences={"nav": 0.0}), "differences"),
        (lambda r: r["sides"].__setitem__(0, _side("stable")), "candidate"),
        (lambda r: r["sides"].__setitem__(0, _side("production")), "candidate"),
        (lambda r: r["sides"].append(_side("production")), "candidate"),
        (lambda r: r["sides"].append(_side("candidate")), "candidate"),
        (lambda r: r["sides"].clear(), "candidate"),
        (lambda r: r["signals"][0]["observations"].append(None), "observations"),
    ],
)
def test_candidate_defensive_validation(mutator, match):
    report = _candidate_report()
    mutator(report)
    with pytest.raises(ValueError, match=match):
        render_markdown(report)


def test_top_level_and_side_structural_validation():
    with pytest.raises(ValueError, match="dict"):
        render_markdown([])  # type: ignore[arg-type]

    report = _candidate_report()
    del report["shared_account"]
    with pytest.raises(ValueError, match="missing required key"):
        render_markdown(report)

    report = _candidate_report()
    del report["sides"][0]["metrics"]
    with pytest.raises(ValueError, match="missing required key"):
        render_markdown(report)
