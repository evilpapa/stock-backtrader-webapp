"""Pure standard-library Markdown renderer for daily comparison and candidate reports."""
from __future__ import annotations

import math
from typing import Any, NamedTuple

MISSING = "—"

_VALID_KINDS = ("comparison", "candidate")
_SIGNAL_LABELS = {
    "buy": "买入",
    "sell": "卖出",
    "hold": "持有",
    "none": "无信号",
}
_REPORT_REQUIRED_KEYS = (
    "kind",
    "trade_date",
    "strategy_id",
    "sides",
    "differences",
    "signals",
    "shared_account",
)
_SIDE_REQUIRED_KEYS = (
    "role",
    "instance_id",
    "release",
    "model_sha256",
    "parameters_sha256",
    "data_cutoff",
    "budget",
    "metrics",
)


class _MetricSpec(NamedTuple):
    key: str
    label: str
    unit: str
    diff_unit: str
    direction: str
    fmt_kind: str


_CORE_METRICS: tuple[_MetricSpec, ...] = (
    _MetricSpec("ordered_bps", "参考委托", "bps（占预算）", "bps（占预算）", "越大表示委托占比越高", "bps"),
    _MetricSpec("filled_bps", "实际成交", "bps（占预算）", "bps（占预算）", "越大表示成交占比越高", "bps"),
    _MetricSpec("fill_rate", "成交率", "%", "pct", "越高越好（0%～100%）", "rate"),
    _MetricSpec("latency_ms", "执行延迟", "ms", "ms", "越低越好", "ms"),
    _MetricSpec("slippage_bps", "执行滑点", "bps（占参考成交额）", "bps（占参考成交额）", "正为不利，负为有利（越低越好）", "signed_bps"),
    _MetricSpec("fees_bps", "交易费用", "bps（占预算）", "bps（占预算）", "正为成本（越低越好）", "bps"),
    _MetricSpec("nav", "单位净值", "单位净值", "单位净值", "按权益与份额计算", "nav"),
    _MetricSpec("return_bps", "当日收益", "bps", "bps", "正为盈利，负为亏损（越高越好）", "signed_bps"),
)

_GAP_METRICS: tuple[_MetricSpec, ...] = (
    _MetricSpec("rounding_bps", "整手取整差额", "bps（占预算）", "bps（占预算）", "正为下取整，负为上取整", "bps"),
    _MetricSpec("protected_bps", "人工保护拦截", "bps（占预算）", "bps（占预算）", "为保护人工持仓而扣减", "bps"),
    _MetricSpec("other_gap_bps", "其他未委托缺口", "bps（占预算）", "bps（占预算）", "正为未委托，负值需核对重报", "bps"),
    _MetricSpec("unfilled_bps", "已委托未成交", "bps（占预算）", "bps（占预算）", "含已撤未成和拒单", "bps"),
)

_ALL_METRIC_KEYS = tuple(spec.key for spec in (_CORE_METRICS + _GAP_METRICS))


