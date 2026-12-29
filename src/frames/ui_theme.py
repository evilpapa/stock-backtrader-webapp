"""全站 Streamlit 页面共用的现代卡片式主题样式与语义化展示辅助。

与 ``strategy_template.py``（策略回测页）保持同一套配色、卡片圆角、眉标排版与 KPI 指标样式，
使资产管理、策略管理、每日流程与顶部导航在视觉上完全统一。
"""

from __future__ import annotations

import html
from collections.abc import Sequence

import streamlit as st

BadgeTone = str

WORKSPACE_THEME_CSS = """
<style>
/* ===== 全局画布、全站居中舞台与防滚动条抖动 ===== */
[data-testid="stAppViewContainer"],
[data-testid="stMain"] {
	background: #f8fafc;
}
[data-testid="stMain"] {
	width: 100% !important;
	scrollbar-gutter: stable;
}
[data-testid="stMainBlockContainer"] {
	max-width: 1440px !important;
	margin: 0 auto !important;
	padding-top: 74px !important;
	padding-left: 4rem !important;
	padding-right: 4rem !important;
	padding-bottom: 2.5rem !important;
}
@media (max-width: 768px) {
	[data-testid="stMainBlockContainer"] {
		padding-left: 1rem !important;
		padding-right: 1rem !important;
	}
}
[data-testid="stMainBlockContainer"] .stElementContainer:has(> .st-key-app_header),
[data-testid="stMainBlockContainer"] .stElementContainer:has([data-testid="stMarkdownContainer"] > style) {
	display: contents !important;
}
[data-testid="stMainBlockContainer"] .stElementContainer:has([data-testid="stHtml"] script) {
	display: none !important;
}

/* ===== 原生 Streamlit Header 透明融合（仅放行实际按钮，中间完全穿透点击） ===== */
header[data-testid="stHeader"],
header[data-testid="stHeader"] [data-testid="stToolbar"],
header[data-testid="stHeader"] [data-testid="stToolbar"] * {
	pointer-events: none !important;
}
header[data-testid="stHeader"] {
	background: transparent !important;
	height: 60px !important;
	min-height: 60px !important;
	z-index: 999992 !important;
}
header[data-testid="stHeader"] button,
header[data-testid="stHeader"] button *,
header[data-testid="stHeader"] a,
header[data-testid="stHeader"] a *,
header[data-testid="stHeader"] [data-testid="stExpandSidebarButton"],
header[data-testid="stHeader"] [data-testid="stExpandSidebarButton"] *,
header[data-testid="stHeader"] [data-testid="stStatusWidget"],
header[data-testid="stHeader"] [data-testid="stStatusWidget"] *,
header[data-testid="stHeader"] [data-testid="stToolbarActions"],
header[data-testid="stHeader"] [data-testid="stToolbarActions"] *,
header[data-testid="stHeader"] [data-testid="stAppDeployButton"],
header[data-testid="stHeader"] [data-testid="stAppDeployButton"] *,
header[data-testid="stHeader"] [data-testid="stMainMenu"],
header[data-testid="stHeader"] [data-testid="stMainMenu"] * {
	pointer-events: auto !important;
}

/* 侧栏折叠后的展开按钮：移出顶栏，作为清爽的独立悬浮按钮停靠在顶栏下方左侧 */
header[data-testid="stHeader"] [data-testid="stExpandSidebarButton"] {
	position: fixed !important;
	top: 74px !important;
	left: 14px !important;
	z-index: 999986 !important;
	width: 38px !important;
	height: 38px !important;
	padding: 0 !important;
	border-radius: 10px !important;
	background: #ffffff !important;
	border: 1px solid #e2e8f0 !important;
	box-shadow: 0 2px 8px rgba(15, 23, 42, 0.08) !important;
	color: #334155 !important;
	display: inline-flex !important;
	align-items: center !important;
	justify-content: center !important;
	transition: background 0.15s ease, border-color 0.15s ease, box-shadow 0.15s ease !important;
}
header[data-testid="stHeader"] [data-testid="stExpandSidebarButton"]:hover {
	background: #f8fafc !important;
	border-color: #cbd5e1 !important;
	color: #0f172a !important;
	box-shadow: 0 4px 12px rgba(15, 23, 42, 0.12) !important;
}

/* ===== 顶部应用导航栏（固定在视口最顶部，与 Header 融为一体） ===== */
[class*="st-key-app_header"] {
	position: fixed !important;
	top: 0 !important;
	left: 0 !important;
	right: 0 !important;
	width: 100% !important;
	height: 60px !important;
	min-height: 60px !important;
	z-index: 999991 !important;
	pointer-events: auto !important;
	display: flex !important;
	flex-direction: row !important;
	align-items: center !important;
	justify-content: space-between !important;
	background: rgba(255, 255, 255, 0.96) !important;
	backdrop-filter: blur(10px);
	-webkit-backdrop-filter: blur(10px);
	border: 0 !important;
	border-bottom: 1px solid #e5e7eb !important;
	border-radius: 0 !important;
	box-shadow: 0 1px 3px rgba(15, 23, 42, 0.05) !important;
	padding: 0 164px 0 28px !important;
	margin: 0 !important;
	box-sizing: border-box !important;
	gap: 12px !important;
}
[class*="st-key-app_header"] > [data-testid="stHorizontalBlock"],
[class*="st-key-app_header"] > [data-testid="stVerticalBlock"] {
	width: 100% !important;
	height: 100% !important;
	display: flex !important;
	flex-direction: row !important;
	align-items: center !important;
	justify-content: space-between !important;
	gap: 12px !important;
	padding: 0 !important;
	margin: 0 !important;
	border: 0 !important;
}
[class*="st-key-app_header"] .stElementContainer {
	flex: 0 0 auto !important;
	width: auto !important;
	height: 100% !important;
	display: flex !important;
	align-items: center !important;
	margin: 0 !important;
	padding: 0 !important;
	min-height: 0 !important;
}
[class*="st-key-app_header"] [data-testid="stMarkdown"],
[class*="st-key-app_header"] [data-testid="stMarkdownContainer"],
[class*="st-key-app_header"] [data-testid="stButtonGroup"] {
	display: flex !important;
	align-items: center !important;
	height: 100% !important;
	margin: 0 !important;
	padding-top: 0 !important;
	padding-bottom: 0 !important;
	min-height: 0 !important;
	width: auto !important;
}
[class*="st-key-app_header"] [data-testid="stMarkdownContainer"] {
	white-space: nowrap;
}
[class*="st-key-app_header"] p {
	display: inline-flex !important;
	align-items: center !important;
	gap: 6px;
	margin: 0 !important;
	padding: 0 !important;
	font-size: 0.96rem;
	color: #0f172a;
	line-height: 1.2 !important;
	white-space: nowrap;
}
[class*="st-key-app_header"] strong {
	display: inline-flex !important;
	align-items: center !important;
	gap: 6px;
	line-height: 1.2 !important;
}
[class*="st-key-app_header"] [data-testid="stIconMaterial"] {
	display: inline-flex !important;
	align-items: center !important;
	line-height: 1 !important;
	vertical-align: middle !important;
}
.stpl-brand-sub {
	color: #64748b;
	font-weight: 500;
}
@media (max-width: 1240px) {
	.stpl-brand-sub {
		display: none;
	}
}
[class*="st-key-app_header"] button[data-variant="segmented_control"] {
	border-radius: 20px;
	border: 0;
	background: transparent;
	color: #64748b;
	font-weight: 500;
	white-space: nowrap;
	padding: 4px 12px;
}
[class*="st-key-app_header"] button[data-variant="segmented_control"]:hover {
	background: #f1f5f9;
	color: #0f172a;
}
[class*="st-key-app_header"] button[data-variant="segmented_control"][data-selected="true"] {
	background: #eef2ff !important;
	color: #4338ca !important;
	border: 0 !important;
	font-weight: 600 !important;
}
[class*="st-key-app_header"] button[data-variant="segmented_control"] p {
	color: inherit;
	font-size: 0.88rem;
}

/* ===== 策略回测侧栏：浮动抽屉（不挤压主内容流，切页与开合均 0px 晃动） ===== */
section[data-testid="stSidebar"] {
	position: fixed !important;
	top: 60px !important;
	left: 0 !important;
	height: calc(100vh - 60px) !important;
	z-index: 999985 !important;
	background: #ffffff !important;
	border-right: 1px solid #e2e8f0 !important;
	transition: transform 0.22s cubic-bezier(0.22, 1, 0.36, 1), box-shadow 0.22s ease !important;
}
section[data-testid="stSidebar"][data-collapsed="false"],
section[data-testid="stSidebar"][aria-expanded="true"] {
	width: 320px !important;
	min-width: 320px !important;
	max-width: 320px !important;
	transform: translateX(0) !important;
	box-shadow: 10px 0 32px rgba(15, 23, 42, 0.12) !important;
	pointer-events: auto !important;
}
section[data-testid="stSidebar"][data-collapsed="true"],
section[data-testid="stSidebar"][aria-expanded="false"] {
	width: 320px !important;
	min-width: 320px !important;
	max-width: 320px !important;
	transform: translateX(-105%) !important;
	box-shadow: none !important;
	pointer-events: none !important;
}
section[data-testid="stSidebar"] [data-testid="stSidebarHeader"] {
	height: auto !important;
	padding: 12px 16px 6px 16px !important;
	margin-bottom: 4px !important;
	display: flex !important;
	align-items: center !important;
	justify-content: flex-end !important;
	gap: 6px !important;
}
section[data-testid="stSidebar"] [data-testid="stSidebarCollapseButton"] {
	opacity: 1 !important;
	visibility: visible !important;
	margin-left: 0 !important;
}
section[data-testid="stSidebar"] [data-testid="stSidebarCollapseButton"] button {
	border-radius: 8px !important;
	border: 1px solid #e2e8f0 !important;
	background: #f8fafc !important;
	color: #334155 !important;
	width: 28px !important;
	height: 28px !important;
	padding: 0 !important;
	display: inline-flex !important;
	align-items: center !important;
	justify-content: center !important;
}
section[data-testid="stSidebar"] [data-testid="stSidebarCollapseButton"] button:hover {
	background: #f1f5f9 !important;
	border-color: #cbd5e1 !important;
	color: #0f172a !important;
}
.stpl-sidebar-pin-btn {
	margin-left: auto;
	width: 28px;
	height: 28px;
	padding: 0;
	border-radius: 8px;
	border: 1px solid #e2e8f0;
	background: #f8fafc;
	color: #64748b;
	display: inline-flex;
	align-items: center;
	justify-content: center;
	cursor: pointer;
	flex: 0 0 auto;
	transition: background 0.15s ease, border-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}
.stpl-sidebar-pin-btn svg {
	width: 15px;
	height: 15px;
	transition: transform 0.18s ease;
	transform: rotate(45deg);
}
.stpl-sidebar-pin-btn:hover {
	background: #f1f5f9;
	border-color: #cbd5e1;
	color: #0f172a;
}
.stpl-sidebar-pin-btn[data-pinned="true"] {
	background: #eef2ff;
	border-color: #c7d2fe;
	color: #4338ca;
	box-shadow: 0 1px 4px rgba(67, 56, 202, 0.16);
}
.stpl-sidebar-pin-btn[data-pinned="true"]:hover {
	background: #e0e7ff;
	border-color: #a5b4fc;
	color: #3730a3;
}
.stpl-sidebar-pin-btn[data-pinned="true"] svg {
	transform: rotate(0deg);
}
section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] {
	padding: 0 16px 24px 16px !important;
}
[data-testid="stSidebarResizeHandle"] {
	display: none !important;
}

/* ===== 现代卡片式容器（与 strategy_template.py stpl_* 视觉一致） ===== */
[class*="st-key-stpl_"] {
	background: #ffffff;
	border-color: #e2e8f0;
	border-radius: 16px;
	box-shadow: 0 2px 10px rgba(15, 23, 42, 0.04);
}
[class*="st-key-stpl_"] button[data-variant] p {
	color: inherit;
}
[class*="st-key-stpl_"] button[data-variant="pills"][data-selected="true"] {
	background: #0f172a;
	border-color: #0f172a;
	color: #ffffff !important;
}
[class*="st-key-stpl_"] button[data-variant="segmented_control"] {
	border-radius: 20px;
	border: 0;
	background: #f8fafc;
	color: #64748b;
}
[class*="st-key-stpl_"] button[data-variant="segmented_control"][data-selected="true"] {
	background: #eef2ff;
	color: #4338ca;
	font-weight: 600;
}

/* Hero / Section 原生标题与策略回测对齐 */
[class*="st-key-stpl_hero_"] h1,
[class*="st-key-stpl_hero_"] h2 {
	color: #0f172a;
	font-size: 1.95rem;
	font-weight: 800;
	line-height: 1.18;
	letter-spacing: -0.02em;
	padding-top: 0;
	padding-bottom: 4px;
	margin: 0;
}
[class*="st-key-stpl_hero_"] h3 {
	color: #0f172a;
	font-size: 1.55rem;
	font-weight: 800;
	line-height: 1.22;
	letter-spacing: -0.02em;
	padding-top: 2px;
	padding-bottom: 4px;
	margin: 0;
}
[class*="st-key-stpl_sec_"] h3,
[class*="st-key-stpl_wf_"] h3 {
	color: #0f172a;
	font-size: 1.26rem;
	font-weight: 750;
	line-height: 1.25;
	padding-top: 0;
	padding-bottom: 4px;
	margin: 0;
}

/* 统一原生 st.metric 为 .stpl-kpi-card 视觉 */
[class*="st-key-stpl_"] [data-testid="stMetric"] {
	background: #f8fafc;
	border: 1px solid #eef0f4;
	border-radius: 12px;
	padding: 14px 16px 13px 16px;
}
[class*="st-key-stpl_"] [data-testid="stMetricLabel"] {
	color: #475569;
	font-size: 0.84rem;
	font-weight: 500;
}
[class*="st-key-stpl_"] [data-testid="stMetricLabel"] p {
	color: #475569;
	font-size: 0.84rem;
	font-weight: 500;
}
[class*="st-key-stpl_"] [data-testid="stMetricValue"] {
	color: #0f172a;
	font-size: 1.52rem;
	font-weight: 750;
	letter-spacing: -0.02em;
	font-variant-numeric: tabular-nums;
}
[class*="st-key-stpl_"] [data-testid="stMetricDelta"] {
	font-size: 0.8rem;
	font-weight: 600;
	font-variant-numeric: tabular-nums;
}

/* 纵向执行时间线（每日流程看板） */
.stpl-timeline {
	display: flex;
	flex-direction: column;
	margin: 10px 0 8px 0;
}
.stpl-tl-item {
	display: grid;
	grid-template-columns: 108px 28px minmax(0, 1fr);
	column-gap: 10px;
	align-items: stretch;
}
.stpl-tl-time {
	text-align: right;
	padding-top: 12px;
	padding-bottom: 12px;
	display: flex;
	flex-direction: column;
	align-items: flex-end;
	gap: 3px;
}
.stpl-tl-clock {
	color: #0f172a;
	font-size: 0.96rem;
	font-weight: 750;
	line-height: 1.3;
	letter-spacing: -0.01em;
	font-variant-numeric: tabular-nums;
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}
.stpl-tl-subtime {
	color: #64748b;
	font-size: 0.72rem;
	font-weight: 500;
	line-height: 1.25;
	font-variant-numeric: tabular-nums;
	white-space: nowrap;
}
.stpl-tl-axis {
	position: relative;
	display: flex;
	justify-content: center;
}
.stpl-tl-axis::before,
.stpl-tl-axis::after {
	content: "";
	position: absolute;
	left: 50%;
	width: 2px;
	transform: translateX(-50%);
	background: #e2e8f0;
}
.stpl-tl-axis::before {
	top: 0;
	height: 22px;
}
.stpl-tl-axis::after {
	top: 22px;
	bottom: 0;
}
.stpl-tl-item:first-child .stpl-tl-axis::before {
	display: none;
}
.stpl-tl-item:last-child .stpl-tl-axis::after {
	display: none;
}
.stpl-tl-dot {
	position: relative;
	z-index: 1;
	width: 12px;
	height: 12px;
	border-radius: 999px;
	margin-top: 16px;
	box-sizing: border-box;
	flex: 0 0 auto;
}
.stpl-tl-dot-completed {
	background: #10b981;
	border: 2px solid #ffffff;
	box-shadow: 0 0 0 3px #d1fae5;
}
.stpl-tl-dot-warning {
	background: #f59e0b;
	border: 2px solid #ffffff;
	box-shadow: 0 0 0 3px #fef3c7;
}
.stpl-tl-dot-failed {
	background: #ef4444;
	border: 2px solid #ffffff;
	box-shadow: 0 0 0 3px #fee2e2;
}
.stpl-tl-dot-running {
	background: #2563eb;
	border: 2px solid #ffffff;
	box-shadow: 0 0 0 3px #dbeafe;
}
.stpl-tl-dot-pending {
	background: #ffffff;
	border: 2.5px solid #94a3b8;
	box-shadow: 0 0 0 3px #f1f5f9;
}
.stpl-tl-dot-missed {
	background: #cbd5e1;
	border: 2px solid #ffffff;
	box-shadow: 0 0 0 3px #f1f5f9;
}
.stpl-tl-dot-manual {
	background: #7c3aed;
	border: 2px solid #ffffff;
	box-shadow: 0 0 0 3px #ede9fe;
}
.stpl-tl-card-wrap {
	padding-bottom: 12px;
	min-width: 0;
}
.stpl-tl-item:last-child .stpl-tl-card-wrap {
	padding-bottom: 2px;
}
.stpl-tl-card {
	background: #f8fafc;
	border: 1px solid #e6edf5;
	border-left: 3px solid #cbd5e1;
	border-radius: 12px;
	padding: 12px 15px;
	transition: border-color 0.15s ease, background 0.15s ease, box-shadow 0.15s ease;
}
.stpl-tl-card:hover {
	background: #ffffff;
	box-shadow: 0 2px 8px rgba(15, 23, 42, 0.05);
}
.stpl-tl-card-completed {
	border-left-color: #10b981;
}
.stpl-tl-card-warning {
	border-left-color: #f59e0b;
	background: #fffdf7;
}
.stpl-tl-card-failed {
	border-left-color: #ef4444;
	background: #fffafa;
}
.stpl-tl-card-running {
	border-left-color: #2563eb;
	background: #f8fbff;
}
.stpl-tl-card-pending {
	border-left-color: #94a3b8;
}
.stpl-tl-card-missed {
	border-left-color: #cbd5e1;
}
.stpl-tl-card-manual {
	border-left-color: #7c3aed;
}
.stpl-tl-card-head {
	display: flex;
	align-items: center;
	justify-content: space-between;
	flex-wrap: wrap;
	gap: 8px;
	margin-bottom: 6px;
}
.stpl-tl-card-title-group {
	display: inline-flex;
	align-items: center;
	flex-wrap: wrap;
	gap: 8px;
	min-width: 0;
}
.stpl-tl-card-title {
	color: #0f172a;
	font-size: 0.98rem;
	font-weight: 700;
	line-height: 1.3;
}
.stpl-tl-card-stage {
	color: #64748b;
	background: #ffffff;
	border: 1px solid #e2e8f0;
	border-radius: 5px;
	padding: 1px 6px;
	font-size: 0.72rem;
	font-weight: 600;
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}
.stpl-tl-card-summary {
	color: #475569;
	font-size: 0.84rem;
	line-height: 1.5;
	margin-bottom: 8px;
}
.stpl-tl-card-meta {
	display: flex;
	flex-wrap: wrap;
	align-items: center;
	gap: 6px 14px;
	padding-top: 7px;
	border-top: 1px dashed #e2e8f0;
	color: #334155;
	font-size: 0.80rem;
	line-height: 1.45;
}
.stpl-tl-card-runtime {
	color: #0f172a;
	font-weight: 600;
	font-variant-numeric: tabular-nums;
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
}
.stpl-tl-card-outcome {
	color: #334155;
}
.stpl-tl-card-muted {
	color: #64748b;
}
.stpl-tl-card-highlights {
	margin-top: 6px;
	display: flex;
	flex-direction: column;
	gap: 3px;
}
.stpl-tl-card-highlight {
	color: #475569;
	background: rgba(255, 255, 255, 0.78);
	border: 1px solid #e2e8f0;
	border-radius: 6px;
	padding: 3px 8px;
	font-size: 0.76rem;
	line-height: 1.4;
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	word-break: break-word;
}
@media (max-width: 640px) {
	.stpl-tl-item {
		grid-template-columns: 76px 24px minmax(0, 1fr);
		column-gap: 6px;
	}
	.stpl-tl-clock {
		font-size: 0.86rem;
	}
	.stpl-tl-card {
		padding: 10px 12px;
	}
}

/* 语义化眉标、标题、徽章与胶囊 */
.stpl-ui-eyebrow {
	color: #64748b;
	font-size: 0.80rem;
	font-weight: 600;
	letter-spacing: 0.04em;
	margin-bottom: 4px;
	display: flex;
	align-items: center;
	flex-wrap: wrap;
	gap: 8px;
}
.stpl-ui-section-title {
	color: #0f172a;
	font-size: 1.26rem;
	font-weight: 750;
	line-height: 1.25;
	margin: 0 0 8px 0;
}
.stpl-ui-subtitle {
	color: #64748b;
	font-size: 0.92rem;
	line-height: 1.55;
	margin: 2px 0 12px 0;
}
.stpl-ui-badge-row {
	display: inline-flex;
	align-items: center;
	flex-wrap: wrap;
	gap: 6px;
}
.stpl-ui-badge {
	display: inline-flex;
	align-items: center;
	font-size: 0.76rem;
	font-weight: 600;
	padding: 2px 10px;
	border-radius: 6px;
	line-height: 1.45;
	letter-spacing: 0.02em;
}
.stpl-ui-badge-neutral {
	background: #f8fafc;
	border: 1px solid #e2e8f0;
	color: #475569;
}
.stpl-ui-badge-green {
	background: #ecfdf5;
	border: 1px solid #a7f3d0;
	color: #059669;
}
.stpl-ui-badge-amber {
	background: #fffbeb;
	border: 1px solid #fde68a;
	color: #b45309;
}
.stpl-ui-badge-red {
	background: #fef2f2;
	border: 1px solid #fecaca;
	color: #dc2626;
}
.stpl-ui-badge-blue {
	background: #eff6ff;
	border: 1px solid #bfdbfe;
	color: #2563eb;
}
.stpl-ui-badge-purple {
	background: #f5f3ff;
	border: 1px solid #ddd6fe;
	color: #6d28d9;
}
.stpl-ui-chip-row {
	display: flex;
	flex-wrap: wrap;
	gap: 8px;
	margin: 6px 0 10px 0;
}
.stpl-ui-chip {
	display: inline-flex;
	align-items: center;
	gap: 6px;
	background: #f8fafc;
	border: 1px solid #e2e8f0;
	border-radius: 10px;
	padding: 5px 12px;
	font-size: 0.84rem;
	color: #334155;
}
.stpl-ui-chip-ok {
	background: #ecfdf5;
	border-color: #a7f3d0;
	color: #065f46;
}
.stpl-ui-chip-muted {
	background: #f8fafc;
	border-color: #e2e8f0;
	color: #64748b;
}
.stpl-ui-chip-label {
	font-weight: 600;
}
.stpl-ui-chip-meta {
	font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
	font-size: 0.78rem;
	opacity: 0.85;
}
.stpl-ui-status-pill {
	display: flex;
	flex-direction: column;
	align-items: flex-end;
	gap: 4px;
	padding: 10px 14px;
	border-radius: 12px;
	border: 1px solid #e2e8f0;
	background: #f8fafc;
}
.stpl-ui-status-pill-green {
	border-color: #bbf7d0;
	background: linear-gradient(135deg, #f0fdf4 0%, #dcfce7 100%);
	color: #166534;
}
.stpl-ui-status-pill-amber {
	border-color: #fed7aa;
	background: linear-gradient(135deg, #fffbeb 0%, #ffedd5 100%);
	color: #9a3412;
}
.stpl-ui-status-pill-red {
	border-color: #fecaca;
	background: linear-gradient(135deg, #fff5f5 0%, #ffe4e6 100%);
	color: #991b1b;
}
.stpl-ui-status-pill-label {
	font-size: 0.72rem;
	font-weight: 600;
	letter-spacing: 0.06em;
	opacity: 0.78;
}
.stpl-ui-status-pill-value {
	font-size: 1.28rem;
	font-weight: 800;
	line-height: 1.1;
	font-variant-numeric: tabular-nums;
}
.stpl-ui-status-pill-sub {
	font-size: 0.74rem;
	opacity: 0.82;
}
</style>
"""

