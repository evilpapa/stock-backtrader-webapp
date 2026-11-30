"""YAML/环境变量配置。"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from .normalizer import UnitConfig
from .router import DataRouter, RoutePolicy
from .ticker import TickerMapper


@dataclass
class DataHubConfig:
    """DataHub 运行配置。凭证在运行时注入。"""

    providers: dict[str, dict[str, Any]] = field(default_factory=dict)
    routing: dict[str, RoutePolicy] = field(default_factory=dict)
    storage: dict[str, Any] = field(default_factory=dict)
    cache: dict[str, Any] = field(default_factory=dict)
    xtquant_formats: dict[str, dict[str, str]] = field(default_factory=dict)
    units: dict[str, UnitConfig] = field(default_factory=dict)
    retry: dict[str, Any] = field(default_factory=dict)

    @property
    def ticker_mapper(self) -> TickerMapper:
        return TickerMapper(self.xtquant_formats)


def resolve_tushare_token(token: str = "", *, dotenv_path: Path | None = None) -> str | None:
    """按显式参数、进程环境和指定的 .env 路径解析凭证。"""
    resolved = token.strip() or os.getenv("TUSHARE_TOKEN", "").strip()
    if resolved:
        return resolved
    if dotenv_path is None or not dotenv_path.exists():
        return None
    match = re.search(
        r"^TUSHARE_TOKEN\s*=\s*[\"']?([^\"'\s#]+)",
        dotenv_path.read_text(encoding="utf-8"),
        re.MULTILINE,
    )
    return match.group(1) if match else None


def load_config(path: str | Path | None = None) -> DataHubConfig:
    """读取 YAML 并注入 Token/QMT 路径等环境变量。"""

    config_path = Path(path) if path else Path(__file__).with_name("config") / "datahub.yaml"
    raw: dict[str, Any] = {}
    if config_path.exists():
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    providers = dict(raw.get("providers", {}))
    providers.setdefault("tushare", {})["token"] = os.getenv("TUSHARE_TOKEN", providers.get("tushare", {}).get("token", ""))
    providers.setdefault("xtquant", {})["qmt_path"] = os.getenv("QMT_PATH", providers.get("xtquant", {}).get("qmt_path", ""))
    retry = dict(raw.get("retry", {}))
    route_values: dict[str, dict[str, Any]] = {}
    if raw.get("inherit_default_routes", False):
        route_values = {
            kind.value: {"providers": policy.providers, "fallback_on_empty": policy.fallback_on_empty}
            for kind, policy in DataRouter.DEFAULT_POLICIES.items()
        }
    for kind, overrides in (raw.get("routing") or {}).items():
        route_values[kind] = {**route_values.get(kind, {}), **(overrides or {})}
    routing = {
        kind: RoutePolicy.from_mapping(values, default_retries=retry.get("count", 0))
        for kind, values in route_values.items()
    }
    units = {name: UnitConfig(**values) for name, values in raw.get("units", {}).items()}
    return DataHubConfig(
        providers=providers, routing=routing, storage=dict(raw.get("storage", {})),
        cache=dict(raw.get("cache", {})), xtquant_formats=dict(raw.get("ticker", {}).get("xtquant_formats", {})),
        units=units, retry=retry,
    )
