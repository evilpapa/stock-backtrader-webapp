# Attack Husky 运行与年度滚动手册

本手册记录 Attack Husky `milestone-1` 与 `milestone-2` 在本仓库内的模拟盘每日调度、隔离状态目录、年度模型滚动训练步骤及离线复核命令。策略数学规则与模型特征契约分别见 [SPEC.md](SPEC.md) 与 [MODELS_AND_FEATURES.md](MODELS_AND_FEATURES.md)。

## 1. 模拟盘架构与隔离边界

两个版本在现有模拟账户下分账运行，均以 100 万元初始现金、空仓起步，共用账户级派单锁、可用资金校验与券商通道，状态目录与日志目录按版本完全隔离：

| 项目 | `milestone-1` | `milestone-2` |
| --- | --- | --- |
| 策略 ID | `attack_husky_milestone_1` | `attack_husky_milestone_2` |
| 订单编号前缀 | 默认 `ah` 链路 | `ah2` |
| 模拟钱包状态目录 | `data/trading/attack_husky_milestone_1/` | `data/trading/attack_husky_milestone_2/` |
| 运行日志目录（按北京日期） | `logs/attack_husky/` | `logs/attack_husky_milestone_2/` |
| systemd 单元目录 | `deploy/systemd/attack-husky/` | `deploy/systemd/attack-husky-m2/` |
| 统一 CLI 入口 | `scripts/attack_husky_daily.py`（纸面独立账本为 `scripts/attack_husky_paper.py`） | `scripts/attack_husky_daily.py`（`--variant milestone-2`） |

核心运行守卫：

- 两版竞价进程仅订阅沪深全推（`SH`、`SZ`），自动过滤旧盘前文件中的北交所合约；全市场沪深京竞价录制由独立的 `scripts/record_open_auction.py` 负责。
- 定时任务统一设置 `Persistent=false`，错过竞价窗口不补发买单。
- 每年最后一个交易日（如 2026-12-31、2027-12-31）禁止新开仓，仅处理存量旧仓卖出与收盘对账。
- 账户对账异常、可用资金校验失败、模型清单摘要不匹配或 M2 市场广度有效报价数不足近 60 日中位数 80% 时，直接阻断当日新开仓；旧仓卖出仅依赖共用 `sell10` 模型，不受买入侧扩展包故障阻断。

## 2. 每日调度时点（北京时间）

| 阶段 | `milestone-1` 时间 | `milestone-2` 时间 | 核心动作 |
| --- | --- | --- | --- |
| `prepare` | 08:35 | 08:42 | 校验交易日历、同步前一日日频增量、构建盘前候选与 20 日竞价中位数、核验年度模型清单摘要 |
| `auction` | 09:19:30 | 09:18:30 | 预热模型，09:20 起流式采集沪深竞价，09:24:57 冻结并打分，09:25 前完成限价派单并随后清理未成交买单 |
| `sell` | 09:30:30 | 09:30:35 | 仅处理可卖旧仓，M2 于 09:35 检查 R44 修复失败快卖，两版于 10:00 重算 `sell10` 并按最低佣金步长滚动卖出 |
| `cleanup` | 14:53 | 14:55 | 同步柜台回报并撤销本策略剩余未成交挂单 |
| `reconcile` | 15:15、16:05 | 15:18、16:08 | 读取模拟账户持仓与资金完成估值对账，刷新同日单位净值归档 |

独立纸面模拟入口 `scripts/attack_husky_paper.py` 另在 23:45 提供盘后结算，并将每日冻结决策写入对应交易日目录的 `decision.parquet`、`instructions.csv`、`orders.csv`、`summary.json` 与最后发布的 `state.json`。

## 3. 年度滚动

### 3.1 跨年切换与训练规则

- **零调参预算**：年度滚动仅向前推进训练窗口与交易日历绑定，固定 `LightGBM == 4.6.0`、`seed = 42` 与各家族原始训练函数，不改动超参或交易规则。
- **按交易日路由模型**：处理 2026 年交易日（含延迟补结）加载 2026 冻结包；自 2027-01-04 起按交易日加载已验收的 2027 正式包，现金、持仓批次、原始买入日期与滞留天数无缝跨年结转。
- **重合边界核验与原子发布**：
  1. 增量日线、竞价与分钟数据拼接前，先与历史冻结归档的重合交易日逐列核对（数值容差 `1e-9`），不一致即中止。
  2. 先在同文件系统临时目录完成全部模型训练，逐项检查特征名顺序、树数、可加载性、有限预测输出、标签截止日期与文件 SHA-256。
  3. 整包校验通过后原子重命名发布为正式年度目录。已有正式包时重复执行仅做复核，拒绝覆写。
  4. M2 扩展包在 `manifest.json` 中显式绑定同期 M1 共用包清单的 SHA-256；必须先生成并验收 M1 正式年度包，再训练 M2 的 9 个扩展模型。