_SIDEBAR_HOVER_HTML = """<script>
(() => {
	if (window.__stplSidebarHoverBound) return;
	window.__stplSidebarHoverBound = true;

	const PIN_STORAGE_KEY = "stpl_sidebar_pinned";
	const SVG_NS = "http://www.w3.org/2000/svg";

	const createPinIcon = () => {
		const svg = document.createElementNS(SVG_NS, "svg");
		svg.setAttribute("viewBox", "0 0 24 24");
		svg.setAttribute("fill", "none");
		svg.setAttribute("stroke", "currentColor");
		svg.setAttribute("stroke-width", "2");
		svg.setAttribute("stroke-linecap", "round");
		svg.setAttribute("stroke-linejoin", "round");
		svg.setAttribute("aria-hidden", "true");
		for (const d of [
			"M12 17v5",
			"M9 10.76a2 2 0 0 1-1.11 1.79l-1.78.9A2 2 0 0 0 5 15.24V16a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1v-.76a2 2 0 0 0-1.11-1.79l-1.78-.9A2 2 0 0 1 15 10.76V7a1 1 0 0 1 1-1 2 2 0 0 0 0-4H8a2 2 0 0 0 0 4 1 1 0 0 1 1 1z",
		]) {
			const path = document.createElementNS(SVG_NS, "path");
			path.setAttribute("d", d);
			svg.appendChild(path);
		}
		return svg;
	};

	let closeTimer = null;
	let openedAt = 0;
	let lastX = -1;
	let lastY = -1;
	let pinned = false;
	try {
		pinned = sessionStorage.getItem(PIN_STORAGE_KEY) === "1";
	} catch (_) {}

	const getSidebar = () => document.querySelector('section[data-testid="stSidebar"]');
	const getExpandBtn = () => document.querySelector('[data-testid="stExpandSidebarButton"]');
	const getCollapseBtn = () => document.querySelector('[data-testid="stSidebarCollapseButton"]');

	const isExpanded = (sb) => {
		if (!sb) return false;
		const dc = sb.getAttribute("data-collapsed");
		if (dc !== null) return dc === "false";
		return sb.getAttribute("aria-expanded") === "true";
	};

	const updatePinButtonVisual = (btn) => {
		if (!btn) return;
		btn.setAttribute("data-pinned", pinned ? "true" : "false");
		btn.setAttribute("aria-pressed", pinned ? "true" : "false");
		btn.title = pinned ? "取消固定（移出自动隐藏）" : "固定侧栏（不自动隐藏）";
		btn.setAttribute("aria-label", btn.title);
	};

	const setPinned = (next) => {
		pinned = !!next;
		try {
			sessionStorage.setItem(PIN_STORAGE_KEY, pinned ? "1" : "0");
		} catch (_) {}
		if (pinned) cancelClose();
		updatePinButtonVisual(document.querySelector('[data-testid="stplSidebarPinButton"]'));
	};

	const ensurePinButton = () => {
		const sb = getSidebar();
		if (!sb) return;
		const header = sb.querySelector('[data-testid="stSidebarHeader"]');
		if (!header) return;
		let btn = header.querySelector('[data-testid="stplSidebarPinButton"]');
		if (!btn) {
			btn = document.createElement("button");
			btn.type = "button";
			btn.setAttribute("data-testid", "stplSidebarPinButton");
			btn.className = "stpl-sidebar-pin-btn";
			btn.appendChild(createPinIcon());
			btn.addEventListener("click", (e) => {
				e.preventDefault();
				e.stopPropagation();
				setPinned(!pinned);
			});
			const collapseWrap = header.querySelector('[data-testid="stSidebarCollapseButton"]');
			if (collapseWrap) {
				header.insertBefore(btn, collapseWrap);
			} else {
				header.appendChild(btn);
			}
		}
		updatePinButtonVisual(btn);
	};

	const clickControl = (el) => {
		if (!el) return;
		const btn = el.matches("button") ? el : (el.querySelector("button") || el);
		btn.click();
	};

	const isPointInRect = (x, y, rect, pad = 0) =>
		rect && rect.width > 0 && rect.height > 0 &&
		x >= rect.left - pad && x <= rect.right + pad &&
		y >= rect.top - pad && y <= rect.bottom + pad;

	const hasOpenFloatingMenu = () => {
		const nodes = document.querySelectorAll('[role="listbox"], [data-baseweb="menu"], [data-baseweb="calendar"]');
		for (const el of nodes) {
			const r = el.getBoundingClientRect();
			if (r.width > 0 && r.height > 0) return true;
		}
		return false;
	};

	const isInsideInteractiveZone = (target, x, y) => {
		const sb = getSidebar();
		const eb = getExpandBtn();
		if (target && target.closest) {
			if (target.closest('section[data-testid="stSidebar"]')) return true;
			if (target.closest('[data-testid="stExpandSidebarButton"]')) return true;
			if (target.closest('[role="listbox"], [data-baseweb="menu"], [data-baseweb="calendar"]')) return true;
		}
		if (sb && isExpanded(sb) && isPointInRect(x, y, sb.getBoundingClientRect(), 4)) return true;
		if (eb && isPointInRect(x, y, eb.getBoundingClientRect(), 4)) return true;
		return false;
	};

	const cancelClose = () => {
		if (closeTimer !== null) {
			clearTimeout(closeTimer);
			closeTimer = null;
		}
	};

	const scheduleClose = (delayMs = 200) => {
		cancelClose();
		if (pinned) return;
		closeTimer = setTimeout(() => {
			closeTimer = null;
			if (pinned) return;
			const sb = getSidebar();
			if (!sb || !isExpanded(sb)) return;
			if (hasOpenFloatingMenu()) return;
			if (lastX >= 0 && isPointInRect(lastX, lastY, sb.getBoundingClientRect(), 4)) return;
			clickControl(getCollapseBtn());
		}, delayMs);
	};

	const pinObserver = new MutationObserver(() => ensurePinButton());
	pinObserver.observe(document.body, { childList: true, subtree: true });
	ensurePinButton();

	document.addEventListener("pointermove", (e) => {
		lastX = e.clientX;
		lastY = e.clientY;
		const sb = getSidebar();
		if (!sb) {
			cancelClose();
			return;
		}
		ensurePinButton();
		const target = e.target;
		if (!isExpanded(sb)) {
			if (Date.now() - openedAt < 350) return;
			const eb = getExpandBtn();
			if (eb && ((target && target.closest && target.closest('[data-testid="stExpandSidebarButton"]')) || isPointInRect(lastX, lastY, eb.getBoundingClientRect(), 0))) {
				cancelClose();
				openedAt = Date.now();
				clickControl(eb);
			}
			return;
		}
		if (pinned || isInsideInteractiveZone(target, lastX, lastY) || hasOpenFloatingMenu()) {
			cancelClose();
			return;
		}
		if (Date.now() - openedAt < 260) {
			scheduleClose(300);
			return;
		}
		scheduleClose(200);
	}, true);

	document.addEventListener("mouseleave", () => {
		lastX = -1;
		lastY = -1;
		if (pinned) return;
		const sb = getSidebar();
		if (sb && isExpanded(sb) && !hasOpenFloatingMenu()) {
			scheduleClose(220);
		}
	});

	// 手动点击折叠按钮时解除固定；选择下拉选项关闭弹层后，未固定且光标在侧栏外则自动收起
	document.addEventListener("click", (e) => {
		const target = e.target;
		if (target && target.closest && target.closest('[data-testid="stSidebarCollapseButton"]')) {
			if (pinned) setPinned(false);
			return;
		}
		if (target && target.closest && target.closest('[role="listbox"], [data-baseweb="menu"], [data-baseweb="calendar"]')) {
			setTimeout(() => {
				if (pinned) return;
				const sb = getSidebar();
				if (sb && isExpanded(sb) && !hasOpenFloatingMenu()) {
					if (lastX < 0 || !isPointInRect(lastX, lastY, sb.getBoundingClientRect(), 4)) {
						scheduleClose(180);
					}
				}
			}, 120);
		}
	}, true);
})();
</script>"""

