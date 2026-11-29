"""STOP_LOSS_RULES.md 的持仓与账户评估。"""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field, model_validator

if TYPE_CHECKING:
    from .account_assets import AssetPoint, Holding


StopMethod = Literal["cost", "trailing", "price"]
HoldingType = Literal["short_stock", "long_stock", "broad_etf", "theme_etf", "bond"]


@dataclass(frozen=True)
class StopPreset:
    label: str
    method: StopMethod
    percent: int
    guidance: str


PRESETS: dict[HoldingType, StopPreset] = {
    "short_stock": StopPreset("短线个股", "cost", 10, "成本下方 7%–10%，也可参考关键均线或买入价下方 2–3 倍 ATR。"),
    "long_stock": StopPreset("中长期个股", "trailing", 20, "成本下方 15%–20%，或较高点回撤 20%–25%。"),
    "broad_etf": StopPreset("宽基 ETF", "cost", 20, "优先用再平衡和仓位上限。若设置止损，可参考 15%–20% 或年线。"),
    "theme_etf": StopPreset("行业／主题 ETF", "trailing", 20, "成本下方约 15%，或较高点回撤 20%。"),
    "bond": StopPreset("债券 ETF／债基", "trailing", 3, "较高点回撤 2%–3% 时复核原因。"),
}

GRADE_ORDER = ("已触发", "复核信号", "高风险", "预警", "正常", "待数据", "未设置")


class StopRule(BaseModel):
    holding_type: HoldingType
    method: StopMethod
    value: Decimal = Field(gt=0, allow_inf_nan=False)

    @model_validator(mode="after")
    def validate_value(self):
        if self.method != "price" and self.value >= 1:
            raise ValueError("止损幅度必须小于 100%")
        return self

    def threshold(self, cost: Decimal | None, high: Decimal | None) -> Decimal | None:
        if self.method == "price":
            return self.value
        base = cost if self.method == "cost" else high
        return base * (1 - self.value) if base is not None and base > 0 else None


@dataclass(frozen=True)
class HoldingRisk:
    grade: str
    reason: str
    stop_price: Decimal | None = None
    drawdown: Decimal | None = None
    loss_share: Decimal | None = None


def evaluate_holding(
    holding: Holding,
    total_asset: Decimal,
    rule: StopRule | None,
    high: Decimal | None,
    floor: Decimal | None = None,
) -> HoldingRisk:
    price = holding.price if holding.price is not None and holding.price > 0 else None
    drawdown = price / high - 1 if price is not None and high is not None and high > 0 else None
    if rule is None:
        return HoldingRisk("未设置", "选择品种与止损方式", drawdown=drawdown)
    line = rule.threshold(holding.cost_price, high)
    if floor is not None:
        line = max(line, floor) if line is not None else floor
    if line is None or price is None:
        return HoldingRisk("待数据", "缺少有效成本、现价或高点", line, drawdown)

    weight = (holding.market_value / total_asset
              if holding.market_value is not None and holding.market_value >= 0 and total_asset > 0 else None)
    cost = holding.cost_price
    loss_share = (max(cost - line, Decimal(0)) / price * weight
                  if cost is not None and cost > 0 and weight is not None else None)
    if price <= line:
        grade, reason = ("复核信号", "债券品种达到异常回撤线") if rule.holding_type == "bond" else (
            "已触发", "现价达到止损线"
        )
    elif loss_share is not None and loss_share > Decimal("0.01"):
        grade, reason = "高风险", "预计亏损超过总资产的 1%"
    elif weight is not None and rule.holding_type in {"short_stock", "long_stock"} and weight > Decimal("0.05"):
        grade, reason = "预警", "单只个股仓位超过总资产的 5%"
    elif loss_share is not None and loss_share > Decimal("0.005"):
        grade, reason = "预警", "预计亏损超过总资产的 0.5%"
    elif price <= line * Decimal("1.02"):
        grade, reason = "预警", "现价距止损线不超过 2%"
    else:
        grade, reason = "正常", "现价高于预警区间"
    return HoldingRisk(grade, reason, line, drawdown, loss_share)


ACCOUNT_LEVELS = (
    (Decimal("-0.10"), "防守", "将权益仓位降至 5% 以内，保留生活费安全垫"),
    (Decimal("-0.08"), "降仓", "将权益仓位降至 15%–20%，资金转入安全垫"),
    (Decimal("-0.05"), "复盘", "查明回撤来源，暂停新增风险资产"),
    (Decimal("-0.03"), "预警", "检查回撤来源，暂不操作"),
    (Decimal("0"), "正常", "维持计划"),
)


def account_drawdown(history: list[AssetPoint]) -> tuple[Decimal, str, str, str] | None:
    ordered = sorted(history, key=lambda point: point.day)
    indices = [point.net_value_index for point in ordered
               if point.net_value_index is not None and point.net_value_index > 0]
    use_index = len(indices) > 1 and ordered[-1].net_value_index == indices[-1]
    values = indices if use_index else [point.net_asset for point in ordered]
    if len(values) < 2 or max(values) <= 0:
        return None
    drawdown = values[-1] / max(values) - 1
    label, guidance = next((label, text) for threshold, label, text in ACCOUNT_LEVELS if drawdown <= threshold)
    return drawdown, label, guidance, "累计净值指数" if use_index else "资产净值金额（受出入金影响）"
