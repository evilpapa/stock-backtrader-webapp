# 混合账户建账、订单归属与净值核算

[实施计划](live_sim_plan.md) · [账户归属设计](live_sim_architecture.md) · [账本接口](../../src/trading/allocation.py) · [模拟验收](../../tests/trading_allocation_test.py)

本阶段提供 Python 记账接口和离线演练。日常入口不会自动建基线、分配柜台余额或连接正式账户。已有模拟服务继续使用原账本。未建基线的钱包仍以初始资金为份额，累计净划入为零。

## 建账顺序

1. 先在隔离副本完成 [D09 迁移](simulation_migration.md)，统一策略 ID 并核验持仓、成交和原有资金。D09 面向旧账本，混合账户的账户级流水不属于任何单个策略，旧迁移工具会拒绝。建账后保留整本数据库，禁止单独改名、重建钱包、覆写调整流水或从旧备份接着交易。
2. 在无并发交易的窗口核对同一账户的现金、冻结、持仓、可卖量、当日委托与成交。逐个确认现有策略持仓和人工归属。操作人负责核实凭证，接口不自行查询成交。所有钱包日期须对齐到入账日。柜台有冻结资金、非终态订单或本地仍有未决委托时，先处理差异。终态已报成交但明细未齐也算未决。
3. 调用 `ledger.allocations(account).baseline(...)`。已有策略保留现金、持仓、初始资金和历史损益。用 `manual_cash` 与 `manual_positions` 指定人工资产，其余现金和股数进入未分配项。基线记录柜台总股数和可卖数，人工与未分配部分只记录归属数量，二者均无下单钱包。这两类持仓默认完全保护。D12 可逐证券明确调整保护方式，见下文。
4. 在新账户用 `transfer(..., open_wallet=True)` 从未分配现金划入首笔预算，金额须与实例计划的初始资金一致。此后每次调整按凭证单独记账。核对通过后再做当日收盘归档。同日归档后发生调整须重新对账，尤其要更新 Husky 下一次竞价读取的上日收盘权益。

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

- 每笔 `Posting` 包含账户内唯一凭证号、操作人、带时区时间。时间按北京时间排序。账户内的写入共用 SQLite 写事务，钱包、持仓和 `adjustments` 中的 `@allocation` 流水共同提交或回滚。凭证和内容一致时重放返回 `False`，同号不同内容拒绝。不同归属方的凭证使用独立分录号。用 `history()` 查请求、计价证据和变动后的归属，用 `state()` 查最新状态。
- `transfer` 只划拨现金。对每个涉及的策略，按划拨前权益除以份额得到单位净值，再按现金变动除以该净值增减份额。持仓需提供 `quotes={证券代码: Quote(...)}`，覆盖双方全部持仓。使用经核实的当日同一估值时点价格，接口拒绝缺价、错证券、跨日和未来报价。拒绝现金透支和全额赎回。股票归属不会随现金改变。
- `adjust` 只处理已确认的归属。用 `fee` 扣另行核实的额外费用，已在成交中扣除的佣金不可再次计入。`dividend` 按证券记现金分红，`bonus` 按新增股数记送转，`rights` 按新增股数与认购总额记配股。后三项要求现有持仓证据。策略送转或配股摊薄单位成本，保留原可卖数，新增部分按账本跨日规则解锁，仍需通过柜台可卖量核对。复杂到账日、已清仓后的权益及归属不明事项留待人工核实。混合账户禁用回测复权代理。
- `reconciliation` 以策略、人工、未分配三类资产之和对照柜台。股数差额或超过 0.02 元的现金差额使核对失败，`pending_review` 按柜台减账面列出差额，随对账报告保存到 `account.json`。不会自动把差额变成可用预算。未识别的挂单、持仓差额和可卖不足阻断派发。仅现金不足时，禁止新增买入，仍可按原策略意图核实并卖出。

## 收益验收

两套策略的 `daily_nav_log.csv` 记录初始资金 `initial_cash`、收盘份额 `units` 和自首笔预算后累计净划入 `net_flow`。单位净值等于收盘权益除以份额。累计盈亏等于收盘权益减初始资金再减累计净划入。区间盈亏取累计盈亏之差，收益率按未取整的单位净值变化计算。首期从净值 1 起算。兼容升级前连续的旧记录，出现份额记录后不能再退回旧格式。

