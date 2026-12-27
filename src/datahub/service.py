"""MarketDataService Facade：业务层唯一入口。"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pandas as pd

from .exceptions import ProviderUnavailable
from .models import DataKind, DataRequest, DataResult
from .normalizer import Normalizer
from .provider import Callback
from .router import DataRouter
from .resource_lifecycle import close_resources
from .storage import DataRepository, MemoryCache
from .ticker import TickerMapper


@dataclass
class MarketDataService:
    """统一获取、标准化、缓存和持久化的 Facade。"""

    router: DataRouter
    normalizer: Normalizer | None = None
    repository: DataRepository | None = None
    cache: MemoryCache | None = None
    ticker_mapper: TickerMapper | None = None

    def __post_init__(self) -> None:
        self.normalizer = self.normalizer or Normalizer(ticker_mapper=self.ticker_mapper or TickerMapper())

    def get(self, data_kind: DataKind | str, request: DataRequest, *, use_cache: bool = True, persist: bool = False) -> pd.DataFrame:
        kind = data_kind if isinstance(data_kind, DataKind) else DataKind(str(data_kind))
        source_hint = self._cache_source(kind)
        # 数据类型必须参与 Key；相同 symbol/date 参数在 stock_basic 与 daily
        # 场景下不能共享缓存。
        key = f"{kind.value}:{request.cache_key(source_hint)}"
        if use_cache and self.cache:
            cached = self.cache.get(key)
            if cached is not None:
                if persist and self.repository:
                    self.repository.save(cached, request)
                return cached.data.copy()
        routed = self.router.route(kind, request)
        normalized = self.normalizer.normalize(routed, request)
        if use_cache and self.cache:
            actual_key = f"{kind.value}:{request.cache_key(normalized.source)}"
            self.cache.put(actual_key, normalized)
        if persist and self.repository:
            self.repository.save(normalized, request)
        return normalized.data.copy()

    def _cache_source(self, kind: DataKind) -> str | None:
        """选择当前可用的首选源，避免备用源结果污染首选源缓存。"""

        policy = self.router.policies.get(kind)
        if policy is None:
            return None
        for name in policy.providers:
            provider = self.router.providers.get(name)
            if provider is None or not provider.supports(kind):
                continue
            try:
                if provider.is_available():
                    return name
            except Exception:
                continue
        return policy.providers[0] if policy.providers else None

    def get_cached(self, data_kind: DataKind | str, request: DataRequest, *, source: str | None = None) -> pd.DataFrame | None:
        """从配置的 Repository 读取已规范的缓存或显式标注口径的原始快照。"""
        if self.repository is None:
            raise ValueError('尚未配置数据仓库')
        kind = data_kind if isinstance(data_kind, DataKind) else DataKind(str(data_kind))
        result = self.repository.query(kind, request, source=source)
        if result is None:
            return None
        frame = result.data.copy()
        frame.attrs.update(result.metadata)
        frame.attrs.update({'source': result.source, 'data_kind': kind.value})
        return frame

    def get_daily(self, request: DataRequest, **kwargs: bool) -> pd.DataFrame:
        return self.get(DataKind.DAILY, request, **kwargs)

    def get_minute(self, request: DataRequest, **kwargs: bool) -> pd.DataFrame:
        return self.get(DataKind.MINUTE, request, **kwargs)

    def get_tick(self, request: DataRequest, **kwargs: bool) -> pd.DataFrame:
        return self.get(DataKind.TICK, request, **kwargs)

    def get_realtime(self, request: DataRequest, **kwargs: bool) -> pd.DataFrame:
        return self.get(DataKind.REALTIME, request, **kwargs)

    def get_stock_basic(self, request: DataRequest, **kwargs: bool) -> pd.DataFrame:
        return self.get(DataKind.STOCK_BASIC, request, **kwargs)

    def get_trade_calendar(self, request: DataRequest, **kwargs: bool) -> pd.DataFrame:
        return self.get(DataKind.TRADE_CALENDAR, request, **kwargs)

    def get_financial(self, request: DataRequest, **kwargs: bool) -> pd.DataFrame:
        return self.get(DataKind.FINANCIAL, request, **kwargs)

    def get_adj_factor(self, request: DataRequest, **kwargs: bool) -> pd.DataFrame:
        return self.get(DataKind.ADJ_FACTOR, request, **kwargs)

    def query(self, data_kind: DataKind | str, request: DataRequest, **kwargs: bool) -> pd.DataFrame:
        """查询 DataHub 扩展能力，保持与标准数据相同的路由/缓存流程。"""

        return self.get(data_kind, request, **kwargs)

    def _provider_with(self, method_name: str, kind: DataKind = DataKind.REALTIME) -> Any:
        policy = self.router.policies.get(kind)
        candidates: list[str] = list(policy.providers) if policy else []
        for name in self.router.providers:
            if name not in candidates:
                candidates.append(name)
        for name in candidates:
            provider = self.router.providers.get(name)
            if provider is not None and callable(getattr(provider, method_name, None)):
                return provider
        raise ProviderUnavailable(f"当前 DataHub 未配置支持 {method_name} 的数据源")

    def subscribe_whole_quote(self, symbols: Sequence[str], callback: Callback | None = None) -> str:
        """经 DataHub 订阅全推实时行情（支持 SH/SZ/BJ 市场代码或股票代码）。"""
        provider = self._provider_with("subscribe_whole_quote", DataKind.REALTIME)
        return provider.subscribe_whole_quote(symbols, callback=callback)

    def unsubscribe_quote(self, subscription_id: str) -> None:
        """释放经 DataHub 建立的实时/全推订阅。"""
        provider = self._provider_with("unsubscribe_quote", DataKind.REALTIME)
        provider.unsubscribe_quote(subscription_id)

    def get_whole_tick(
        self,
        symbols: Sequence[str],
        *,
        types: Sequence[str] | None = None,
        timeout_seconds: float | None = None,
    ) -> dict[str, dict[str, Any]]:
        """经 DataHub 拉取全推 tick 原始快照（适合市场级全量兜底）。"""
        provider = self._provider_with("get_whole_tick", DataKind.REALTIME)
        return provider.get_whole_tick(symbols, types=types, timeout_seconds=timeout_seconds)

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
        """经 DataHub 触发底层行情源批量历史数据下载（如填充 QMT 本地 DAT）。"""
        provider = self._provider_with("download_history", DataKind.MINUTE)
        return provider.download_history(
            symbols,
            period,
            start,
            end,
            chunk_size=chunk_size,
            download_timeout_seconds=download_timeout_seconds,
            data_wait_seconds=data_wait_seconds,
            incrementally=incrementally,
            server_only=server_only,
        )

    def close(self) -> None:
        """Attempt every distinct close before reporting the first failure."""
        close_resources((self.repository, *self.router.providers.values()))