def _require_non_empty_str(value: Any, name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a non-empty string")
    return value


def _require_optional_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{name} must be a string or None")
    return value


def _require_optional_number(value: Any, name: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{name} must be a finite number or None")
    numeric = float(value)
    if not math.isfinite(numeric):
        raise ValueError(f"{name} must be a finite number or None")
    return numeric


def _require_optional_int(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"{name} must be an integer or None")
    return value


def _validate_metric_dict(data: Any, name: str) -> dict[str, float | None]:
    if not isinstance(data, dict):
        raise ValueError(f"{name} must be a dict")
    validated: dict[str, float | None] = {}
    for key in _ALL_METRIC_KEYS:
        validated[key] = _require_optional_number(data.get(key), f"{name}.{key}")
    return validated


def _validate_side(side: Any, index: int) -> dict[str, Any]:
    if not isinstance(side, dict):
        raise ValueError(f"sides[{index}] must be a dict")
    for key in _SIDE_REQUIRED_KEYS:
        if key not in side:
            raise ValueError(f"sides[{index}] missing required key: {key}")
    role = _require_non_empty_str(side["role"], f"sides[{index}].role")
    instance_id = _require_non_empty_str(side["instance_id"], f"sides[{index}].instance_id")
    release = _require_non_empty_str(side["release"], f"sides[{index}].release")
    model_sha256 = _require_optional_str(side["model_sha256"], f"sides[{index}].model_sha256")
    parameters_sha256 = _require_optional_str(
        side["parameters_sha256"], f"sides[{index}].parameters_sha256"
    )
    data_cutoff = _require_optional_str(side["data_cutoff"], f"sides[{index}].data_cutoff")
    budget = _require_optional_number(side["budget"], f"sides[{index}].budget")
    metrics = _validate_metric_dict(side["metrics"], f"sides[{index}].metrics")
    return {
        "role": role,
        "instance_id": instance_id,
        "release": release,
        "model_sha256": model_sha256,
        "parameters_sha256": parameters_sha256,
        "data_cutoff": data_cutoff,
        "budget": budget,
        "metrics": metrics,
        "source": side.get("source"),
    }


def _validate_signals(signals: Any, side_count: int) -> list[dict[str, Any]]:
    if not isinstance(signals, list):
        raise ValueError("signals must be a list")
    validated: list[dict[str, Any]] = []
    for idx, item in enumerate(signals):
        if not isinstance(item, dict):
            raise ValueError(f"signals[{idx}] must be a dict")
        if "symbol" not in item or "observations" not in item:
            raise ValueError(f"signals[{idx}] must contain symbol and observations")
        symbol = _require_non_empty_str(item["symbol"], f"signals[{idx}].symbol")
        observations = item["observations"]
        if not isinstance(observations, list) or len(observations) != side_count:
            raise ValueError(
                f"signals[{idx}].observations must be a list of length {side_count}"
            )
        parsed_obs: list[dict[str, Any] | None] = []
        for obs_idx, obs in enumerate(observations):
            if obs is None:
                parsed_obs.append(None)
                continue
            if not isinstance(obs, dict):
                raise ValueError(
                    f"signals[{idx}].observations[{obs_idx}] must be a dict or None"
                )
            rank = _require_optional_int(
                obs.get("rank"), f"signals[{idx}].observations[{obs_idx}].rank"
            )
            sig = obs.get("signal")
            if sig is not None and (not isinstance(sig, str) or sig not in _SIGNAL_LABELS):
                raise ValueError(
                    f"signals[{idx}].observations[{obs_idx}].signal must be one of "
                    f"{tuple(_SIGNAL_LABELS)} or None"
                )
            weight = _require_optional_number(
                obs.get("target_weight"),
                f"signals[{idx}].observations[{obs_idx}].target_weight",
            )
            parsed_obs.append({"rank": rank, "signal": sig, "target_weight": weight})
        validated.append({"symbol": symbol, "observations": parsed_obs})
    return validated


def _validate_report(
    report: Any,
) -> tuple[str, str, str, list[dict[str, Any]], dict[str, float | None] | None, list[dict[str, Any]], bool]:
    if not isinstance(report, dict):
        raise ValueError("report must be a dict")
    for key in _REPORT_REQUIRED_KEYS:
        if key not in report:
            raise ValueError(f"report missing required key: {key}")

    kind = report["kind"]
    if not isinstance(kind, str) or kind not in _VALID_KINDS:
        raise ValueError(f"kind must be one of {_VALID_KINDS}")

    trade_date = _require_non_empty_str(report["trade_date"], "trade_date")
    strategy_id = _require_non_empty_str(report["strategy_id"], "strategy_id")

    shared_account = report["shared_account"]
    if not isinstance(shared_account, bool):
        raise ValueError("shared_account must be a bool")

    raw_sides = report["sides"]
    if not isinstance(raw_sides, list):
        raise ValueError("sides must be a list")
    sides = [_validate_side(side, idx) for idx, side in enumerate(raw_sides)]
    roles = [side["role"] for side in sides]

    raw_differences = report["differences"]
    if kind == "comparison":
        if roles != ["stable", "production"]:
            raise ValueError(
                "comparison report requires sides with roles ['stable', 'production']; "
                f"got {roles}"
            )
        if raw_differences is None:
            raise ValueError("comparison report requires differences dict")
        differences: dict[str, float | None] | None = _validate_metric_dict(
            raw_differences, "differences"
        )
    else:
        if roles != ["candidate"]:
            raise ValueError(
                f"candidate report requires exactly one side with role 'candidate'; got {roles}"
            )
        if raw_differences is not None:
            raise ValueError("candidate report must set differences to None")
        differences = None

    signals = _validate_signals(report["signals"], len(sides))
    return kind, trade_date, strategy_id, sides, differences, signals, shared_account


def _escape_cell(text: str) -> str:
    return text.replace("|", "\\|").replace("\r\n", " ").replace("\n", " ").replace("\r", " ")


def _fmt_text(value: str | None, *, code: bool = False) -> str:
    if value is None or not value.strip():
        return MISSING
    escaped = _escape_cell(value.strip())
    if code:
        escaped = escaped.replace("`", "\\`")
        return f"`{escaped}`"
    return escaped


def _normalize_zero(value: float, decimals: int) -> float:
    return 0.0 if round(value, decimals) == 0 else value


def _fmt_number(
    value: float | None,
    decimals: int,
    *,
    signed: bool = False,
    comma: bool = False,
    suffix: str = "",
) -> str:
    if value is None:
        return MISSING
    normalized = _normalize_zero(value, decimals)
    comma_spec = "," if comma else ""
    sign_spec = "+" if signed and normalized != 0.0 else ""
    return f"{normalized:{sign_spec}{comma_spec}.{decimals}f}{suffix}"


def _fmt_metric(value: float | None, fmt_kind: str, *, is_diff: bool = False) -> str:
    if value is None:
        return MISSING
    if fmt_kind == "rate":
        suffix = "pct" if is_diff else "%"
        return _fmt_number(value * 100.0, 2, signed=is_diff, suffix=suffix)
    if fmt_kind == "nav":
        return _fmt_number(value, 4, signed=is_diff)
    if fmt_kind == "signed_bps":
        return _fmt_number(value, 2, signed=True)
    if fmt_kind in {"bps", "ms"}:
        return _fmt_number(value, 2, signed=is_diff)
    raise ValueError(f"unsupported metric format kind: {fmt_kind}")


def _fmt_rank(value: int | None) -> str:
    return MISSING if value is None else str(value)


def _fmt_signal(value: str | None) -> str:
    return MISSING if value is None else _SIGNAL_LABELS[value]


def _fmt_weight(value: float | None) -> str:
    if value is None:
        return MISSING
    return _fmt_number(value * 100.0, 2, suffix="%")


def _describe_signal_change(
    stable_obs: dict[str, Any] | None,
    prod_obs: dict[str, Any] | None,
) -> tuple[bool, set[str], str]:
    if stable_obs is None and prod_obs is None:
        return False, set(), "双侧缺失"
    if stable_obs is None:
        return True, {"missing_side"}, "**正式新增（稳定缺失）**"
    if prod_obs is None:
        return True, {"missing_side"}, "**正式缺失（稳定存在）**"

    parts: list[str] = []
    categories: set[str] = set()

    s_rank = stable_obs["rank"]
    p_rank = prod_obs["rank"]
    if s_rank != p_rank:
        categories.add("rank")
        if s_rank is not None and p_rank is not None:
            delta = p_rank - s_rank
            direction = f"升{-delta}位" if delta < 0 else f"降{delta}位"
            parts.append(f"排序 {s_rank}→{p_rank}（{direction}）")
        else:
            parts.append(f"排序 {_fmt_rank(s_rank)}→{_fmt_rank(p_rank)}")

    s_sig = stable_obs["signal"]
    p_sig = prod_obs["signal"]
    if s_sig != p_sig:
        categories.add("signal")
        parts.append(f"信号 {_fmt_signal(s_sig)}→{_fmt_signal(p_sig)}")

    s_weight = stable_obs["target_weight"]
    p_weight = prod_obs["target_weight"]
    if (s_weight is None) != (p_weight is None):
        categories.add("weight")
        parts.append(f"权重 {_fmt_weight(s_weight)}→{_fmt_weight(p_weight)}")
    elif s_weight is not None and p_weight is not None and abs(p_weight - s_weight) > 1e-9:
        categories.add("weight")
        delta_pp = (p_weight - s_weight) * 100.0
        if round(delta_pp, 2) == 0:
            sign = "+" if delta_pp > 0 else "-"
            delta_text = f"{sign}<0.01pct"
        else:
            delta_text = _fmt_number(delta_pp, 2, signed=True, suffix="pct")
        parts.append(f"权重 {_fmt_weight(s_weight)}→{_fmt_weight(p_weight)}（{delta_text}）")

    if not parts:
        return False, set(), "一致"
    return True, categories, f"**{'，'.join(parts)}**"


def _render_metadata_section(kind: str, sides: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    if kind == "comparison":
        stable, prod = sides
        lines.append("## 配对与实例信息")
        lines.append("")
        lines.append("| 字段 | 稳定模拟（stable） | 正式（production） |")
        lines.append("| --- | --- | --- |")
        rows = (
            ("实例 ID", _fmt_text(stable["instance_id"], code=True), _fmt_text(prod["instance_id"], code=True)),
            ("发布版本", _fmt_text(stable["release"], code=True), _fmt_text(prod["release"], code=True)),
            ("模型 SHA256", _fmt_text(stable["model_sha256"], code=True), _fmt_text(prod["model_sha256"], code=True)),
            ("参数 SHA256", _fmt_text(stable["parameters_sha256"], code=True), _fmt_text(prod["parameters_sha256"], code=True)),
            ("数据时点", _fmt_text(stable["data_cutoff"], code=True), _fmt_text(prod["data_cutoff"], code=True)),
            ("预算（元）", _fmt_number(stable["budget"], 2, comma=True), _fmt_number(prod["budget"], 2, comma=True)),
        )
        for label, s_val, p_val in rows:
            lines.append(f"| {label} | {s_val} | {p_val} |")

        pair_fields = (
            ("release", "发布版本"),
            ("model_sha256", "模型 SHA256"),
            ("parameters_sha256", "参数 SHA256"),
            ("data_cutoff", "数据时点"),
        )
        mismatched = [label for key, label in pair_fields if stable[key] != prod[key]]
        lines.append("")
        if mismatched:
            lines.append(f"- **配对差异** 双侧在{'、'.join(mismatched)}上不一致。")
        elif any(stable[key] is None for key, _ in pair_fields):
            lines.append(f"- 已提供配对字段在双侧一致，缺失项以 `{MISSING}` 表示。")
        else:
            lines.append("- 发布版本、模型 SHA256、参数 SHA256 与数据时点在双侧一致。")
    else:
        cand = sides[0]
        lines.append("## 候选实例信息")
        lines.append("")
        lines.append("| 字段 | 候选模拟（candidate） |")
        lines.append("| --- | --- |")
        rows = (
            ("实例 ID", _fmt_text(cand["instance_id"], code=True)),
            ("发布版本", _fmt_text(cand["release"], code=True)),
            ("模型 SHA256", _fmt_text(cand["model_sha256"], code=True)),
            ("参数 SHA256", _fmt_text(cand["parameters_sha256"], code=True)),
            ("数据时点", _fmt_text(cand["data_cutoff"], code=True)),
            ("预算（元）", _fmt_number(cand["budget"], 2, comma=True)),
        )
        for label, c_val in rows:
            lines.append(f"| {label} | {c_val} |")
    return lines


def _render_signals_section(kind: str, signals: list[dict[str, Any]]) -> list[str]:
    lines: list[str] = []
    if kind == "comparison":
        lines.append("## 信号、排序与目标权重对照")
        lines.append("")
        if not signals:
            lines.append("本日无信号记录。")
            return lines

        changed_count = 0
        rank_changes = 0
        signal_changes = 0
        weight_changes = 0
        missing_side_changes = 0
        table_rows: list[str] = []

        for item in signals:
            symbol = _escape_cell(item["symbol"])
            stable_obs, prod_obs = item["observations"]
            changed, categories, summary = _describe_signal_change(stable_obs, prod_obs)
            if changed:
                changed_count += 1
                if "rank" in categories:
                    rank_changes += 1
                if "signal" in categories:
                    signal_changes += 1
                if "weight" in categories:
                    weight_changes += 1
                if "missing_side" in categories:
                    missing_side_changes += 1

            sym_cell = f"**{symbol}**" if changed else symbol
            s_rank = _fmt_rank(stable_obs["rank"]) if stable_obs is not None else MISSING
            p_rank = _fmt_rank(prod_obs["rank"]) if prod_obs is not None else MISSING
            s_sig = _fmt_signal(stable_obs["signal"]) if stable_obs is not None else MISSING
            p_sig = _fmt_signal(prod_obs["signal"]) if prod_obs is not None else MISSING
            s_wt = _fmt_weight(stable_obs["target_weight"]) if stable_obs is not None else MISSING
            p_wt = _fmt_weight(prod_obs["target_weight"]) if prod_obs is not None else MISSING
            table_rows.append(
                f"| {sym_cell} | {s_rank} | {p_rank} | {s_sig} | {p_sig} | {s_wt} | {p_wt} | {summary} |"
            )

        if changed_count:
            lines.append(
                f"共 {len(signals)} 只标的，其中 **{changed_count} 只存在变化**"
                f"（排序变化 {rank_changes} 只、信号变化 {signal_changes} 只、"
                f"权重变化 {weight_changes} 只、单侧缺失 {missing_side_changes} 只）。"
                "权重单位为 `%`，方向为正式相对稳定，`pct` 表示百分点。"
            )
        else:
            lines.append(
                f"共 {len(signals)} 只标的，双侧排序、信号与目标权重无变化。权重单位为 `%`。"
            )
        lines.append("")
        lines.append(
            "| 标的 | 稳定排序 | 正式排序 | 稳定信号 | 正式信号 | 稳定目标权重（%） | 正式目标权重（%） | 变化说明（正式相对稳定） |"
        )
        lines.append("| --- | --- | --- | --- | --- | --- | --- | --- |")
        lines.extend(table_rows)
    else:
        lines.append("## 候选信号、排序与目标权重")
        lines.append("")
        if not signals:
            lines.append("本日无信号记录。")
            return lines
        lines.append(f"共 {len(signals)} 只标的。权重单位为 `%`。")
        lines.append("")
        lines.append("| 标的 | 排序 | 信号 | 目标权重（%） |")
        lines.append("| --- | --- | --- |")
        for item in signals:
            symbol = _escape_cell(item["symbol"])
            obs = item["observations"][0]
            if obs is None:
                lines.append(f"| {symbol} | {MISSING} | {MISSING} | {MISSING} |")
            else:
                lines.append(
                    f"| {symbol} | {_fmt_rank(obs['rank'])} | {_fmt_signal(obs['signal'])} | "
                    f"{_fmt_weight(obs['target_weight'])} |"
                )
    return lines


def _render_metrics_table(
    kind: str,
    specs: tuple[_MetricSpec, ...],
    sides: list[dict[str, Any]],
    differences: dict[str, float | None] | None,
    first_col_title: str,
) -> list[str]:
    lines: list[str] = []
    if kind == "comparison":
        assert differences is not None
        stable_metrics = sides[0]["metrics"]
        prod_metrics = sides[1]["metrics"]
        lines.append(
            f"| {first_col_title} | 稳定模拟 | 正式 | 差值（正式 - 稳定） | 单位 | 方向说明 |"
        )
        lines.append("| --- | --- | --- | --- | --- | --- |")
        for spec in specs:
            s_val = _fmt_metric(stable_metrics[spec.key], spec.fmt_kind)
            p_val = _fmt_metric(prod_metrics[spec.key], spec.fmt_kind)
            d_val = _fmt_metric(differences[spec.key], spec.fmt_kind, is_diff=True)
            unit = (
                spec.unit
                if spec.unit == spec.diff_unit
                else f"{spec.unit}（差值为 {spec.diff_unit}）"
            )
            lines.append(
                f"| {spec.label} (`{spec.key}`) | {s_val} | {p_val} | {d_val} | {unit} | {spec.direction} |"
            )
    else:
        cand_metrics = sides[0]["metrics"]
        lines.append(f"| {first_col_title} | 候选值 | 单位 | 方向说明 |")
        lines.append("| --- | --- | --- | --- |")
        for spec in specs:
            c_val = _fmt_metric(cand_metrics[spec.key], spec.fmt_kind)
            lines.append(
                f"| {spec.label} (`{spec.key}`) | {c_val} | {spec.unit} | {spec.direction} |"
            )
    return lines


def _render_budget_diff_note(sides: list[dict[str, Any]]) -> str:
    stable_budget = sides[0]["budget"]
    prod_budget = sides[1]["budget"]
    if stable_budget is None or prod_budget is None:
        return (
            f"- 正式预算减稳定预算为 {MISSING}"
            f"（稳定 {_fmt_number(stable_budget, 2, comma=True)} 元，"
            f"正式 {_fmt_number(prod_budget, 2, comma=True)} 元）。"
        )
    diff = prod_budget - stable_budget
    return (
        f"- 正式预算减稳定预算为 {_fmt_number(diff, 2, signed=True, comma=True)} 元"
        f"（稳定 {_fmt_number(stable_budget, 2, comma=True)} 元，"
        f"正式 {_fmt_number(prod_budget, 2, comma=True)} 元）。"
    )


SOURCES = {"simulation": "稳定模拟", "shadow": "影子推演", "paper": "独立纸盘", "shared": "共用模拟账户"}


def _number(value):
    return MISSING if value is None else _fmt_number(value, 6, comma=True).rstrip("0").rstrip(".")


def _execution_details(report):
    lines = [""]
    if report["kind"] == "comparison":
        impacts = report["filled_attribution"]
        labels = dict(planned_bps="取整前计划", rounding_bps="整手取整", protected_bps="人工保护",
                      other_gap_bps="其他委托差额", unfilled_bps="未成交")
        lines.extend(["## 成交占预算比例的变化", "",
                      "按参考价计算，每项表示对成交占比的影响，正数增加成交占比。"
                      "下表不用于解释净值收益。", "",
                      "| 项目 | 影响（基点） |", "| --- | ---: |"])
        for key, label in labels.items():
            lines.append(f"| {label} | {impacts[key]:+.2f} |")
        lines.extend([f"| **合计** | **{report['differences']['filled_bps']:+.2f}** |", ""])
        if report["order_changes"]:
            lines.extend(["### 逐证券对照（占预算基点）", "",
                          "| 证券 | 方向 | 稳定委托 | 影子委托 | 委托差 | 稳定成交 | 影子成交 | 成交差 |",
                          "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: |"])
            for row in report["order_changes"]:
                values = [*row["ordered_bps"], row["ordered_delta_bps"], *row["filled_bps"], row["filled_delta_bps"]]
                direction = "买" if row["side"] == "buy" else "卖"
                lines.append("| " + " | ".join([row["symbol"], direction, *map(_number, values)]) + " |")
            lines.append("")
    lines.extend(["## 数据来源与执行明细", ""])
    for side in report["sides"]:
        lines.extend([f"### {side['instance_id']} · {SOURCES[side['source']]}", "",
                      f"决策数据 SHA-256 `{side['data_sha256']}`", "",
                      f"上个交易日 {side['previous_trade_date'] or '—'}，单位净值 {_number(side['previous_nav'])}。", ""])
        if not side["orders"]:
            lines.extend(["当日无交易计划。", ""])
            continue
        lines.extend(["| 证券 | 方向 | 参考价 | 未取整股数 | 取整后 | 人工保护扣减 | 委托 | 成交 | 均价 | 费用（元） | 延迟（ms） |",
                      "| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |"])
        for order in side["orders"]:
            numbers = [_number(order[k]) for k in ("reference_price", "desired_qty", "rounded_qty",
                       "protected_qty", "ordered_qty", "filled_qty", "avg_price", "fees", "latency_ms")]
            direction = "买" if order["side"] == "buy" else "卖"
            lines.append("| " + " | ".join([order["symbol"], direction, *numbers]) + " |")
        lines.append("")
    return lines


def render_markdown(report: dict[str, Any]) -> str:
    """Render a daily stable-vs-production comparison or standalone candidate report as Markdown."""
    kind, trade_date, strategy_id, sides, differences, signals, shared_account = _validate_report(
        report
    )

    sections: list[str] = []
    if kind == "comparison":
        sections.append(f"# 同版本日对照 · {strategy_id}（{trade_date}）")
        if sides[1]["source"] == "shadow":
            sections.append("")
            sections.append("> **正式侧为影子推演，未接入正式委托。**")
        sections.append("")
        sections.append(
            f"> 本报告对照稳定模拟（stable）与正式（production）同版本表现，不含候选版。"
            f"差值均按正式减稳定计算，缺失项以 `{MISSING}` 表示。"
        )
        if shared_account:
            sections.append("")
            sections.append(
                "> 模拟侧共用模拟账户，解读资金与成交差异时请结合同账户其他实例状态。"
            )
    else:
        sections.append(f"# 候选独立日报 · {strategy_id}（{trade_date}）")
        sections.append("")
        sections.append(
            f"> 本报告为候选版独立日报，仅记录候选实例自身表现，不混入稳定对照。"
            f"缺失项以 `{MISSING}` 表示。"
        )
        if shared_account:
            sections.append("")
            sections.append(
                "> **警示** 当前候选实例与其他模拟实例共用模拟账户，"
                "资金、持仓及成交结果可能受同账户其他实例影响，请谨慎解读。"
            )

    sections.append("")
    sections.extend(_render_metadata_section(kind, sides))

    sections.append("")
    sections.extend(_render_signals_section(kind, signals))

    sections.append("")
    if kind == "comparison":
        sections.append("## 执行与净值对照")
        sections.append("")
        sections.append("差值方向统一为正式减稳定。")
    else:
        sections.append("## 执行与净值指标")
    sections.append("")
    sections.extend(_render_metrics_table(kind, _CORE_METRICS, sides, differences, "指标"))

    sections.append("")
    if kind == "comparison":
        sections.append("## 偏差归因与资金差异")
        sections.append("")
        sections.append("单独记录整手取整、人工保护、其他未委托、未成交及预算规模差异，差值方向统一为正式减稳定。")
    else:
        sections.append("## 偏差归因分解")
    sections.append("")
    sections.extend(_render_metrics_table(kind, _GAP_METRICS, sides, differences, "偏差项"))

    if kind == "comparison":
        sections.append("")
        sections.append(_render_budget_diff_note(sides))

    if all("orders" in side for side in report["sides"]):
        sections.extend(_execution_details(report))
    return "\n".join(sections).rstrip() + "\n"
