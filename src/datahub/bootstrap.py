"""DataHub 默认组装入口。"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING

from .config import DataHubConfig, load_config
from .factory import ProviderFactory
from .normalizer import Normalizer
from .router import DataRouter, RoutePolicy
from .resource_lifecycle import close_on_error
from .service import MarketDataService
from .storage import DataRepository, MemoryCache

if TYPE_CHECKING:
    from .providers.qmt_bridge import BridgeProfile, SimulationDispatch


@contextmanager
def open_qmt_service(profile: BridgeProfile, *, clock=None, dispatch: SimulationDispatch | None = None):
    """默认只读的部署入口。执行行情仅使用同一个经身份检查的桥接，不构造备用源或缓存。"""
    from .providers.qmt_bridge import bridge_providers

    with bridge_providers(profile, clock=clock, dispatch=dispatch) as (broker, quotes):
        router = DataRouter({quotes.name: quotes}, {
            kind: RoutePolicy((quotes.name,)) for kind in DataRouter.DEFAULT_POLICIES if quotes.supports(kind)
        })
        yield broker, MarketDataService(router)


def create_repository_service(repository: DataRepository) -> MarketDataService:
    """接管本地仓库并创建无远程 Provider 的服务；组装失败同样释放仓库。"""
    with close_on_error((repository,)):
        return MarketDataService(DataRouter({}), repository=repository)


def create_service(
    config: DataHubConfig | None = None,
    *,
    config_path: str | Path | None = None,
    repository: DataRepository | None = None,
    tushare_token: str | None = None,
    tushare_timeout: float | None = None,
) -> MarketDataService:
    """按 YAML 创建生产 Facade；真实 SDK 仍在 Provider 内延迟加载。"""

    config = config or load_config(config_path)
    overrides = {
        key: value
        for key, value in (("token", tushare_token or None), ("timeout", tushare_timeout))
        if value is not None
    }
    if overrides and "tushare" in config.providers:
        tushare = {**config.providers["tushare"], **overrides}
        config = replace(config, providers={**config.providers, "tushare": tushare})
    providers = ProviderFactory.create_enabled(config)
    with close_on_error(providers.values()):
        router = DataRouter(providers, config.routing)
        normalizer = Normalizer(unit_configs={**Normalizer().unit_configs, **config.units}, ticker_mapper=config.ticker_mapper)
        cache = MemoryCache(float(config.cache.get("ttl_seconds", 3600))) if config.cache.get("enabled", True) else None
        return MarketDataService(router, normalizer, repository, cache, config.ticker_mapper)
