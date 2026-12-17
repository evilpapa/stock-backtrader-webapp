# 用 mixin 给全部策略加横切逻辑（Backtrader）

目标：风控/仓位/审计这类"每个交易日先跑"的逻辑只写一遍，所有策略自动生效，不启用时行为零变化。

## 为什么不能覆盖 `_next()`

Backtrader 两条执行路径最终都调用策略的 `next()`：

- runonce：`Strategy._oncepost(dt)` → 推进指标 → `self.next()` / `nextstart()` / `prenext()`
- 逐根：`Strategy._next()` → `LineIterator._next()` → 调 `self.next()`

`_next()` 覆盖会早于 `_clk_update()` 执行，此时指标线还停在前一根 K 线。所以用**类属性包装 `next` / `next_open`**：

```python
def _wrap_hook(func, hook):
	@functools.wraps(func)
	def _hooked(self, *args, **kwargs):
		if self._before_bar(in_open=hook == "next_open"):
			return None            # 当日跳过策略逻辑
		return func(self, *args, **kwargs)
	setattr(_hooked, "__guarded__", True)   # 防重复包装
	return _hooked


class Mixin:
	def __init_subclass__(cls, **kwargs):
		super().__init_subclass__(**kwargs)
		for hook in ("next", "next_open"):
			func = cls.__dict__.get(hook)          # 只看本类定义，继承来的已包装过
			if func is None or getattr(func, "__guarded__", False):
				continue
			setattr(cls, hook, _wrap_hook(func, hook))


class BaseStrategy(Mixin, bt.Strategy):
	params = (("print_log", False), ("risk_config", None))

	def __init__(self):
		super().__init__()          # 先让 Backtrader 建好 datas/broker/lines
		self._init_layer()          # 再挂横切状态
```

要点：

- `__init_subclass__` 在 `BaseStrategy` 自身创建时也会执行，基类自己的 `next` 同样被包装；子类不重写时直接复用，不会叠加。
- 每根 K 线只评估一次：`if len(self) == self._last_eval_bar: return self._skip_bar`。否则 `next_open` + `next` 会把收益率/回撤算两遍。
- 横切层抛异常时不要打断整个回测：`logger.exception(...)` + `self._layer_disabled = True`，否则每根 K 线刷一屏 traceback。

## 参数继承

`backtrader/metabase.py` 的 `MetaParams.__new__` 把 `dct.pop('params')` 作为新参数与 bases 的 params 合并派生，所以公共参数只在 `BaseStrategy.params` 声明一次即可（可用 `dict(SomeStrategy.params._getitems())` 断言继承结果）。派生 params 里出现非标量对象时，`_getkwargs()` 输出来要显式排除。

## 订单拦截

```python
def buy(self, *args, **kwargs):
	if not self._buy_allowed(args, kwargs):
		return None
	return super().buy(*args, **kwargs)
```

- 前提：调用方统一 `self._track_order(self.buy(...))`（`_track_order(None)` 直接跳过）。先 grep 全部调用点再改。
- 判断买的是哪个标的：优先 `kwargs["data"]`，其次 `isinstance(args[0], bt.feed.AbstractDataBase)`，最后 `self.datas[0]`。
- 事件日志要限流：同一根 K 线只记一条（`_last_block_bar == len(self)` 就 return），否则几百根 K 线会刷出几百条同样事件。

## 目标权重裁剪

轮动策略的形态统一是"先算 `target_weights`，再按 `总资产 * w` 差额下单"，因此裁剪点只有一个：

```python
weights = {data._name: ... for data in self.datas}
adjusted = self.apply_weights(weights)                        # 关闭时原样返回
weights = {name: adjusted.get(name, 0.0) for name in weights}  # 保持键完整
```

- 保持键完整是硬要求：调仓记录 `[target[name] for data in self.datas]` 缺键即 KeyError。
- 数组形态（`np.zeros(len(datas))`）用 `apply_weights_to_array` 转字典再转回，避免每处重写。
- 裁剪语义：按仓位系数缩放 → 截断单标的上限 → 总和超上限则按比例压缩并重新截断（几次迭代即收敛）→ 冷却中的标的归零。**不重新分配**被裁掉的权重，剩余变成现金——比自创再分配规则好解释。
- 用 `order_target_percent(data=..., target=...)` 的策略绕过了 `buy()`，只能靠权重裁剪。

## 数据源命名

`data._name` 在 `cerebro.adddata(..., name=...)` 缺省时可能是 `""`/`None`。整个横切层（快照、平仓、拦截、权重键）必须共用同一个命名 helper：

```python
def _layer_name(self, data):
	name = getattr(data, "_name", "") or ""
	return name or f"data{self.datas.index(data)}"
```

反例：判定处写 `if name and blocked(name)`，未命名标的永远不命中，止损静默失效——多标的示例里几乎看不出来。
