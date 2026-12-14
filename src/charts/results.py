import pandas as pd
from pyecharts import options as opts
from pyecharts.charts import Bar, Line

from .comparison import build_drawdown_comparison_chart, build_return_comparison_chart


def draw_result_bar(df: pd.DataFrame, n_scors: int = 3) -> Bar:
	"""将参数扫描结果绘制为柱状图，末尾 n_scors 列作为评分指标。"""
	params_columns = df.columns[:-n_scors]
	scores_columns = df.columns[-n_scors:]
	# 多个参数列合并为 x 轴标签，方便对比不同参数组合的绩效。
	x_data = (
		df[params_columns]
		.apply(
			lambda x: "\n".join([f"{name}_{value}" for name, value in zip(params_columns, x)]),
			axis=1,
		)
		.values.tolist()
	)
	bar = (
		Bar()
		.add_xaxis(x_data)
		.set_global_opts(
			tooltip_opts=opts.TooltipOpts(trigger="axis"),
			legend_opts=opts.LegendOpts(selected_mode="single"),
		)
	)
	for col in scores_columns:
		bar.add_yaxis(col, df[col].values.tolist())
	# 在每个指标序列上标注最大值和最小值，快速定位最优和最差组合。
	bar.set_series_opts(
		label_opts=opts.LabelOpts(is_show=False),
		markpoint_opts=opts.MarkPointOpts(
			data=[
				opts.MarkPointItem(type_="max", name="最大值"),
				opts.MarkPointItem(type_="min", name="最小值"),
			]
		),
	)

	return bar


def draw_multi_line(df: pd.DataFrame, title: str = "") -> Line:
	"""绘制带缩放控件的多序列折线图，要求日期列名为 Date。"""
	x_data = pd.to_datetime(df["Date"]).dt.strftime("%Y-%m-%d").tolist()
	line = (
		Line()
		.add_xaxis(x_data)
		.set_global_opts(
			title_opts=opts.TitleOpts(title=title),
			tooltip_opts=opts.TooltipOpts(trigger="axis"),
			legend_opts=opts.LegendOpts(type_="scroll", pos_top="8%"),
			# pyecharts 默认缩放窗口是 20%~80%，会裁掉最新一段数据；这里显式展示全区间。
			datazoom_opts=[
				opts.DataZoomOpts(type_="inside", range_start=0, range_end=100),
				opts.DataZoomOpts(type_="slider", range_start=0, range_end=100),
			],
			yaxis_opts=opts.AxisOpts(is_scale=True),
		)
	)
	for column in df.columns:
		if column == "Date":
			continue
		# 非日期列均视作需要展示的指标序列；缺失值转为 None 避免 ECharts JSON 出现 NaN。
		series = pd.to_numeric(df[column], errors="coerce").round(6)
		values = [None if pd.isna(v) else float(v) for v in series]
		line.add_yaxis(
			column,
			values,
			is_smooth=True,
			is_symbol_show=False,
			label_opts=opts.LabelOpts(is_show=False),
		)
	return line


def draw_weight_area(df: pd.DataFrame) -> Line:
	"""绘制每日资产权重堆叠面积图。"""
	plot_df = df.drop(columns=["权重合计"], errors="ignore")
	x_data = pd.to_datetime(plot_df["Date"]).dt.strftime("%Y-%m-%d").tolist()
	line = (
		Line()
		.add_xaxis(x_data)
		.set_global_opts(
			title_opts=opts.TitleOpts(title="每日权重"),
			tooltip_opts=opts.TooltipOpts(trigger="axis"),
			legend_opts=opts.LegendOpts(type_="scroll", pos_top="8%"),
			# 与折线图一致：显式展示全区间，避免 pyecharts 默认的 20%~80% 裁掉最新数据。
			datazoom_opts=[
				opts.DataZoomOpts(type_="inside", range_start=0, range_end=100),
				opts.DataZoomOpts(type_="slider", range_start=0, range_end=100),
			],
			yaxis_opts=opts.AxisOpts(min_=0, max_=1),
		)
	)
	for column in plot_df.columns:
		if column == "Date":
			continue
		# 使用同一个 stack 名称实现各资产权重按日期堆叠。
		line.add_yaxis(
			column,
			plot_df[column].round(6).tolist(),
			stack="weights",
			is_symbol_show=False,
			areastyle_opts=opts.AreaStyleOpts(opacity=0.55),
			label_opts=opts.LabelOpts(is_show=False),
		)
	return line


__all__ = [
	"build_drawdown_comparison_chart",
	"build_return_comparison_chart",
	"draw_multi_line",
	"draw_result_bar",
	"draw_weight_area",
]
