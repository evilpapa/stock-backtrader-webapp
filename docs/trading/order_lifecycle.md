# 订单状态与恢复

真实券商合同编号只证明受理。进一步核对 `settled`、`failed` 和 `outcome`，成交报告与逐笔成交对齐后账本才结清。券商终态先于成交流水时，账本继续保留待对齐的冻结。

桥接查无订单有时返回状态 57。只有带真实合同编号的明确券商拒绝才能据此释放相应预留。超时或回报缺失时，通过原委托备注和合同编号核对，保留同一委托身份。撤单 RPC 确认后仍须等券商终态并对齐已成交部分。

本地账本事务提供原子预留和最多一次自动派发。进程崩溃、网络应答丢失和多证券篮子仍须通过券商状态与账本对账恢复。参见 [2026-11-18 的一次实际恢复记录](execution_20261118.md)。

集合竞价短窗口批量发单通过 `ExecutionEngine.submit_order_batch(..., wait_settlement=False)` 执行：先解析既有订单支持只读重放，再在批前拒绝重复 `client_id` 与 `(symbol, side)`，整批只做一次 `sync()` 与全账户对账。明确异步受理的委托保留 `status="sending"` 并继续冻结资金，合同编号由后续回报或 `sync()` 按 `client_id` 回填；批内一旦出现 `unknown` 兄弟单立即熔断停发后续新单。详见 [集合竞价冷热解耦与低延迟报单](open_auction_execution.md)。

```bash
uv run python -m examples.qmt_order_lifecycle --help
```
