"""Stable strategy identities and the metadata shared by execution and the app."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StrategySpec:
    strategy_id: str
    title: str
    kind: str
    class_name: str | None = None


@dataclass(frozen=True)
class StrategyDefinition:
    strategy_id: str
    title: str
    description: str
    kind: str | None = None
    class_name: str | None = None
    app_key: str | None = None
    app_title: str | None = None


STRATEGY_CATALOG = {
    strategy.strategy_id: strategy
    for strategy in (
        StrategyDefinition(
            "ma", "单均线", "以价格与单条移动均线的关系生成买卖信号。",
            "backtrader", "MaStrategy", app_key="Ma",
        ),
        StrategyDefinition(
            "macross", "双均线", "以快慢均线交叉识别趋势变化。",
            "backtrader", "MaCrossStrategy", app_key="MaCross",
        ),
        StrategyDefinition(
            "etf_momentum", "ETF动量", "按动量强弱在 ETF 池内轮动。",
            "backtrader", "EtfMomentumStrategy", app_key="EtfMomentum", app_title="ETF动量轮动",
        ),
        StrategyDefinition(
            "leading_rotation", "龙头轮动", "按动量在龙头标的之间轮动。",
            "backtrader", "LeadingRotationStrategy", app_key="LeadingRotation", app_title="龙头动量轮动",
        ),
        StrategyDefinition(
            "sector_rotation", "行业轮动", "比较行业 ETF 动量，配置相对强势的行业。",
            "backtrader", "SectorRotationStrategy", app_key="SectorRotation", app_title="行业ETF动量轮动",
        ),
        StrategyDefinition(
            "small_cap", "小市值", "主板小市值五份错峰轮动，叠加五道风控、恐慌层与逐只止盈（Small Cap V3）。",
            "backtrader", "SmallCapStrategy", app_key="SmallCap", app_title="全市场小市值选股",
        ),
        StrategyDefinition(
            "small_cap_v5_blend50", "小市值V5双引擎(50/50季调)",
            "Small Cap V5 申万价值打分与中信一级行业15%上限，50% V5_S1(V3风控) + 50% V5_S4(微盘择时) 季调合并目标。",
            "targets",
        ),
        StrategyDefinition(
            "mysterious_spiral", "神秘螺旋", "按相对强度筛选资产，形成月度轮动组合。",
            "backtrader", "MysteriousSpiralStrategy", app_key="MysteriousSpiral", app_title="神秘螺旋月度轮动",
        ),
        StrategyDefinition(
            "turtle_trading", "海龟交易（现金多头）", "通过价格通道突破判断趋势，以 ATR 管理仓位和退出。",
            "backtrader", "TurtleTradingStrategy", app_key="TurtleTrading", app_title="海龟交易",
        ),
        StrategyDefinition(
            "equal_weight", "等权持有", "对选定证券分配相同的初始权重并持有。",
            "backtrader", "EqualWeightStrategy",
        ),
        StrategyDefinition(
            "just_buy_hold", "买入持有", "买入选定证券后持有，用于比较策略表现。",
            "backtrader", "JustBuyHoldStrategy",
        ),
        StrategyDefinition(
            "sector_rotation_dual", "双轮行业ETF", "在行业 ETF 的趋势篮子与双冷门篮子之间动态配置。",
            "dual", app_key="SectorRotationDual", app_title="双轮配置行业ETF",
        ),
        StrategyDefinition(
            "micro_cap_timing_plus", "微盘择时增强", "结合微盘股组合与仓位择时信号管理敞口。",
            "timing", app_key="MicroCapTimingPlus", app_title="微盘股择时增强",
        ),
        StrategyDefinition(
            "free_cash_flow", "自由现金流", "以自由现金流为核心信号构建股票组合。",
            "weights", app_key="FreeCashFlow", app_title="增强型自由现金流",
        ),
        StrategyDefinition(
            "free_cash_flow_account", "自由现金流约束账户", "在自由现金流选股基础上加入账户预算和交易约束。",
            "weights",
        ),
        StrategyDefinition(
            "intraday46", "46因子中证500", "用价量、竞价等高频因子为中证 500 成分股打分并调整组合。",
            "targets", app_key="IntradayAllFactor", app_title="高频46因子中证500",
        ),
        StrategyDefinition(
            "turnover_stability", "量稳换手率(STR/SCR)", "使用换手率稳定性的 STR / SCR 指标筛选股票。",
            app_key="TurnoverStability",
        ),
        StrategyDefinition(
            "index_timing", "指数择时(MA/RSRS)", "用均线和 RSRS 方法判断指数仓位信号。",
            app_key="IndexTiming",
        ),
        StrategyDefinition(
            "attack_husky", "进击的哈士奇", "活跃股集合竞价隔日反抽与 T+1 逐分钟卖出研究（Attack Husky）。",
            app_key="AttackHusky", app_title="进击的哈士奇(集合竞价反抽)",
        ),
        StrategyDefinition(
            "attack_husky_k5_ens20_pos345", "进击的哈士奇(K5_ens20_pos345)",
            "Attack Husky R17-21 低回撤均衡版：双时点竞价量价与深低开确认替补（ind20/pos345），叠加 T+1 10:00 卖出模型与因果涨停锁仓。",
            "targets",
        ),
        StrategyDefinition(
            "attack_husky_milestone_1", "进击的哈士奇(milestone-1)",
            "Attack Husky milestone-1 实跑版：集合竞价全推流式采集与 09:24:57 限时买单，叠加盘中因果涨停锁仓与分批卖出。",
            "targets",
        ),
        StrategyDefinition(
            "cycle_agnostic", "全天候多资产配置", "按风险桶分配多资产权重，结合波动率目标和相对漂移带调仓。",
            kind="backtrader", class_name="CycleAgnosticStrategy", app_key="CycleAgnostic", app_title="周期无关全天候",
        ),
    )
}

STRATEGIES = {
    strategy_id: StrategySpec(strategy_id, definition.title, definition.kind, definition.class_name)
    for strategy_id, definition in STRATEGY_CATALOG.items()
    if definition.kind is not None
}
APP_STRATEGIES = {
    definition.app_key: definition for definition in STRATEGY_CATALOG.values() if definition.app_key is not None
}
APP_STRATEGY_LABELS = {
    key: f"{key} · {definition.app_title or definition.title}" for key, definition in APP_STRATEGIES.items()
}
_BACKTRADER_ALIASES = {
    definition.class_name.removesuffix("Strategy"): definition
    for definition in STRATEGY_CATALOG.values()
    if definition.class_name is not None
}


def strategy_spec(strategy_id: str) -> StrategySpec:
    try:
        return STRATEGIES[strategy_id]
    except KeyError as exc:
        raise ValueError(f"unknown strategy {strategy_id!r}; choose from {', '.join(STRATEGIES)}") from exc


def definition_for_app_key(key: str) -> StrategyDefinition | None:
    return APP_STRATEGIES.get(key) or _BACKTRADER_ALIASES.get(key) or STRATEGY_CATALOG.get(key)
