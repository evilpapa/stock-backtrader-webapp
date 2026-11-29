"""Console and Matplotlib presentation for backtest examples."""

from pathlib import Path

import matplotlib.dates as mdates
import matplotlib.pyplot as plt
import pandas as pd
from matplotlib.gridspec import GridSpec


def format_metrics_for_console(metrics_df: pd.DataFrame) -> pd.DataFrame:
	"""将绩效指标表格式化为控制台友好的展示文本。"""
	formatted = metrics_df.copy()
	for column in ["年化收益率", "年化波动率", "最大回撤", "胜率"]:
		formatted[column] = formatted[column].map(lambda value: f"{value:.2%}" if pd.notna(value) else "N/A")
	for column in ["夏普比率", "卡尔马比率", "索提诺比率"]:
		formatted[column] = formatted[column].map(lambda value: f"{value:.3f}" if pd.notna(value) else "N/A")
	return formatted


def plot_compare(
	left_name: str,
	right_name: str,
	cumulative_df: pd.DataFrame,
	drawdown_df: pd.DataFrame,
	colors: dict[str, str],
	output_dir: Path,
	filename: str,
) -> None:
	"""绘制策略与参照组合的累计净值和回撤对比图。"""
	fig = plt.figure(figsize=(12, 8))
	grid = GridSpec(2, 1, height_ratios=[2, 1], hspace=0.05)

	ax_top = fig.add_subplot(grid[0])
	ax_top.plot(cumulative_df["Date"], cumulative_df[left_name], label=left_name, color=colors[left_name], linewidth=2)
	ax_top.plot(cumulative_df["Date"], cumulative_df[right_name], label=right_name, color=colors[right_name], linewidth=2)
	ax_top.set_ylabel("累计净值")
	ax_top.set_title(f"{left_name} vs {right_name}")
	ax_top.legend(loc="upper left")
	ax_top.grid(alpha=0.3)
	ax_top.set_xticklabels([])

	ax_bottom = fig.add_subplot(grid[1])
	ax_bottom.fill_between(drawdown_df["Date"], drawdown_df[left_name], 0, color=colors[left_name], alpha=0.3)
	ax_bottom.fill_between(drawdown_df["Date"], drawdown_df[right_name], 0, color=colors[right_name], alpha=0.3)
	ax_bottom.set_xlabel("日期")
	ax_bottom.set_ylabel("回撤")
	ax_bottom.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
	ax_bottom.grid(alpha=0.3)

	fig.subplots_adjust(left=0.09, right=0.97, top=0.94, bottom=0.1)
	output_dir.mkdir(parents=True, exist_ok=True)
	fig.savefig(output_dir / filename, dpi=250, format="png")
	plt.close(fig)


def plot_weights(weights_df: pd.DataFrame, strategy_name: str, output_dir: Path) -> None:
	"""绘制组合每日目标权重的堆叠面积图。"""
	if weights_df.empty:
		return
	plot_df = weights_df.copy()
	plot_df["Date"] = pd.to_datetime(plot_df["Date"])
	plot_df = plot_df.set_index("Date").drop(columns=["权重合计"], errors="ignore")
	plot_df = plot_df.loc[:, (plot_df.sum(axis=0) > 0)]
	if plot_df.empty:
		return
	fig, ax = plt.subplots(figsize=(14, 7))
	ax.stackplot(plot_df.index, plot_df.T.values, labels=plot_df.columns, alpha=0.8)
	ax.set_title(f"{strategy_name}每日权重分配")
	ax.set_xlabel("日期")
	ax.set_ylabel("权重")
	ax.grid(alpha=0.25)
	ax.xaxis.set_major_formatter(mdates.DateFormatter("%Y-%m"))
	ax.legend(loc="upper left", ncol=2, fontsize=9)
	fig.subplots_adjust(left=0.08, right=0.98, top=0.92, bottom=0.12)
	output_dir.mkdir(parents=True, exist_ok=True)
	fig.savefig(output_dir / "daily_weights_plot.png", dpi=250, format="png")
	plt.close(fig)
