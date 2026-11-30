from collections.abc import Callable

import streamlit as st

from src.utils.logs import logger


def render_backtest_result[Result](
    key: str,
    loader: Callable[[], Result | None],
    *,
    result: Result | None = None,
) -> Result | None:
    """保留本会话成功结果，显式重读后才恢复已保存结果。"""
    if result is not None:
        st.session_state[key] = result
    frames = st.session_state.get(key)
    reload_saved = frames is not None and st.button("重新读取已保存结果", key=f"{key}_reload")
    if frames is None or reload_saved:
        try:
            saved = loader()
        except Exception as exc:
            logger.exception("Failed to read saved backtest result: {}", key)
            st.error(f"读取已保存回测结果失败: {exc}")
        else:
            st.session_state.pop(key, None)
            frames = saved
    if frames is not None:
        source = "当前会话最后成功回测" if key in st.session_state else "已保存回测结果"
        st.caption(f"结果来源: {source}")
    return frames
