# DataHub

生产配置从 [`datahub.yaml`](../../src/datahub/config/datahub.yaml) 加载。`DataRouter.DEFAULT_POLICIES` 保存默认路由，执行行情用独立的 [`trading.yaml`](../../src/datahub/config/trading.yaml)。可用权限、缓存是否完整和实时行情延迟取决于部署环境。

## 使用入口

标准查询走 `MarketDataService` 和 `DataRequest`。使用注入的 `MockProvider` 验证新调用，参考 [可运行的 DataHub 测试](../../tests/datahub_test.py)。在配置好本地凭证后，外部联调入口见 [集成测试](../../tests/integration/test_datahub_integration.py)。

研究缓存可以只读使用 `create_repository_service()`。`get_cached()` 保留源缓存的字段和单位，标准化后的列和单位见 `Normalizer`。不同来源的数据覆盖和口径不能由路由顺序推断。

## 数据可见性

- 通用财务 `as_of` 使用已知 `ann_date`，仍会返回未知公告日的记录。严格时点研究需另行核实实际披露日及修订版本。
- 本地分钟数据的供应商、价格复权和分钟时间标签尚未核实。股、元和分钟末是研究假设，核对样本见 [46 因子研究记录](../strategies/intraday_factors/README.md)。
- 竞价快照的源单位和盘口字段见 [竞价分区说明](../strategies/intraday_factors/auction_tick_data.md)。
- 日线和分钟归档同步由独立的 `qmt-sync` 维护。执行行情及已受理委托的进一步查询见 [交易文档](../trading/README.md)。