### 3.2 2027 正式年度包登记记录

2026-12-31 盘后已完成 2027 正式年度包训练与验收，2027-01-04 起由模拟策略按交易日自动加载：

| 策略包 | 发布路径 | 模型数 | `manifest.json` SHA-256 |
| --- | --- | ---: | --- |
| `milestone-1` 共用包 | `data/trading/attack_husky_milestone_1/models/2027/` | 17 | `c748b92e080d67556845f788a594095a8bbedc940585f0281944ea50981017fd` |
| `milestone-2` 扩展包 | `data/trading/attack_husky_milestone_2/models/2027/` | 9 | `dbd9316484c7112420b5c6dae77a3048d550e6f3d8258b96cda184761358d5f3` |

各训练表样本规模（单模型有效标签过滤前的训练表行数）：

| 模型家族 | 模型数 | 起始日 | 样本行数 | 末个信号日 | 末个标签日 |
| --- | ---: | --- | ---: | --- | --- |
| `volume` | 1 | 2022-01-04 | 1,049,884 | 2026-12-30 | 2026-12-31 |
| `retention` | 5 | 2022-01-04 | 1,066,929 | 2026-12-30 | 2026-12-31 |
| `path` | 3 | 2022-01-04 | 1,066,929 | 2026-12-30 | 2026-12-31 |
| `deep` | 7 | 2022-01-04 | 67,847 | 2026-12-30 | 2026-12-31 |
| `sell10` | 1 | 2021-01-05 | 37,818 | 2026-12-31 | 2026-12-31 |
| `touch` (R33) | 3 | 2022-01-04 | 873,842 | 2026-12-30 | 2026-12-31 |
| `jump` (R36) | 4 | 2022-01-04 | 165,255 | 2026-12-31 | 2026-12-31 |
| `delta` (R37) | 1 | 2022-01-04 | 21,690 | 2026-12-30 | 2026-12-31 |
| `value` (R43) | 1 | 2022-01-04 | 65,070 | 2026-12-30 | 2026-12-31 |

### 3.3 年度滚动命令

先复核或生成 M1 年度包，再执行 M2 年度扩展包训练（两入口均不连接交易账户）：

```bash
PYTHONPATH=. OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=5 uv run --no-sync python -m scripts.attack_husky_rollover
PYTHONPATH=. OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=5 uv run --no-sync python -m scripts.attack_husky_m2_rollover --year 2027
```

如需基于历史截断日期做预演包检查（独立存放在 `preview-YYYY-MM-DD/`，拒绝用于正式开仓）：

```bash
PYTHONPATH=. OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=5 uv run --no-sync python -m scripts.attack_husky_rollover --preview-through 2026-12-18
```

## 4. 离线复现与核验命令

### 4.1 研究归档校验

复跑或逐文件校验 `milestone-1`（11 情景归档位于 `data/attack_husky/milestone-1/`）与 `milestone-2`（6 情景归档位于 `data/attack_husky/milestone-2/`）：

```bash
uv run --no-sync python -m scripts.attack_husky_milestone_1
(cd data/attack_husky/milestone-1 && sha256sum --quiet --check sha256.txt)
uv run --no-sync python -m scripts.attack_husky_milestone_2
```

### 4.2 纸面一致性、定时器与单元测试

```bash
PYTHONPATH=. OPENBLAS_NUM_THREADS=1 OMP_NUM_THREADS=5 uv run --no-sync python -m scripts.attack_husky_paper_verify
systemctl --user list-timers 'attack-husky-*'
uv run --no-sync python -m pytest -q \
  tests/attack_husky_test.py \
  tests/attack_husky_live_test.py \
  tests/attack_husky_milestone_2_test.py \
  tests/attack_husky_results_test.py \
  tests/attack_husky_rollover_test.py
```