_ALLOWED_TONES = frozenset({"neutral", "green", "amber", "red", "blue", "purple"})


def inject_workspace_theme() -> None:
	"""注入全站共用的卡片式主题 CSS 与侧栏悬停交互脚本（幂等、可独立页面调用）。"""
	st.markdown(WORKSPACE_THEME_CSS, unsafe_allow_html=True)
	st.html(_SIDEBAR_HOVER_HTML, unsafe_allow_javascript=True)


def badges_html(items: Sequence[tuple[str, BadgeTone]]) -> str:
	"""将 ``(文案, 色调)`` 列表渲染为与策略回测一致的圆角徽章 HTML。"""
	parts = []
	for text, tone in items:
		if not text:
			continue
		safe_tone = tone if tone in _ALLOWED_TONES else "neutral"
		parts.append(f'<span class="stpl-ui-badge stpl-ui-badge-{safe_tone}">{html.escape(text)}</span>')
	return f'<span class="stpl-ui-badge-row">{"".join(parts)}</span>' if parts else ""


def render_eyebrow(text: str, badges: Sequence[tuple[str, BadgeTone]] = ()) -> None:
	"""渲染卡片顶部眉标与可选状态徽章。"""
	st.markdown(
		f'<div class="stpl-ui-eyebrow"><span>{html.escape(text)}</span>{badges_html(badges)}</div>',
		unsafe_allow_html=True,
	)