模拟用例中，初始 100 万份，收盘权益 101 万元。先划入 10.1 万元再划出 10.1 万元，份额从 100 万增至 110 万又回到 100 万，净值始终为 1.01。再扣 101 元手续费，净值变为 1.009899，当期亏损 101 元，收益率为 −0.01%。

## D12 订单归属和持仓保护

[归属检查](../../src/trading/ownership.py) · [派发与撤单](../../src/trading/execution.py) · [模拟用例](../../tests/trading_ownership_test.py)

建账后，人工合同、保护设置及已核实的外部现金变动通过 `AllocationBook` 的 Python 接口登记。调用方负责核实原始凭证，保持账户、交易日、操作人及凭证号可追溯。此阶段没有启用线上自动认领或实际交易。

| 来源 | 判断依据 | 处理 |
| --- | --- | --- |
| 策略 | 备注匹配本地订单。仅当备注为空时，允许按账户、交易日、唯一柜台合同匹配。还须核对证券、方向和已绑定合同 | 只由所属策略处理回报。撤单前需在最新快照中找到唯一匹配且处于已报或部分成交的合同 |
| 人工 | 经核验的人工委托用 `book.confirm_manual(posting, event, quantity=原委托股数, limit_price=原限价)` 登记。后续回报核对账户、北京时间交易日、合同、原备注、证券和方向 | 只记人工资产，保留同证券冲突和剩余占用，策略无权撤单 |
| 未知 | 空备注且合同未核实、仅有人工字样、身份冲突、合同缺失或无法排除丢失应答的策略单 | 不修改策略归属。未知挂单阻断账户派发，未归属的有效回报留在事件表，重启后仍须复核 |

确认人工单需要真实柜台合同号。原始备注即使为空也要保持原样。缺失合同的同证券同方向策略单尚未查明时不能认领人工单。若回报无法凭原始身份重新匹配，继续停发并核对凭证，禁止直接清除事件。对账的 `open_orders` 统计三类当前挂单，`unattributed_reports` 标识需核实的回报，`manual_blocked_symbols` 标识不能派发的证券。

### 人工挂撤、成交与取现

- `ExecutionEngine.sync()` 处理已登记人工单的委托与逐笔成交。人工买单预留剩余限价金额和增量佣金，人工卖单占用人工股数。挂单从快照消失不能解冻。撤单须收到终态，已报成交量和逐笔数量须一致。重复推送及多实例轮询按合同内成交号去重。手续费沿用账本按单累计的估算，实际差额须复核。
- 已确认的人工买卖只改人工现金和股数。人工卖出越过自有份额时拒绝扣别人的股数。股数差异、可卖不足或人工卖单超出归属时，当前实现保守地暂停账户派发，核实后再恢复。
- 外部入金或取现用 `book.cash_movement(posting, MANUAL, delta)` 或指定 `UNALLOCATED` 记账，正数为入金，负数为取现。未核实的现金差额不自动入账。可用现金同时受柜台可用额、账户含冻结总额减已知预留、策略可用额约束，检查含费用。人工用款超出归属或现金核对失败时暂停买入，禁止自动挪用钱包或强行清仓。
- 盘中须保证各钱包日期已对齐。人工凭证与外部现金变动可在无关策略挂单期间登记。内部划拨、保护变更和权益调整仍须等未决委托处理完毕。

### 同股混持

通过 `book.protect(posting, "600000.SH", mode)` 设置保护。策略单仍受自身可卖量、当日买入限制和本地预留约束。

| 模式 | 规则 |
| --- | --- |
| `full` 完全保护 | 禁止程序买卖该股。人工或未分配持仓默认采用此模式 |
| `quantity` 数量保护 | 从柜台可卖量再扣人工与未分配总股数，以及其他策略尚可卖的份额。超过上限拒单，不擅自改量 |
| `ordinary` 普通共存 | 只允许动用本策略自有份额。没有人工或未分配持仓时默认采用此模式 |

人工持有 5,000 股，策略有 1,000 股且全部可卖。数量保护下柜台可卖 6,000 股时策略最多卖 1,000 股，可卖 5,900 股时最多卖 900 股。若该股有已核实人工挂单，则买卖均暂停至结清。

混合账户每次派发都读取最新快照。批量入口遇到已核实的单证券冲突会跳过该笔，继续检查其他证券。未知来源或账户级检查失败会停止后续派发。逐笔查询增加的竞价耗时尚未在实际桥接上测量。跨策略反向挂单、并发预留、统一撤单及跨日未决处理见 [D13 账户级执行与恢复](order_lifecycle.md)。
