"""Offline deployment manifest and explicit instance-to-bridge binding."""
from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Annotated, Literal, NamedTuple, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

Name = Annotated[str, Field(pattern=r"^[a-z][a-z0-9_-]{0,63}$")]
Environment = Literal["sim", "live"]
SMALL = "small_cap_v5_blend50"
HUSKY = "attack_husky_milestone_1"
ORDER_STAGES = {SMALL: {"execute", "resume", "cleanup"}, HUSKY: {"auction", "sell", "cleanup"}}


class _Record(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True, hide_input_in_errors=True)


class _Account(_Record):
    account_alias: Name
    channel: Name
    valkey_port: int = Field(ge=1, le=65535)
    valkey_db: int = Field(ge=0)


class Simulation(_Account):
    qmt_host: Literal["192.168.0.100"]


class Production(_Account):
    qmt_host: Literal["192.168.0.200"]


class Instance(_Record):
    instance_id: Name
    role: Literal["stable", "candidate", "production"]
    strategy_id: Name
    release: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")
    mode: Literal["disabled", "observe", "shadow", "auto", "sell_only"]
    capital_yuan: int = Field(ge=0)

    @property
    def environment(self) -> Environment:
        return "live" if self.role == "production" else "sim"

    @model_validator(mode="after")
    def validate_mode(self) -> Self:
        if self.role != "stable" and self.mode in {"auto", "sell_only"}:
            raise ValueError("only stable simulation may declare order modes")
        if self.mode in {"auto", "shadow"} and self.capital_yuan == 0:
            raise ValueError("auto and shadow require positive capital")
        return self


class Layout(NamedTuple):
    ledger: Path | None
    state: Path


class Manifest(_Record):
    sim: Simulation
    live: Production
    instances: tuple[Instance, ...] = Field(strict=False, min_length=1)

    @model_validator(mode="after")
    def validate_bindings(self) -> Self:
        if self.sim.channel == self.live.channel or self.sim.account_alias == self.live.account_alias:
            raise ValueError("simulation and production need distinct channels and aliases")
        ids = set()
        stable = {}
        production = {}
        for item in self.instances:
            if item.instance_id in ids:
                raise ValueError("duplicate instance_id")
            ids.add(item.instance_id)
            if item.role == "candidate":
                continue
            group = stable if item.role == "stable" else production
            if item.strategy_id in group:
                raise ValueError("duplicate deployment for strategy and role")
            group[item.strategy_id] = item
        for strategy, item in production.items():
            reference = stable.get(strategy)
            if reference is None or reference.release != item.release:
                raise ValueError("production needs a matching stable simulation release")
            if item.mode == "shadow" and reference.mode != "auto":
                raise ValueError("shadow comparison requires active stable simulation")
        return self

    def account_ledger(self, root: Path, environment: Environment) -> Path:
        """Physical account path for reconciliation. Does not open a database."""
        account = {"live": self.live, "sim": self.sim}[environment]
        return root / environment / account.account_alias / "portfolios.sqlite"

    def instance(self, instance_id: str) -> Instance:
        item = next((i for i in self.instances if i.instance_id == instance_id), None)
        if item is None:
            raise ValueError("unknown instance_id")
        return item

    def layout(self, root: Path, instance_id: str) -> Layout:
        """Derive paths only. Treat root as a trusted, dedicated data directory."""
        item = self.instance(instance_id)
        account_ledger = self.account_ledger(root, item.environment)
        shadow = item.mode == "shadow"
        state = account_ledger.parent / ("shadow" if shadow else "instances") / item.instance_id
        ledger = account_ledger if item.mode in {"auto", "sell_only"} else None
        return Layout(ledger, state)


def load_manifest(path: Path) -> Manifest:
    with path.open("rb") as stream:
        return Manifest.model_validate(tomllib.load(stream))


def instance_profile(manifest: Manifest, instance_id: str, private: dict):
    """Check the local profile even for offline stages, without opening a connection."""
    from src.datahub.providers.qmt_bridge import BridgeProfile

    instance = manifest.instance(instance_id)
    if instance.mode == "disabled":
        raise ValueError("instance disabled")
    account = manifest.live if instance.environment == "live" else manifest.sim
    profile = BridgeProfile.model_validate(private)
    if profile.model_dump() != {"environment": instance.environment, **account.model_dump()}:
        raise ValueError("private bridge profile differs from deployment")
    return profile


def open_instance_bridge(manifest: Manifest, instance_id: str, private: dict, *, clock=None,
                         order_stage: str | None = None):
    """Read-only unless explicitly requested for a stable automatic simulation stage."""
    from src.datahub.bootstrap import open_qmt_service
    from src.datahub.providers.qmt_bridge import SimulationDispatch

    profile = instance_profile(manifest, instance_id, private)
    item = manifest.instance(instance_id)
    dispatch = None
    if order_stage is not None:
        if (item.role != "stable" or item.mode != "auto"
                or order_stage not in ORDER_STAGES.get(item.strategy_id, ())):
            raise ValueError("simulation orders require stable auto mode")
        dispatch = SimulationDispatch(strategy_id=item.strategy_id, stage=order_stage)
    return open_qmt_service(profile, clock=clock, dispatch=dispatch)
