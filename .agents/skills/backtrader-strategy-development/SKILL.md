---
name: backtrader-strategy-development
description: Use when adding or changing Backtrader strategies.
version: 1.0.0
author: Hermes Agent
license: MIT
metadata:
  hermes:
    tags: [backtrader, strategy, backtest, risk-control, python]
    related_skills: [test-driven-development, tushare-data]
---

# Backtrader 策略开发（stock-backtrader-webapp）

## When to Use（何时加载）

- 新增策略类、改 `next()` 逻辑、加横切能力（风控、仓位管理、审计日志、报表）
- 打通策略 → 示例脚本 → Streamlit 页面 → 参数扫描
- 策略"不建仓 / 没信号 / 结果异常 / 回测很慢"的排查

## 动手前先读四处

1. `src/strategy/_base.py`：BaseStrategy 契约（`params`、`_track_order`、`pending_orders`、`log`、`notify_order`、`stop`）。
2. 目标策略 + 同族策略：单标的 `ma.py`/`macross.py`；多标的 `rotation_base.py`/`etf_momentum.py`/`qb_etf_momentum.py`/`small_cap.py`/`mysterious_spiral.py`；自带定仓与止损的 `turtle_trading.py`。
3. 对应流水线 `src/utils/<name>_backtest.py` 与 CLI `examples/*.py`（结果表、`--data-source`、输出目录）。
4. 对应 `tests/<name>_test.py`（unittest 风格，只用模拟数据）。

## 策略类写法（硬规则）

- 类名 `{Name}Strategy`，`_name` 供日志与结果表使用；`params` 写成 `((name, default), ...)` 且逐行中文注释；缩进跟同目录文件保持一致（本仓库多为 Tab，`examples/etf_momentum.py` 是 4 空格）。
- 一律 `self._track_order(self.buy/sell/close(...))` 下单，靠 `_has_pending_orders()` 在订单终态前跳过新的调仓。
- 覆盖 `notify_order` / `stop` / `__init__` 时先 `super()`；注意**覆盖 `stop()` 的策略拿不到基类追加的摘要输出**，流水线要自己打印。
- 参数校验写在 `__init__`，非法值立刻 `ValueError`，别让它在回测中途才炸。

## 横切能力：包装钩子，而不是改每个策略

要加"每个交易日都要跑"的逻辑（风控、仓位上限、审计），放在 `BaseStrategy` 的 mixin 里，用 `__init_subclass__` 包装子类的 `next` / `next_open`：

- 只包装 `cls.__dict__` 里的钩子，并在包装函数上打标记（如 `__guarded__`），避免继承链上重复套娃。
- **不要覆盖 `_next()`**：它在 `_clk_update()` 之前执行，指标还停在上一根 K 线，读到的是旧值。
- 包装类属性对 runonce 和逐根两种模式都生效；未到 `minperiod` 的预热期不会调用 `next`，这正是我们想要的。
- 同一根 K 线可能先后触发 `next_open`（cheat-on-open）与 `next`：按 `len(self)` 记录"已评估过"只评估一次；开盘阶段用 `data.open[0]` 取价。
- 具体骨架、订单拦截、权重裁剪和内部证据见 `references/backtrader-hook-wrapping.md`。

## 参数

- 基类 `params` 会被子类继承（`MetaParams.__new__` 合并 bases 的 params），公共参数只在 `BaseStrategy` 声明一次。
- 非标量参数（dataclass、字典、快照对象）不进 `src/config/strategy.yaml`：`cerebro.optstrategy` 按参数组合展开，对象参数没有意义。
- 打印参数时过滤非标量项（`self.p._getkwargs()` 排除 `print_log` 与配置对象），否则日志被 repr 淹没。

## 目标权重 / 仓位调整

- 权重算完后调用统一入口（如 `self.apply_risk_weights(weights)`；关闭时原样返回），保证未启用时回测行为一字不变。
- 裁剪后**保持键完整**：`{name: adjusted.get(name, 0.0) for name in weights}`。调仓记录按 `data._name` 逐项取值，缺键直接 KeyError。
- `data._name` 可能是空串或 `None`。用稳定命名 helper（`data0`/`data1` 回退，基于 `self.datas` 下标），不要在判定处写 `if name:` 真值守卫——否则未命名标的的拦截/平仓静默失效。
- 用 `order_target_percent` 的策略不走 `buy()`，只能靠裁剪目标权重控制回补。

## 拦截下单

- 包装 `buy()` 并在不允许时返回 `None` 是安全的**仅当**调用方都写成 `self._track_order(self.buy(...))`（`_track_order(None)` 是 no-op）。改之前先 `grep -rn "self\.buy(" src/strategy/`。
- 平仓/止损当根 K 线要顺手跳过策略调仓，避免"平仓单 + 回补单"在同一根 K 线互相打架。

## 测试

- 合成行情**必须带日间波动**：常量日收益 → 收益率标准差≈0 → 风险调整动量=0 → 策略从不建仓，测试"通过"却什么都没验证。断言持仓或成交笔数 > 0。
- 流水线测试传 `price_data=`（预处理好的 DataFrame 字典）与 `strategy_class=` 走离线路径，不打网络、不依赖 token。
- 自定义 `strategy_class` 跑标准流水线时，权重表要用 `getattr(result, "rebalance_history", [])`——买入持有类策略没有该属性。
- 结构断言很好用：`getattr(SomeStrategy.__dict__["next"], "__guarded__", False)` 验证钩子被包了一层，且 `__wrapped__` 不是包装函数（没重复套娃）。

## 真跑回测

- `.venv/bin/python examples/etf_momentum.py --data-source cache --dividend-type none --start 2025-01-01 --output-dir <scratch>`；`cache` 只读 `data/*.duckdb`，必须显式 `--dividend-type none`。
- `none`（不复权）缓存在**除权日有价格断层**（例：一天 -50%），止损/熔断会当成真实暴跌误触发。判断风控参数优劣要用 `front`/`back` 复权数据，`none` 只适合验证代码路径。
- 结果写到 scratch 目录，别覆盖 `examples/<name>/` 下被 git 跟踪的 CSV/PNG。
- 汇报用 CSV 里的真实数值（`performance_metrics.csv`、`risk_summary.csv`），并说明是单一样本路径。
- 回归：改动前先跑一次全量 `pytest` 记下基线失败集合，改动后必须是同一批。基线对齐比"0 failed"更可信。

## 收尾

- 批量自检：`.venv/bin/python -m py_compile <改过的每个 .py>`，再跑该策略的测试。
- `AGENTS.md` / `CLAUDE.md` 是受保护的指令文件：写入被拒时不要换路径重试，把建议措辞写进回复交给用户决定。
- 改了策略行为，同步更新对应 `docs/<strategy>/`；改了数据字段/单位/路由/缓存键，更新 `docs/datahub/README.md`。
