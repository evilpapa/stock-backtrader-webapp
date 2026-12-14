"""策略与基准的百分比累计收益、动态回撤对比 ECharts 配置构造器。"""

from __future__ import annotations

import pandas as pd

_COMPARISON_SERIES_STYLES = {
	"strategy": {
		"color": "#ef4444",
		"width": 2.0,
		"return_area": {
			"color": {
				"type": "linear",
				"x": 0,
				"y": 0,
				"x2": 0,
				"y2": 1,
				"colorStops": [
					{"offset": 0, "color": "rgba(239, 68, 68, 0.16)"},
					{"offset": 1, "color": "rgba(239, 68, 68, 0.01)"},
				],
			}
		},
		"drawdown_area": {"color": "rgba(239, 68, 68, 0.14)", "origin": "auto"},
	},
	"benchmark": {
		"color": "#2563eb",
		"width": 1.9,
		"return_area": None,
		"drawdown_area": {"color": "rgba(37, 99, 235, 0.12)", "origin": "auto"},
	},
	"excess": {
		"color": "#f59e0b",
		"width": 1.8,
		"return_area": None,
		"drawdown_area": None,
	},
}


def _comparison_mark_line(last_value: float | None, color: str) -> dict | None:
	"""为对比曲线生成末值水平虚线及右侧彩色标签。"""
	if last_value is None:
		return None
	return {
		"silent": True,
		"symbol": ["none", "none"],
		"animation": False,
		"lineStyle": {"type": "dashed", "color": color, "width": 1.1, "opacity": 0.85},
		"label": {
			"show": True,
			"position": "end",
			"distance": 6,
			"formatter": f"{last_value:.1f}%",
			"backgroundColor": color,
			"color": "#ffffff",
			"fontSize": 11,
			"fontWeight": 600,
			"padding": [4, 8],
			"borderRadius": 4,
		},
		"data": [{"yAxis": round(last_value, 4)}],
	}


_BENCHMARK_PALETTE = [
	("#2563eb", "rgba(37, 99, 235, 0.12)"),
	("#8b5cf6", "rgba(139, 92, 246, 0.10)"),
	("#0891b2", "rgba(8, 145, 178, 0.10)"),
	("#10b981", "rgba(16, 185, 129, 0.10)"),
	("#6366f1", "rgba(99, 102, 241, 0.10)"),
]

_EXCESS_PALETTE = [
	"#f59e0b",
	"#ec4899",
	"#84cc16",
	"#14b8a6",
]


def _series_style(role: str, role_index: int) -> dict:
	"""按序列角色与同角色序号返回颜色、线宽及面积填充样式。"""
	if role == "strategy":
		return _COMPARISON_SERIES_STYLES["strategy"]
	if role == "excess":
		color = _EXCESS_PALETTE[role_index % len(_EXCESS_PALETTE)]
		return {"color": color, "width": 1.8, "return_area": None, "drawdown_area": None}
	color, dd_fill = _BENCHMARK_PALETTE[role_index % len(_BENCHMARK_PALETTE)]
	return {
		"color": color,
		"width": 1.9,
		"return_area": None,
		"drawdown_area": {"color": dd_fill, "origin": "auto"},
	}


