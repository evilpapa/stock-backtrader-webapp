# Small Cap 运行与研究复现手册

本手册记录 Small Cap 在本仓库内的 `small_cap_v5_blend50` 模拟盘每日自动化运行、命令行接口、账本迁移规则及离线研究复现命令。策略数学规则与状态机见 [SPEC.md](SPEC.md)。

## 1. 现役模拟盘架构（`small_cap_v5_blend50`）

- **策略标识**：`small_cap_v5_blend50`（合并 `50% V5_S1 + 50% V5_S4` 季调目标权重进入单一公共钱包，避免双账本对敲与 5 元最低佣金放大）。
- **模拟账户与资金**：默认绑定模拟账户 `99021736`，初始资金 100 万元，状态目录 `data/trading/small_cap_v5_blend50/`，公共账本 `data/trading/portfolios.sqlite`。
- **代码与调度资产**：
  - 核心领域实现：`src/strategy/small_cap.py`、`src/utils/small_cap_fundamentals.py`、`src/utils/small_cap_panel.py`
  - 模拟盘服务与 CLI：`src/utils/small_cap_live.py`、`scripts/small_cap_v5_daily.py`
  - systemd 单元模板：`deploy/systemd/small-cap-v5/`
  - 服务日志目录：按北京交易日追加记录在 `logs/small_cap/YYYY-MM-DD.log`（由 `SERVICE_LOG_DIR` 指定）。

### 1.1 每日定时任务（北京时间）

所有定时器均设 `Persistent=false`（离线错过不补触发），交易所休市日由脚本校验日历后自动跳过：

| 北京时间 | 阶段 | systemd 单元 | 动作 |
| --- | --- | --- | --- |
| 08:30（工作日） | `prepare` | `small-cap-v5-prepare.timer` | 增量同步 `daily`/`daily_basic`/`moneyflow`/`stock_st`、参考指数与日经 ETF，生成当日因果目标 |
| 09:31（工作日） | `execute` | `small-cap-v5-execute.timer` | 开盘 100 股整手先卖后买自动调仓（窗口 600 秒） |
| 10:00、13:30（工作日） | `resume` | `small-cap-v5-resume.timer` | 盘中幂等续跑未完成调仓批次（窗口 300 秒） |
| 14:50（工作日） | `cleanup` | `small-cap-v5-cleanup.timer` | 盘尾同步并撤销未成交挂单（窗口 180 秒） |
| 15:10（工作日）、16:00（每日） | `reconcile` | `small-cap-v5-reconcile.timer` | 盘后只读对账并刷新 `daily_nav_log.csv` 同日单位净值归档（不下单不撤单） |

### 1.2 手动运维命令

```bash
# 盘前数据增量同步与当日目标生成
uv run --no-sync python scripts/small_cap_v5_daily.py prepare --account 99021736 --capital 1000000

# 只读计划预览与建账（绝不下单）
uv run --no-sync python scripts/small_cap_v5_daily.py plan --account 99021736 --capital 1000000

# 只读查看物理账户中扣除当前策略后的其他持仓（绝不下单）
uv run --no-sync python scripts/small_cap_v5_daily.py holdings --account 99021736

# 开盘自动执行与盘中幂等续跑
uv run --no-sync python scripts/small_cap_v5_daily.py execute --account 99021736 --capital 1000000 --enable-orders --seconds 600 --interval 5
uv run --no-sync python scripts/small_cap_v5_daily.py resume --account 99021736 --capital 1000000 --enable-orders --seconds 300 --interval 5

# 盘尾撤未成交挂单与盘后对账归档
uv run --no-sync python scripts/small_cap_v5_daily.py cleanup --account 99021736 --capital 1000000 --cancel-unfilled --enable-orders --seconds 180
uv run --no-sync python scripts/small_cap_v5_daily.py reconcile --account 99021736 --capital 1000000

# 一次性幂等身份迁移（将旧 ID small_cap_v05_blend50 迁移至 small_cap_v5_blend50）
uv run --no-sync python scripts/small_cap_v5_daily.py migrate --account 99021736
```

### 1.3 安全边界、口径差异与退出码

- **旧策略 ID 失败关闭**：`plan`、`execute`、`resume`、`cleanup`、`reconcile`、`holdings` 检测到账本残留历史 ID `small_cap_v05_blend50` 时立即报错退出，必须先执行 `migrate`，绝不以空仓重建账本。
- **持仓口径区分**：`holdings` 与 `plan` 输出的 `non_strategy_holdings` 表示物理持仓扣除当前策略归属后的余额（包含其他策略持仓与手工持仓）；`reconciliation.unallocated_positions` 表示扣除账户内全部已知策略后的未归属余额。
- **退出码定义**：`0` 表示完成或非交易日跳过；`2` 表示调仓被拒或终态存在未完成委托；`3` 表示仍有未决订单结果；`4` 表示账户对账失败。
- **页面与通知**：各阶段结束时通过 Linux 用户会话发送桌面通知（通知失败仅记日志不改变退出码）；Streamlit「V5 模拟盘盈亏」页打开时每分钟重读本地归档，显示时间取自最新交易日 `updated_at`。

## 2. 离线研究与回归验证命令

所有研究命令统一经由 `examples/small_cap.py` 执行，不发送任何券商委托：

```bash
# 1. V3 全市场面板回测与消融对照（输出至 examples/small_cap/v3_panel/）
uv run --no-sync python examples/small_cap.py --mode panel --start-date 2019-06-25 --end-date 2026-10-23 --ablation

# 2. V4 微盘择时增强 11 组预登记研究（输出至 examples/small_cap/v4_panel/）
uv run --no-sync python examples/small_cap.py --mode v4-research --start-date 2019-06-25 --end-date 2026-10-23

# 3. V5 申万质量/价值/行业上限/红利防御 20 组消融与定型方案（输出至 examples/small_cap/v5_panel/）
uv run --no-sync python examples/small_cap.py --mode v5-research --start-date 2019-06-25 --end-date 2026-10-23

# 4. V3.1 放量低位二筛证伪对照（输出至 examples/small_cap/v31_panel/）
uv run --no-sync python examples/small_cap.py --mode v31-research --start-date 2019-06-25

# 5. V5 集合竞价与 09:30 首分钟执行时序对照（读取 v5_panel/replay_audit/ 目标）
uv run --no-sync python examples/small_cap.py --mode v5-execution --start-date 2024-01-01 --end-date 2026-10-23

# 6. Backtrader 冒烟测试
uv run --no-sync python examples/small_cap.py --mode backtrader
```

### 单元测试与架构门禁

```bash
uv run --no-sync python -m pytest -q \
  tests/small_cap_test.py \
  tests/small_cap_live_test.py \
  tests/architecture_test.py
```