def render_section_header(eyebrow: str, title: str, *, badges: Sequence[tuple[str, BadgeTone]] = ()) -> None:
	"""渲染与策略回测一致的两行区块标题（眉标 + 主标题）。"""
	st.markdown(
		f'<div class="stpl-ui-eyebrow"><span>{html.escape(eyebrow)}</span>{badges_html(badges)}</div>'
		f'<div class="stpl-ui-section-title">{html.escape(title)}</div>',
		unsafe_allow_html=True,
	)


def render_status_pill(label: str, value: str, *, subtext: str = "", tone: BadgeTone = "green") -> None:
	"""渲染卡片右上角醒目状态铭牌（呼应策略回测的综合评级铭牌）。"""
	safe_tone = tone if tone in {"green", "amber", "red"} else "green"
	sub_html = f'<div class="stpl-ui-status-pill-sub">{html.escape(subtext)}</div>' if subtext else ""
	st.markdown(
		f'<div class="stpl-ui-status-pill stpl-ui-status-pill-{safe_tone}">'
		f'<div class="stpl-ui-status-pill-label">{html.escape(label)}</div>'
		f'<div class="stpl-ui-status-pill-value">{html.escape(value)}</div>'
		f"{sub_html}"
		f"</div>",
		unsafe_allow_html=True,
	)