def _build_percent_comparison_chart(
	df: pd.DataFrame,
	series_specs: list[tuple[str, str, str]],
	*,
	is_drawdown: bool = False,
) -> dict:
	"""构建右侧百分比坐标轴、末值虚线标签和底部缩略滑块的 ECharts 对比曲线配置。

	Args:
		df: 包含 Date 列及百分比数值列（如 114.0 表示 114.0%）的数据表。
		series_specs: ``(column_name, display_name, role)`` 列表，role 取 ``strategy`` / ``benchmark`` / ``excess``。
		is_drawdown: 为真时 Y 轴上限固定为 0 并使用回撤填充样式。
	"""
	x_dates = pd.to_datetime(df["Date"]).dt.strftime("%Y-%m-%d").tolist()
	series_list: list[dict] = []
	role_counts: dict[str, int] = {}
	for column, label, role in series_specs:
		if column not in df.columns:
			continue
		role_index = role_counts.get(role, 0)
		role_counts[role] = role_index + 1
		style = _series_style(role, role_index)
		numeric = pd.to_numeric(df[column], errors="coerce")
		pairs: list[list[object]] = []
		last_finite: float | None = None
		for date_str, val in zip(x_dates, numeric):
			if pd.isna(val):
				pairs.append([date_str, None])
			else:
				num = round(float(val), 4)
				pairs.append([date_str, num])
				last_finite = num
		item: dict = {
			"name": label,
			"type": "line",
			"data": pairs,
			"showSymbol": False,
			"smooth": False,
			"lineStyle": {"color": style["color"], "width": style["width"]},
			"itemStyle": {"color": style["color"]},
		}
		area_style = style["drawdown_area"] if is_drawdown else style["return_area"]
		if area_style is not None:
			item["areaStyle"] = area_style
		mark_line = _comparison_mark_line(last_finite, style["color"])
		if mark_line is not None:
			item["markLine"] = mark_line
		series_list.append(item)

	yaxis: dict = {
		"type": "value",
		"position": "right",
		"scale": True,
		"axisLine": {"show": False},
		"axisTick": {"show": False},
		"axisLabel": {"color": "#475569", "fontSize": 12, "formatter": "{value}%"},
		"splitLine": {"show": True, "lineStyle": {"color": "#f1f5f9", "width": 1}},
	}
	if is_drawdown:
		yaxis["max"] = 0

	return {
		"animation": False,
		"backgroundColor": "#ffffff",
		"grid": {"left": 16, "right": 76, "top": 20, "bottom": 72, "containLabel": False},
		"legend": {"show": False},
		"tooltip": {
			"trigger": "axis",
			"backgroundColor": "rgba(255, 255, 255, 0.96)",
			"borderColor": "#e2e8f0",
			"borderWidth": 1,
			"textStyle": {"color": "#0f172a", "fontSize": 12},
			"axisPointer": {
				"type": "line",
				"lineStyle": {"color": "#cbd5e1", "type": "dashed"},
			},
		},
		"xAxis": {
			"type": "category",
			"boundaryGap": False,
			"data": x_dates,
			"axisLine": {"show": False},
			"axisTick": {"show": False},
			"axisLabel": {"color": "#475569", "fontSize": 12, "fontWeight": 500, "hideOverlap": True},
			"splitLine": {"show": True, "lineStyle": {"color": "#f8fafc", "width": 1}},
		},
		"yAxis": yaxis,
		"dataZoom": [
			{"type": "inside", "start": 0, "end": 100},
			{
				"type": "slider",
				"start": 0,
				"end": 100,
				"height": 34,
				"bottom": 8,
				"borderColor": "#e2e8f0",
				"backgroundColor": "#ffffff",
				"fillerColor": "rgba(148, 163, 184, 0.16)",
				"dataBackground": {
					"lineStyle": {"color": "#94a3b8", "width": 1.2},
					"areaStyle": {"color": "rgba(148, 163, 184, 0.08)"},
				},
				"selectedDataBackground": {
					"lineStyle": {"color": "#64748b", "width": 1.4},
					"areaStyle": {"color": "rgba(100, 116, 139, 0.10)"},
				},
				"handleIcon": "circle",
				"handleSize": "80%",
				"handleStyle": {
					"color": "#ffffff",
					"borderColor": "#cbd5e1",
					"borderWidth": 1.5,
					"shadowBlur": 4,
					"shadowColor": "rgba(15, 23, 42, 0.12)",
				},
				"moveHandleSize": 0,
				"showDetail": False,
			},
		],
		"series": series_list,
	}


def build_return_comparison_chart(
	df: pd.DataFrame,
	series_specs: list[tuple[str, str, str]],
) -> dict:
	"""构建“策略 vs 基准累计收益”ECharts 配置。"""
	return _build_percent_comparison_chart(df, series_specs, is_drawdown=False)


def build_drawdown_comparison_chart(
	df: pd.DataFrame,
	series_specs: list[tuple[str, str, str]],
) -> dict:
	"""构建“策略 vs 基准回撤”ECharts 配置。"""
	return _build_percent_comparison_chart(df, series_specs, is_drawdown=True)
