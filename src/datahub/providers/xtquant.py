"""XtQuant / BigQMT Adapter。

默认优先导入 ``bigqmt_signal_trader.xtquant_compat``，只有桥接包不可用时才
尝试官方 ``xtquant.xtdata``。这使开发机和 QMT 端使用同一套 DataHub 接口。
"""

from __future__ import annotations

import inspect
import os
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import numpy as np
import pandas as pd

from ..exceptions import (
    DataSourceTimeout, ProviderPermissionError, ProviderUnavailable, SubscriptionError,
)
from ..models import DataKind, DataRequest, DataResult
from ..provider import Callback, MarketDataProvider, RealtimeProvider
from ..ticker import TickerMapper


TICK_FIELDS = ["lastPrice", "volume", "amount", "bidPrice", "askPrice", "bidVol", "askVol"]
MARKET_TOKENS = frozenset({"SH", "SZ", "BJ", "HK"})


@dataclass
class _QuoteSubscription:
    callback: Callback | None = None
    handles: list[Any] = field(default_factory=list)

    def dispatch(self, payload: Any) -> None:
        callback = self.callback
        if callback is not None:
            callback(payload)


class XtQuantProvider(MarketDataProvider, RealtimeProvider):
    """XtQuant 行情 Adapter，所有 SDK 差异均封装在本类。"""

    name = "xtquant"
    _supported = {
        DataKind.DAILY, DataKind.MINUTE, DataKind.TICK, DataKind.REALTIME,
        DataKind.STOCK_BASIC, DataKind.TRADE_CALENDAR, DataKind.FINANCIAL,
        DataKind.ADJ_FACTOR, DataKind.LEVEL2,
        DataKind.ST, DataKind.SECTOR_LIST, DataKind.SECTOR_MEMBER, DataKind.INSTRUMENT,
    }

    def __init__(self, xtdata_client: Any | None = None, ticker_mapper: TickerMapper | None = None) -> None:
        self.xtdata = xtdata_client
        self.ticker_mapper = ticker_mapper or TickerMapper()
        self._callbacks: list[Callback] = []
        self._subscriptions: dict[str, _QuoteSubscription] = {}

    def _api(self) -> Any:
        if self.xtdata is not None:
            return self.xtdata
        try:
            from bigqmt_signal_trader.xtquant_compat import xtdata  # type: ignore
        except ImportError:
            try:
                from xtquant import xtdata  # type: ignore
            except ImportError as exc:  # pragma: no cover - deployment guard
                raise ProviderUnavailable("未安装 bigqmt-adapter，且找不到官方 xtquant.xtdata") from exc
        self.xtdata = xtdata
        return xtdata

    def supports(self, data_kind: DataKind) -> bool:
        return data_kind in self._supported

    def is_available(self) -> bool:
        try:
            self._api()
        except ProviderUnavailable:
            return False
        return True

    def get_daily(self, request: DataRequest) -> DataResult:
        return self._get_history(request, DataKind.DAILY, "1d")

    def get_minute(self, request: DataRequest) -> DataResult:
        return self._get_history(request, DataKind.MINUTE, request.frequency)

    def get_tick(self, request: DataRequest) -> DataResult:
        return self._get_history(request, DataKind.TICK, "tick")

    def _get_history(self, request: DataRequest, kind: DataKind, period: str) -> DataResult:
        api = self._api()
        symbols = [self.ticker_mapper.to_xtquant(item, "market_data") for item in request.symbols]
        start, end = _date(request.start), _date(request.end)
        download_missing = bool(request.options.get("download_missing"))
        if not download_missing and request.options.get("download", True) and hasattr(api, "download_history_data2") and symbols:
            self._download_history(api, symbols, period, start, end)
        kwargs = {
            "field_list": list(request.fields) or (
                ["time", *TICK_FIELDS]
                if kind == DataKind.TICK
                else ["open", "high", "low", "close", "volume", "amount", "preClose"]
            ),
            "stock_list": symbols,
            "period": period,
            "start_time": start,
            "end_time": end,
            "count": -1,
            # XtQuant 官方参数是 none/front/back；DataHub 对外统一为
            # none/qfq/hfq，不能把内部值直接传给第三方。
            "dividend_type": {"none": "none", "qfq": "front", "hfq": "back"}[request.adjust.value],
            "fill_data": bool(request.options.get("fill_data", True)),
        }
        frame = self._read_history(api, kwargs)
        if download_missing:
            returned = set(frame["symbol"]) if "symbol" in frame else set()
            missing = [symbol for symbol in symbols if symbol not in returned]
            if missing:
                self._download_history(api, missing, period, start, end)
                recovered = self._read_history(api, kwargs | {"stock_list": missing})
                if not recovered.empty:
                    frame = recovered if frame.empty else pd.concat([frame, recovered], ignore_index=True)
        return DataResult(frame, self.name, kind, request.request_id, metadata={"provider_unit_contract": "xtquant-native-volume-amount"})

    @staticmethod
    def _download_history(
        api: Any,
        symbols: list[str],
        period: str,
        start: str,
        end: str,
        *,
        chunk_size: int | None = None,
        download_timeout_seconds: float | None = None,
        data_wait_seconds: float | None = None,
        incrementally: bool | None = None,
        server_only: bool = False,
    ) -> dict[str, Any]:
        downloader = getattr(api, "download_history_data2", None)
        if downloader is None:
            raise ProviderUnavailable("XtQuant 未提供历史行情批量下载")
        kwargs: dict[str, Any] = {
            "stock_list": symbols,
            "period": period,
            "start_time": start,
            "end_time": end,
        }
        optional = {
            "chunk_size": chunk_size,
            "download_timeout_seconds": download_timeout_seconds,
            "data_wait_seconds": data_wait_seconds,
            "incrementally": incrementally,
        }
        try:
            parameters = inspect.signature(downloader).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        for key, value in optional.items():
            if value is not None and (accepts_var_kw or key in parameters):
                kwargs[key] = value
        env_disable_cache = os.environ.get("BIGQMT_LOCAL_CACHE_ENABLED", "").strip().lower() in {"0", "false", "no", "off"}
        disable_local_cache = bool(server_only or env_disable_cache)
        client_obj = getattr(api, "client", None)
        cache_cfg = getattr(client_obj, "local_cache_config", None) if client_obj is not None else None
        restore_cache = False
        prev_cache_enabled: Any = None
        if disable_local_cache and isinstance(cache_cfg, dict) and cache_cfg.get("enabled", True):
            prev_cache_enabled = cache_cfg.get("enabled")
            cache_cfg["enabled"] = False
            restore_cache = True
        try:
            reply = downloader(**kwargs)
        except (TimeoutError, ConnectionError) as exc:
            raise DataSourceTimeout(f"XtQuant 下载历史数据失败: {exc}") from exc
        except Exception as exc:
            raise ProviderUnavailable(f"XtQuant 下载历史数据失败: {exc}") from exc
        finally:
            if restore_cache and isinstance(cache_cfg, dict):
                cache_cfg["enabled"] = prev_cache_enabled
        if isinstance(reply, dict):
            return reply
        return {"finished": len(symbols), "total": len(symbols)}

    def download_history(
        self,
        symbols: Sequence[str],
        period: str,
        start: Any = "",
        end: Any = "",
        *,
        chunk_size: int | None = None,
        download_timeout_seconds: float | None = None,
        data_wait_seconds: float | None = None,
        incrementally: bool | None = None,
        server_only: bool = False,
    ) -> dict[str, Any]:
        """触发 XtQuant / BigQMT 服务端历史数据批量下载，填充本地 QMT 缓存与 DAT 文件。"""
        api = self._api()
        external = [self.ticker_mapper.to_xtquant(item, "market_data") for item in symbols]
        if not external:
            return {"finished": 0, "total": 0}
        return self._download_history(
            api,
            external,
            period,
            _date(start),
            _date(end),
            chunk_size=chunk_size,
            download_timeout_seconds=download_timeout_seconds,
            data_wait_seconds=data_wait_seconds,
            incrementally=incrementally,
            server_only=server_only,
        )

    def _to_realtime_targets(self, symbols: Sequence[str]) -> list[str]:
        targets: list[str] = []
        for item in symbols:
            token = str(item).strip().upper()
            if token in MARKET_TOKENS:
                targets.append(token)
            else:
                targets.append(self.ticker_mapper.to_xtquant(item, "realtime"))
        return targets

    def get_whole_tick(
        self,
        symbols: Sequence[str],
        *,
        types: Sequence[str] | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        """获取全市场或指定代码的全推 tick 原始字典快照。"""
        api = self._api()
        targets = self._to_realtime_targets(symbols)
        if not targets:
            return {}
        getter = getattr(api, "get_full_tick", None)
        if getter is None:
            raise ProviderUnavailable("XtQuant 未提供 get_full_tick")
        kwargs: dict[str, Any] = {}
        try:
            parameters = inspect.signature(getter).parameters
        except (TypeError, ValueError):
            parameters = {}
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in parameters.values())
        if types is not None and (accepts_var_kw or "types" in parameters):
            kwargs["types"] = list(types)
        if timeout_seconds is not None and (accepts_var_kw or "timeout_seconds" in parameters):
            kwargs["timeout_seconds"] = timeout_seconds
        try:
            payload = getter(targets, **kwargs)
        except (TimeoutError, ConnectionError) as exc:
            raise DataSourceTimeout(f"XtQuant 全推快照请求失败: {exc}") from exc
        except Exception as exc:
            raise ProviderUnavailable(f"XtQuant 全推快照请求失败: {exc}") from exc
        normalized: dict[str, dict[str, Any]] = {}
        for symbol, value in (payload or {}).items():
            if not isinstance(value, dict):
                continue
            row = dict(value)
            for field_name in ("bidPrice", "askPrice", "bidVol", "askVol"):
                if isinstance(row.get(field_name), np.ndarray):
                    row[field_name] = row[field_name].tolist()
            normalized[str(symbol)] = row
        return normalized

    def _read_history(self, api: Any, kwargs: dict[str, Any]) -> pd.DataFrame:
        symbols = kwargs["stock_list"]
        try:
            getter = getattr(api, "get_market_data_ex", None) or getattr(api, "get_market_data")
            # 桥接扩展支持 subscribe；历史查询不需要常驻订阅，避免批量读取时
            # QMT 持续累积订阅。官方 SDK 的部分版本没有此参数，保持兼容。
            try:
                parameters = inspect.signature(getter).parameters
            except (TypeError, ValueError):
                parameters = {}
            if "subscribe" in parameters:
                kwargs["subscribe"] = False
            payload = getter(**kwargs)
        except (TimeoutError, ConnectionError) as exc:
            raise DataSourceTimeout(f"XtQuant 历史行情请求失败: {exc}") from exc
        except PermissionError as exc:
            raise ProviderPermissionError(f"XtQuant 行情权限不足: {exc}") from exc
        except Exception as exc:
            raise ProviderUnavailable(f"XtQuant 历史行情请求失败: {exc}") from exc
        frame = self._market_payload(payload, symbols)
        if not frame.empty and "symbol" in frame.columns:
            # 某些桥接/模拟实现会返回请求列表之外的证券；Provider 必须
            # 在统一边界截断，避免单证券请求拿到另一证券的最后一根 K 线。
            allowed = set(symbols)
            frame = frame[frame["symbol"].astype(str).isin(allowed)].copy()
        return frame

    def get_realtime(self, request: DataRequest) -> DataResult:
        api = self._api()
        symbols = [self.ticker_mapper.to_xtquant(item, "realtime") for item in request.symbols]
        try:
            payload = api.get_full_tick(symbols)
        except Exception as exc:
            raise ProviderUnavailable(f"XtQuant 实时行情请求失败: {exc}") from exc
        rows = []
        execution_state = {}
        for symbol, value in (payload or {}).items():
            row = dict(value) if isinstance(value, dict) else {"value": value}
            row["symbol"] = symbol
            rows.append(row)
            # Big QMT get_full_tick documents stockStatus as obsolete:
            # cash securities use openInt (13 = continuous trading). Preserve
            # this separately because the canonical OHLCV columns omit it.
            state_field = "openInt" if "openInt" in row else "stockStatus"
            for field_name in ("bidPrice", "askPrice", "bidVol", "askVol"):
                if isinstance(row.get(field_name), np.ndarray):
                    row[field_name] = row[field_name].tolist()
            execution_state[self.ticker_mapper.normalize(symbol)] = {
                "security_status": row.get(state_field), "status_field": state_field,
                "bid_prices": row.get("bidPrice", []), "ask_prices": row.get("askPrice", []),
                "bid_vols": row.get("bidVol", []), "ask_vols": row.get("askVol", []),
                "last_price": row.get("lastPrice"), "last_close": row.get("lastClose"),
            }
        return DataResult(pd.DataFrame(rows), self.name, DataKind.REALTIME, request.request_id,
                          metadata={"execution_state": execution_state})

    def get_stock_basic(self, request: DataRequest) -> DataResult:
        api = self._api()
        rows = []
        for symbol in request.symbols:
            code = self.ticker_mapper.to_xtquant(symbol, "instrument")
            detail = api.get_instrument_detail(code, True)
            if detail:
                rows.append({"symbol": code, **detail})
        return DataResult(pd.DataFrame(rows), self.name, DataKind.STOCK_BASIC, request.request_id)

    def get_trade_calendar(self, request: DataRequest) -> DataResult:
        api = self._api()
        market = request.exchange or "SH"
        getter = getattr(api, "get_trading_calendar", None) or getattr(api, "get_trading_dates")
        values = getter(market, _date(request.start), _date(request.end))
        normalized = [_normalize_calendar_day(v) for v in (values or [])]
        normalized = [day for day in normalized if day]
        frame = pd.DataFrame({"exchange": market, "trade_date": normalized, "is_open": 1})
        return DataResult(frame, self.name, DataKind.TRADE_CALENDAR, request.request_id)

    def get_financial(self, request: DataRequest) -> DataResult:
        api = self._api()
        symbols = [self.ticker_mapper.to_xtquant(item, "financial") for item in request.symbols]
        tables = [request.table or "Income"]
        try:
            payload = api.get_financial_data(
                symbols, table_list=tables, start_time=_date(request.start),
                end_time=_date(request.end), report_type=request.report_type or "report_time",
            )
        except TypeError:
            # 部分桥接版本将 stock_list 定义为关键字参数；两种签名均在
            # Adapter 内兼容，业务层不需要判断安装版本。
            payload = api.get_financial_data(
                stock_list=symbols, table_list=tables, start_time=_date(request.start),
                end_time=_date(request.end), report_type=request.report_type or "report_time",
            )
        frames = []
        for symbol, table_data in (payload or {}).items():
            table_frame = table_data.get(tables[0], table_data) if isinstance(table_data, dict) else table_data
            frame = self._as_frame(table_frame)
            if not frame.empty:
                frame["symbol"] = symbol
                frames.append(frame)
        return DataResult(pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(), self.name, DataKind.FINANCIAL, request.request_id)

    def get_adj_factor(self, request: DataRequest) -> DataResult:
        api = self._api()
        frames = []
        for symbol in request.symbols:
            frame = self._as_frame(api.get_divid_factors(self.ticker_mapper.to_xtquant(symbol, "market_data"), _date(request.start), _date(request.end)))
            if not frame.empty:
                frame["symbol"] = symbol
                frames.append(frame)
        return DataResult(pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(), self.name, DataKind.ADJ_FACTOR, request.request_id)

    def get_level2(self, request: DataRequest) -> DataResult:
        return self._get_history(request, DataKind.LEVEL2, request.frequency or "l2quote")

    def get_extension(self, data_kind: DataKind, request: DataRequest) -> DataResult:
        api = self._api()
        if data_kind == DataKind.SECTOR_LIST:
            return self._get_sector_list(api, request)
        if data_kind == DataKind.INSTRUMENT:
            rows = []
            for symbol in request.symbols:
                external = self.ticker_mapper.to_xtquant(symbol, "instrument")
                # Bridge 0.3.78 accepts only stock_code; official SDK also
                # permits the single-argument form.
                detail = api.get_instrument_detail(external)
                if detail:
                    rows.append({**detail, "symbol": self.ticker_mapper.normalize(symbol)})
            return DataResult(pd.DataFrame(rows), self.name, data_kind, request.request_id,
                              metadata={"adjust": "none", "frequency": "snapshot"})
        if data_kind == DataKind.SECTOR_MEMBER:
            sector_name = str(request.options.get("sector_name", ""))
            getter = getattr(api, "get_stock_list_in_sector", None)
            if getter is None:
                raise ProviderUnavailable("XtQuant 未提供板块成分查询")
            values = getter(sector_name)
            return DataResult(pd.DataFrame({"symbol": list(values or [])}), self.name, data_kind, request.request_id)
        if data_kind == DataKind.ST:
            getter = getattr(api, "get_his_st_data", None)
            if getter is None:
                raise ProviderUnavailable("XtQuant 未提供历史 ST 查询")
            rows = []
            for symbol in request.symbols or (request.options.get("ts_code", ""),):
                if not symbol:
                    continue
                rows.extend(_as_records(getter(self.ticker_mapper.to_xtquant(symbol, "instrument"))))
            return DataResult(pd.DataFrame(rows), self.name, data_kind, request.request_id)
        raise NotImplementedError(f"XtQuant 不支持扩展数据类型 {data_kind.value}")

    def _get_sector_list(self, api: Any, request: DataRequest) -> DataResult:
        getter = getattr(api, "get_sector_list", None)
        if getter is None:
            raise ProviderUnavailable("XtQuant 未提供板块列表查询")
        try:
            try:
                parameters = inspect.signature(getter).parameters
            except (TypeError, ValueError):
                parameters = {}
            accepts_fallback = "allow_fallback" in parameters or any(
                parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
            )
            options = {"allow_fallback": bool(request.options.get("allow_fallback"))} if accepts_fallback else {}
            values = getter(**options)
        except (TimeoutError, ConnectionError) as exc:
            raise DataSourceTimeout(f"XtQuant 板块列表读取失败: {exc}") from exc
        except PermissionError as exc:
            raise ProviderPermissionError(f"XtQuant 板块列表权限不足: {exc}") from exc
        except Exception as exc:
            raise ProviderUnavailable(f"XtQuant 板块列表读取失败: {exc}") from exc
        if isinstance(values, dict):
            values = values.get("sectors", values.get("data"))
        if not isinstance(values, list):
            raise ProviderUnavailable("XtQuant 板块列表返回格式错误")
        frame = pd.DataFrame({"sector": sorted(str(value) for value in values if value)})
        return DataResult(frame, self.name, DataKind.SECTOR_LIST, request.request_id)

    def get_local_data(self, **kwargs: Any) -> Any:
        """读取 QMT 本地缓存，不触发下载；仅暴露给 DataHub 迁移适配层。"""

        api = self._api()
        getter = getattr(api, "get_local_data", None)
        if getter is None:
            raise ProviderUnavailable("XtQuant 当前版本未提供 get_local_data")
        try:
            return getter(**kwargs)
        except (TimeoutError, ConnectionError) as exc:
            raise DataSourceTimeout(f"XtQuant 本地行情读取失败: {exc}") from exc
        except Exception as exc:
            raise ProviderUnavailable(f"XtQuant 本地行情读取失败: {exc}") from exc

    def subscribe_quote(self, symbols: Sequence[str], callback: Callback | None = None) -> str:
        return self._subscribe(symbols, callback)

    def subscribe_tick(self, symbols: Sequence[str], callback: Callback | None = None) -> str:
        return self._subscribe(symbols, callback)

    def subscribe_whole_quote(self, symbols: Sequence[str], callback: Callback | None = None) -> str:
        """订阅全市场（SH/SZ/BJ）或指定代码列表的全推实时快照。"""
        api = self._api()
        if not symbols:
            raise SubscriptionError("订阅列表不能为空")
        subscriber = getattr(api, "subscribe_whole_quote", None)
        if subscriber is None:
            raise SubscriptionError("XtQuant 未提供 subscribe_whole_quote")
        external_targets = self._to_realtime_targets(symbols)
        subscription = _QuoteSubscription(callback or self._emit)
        try:
            handle = subscriber(external_targets, callback=subscription.dispatch)
        except Exception as exc:
            subscription.callback = None
            raise SubscriptionError(f"XtQuant 全推订阅 {external_targets} 失败: {exc}") from exc
        if handle is None or handle == -1:
            subscription.callback = None
            raise SubscriptionError(f"XtQuant 全推订阅 {external_targets} 失败: SDK 返回 {handle!r}")
        subscription.handles.append(handle)
        return self._record_subscription(subscription)

    def _subscribe(self, symbols: Sequence[str], callback: Callback | None) -> str:
        api = self._api()
        if not symbols:
            raise SubscriptionError("订阅列表不能为空")
        external_symbols = [self.ticker_mapper.to_xtquant(symbol, "realtime") for symbol in symbols]
        subscription = _QuoteSubscription(callback or self._emit)
        try:
            for symbol, external in zip(symbols, external_symbols, strict=True):
                try:
                    handle = api.subscribe_quote(external, period="tick", count=0, callback=subscription.dispatch)
                except Exception as exc:
                    raise SubscriptionError(f"XtQuant 订阅 {symbol} 失败: {exc}") from exc
                if handle == -1:
                    raise SubscriptionError(f"XtQuant 订阅 {symbol} 失败: SDK 返回 -1")
                subscription.handles.append(handle)
        except BaseException as exc:
            subscription.callback = None
            if subscription.handles:
                try:
                    self._unsubscribe(self._record_subscription(subscription))
                except Exception as cleanup_error:
                    exc.add_note(f"释放部分 XtQuant 订阅失败: {cleanup_error}")
            raise
        return self._record_subscription(subscription)

    def _record_subscription(self, subscription: _QuoteSubscription) -> str:
        subscription_id = "|".join(str(handle) for handle in subscription.handles)
        self._subscriptions[subscription_id] = subscription
        return subscription_id

    def unsubscribe_quote(self, subscription_id: str) -> None:
        self._unsubscribe(subscription_id)

    def unsubscribe_tick(self, subscription_id: str) -> None:
        self._unsubscribe(subscription_id)

    def _unsubscribe(self, subscription_id: str) -> None:
        subscription = self._subscriptions.get(subscription_id)
        if subscription is None:
            subscription = _QuoteSubscription(handles=[item for item in subscription_id.split("|") if item])
        subscription.callback = None
        api = self._api()
        pending = []
        first_error = None
        for handle in subscription.handles:
            try:
                api.unsubscribe_quote(int(handle) if str(handle).isdigit() else handle)
            except Exception as exc:
                pending.append(handle)
                if first_error is None:
                    first_error = handle, exc
        if first_error is not None:
            subscription.handles = pending
            self._subscriptions[subscription_id] = subscription
            failed_handle, error = first_error
            raise SubscriptionError(f"XtQuant 取消订阅 {failed_handle} 失败: {error}") from error
        self._subscriptions.pop(subscription_id, None)

    def register_callback(self, callback: Callback) -> None:
        if callback not in self._callbacks:
            self._callbacks.append(callback)

    def _emit(self, payload: Any) -> None:
        for callback in tuple(self._callbacks):
            callback(payload)

    def close(self) -> None:
        for subscription_id in tuple(self._subscriptions):
            try:
                self._unsubscribe(subscription_id)
            except SubscriptionError:
                continue
        self._callbacks.clear()

    @classmethod
    def _market_payload(cls, payload: Any, symbols: list[str]) -> pd.DataFrame:
        frames = []
        if isinstance(payload, dict):
            # 官方 get_market_data 的 K 线返回是
            # dict[field] -> DataFrame(index=stock, columns=time)，而桥接层的
            # get_market_data_ex 返回 dict[stock] -> DataFrame；两种结构都在
            # Adapter 内收敛，业务层不需要分支。
            field_names = {"time", "open", "high", "low", "close", "volume", "amount", "preClose", "pre_close"}
            if set(payload).intersection(field_names) and any(isinstance(value, pd.DataFrame) for value in payload.values()):
                return cls._field_payload(payload, symbols)
            for symbol, value in payload.items():
                frame = cls._as_frame(value)
                if frame.empty:
                    continue
                frame["symbol"] = symbol
                frames.append(frame)
        else:
            frame = cls._as_frame(payload)
            if not frame.empty:
                frame["symbol"] = symbols[0] if len(symbols) == 1 else pd.NA
                frames.append(frame)
        return pd.concat(frames, ignore_index=True) if frames else pd.DataFrame()

    @classmethod
    def _field_payload(cls, payload: dict[str, Any], symbols: list[str]) -> pd.DataFrame:
        rows = []
        available = next((value for value in payload.values() if isinstance(value, pd.DataFrame)), pd.DataFrame())
        stocks = list(available.index) if not available.empty else symbols
        times = list(available.columns) if not available.empty else []
        for stock in stocks:
            for timestamp in times:
                row: dict[str, Any] = {"symbol": stock, "time": timestamp}
                for field_name, value in payload.items():
                    if not isinstance(value, pd.DataFrame) or stock not in value.index or timestamp not in value.columns:
                        continue
                    row[field_name] = value.loc[stock, timestamp]
                rows.append(row)
        return pd.DataFrame(rows)

    @staticmethod
    def _as_frame(value: Any) -> pd.DataFrame:
        if value is None:
            return pd.DataFrame()
        if isinstance(value, pd.DataFrame):
            frame = value.reset_index() if value.index.name is not None or not isinstance(value.index, pd.RangeIndex) else value.copy()
            if "index" in frame.columns and "time" not in frame.columns:
                frame = frame.rename(columns={"index": "time"})
            return frame
        if isinstance(value, dict) and value.get("__bigqmt_type__") == "DataFrame":
            return pd.DataFrame(value.get("records", []))
        if isinstance(value, np.ndarray) and value.dtype.names:
            return pd.DataFrame({name: list(value[name]) for name in value.dtype.names})
        if isinstance(value, (list, tuple, dict, np.ndarray)):
            return pd.DataFrame(value)
        return pd.DataFrame()


