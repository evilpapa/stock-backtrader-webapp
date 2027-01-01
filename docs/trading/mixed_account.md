# 混合账户建账、归属与净值

## 建账顺序

1. 旧策略 ID 先做[离线迁移](simulation_setup.md#旧账本迁移与恢复)。未建基线时钱包以初始资金为份额，累计净划入为零。
2. 在无并发交易的窗口，将各钱包日期对齐到入账日，核实柜台现金、冻结、股数、可卖量、当日委托和成交。存在冻结或[未决委托](order_lifecycle.md)时先处理差异。
3. 调用 [`ledger.allocations(account).baseline(...)`](../../src/trading/allocation.py)。已有策略保留现金、持仓和历史损益。`manual_cash` 与 `manual_positions` 指定人工资产，余量归入未分配项。两者均无下单钱包。
4. 新钱包用 `transfer(..., open_wallet=True)` 从未分配现金划入与实例初始资金一致的首笔预算。核对后归档，归档后调整须重新对账并更新 Husky 竞价使用的上日收盘权益。

## 临时账本演练

在仓库根目录以项目 Python 运行以下代码。账户、资金和时间均为合成输入。账本随临时目录清理。

```python
from contextlib import closing
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from src.trading.allocation import MANUAL, UNALLOCATED, Posting
from src.trading.portfolio import PortfolioLedger

at = datetime.fromisoformat("2026-12-21T15:00:00+08:00")
snapshot = dict(account_id="demo", cash=200000, frozen_cash=0, orders=[], positions=[])
with TemporaryDirectory() as root, closing(PortfolioLedger(Path(root) / "demo.sqlite")) as ledger:
    book = ledger.allocations("demo")
    book.baseline(Posting("base", "tester", at), snapshot, manual_cash=20000)
    book.transfer(Posting("open", "tester", at), UNALLOCATED, "alpha", 100000, open_wallet=True)
    book.adjust(Posting("fee", "tester", at), "alpha", "fee", amount=100)
    book.transfer(Posting("in", "tester", at), UNALLOCATED, "alpha", 9990)
    book.transfer(Posting("out", "tester", at), "alpha", MANUAL, 4995)
    assert book.capital("alpha") == {"units": 105000, "net_flow": 4995}
    assert ledger.wallet("demo", "alpha")["cash"] / 105000 == 0.999
    assert ledger.reconciliation("demo", snapshot | {"cash": 199900})["ok"]
    assert len(book.history()) == 5
```

## 划拨与权益

每张 `Posting` 记录账户内唯一凭证号、操作人和带时区时间。钱包、持仓和 `@allocation` 流水同事务提交。同号同内容重放返回 `False`，内容冲突则拒绝。用 `history()` 查凭证和计价证据，`state()` 查最新归属。

| 接口 | 记账规则 |
| --- | --- |
| `transfer` | 只划现金。按划拨前单位净值将现金变动折算成份额。`quotes` 须覆盖双方所有持仓且为当日同一估值时点。拒绝透支、全额赎回、缺价及未来报价 |
| `adjust` | `fee` 只扣未入账费用。`dividend` 记现金分红，`bonus` 记新增股数，`rights` 记新增股数及认购总额。后三者需要持仓证据。送转和配股摊薄成本，新增股份跨日解锁。混合账户禁用回测复权代理 |
| `cash_movement(posting, MANUAL, delta)` | 登记已核实的外部入金（正）和取现（负），也可指定 `UNALLOCATED`。现金差额须先核实归属 |

人工凭证和外部现金变动可在无关策略有挂单时登记。内部划拨、保护变更及权益调整须等待未决委托结清。

### 对账与净值

`reconciliation` 对比柜台与策略、人工、未分配三类资产之和。股数不符或现金差额超过 0.02 元即失败。`account.json` 中 `pending_review` 按柜台减账面列出差额。股数不符、可卖不足或人工卖出超额时暂停派发。仅现金不足时暂停买入，卖出仍需核实策略意图。

`daily_nav_log.csv` 中单位净值为收盘权益除以份额 `units`。累计盈亏为收盘权益减初始资金 `initial_cash` 再减首笔预算后的累计净划入 `net_flow`。区间盈亏取累计值之差，收益率按未取整净值变化计算，首期基准为 1。旧记录可连续承接，出现份额字段后禁止退回旧格式。

## 订单归属

[归属检查](../../src/trading/ownership.py)按账户、交易日、证券、方向和合同核实回报。[同步、预留与撤单](order_lifecycle.md#检查与派发)共用原委托身份。

| 来源 | 认定及处理 |
| --- | --- |
| 策略 | 备注匹配本地订单。仅当备注为空时才可按唯一柜台合同匹配 |
| 人工 | 用 `book.confirm_manual(posting, event, quantity=原委托股数, limit_price=原限价)` 登记真实合同号和原始备注。须先排除同股同向、尚缺合同的策略单。买卖只占用人工资产，费用按单累计估算 |
| 未知 | 仅有人工字样、合同缺失或身份冲突时保留事件待核，未知挂单阻断账户派发 |

对账字段 `open_orders` 统计三类挂单，`unattributed_reports` 标记待归属回报，`manual_blocked_symbols` 列出受阻证券。已确认的人工挂单在结清前阻止该股买卖。

## 同股混持

通过 `book.protect(posting, "600000.SH", mode)` 设置保护。策略单仍受自身可卖量、当日买入限制和本地预留约束。

| 模式 | 规则 |
| --- | --- |
| `full` 完全保护 | 禁止程序买卖该股。人工或未分配持仓默认采用此模式 |
| `quantity` 数量保护 | 从柜台可卖量再扣人工与未分配总股数，以及其他策略尚可卖的份额。超过上限拒单，不擅自改量 |
| `ordinary` 普通共存 | 只允许动用本策略自有份额。没有人工或未分配持仓时默认采用此模式 |
