"""基于 Tushare 基础信息与日线数据的全市场股票池快照服务。"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any

import pandas as pd

from .datahub_client import DataHubClient, normalize_symbol
from src.datahub import TickerMapper

@dataclass(frozen=True)
class StockUniverseSnapshot:
    """Small_Cap 选股所需的同一时点全市场元数据。"""

    as_of: pd.Timestamp
    stocks: pd.DataFrame

    BASE_REQUIRED_COLUMNS = (
        "code", "name", "listing_date", "is_st", "is_suspended", "is_delisted",
    )
    REQUIRED_COLUMNS = (
        "code", "name", "listing_date", "is_st", "is_suspended", "is_delisted",
        "float_market_cap", "float_shares",
    )

    def market_cap_column(self, *, prefer_total: bool = True) -> str:
        """返回可用的市值列：Small Cap V3 优先总市值，兼容仅含流通市值的历史快照。"""
        columns = set(self.stocks.columns)
        if prefer_total and "total_market_cap" in columns:
            values = pd.to_numeric(self.stocks["total_market_cap"], errors="coerce")
            if values.notna().any():
                return "total_market_cap"
        if "float_market_cap" in columns:
            return "float_market_cap"
        if "total_market_cap" in columns:
            return "total_market_cap"
        raise ValueError("股票池快照缺少市值字段: total_market_cap 或 float_market_cap")

    def market_cap_for(self, code: str, *, prefer_total: bool = True) -> float:
        """读取单只股票的市值（亿元）。"""
        cap_col = self.market_cap_column(prefer_total=prefer_total)
        matched = self.stocks.loc[self.stocks["code"] == code, cap_col]
        if matched.empty:
            return float("nan")
        return float(pd.to_numeric(matched.iloc[0], errors="coerce"))

    def eligible_codes(
        self,
        listing_days: int,
        min_cap: float,
        max_cap: float,
        main_board_only: bool = True,
        *,
        min_price: float | None = None,
        cap_basis: str = "total",
    ) -> list[str]:
        """应用 Small Cap V3 的基础股票池过滤规则。市值单位为亿元。"""
        frame = self.stocks.copy()
        missing = set(self.BASE_REQUIRED_COLUMNS).difference(frame.columns)
        if missing:
            raise ValueError(f"股票池快照缺少字段: {', '.join(sorted(missing))}")
        cap_col = self.market_cap_column(prefer_total=(cap_basis == "total"))
        cap_values = pd.to_numeric(frame[cap_col], errors="coerce")
        listing_date = pd.to_datetime(frame["listing_date"], errors="coerce")
        age_days = (self.as_of.normalize() - listing_date.dt.normalize()).dt.days
        keep = (
            frame["code"].notna()
            & ~frame["is_st"].fillna(True)
            & ~frame["is_suspended"].fillna(True)
            & ~frame["is_delisted"].fillna(True)
            & age_days.ge(listing_days)
            & cap_values.between(min_cap, max_cap)
        )
        if main_board_only:
            code_str = frame["code"].astype(str)
            keep &= ~code_str.str.startswith(("688", "30", "4", "8", "9"), na=True)
            keep &= ~code_str.str.endswith(".BJ", na=True)
        if min_price is not None and "close" in frame.columns:
            keep &= pd.to_numeric(frame["close"], errors="coerce").gt(min_price)
        return frame.loc[keep].assign(_sort_cap=cap_values.loc[keep]).sort_values(["_sort_cap", "code"])["code"].tolist()


class DatahubUniverseClient:
    """通过 DataHub 读取全市场元数据；类名保留用于兼容旧调用方。"""

    def __init__(
        self,
        timeout: float = 30.0,
        xtdata_client: Any | None = None,
        tushare_client: Any | None = None,
        token: str | None = None,
    ) -> None:
        self.timeout = timeout
        self.data_client = DataHubClient(
            token=token, timeout=timeout, tushare_client=tushare_client, xtdata_client=xtdata_client,
        )

    def close(self) -> None:
        self.data_client.close()

    def stock_codes(self, sector_name: str = "沪深A股") -> list[str]:
        """读取 Tushare 标的分组并规范化代码。"""
        return [
            TickerMapper.normalize(code)
            for code in self.data_client.stock_list_in_sector(sector_name)
            if isinstance(code, str) and code
        ]

    def instrument_details(self, codes: list[str]) -> dict[str, dict[str, Any]]:
        """逐只读取合约详情（名称、上市/退市日期）。"""
        details = {}
        for code in codes:
            data = self.data_client.instrument_detail(code, is_detail=True)
            if isinstance(data, dict):
                details[code] = data
        return details

    def historical_st_codes(self, codes: list[str], as_of: date | str | pd.Timestamp) -> set[str]:
        """通过 ``get_his_st_data`` 判断目标日期是否处于 ST 区间。"""
        day = pd.Timestamp(as_of).normalize()
        result: set[str] = set()
        for code in codes:
            payload = self.data_client.historical_st_data(code)
            if self._is_st_on(payload, day):
                result.add(code)
        return result

    def daily_bars(self, codes: list[str], start_date: Any, end_date: Any) -> dict[str, pd.DataFrame]:
        """批量取得含成交额的日线；缺少目标日有效 bar 的股票应视为停牌。"""
        return self.data_client.daily_bars(codes, start_date, end_date)

    def capital_shares(self, codes: list[str], as_of: date | str | pd.Timestamp) -> dict[str, tuple[float, float]]:
        """从 ``Capital`` 提取 ``(float_shares, total_shares)``，兼容常见字段命名。"""
        data = self.data_client.financial_data(codes, tables=["Capital"], end_date=as_of)
        result: dict[str, tuple[float, float]] = {}
        for code in codes:
            frame = self._financial_frame(data, code)
            result[code] = (self._extract_float_shares(frame), self._extract_total_shares(frame))
        return result

    def float_shares(self, codes: list[str], as_of: date | str | pd.Timestamp) -> dict[str, float]:
        """从 ``Capital`` 提取流通股本，兼容常见字段命名。"""
        return {code: shares[0] for code, shares in self.capital_shares(codes, as_of).items()}

    def snapshot(
        self,
        as_of: date | str | pd.Timestamp,
        sector_name: str = "沪深A股",
        codes: list[str] | None = None,
    ) -> StockUniverseSnapshot:
        """构建 Small Cap V3 所需快照；总市值与流通市值均以亿元表示。

        ``codes`` 用于冒烟测试或分批构建缓存；省略时读取完整板块股票池。
        """
        day = pd.Timestamp(as_of).normalize()
        codes = [normalize_symbol(code) for code in codes] if codes is not None else self.stock_codes(sector_name)
        details = self.instrument_details(codes)
        st_codes = self.historical_st_codes(codes, day)
        missing_share_codes = [
            code for code in codes
            if not pd.notna(self._detail_float_shares(details.get(code, {})))
            or not pd.notna(self._detail_total_shares(details.get(code, {})))
        ]
        financial_shares = self.capital_shares(missing_share_codes, day) if missing_share_codes else {}
        bars = self.daily_bars(codes, day, day)
        rows = []
        for code in codes:
            detail = details.get(code, {})
            bar = bars.get(code, pd.DataFrame())
            close = float(bar["close"].iloc[-1]) if not bar.empty else float("nan")
            volume = float(bar["volume"].iloc[-1]) if not bar.empty else 0.0
            float_share = self._detail_float_shares(detail)
            total_share = self._detail_total_shares(detail)
            fin_float, fin_total = financial_shares.get(code, (float("nan"), float("nan")))
            if not pd.notna(float_share) or float_share <= 0:
                float_share = fin_float
            if not pd.notna(total_share) or total_share <= 0:
                total_share = fin_total
            rows.append(
                {
                    "code": code,
                    "name": detail.get("InstrumentName") or detail.get("name") or "",
                    "close": close,
                    "listing_date": self._detail_date(detail, "OpenDate", "listing_date", "list_date"),
                    "delisting_date": self._detail_date(detail, "ExpireDate", "delisting_date", "delist_date"),
                    "is_st": code in st_codes or "ST" in str(detail.get("InstrumentName") or detail.get("name") or "").upper(),
                    "is_suspended": bar.empty or volume <= 0 or not pd.notna(close),
                    "is_delisted": self._is_delisted(detail, day),
                    "float_shares": float_share,
                    "float_market_cap": close * float_share / 1e8,
                    "total_shares": total_share,
                    "total_market_cap": close * total_share / 1e8,
                }
            )
        return StockUniverseSnapshot(day, pd.DataFrame(rows))

    @staticmethod
    def _financial_frame(data: Any, code: str) -> pd.DataFrame:
        if isinstance(data, dict):
            data = data.get(code, data.get("Capital", data.get("Capital.CAPITAL", data)))
            if isinstance(data, dict):
                data = data.get("Capital", data.get("Capital.CAPITAL", data))
        if isinstance(data, pd.DataFrame):
            return data.copy()
        if isinstance(data, dict) and data.get("__bigqmt_type__") == "DataFrame":
            return pd.DataFrame(data.get("records", []))
        return pd.DataFrame(data if isinstance(data, list) else [data] if isinstance(data, dict) else [])

    @staticmethod
    def _extract_float_shares(frame: pd.DataFrame) -> float:
        for column in (
            "float_share", "float_shares", "float_share_capital",
            "circulating_share", "circulating_capital",
        ):
            if column in frame.columns:
                values = pd.to_numeric(frame[column], errors="coerce").dropna()
                if not values.empty and values.iloc[-1] > 0:
                    return float(values.iloc[-1])
        return float("nan")

    @staticmethod
    def _extract_total_shares(frame: pd.DataFrame) -> float:
        for column in (
            "total_share", "total_shares", "total_share_capital",
            "total_capital", "capital",
        ):
            if column in frame.columns:
                values = pd.to_numeric(frame[column], errors="coerce").dropna()
                if not values.empty and values.iloc[-1] > 0:
                    return float(values.iloc[-1])
        return float("nan")

    @staticmethod
    def _detail_float_shares(detail: dict[str, Any]) -> float:
        for key in ("FloatVolume", "FloatVolumn", "float_volume", "float_share"):
            value = pd.to_numeric(detail.get(key), errors="coerce")
            if pd.notna(value) and value > 0:
                return float(value)
        return float("nan")

    @staticmethod
    def _detail_total_shares(detail: dict[str, Any]) -> float:
        for key in ("TotalVolume", "TotalVolumn", "total_volume", "total_share"):
            value = pd.to_numeric(detail.get(key), errors="coerce")
            if pd.notna(value) and value > 0:
                return float(value)
        return float("nan")

    @staticmethod
    def _detail_date(detail: dict[str, Any], *keys: str) -> pd.Timestamp:
        for key in keys:
            if key not in detail:
                continue
            value = detail[key]
            # QMT 合约详情的 OpenDate/ExpireDate 是 YYYYMMDD 整数；直接交给
            # pandas 会被解释为纳秒时间戳，必须先按日期文本解析。
            text = str(int(value)) if isinstance(value, (int, float)) and pd.notna(value) else str(value)
            parsed = pd.to_datetime(text, format="%Y%m%d", errors="coerce")
            if pd.isna(parsed):
                parsed = pd.to_datetime(value, errors="coerce")
            if pd.notna(parsed):
                return parsed.tz_localize(None) if getattr(parsed, "tzinfo", None) is not None else parsed
        return pd.NaT

    @staticmethod
    def _is_delisted(detail: dict[str, Any], as_of: pd.Timestamp) -> bool:
        for key in ("ExpireDate", "delisting_date", "delist_date"):
            value = detail.get(key)
            if str(value).split(".", maxsplit=1)[0] in {"", "0", "99999999"}:
                continue
            date_value = DatahubUniverseClient._detail_date({key: value}, key)
            if pd.notna(date_value):
                return bool(date_value.normalize() <= as_of)
        return False

    @staticmethod
    def _is_st_on(payload: Any, day: pd.Timestamp) -> bool:
        if isinstance(payload, bool):
            return payload
        frame = pd.DataFrame(payload if isinstance(payload, list) else [payload] if isinstance(payload, dict) else [])
        if frame.empty:
            return False
        if "is_st" in frame.columns:
            return bool(frame["is_st"].fillna(False).iloc[-1])
        start_column = next((name for name in ("start_date", "begin_date") if name in frame.columns), None)
        end_column = next((name for name in ("end_date", "end_time") if name in frame.columns), None)
        if start_column is not None:
            start = pd.to_datetime(frame[start_column], errors="coerce")
            end = pd.to_datetime(frame[end_column], errors="coerce") if end_column is not None else pd.Series(pd.NaT, index=frame.index)
            return bool(((start <= day) & (end.isna() | (end >= day))).any())
        return bool(frame.get("st", pd.Series(False)).fillna(False).any())
