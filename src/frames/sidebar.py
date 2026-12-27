import datetime
import os

import streamlit as st

from src.utils.schemas import BacktraderParams, DataSourceParams, MarketDataParams


def market_data_source_ui(prefix: str = "") -> DataSourceParams:
	"""渲染 Tushare 行情数据源配置，并返回统一的数据源参数对象。"""
	label_prefix = f"{prefix} " if prefix else ""
	st.sidebar.markdown(f"#### {label_prefix}数据源")
	dividend_type = st.sidebar.selectbox(
		f"{label_prefix}复权类型",
		("front", "back", "none", "front_ratio", "back_ratio"),
	)
	tushare_token = st.sidebar.text_input(
		f"{label_prefix}Tushare Token", value=os.getenv("TUSHARE_TOKEN", ""), type="password"
	)
	tushare_timeout = st.sidebar.number_input(
		f"{label_prefix}Tushare 请求超时", min_value=1.0, max_value=120.0, value=30.0, step=1.0
	)
	return DataSourceParams(
		dividend_type=dividend_type,
		tushare_token=tushare_token,
		tushare_timeout=float(tushare_timeout),
	)


def market_data_selector_ui() -> MarketDataParams:
	"""渲染单标的行情参数，并返回 Tushare 所需的数据对象。"""
	st.sidebar.markdown("#### Tushare 配置")
	symbol = st.sidebar.text_input("股票代码", value="000001.SZ")
	period = st.sidebar.selectbox("周期", ("1d", "1w", "1mon"))
	start_date = st.sidebar.date_input("开始日期", datetime.date(2010, 1, 1))
	start_date = start_date.strftime("%Y%m%d")
	end_date = st.sidebar.date_input("结束日期", datetime.datetime.today())
	end_date = end_date.strftime("%Y%m%d")
	data_source = market_data_source_ui()
	return MarketDataParams(
		symbol=symbol,
		period=period,
		start_date=start_date,
		end_date=end_date,
		**data_source.model_dump(),
	)


def backtrader_selector_ui() -> BacktraderParams:
	"""渲染 Backtrader 回测参数，并返回回测配置对象。"""
	st.sidebar.markdown("#### BackTrader 配置")
	start_date = st.sidebar.date_input("起始日期", datetime.date(2000, 1, 1)) # 防止同上面代码产生 streamlit.errors.StreamlitDuplicateElementId 报错
	end_date = st.sidebar.date_input("终止日期", datetime.datetime.today())
	start_cash = st.sidebar.number_input("开始金额", min_value=0, value=100000, step=10000)
	commission_fee = st.sidebar.number_input("手续费率", min_value=0.0, max_value=1.0, value=0.001, step=0.0001)
	stake = st.sidebar.number_input("stake", min_value=0, value=100, step=10)
	return BacktraderParams(
		start_date=start_date,
		end_date=end_date,
		start_cash=start_cash,
		commission_fee=commission_fee,
		stake=stake,
	)