def _date(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        return value.strftime("%Y%m%d")
    return str(value).replace("-", "")[:14]


def _normalize_calendar_day(value: Any) -> str:
    if value is None:
        return ""
    text = str(value).strip()
    if not text:
        return ""
    if text.endswith(".0") and text[:-2].isdigit():
        text = text[:-2]
    if text.isdigit():
        if len(text) == 8:
            try:
                return datetime.strptime(text, "%Y%m%d").strftime("%Y-%m-%d")
            except ValueError:
                return ""
        if len(text) == 14:
            try:
                return datetime.strptime(text, "%Y%m%d%H%M%S").strftime("%Y-%m-%d")
            except ValueError:
                return ""
        num = int(text)
        # 合法时间戳区间：1990-01-01 .. 2100-01-01
        if 631_152_000_000 <= num <= 4_102_444_800_000:
            return pd.Timestamp(num, unit="ms", tz="UTC").tz_convert("Asia/Shanghai").strftime("%Y-%m-%d")
        if 631_152_000 <= num <= 4_102_444_800:
            return pd.Timestamp(num, unit="s", tz="UTC").tz_convert("Asia/Shanghai").strftime("%Y-%m-%d")
        return ""
    parsed = pd.to_datetime(text, errors="coerce")
    if pd.isna(parsed):
        return ""
    if parsed.tzinfo is not None:
        parsed = parsed.tz_convert("Asia/Shanghai")
    return parsed.strftime("%Y-%m-%d")


def _as_records(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, pd.DataFrame):
        return value.to_dict(orient="records")
    if isinstance(value, dict):
        return [value]
    if isinstance(value, (list, tuple)):
        return [item if isinstance(item, dict) else {"value": item} for item in value]
    return []
