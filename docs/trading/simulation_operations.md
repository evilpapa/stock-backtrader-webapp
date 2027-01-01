# Linux 模拟日常运维与发布

本文说明 Linux 模拟盘的每日调度、账户授权与停发控制、风控限额，以及程序包和每日快照的原子发布与回退。首次环境搭建和旧账本迁移见[Linux 模拟环境部署与迁移](simulation_setup.md)。

## 模拟调度

### 计划时点

[按策略部署的用户单元](../../deploy/systemd/)直接调用日脚本。下表列出仓库定时器的触发时间。工作日运行，小市值 16:00 对账每天触发。

| 策略 | 盘前准备 | 调仓或竞价 | 续跑或卖出 | 清理 | 对账 |
| --- | --- | --- | --- | --- | --- |
| [Small Cap V5](../../deploy/systemd/small-cap-v5/) | 08:30 | 09:31 调仓 | 10:00、13:30 续跑 | 14:50 | 15:10、16:00 |
| [Husky M1](../../deploy/systemd/attack-husky/) | 08:35 | 09:19:30 竞价 | 09:30:30 卖出 | 14:53 | 15:15、16:05 |
| [Husky M2](../../deploy/systemd/attack-husky-m2/) | 08:42 | 09:18:30 竞价 | 09:30:35 卖出 | 14:55 | 15:18、16:08 |

### Husky 跨年

[M1 和 M2](../../scripts/attack_husky_daily.py) 在 2026-12-31、2027-12-31 只处理旧仓，禁止新开。2027 年首个交易日起须使用[核准年度模型](../strategies/attack_husky/OPERATIONS.md#3-年度滚动)，拒绝预览包。

[M1 竞价服务](../../deploy/systemd/attack-husky/attack-husky-auction.service)和 [M2 竞价服务](../../deploy/systemd/attack-husky-m2/attack-husky-m2-auction.service)均沿用日脚本的默认开仓截止日 2027-12-30。两版按交易日加载重新训练的 17 个共用模型，M2 开仓还要校验与共用包绑定的 9 个扩展模型。所需模型缺失或校验失败时禁止新开仓，不回退到旧年度。

### 实例调度模板

[调度入口](../../scripts/trading_schedule.py)只覆盖上表前两行，按[实例](simulation_setup.md#实例与钱包)生成 10 对用户级 [service](../../deploy/trading/systemd/stage@.service.in) 和 [timer](../../deploy/trading/systemd/stage@.timer.in) 模板。`render` 只写入新目录。使用发布包时按[切换步骤](#切换步骤)指定 `--release-home`。

```bash
work=$(mktemp -d)
.venv/bin/python -m scripts.trading_schedule render --output "$work/units"
SYSTEMD_UNIT_PATH="$work/units:/usr/lib/systemd/user" \
  systemd-analyze --user verify --man=no "$work/units/"*
.venv/bin/python -m pytest -q tests/trading_schedule_test.py
```

例如 `small-cap-v5-execute@sim-small.timer` 通过 `%i` 传入实例名。定时精度 1 秒，错过不补跑，失败不自动重启。查实例 `logs/YYYY-MM-DD.log` 和用户单元 journal 定位失败。

| 阶段 | 最长启动宽限 | 服务超时（分钟） |
| --- | --- | --- |
| prepare | 15 分钟 | 20 |
| execute / resume | 1 分钟 | 15 / 10 |
| auction / sell | 30 秒 / 1 分钟 | 15 / 340 |
| cleanup | 1 分钟 | 5 |
| reconcile | 15 分钟 | 5 |

每次启动绑定一个时段，截止秒排除在外。周末、休市跳过。工作日通过 DataHub 用 `TUSHARE_TOKEN` 查询上交所日历，失败即退出。查日历、取锁、建连及校时后复核窗口，竞价还须在 09:20 前完成订阅。

### 本机配置与切换

在 `~/.config/quant/` 配置 [schedule.toml](../../deploy/trading/schedule.example.toml)、[instances.toml](../../deploy/trading/instances.example.toml) 和 [sim.toml](simulation_setup.md#端点与凭据)。主机角色为 `sim`，主机名匹配本机，时区和 `TZ` 均为 `Asia/Shanghai`。`root` 使用绝对路径，有效日期含首尾日。核准调度开关和有效期，委托阶段还需 `enable_orders=true`。

**同一账户只能启用一套调度。**

1. 停止原触发，等待在途任务退出。核实柜台后按需[迁移账本](simulation_setup.md#旧账本迁移与恢复)，核对钱包与[授权](#授权与停发)。
2. 备份原单元与启用链接。调度器要求同一用户下 V5、M1 的 10 个 timer 和 10 个 service 全部持久 `masked` 且 `inactive`，并独占项目默认状态目录中已有的 `.lock`。另行核实 M2、其他用户和自定义目录的任务，这些入口超出自动检查范围。
3. 先验证准备和对账，再启用其余阶段。回切前停用实例调度，按[故障恢复](order_lifecycle.md#故障恢复)核账并确认原程序兼容最新账本。

## 授权与停发

[控制命令](../../scripts/trading_risk.py)管理[已登记实例](simulation_setup.md#实例与钱包)的本机账本，直接运行的日脚本和人工柜台操作在其控制范围之外。

### 授权安装

1. 按[私有配置要求](simulation_setup.md#端点与凭据)填写[授权文件](../../deploy/trading/risk.example.toml)。样例默认关闭全部权限。核定账户别名、递增整数 `version` 和带时区的有效期，含起点、排除终点。
2. 列出每个实例的 ID、策略 ID、发布版本和预算。`install` 整份替换授权，遗漏的实例停发。仅编辑文件不会生效。
3. [风控](../../src/trading/risk.py)逐笔核对交易日、绑定、限额与账户和实例两层权限。任一层缺失、过期、数据不足或存储异常即拒绝派发，查询和对账仍可用。

### 运行控制

省略 `--instance` 时操作整个账户，指定时只改对应实例。两层取更严格的限制，跨日、重启和换授权均保留。停发与预留按同一 SQLite 写事务序列提交。**停发前已预留的订单仍可能发出，已有挂单仍可能成交。** 停发本身不执行撤单或清仓。

| 状态 | 新委托及续跑 | 撤单所需两层权限 |
| --- | --- | --- |
| `normal` | 在授权和限额内买卖 | `cancel` |
| `sell_only` | 只卖策略自有份额 | `cancel` |
| `paused` | 停止买卖 | `cancel` 和 `cancel_when_stopped` |
| `emergency_stop` | 立即停发，无须等待在途柜台调用 | 同 `paused` |

切换后用 `status` 检查最近同步的 `pending_buys` 和 `manual_buys`，按[订单恢复规则](order_lifecycle.md)核对柜台。清理阶段单独运行。

```bash
risk=(.venv/bin/python -m scripts.trading_risk --root /tmp/quant-drill --account-alias paper-main)
"${risk[@]}" status
"${risk[@]}" emergency_stop --operator drill --reason '模拟失联'
"${risk[@]}" status
```

除急停外，每次修改前都要从 `status` 读取最新 `revision` 并赋给 `REV`。它与授权文件的 `version` 独立。以下三条命令分别演示不同操作。

```bash
"${risk[@]}" install --policy "$HOME/.config/quant/risk.toml" --revision "${REV:?}" --operator drill --reason '模拟限额复核'
"${risk[@]}" sell_only --instance sim-husky --revision "${REV:?}" --operator drill --reason '停止新增买入'
"${risk[@]}" paused --instance sim-small --revision "${REV:?}" --operator drill --reason '核实持仓'
```

恢复时先核实异常原因已消除、未决单和成交已对齐、当日计划仍有效、时窗和授权尚有效。再用 `normal` 配合同一作用范围、最新修订号、操作人及原因解除对应限制。账户恢复不会清除实例限制。

### 限额与留痕

| 检查 | 口径 |
| --- | --- |
| `max_order_yuan`、`max_daily_yuan` | 买卖双向按限价乘股数累计策略申报额。已预留、已撤、被拒或结果未知的记录均不退回额度，跨策略合计另受账户限制 |
| `orders_per_minute`、`cancels_per_minute` | 分别统计过去 60 秒已预留的申报与撤单次数，重试同一身份和预检不重复计数 |
| `min_cash_yuan` | 买入后保留的可用现金，扣除手续费和在途预留，冻结抵扣见[派发检查](order_lifecycle.md#检查与派发) |
| `max_symbol_yuan`、`max_exposure_yuan` | 按持仓市值加未决买单和拟买金额，检查拟买证券及总敞口。账户包含人工持仓、已确认人工挂单及未分配持仓。市值缺失时用柜台有效单价估值，无法估值就拒绝买入 |
| `max_loss_yuan`、`max_drawdown` | 买入前用现金加持仓市值减本次预计费用计算权益。相对 `reference_equity_yuan` 的损失或相对 `peak_equity_yuan` 的回撤比例达到限制即停买。两个基准均由操作人核定，资金变动或峰值更新需重新核对和安装，不自动滚动 |

`risk_events` 记录控制操作人、原因和风控拒绝的实例、意图、层级、规则、版本及结果。`status` 返回最近 20 条。受限操作人入口见[受控管理](trading_monitor.md#受控管理)。

## 程序发布与回退

[发布工具](../../scripts/trading_release.py)要求已登记 Small Cap V5 和 Husky M1 两个钱包并安装[授权](#授权安装)。首次导入前停止在途阶段。建立 `publication/` 后，受发布校验的阶段必须使用选定程序及其专用 Python 环境。

### 发布内容

账户目录下的 `publication/current` 指向 `programs/<摘要>/`，`daily` 指向 `snapshots/<摘要>/`。制品存放于各自的 `bundle/`，程序目录另有 `.venv/`。从干净导出目录组包，排除链接、隐藏目录、缓存、账本和私有配置。接收端按可信渠道提供的 SHA-256 校验排序路径与内容，在同一文件系统暂存后发布。

#### 程序包

- `project/` 包含运行源码、资源、`pyproject.toml` 和 `uv.lock`。同级 `bigqmt-adapter/`、`qmt-parser/python/` 与相对依赖声明及锁文件一致。
- `instances.toml` 必须匹配主机清单。实例 `release` 标识策略版本，程序 `build` 标识运行版本。调整策略参数或预算须重新核对绑定和授权。
- `models/` 按 [MODEL_SPECS](../../src/utils/attack_husky_live.py) 的缓存路径存放 17 个冻结模型，导入时逐一加载。**[发布校验器](../../src/trading/release.py)限定 `model_year=2026` 和 `variant=milestone-1`。**
- `release.json` 填写实际提交号、当前账本结构摘要和已安装授权版本。更新授权版本须同步更新程序清单。下方哈希仅演示格式。

```json
{
  "build": "runtime-20261223-01",
  "project_commit": "1111111111111111111111111111111111111111",
  "adapter_commit": "2222222222222222222222222222222222222222",
  "parser_commit": "3333333333333333333333333333333333333333",
  "ledger_schema": "221cfa1e496d40b74d6ee4c9e144b7d54fc18c69b88f3e7127f5cca282af4d35",
  "risk_version": 1,
  "model_year": 2026,
  "variant": "milestone-1"
}
```

#### 每日快照

盘前按上一交易日收盘及以前的数据构建。接收端核对交易日、信号日、带时区的截止与可用时刻，拒绝未收盘数据、未来可用时间、缺项、摘要漂移和快照倒退。

1. 小市值使用 `targets_YYYYMMDD.csv`，只含指定策略、信号日和交易日。
2. Husky 使用同一交易日的 `premarket_YYYYMMDD.duckdb` 与配套 JSON。沿用上游共享候选池的策略标识和格式 22，核对生成时点、日期、记录数和模型数。交易仍由 `milestone-1` 实例执行。
3. `raw/daily/YYYYMMDD.duckdb` 至少覆盖信号日，同时应覆盖所有在持批次自建仓日起需要的交易日。分区内保留 `ts_code`、`trade_date`、`close`，交付方负责核对区间完整性。
4. `snapshot.json` 记录数据来源、版本、日期和带时区的时点。`inputs_sha256` 填写程序包 `digest` 输出中同名值，绑定部署清单和模型。示例值不可用于实际发布。

```json
{
  "source": "synthetic",
  "version": "sample-01",
  "trade_date": "2026-12-23",
  "signal_date": "2026-12-22",
  "cutoff": "2026-12-22T15:00:00+08:00",
  "available_at": "2026-12-23T08:00:00+08:00",
  "inputs_sha256": "0000000000000000000000000000000000000000000000000000000000000000"
}
```

### 切换步骤

工作日 08:20 至 16:20 前禁止切换，盘前发布须在保护窗口开始前完成。运行阶段持共享锁，切换持独占锁。分别用 `digest` 取得核准的程序摘要 `CODE` 和快照摘要 `DATA`，预留兼容旧程序摘要 `OLD`。

```bash
release=(.venv/bin/python -m scripts.trading_release)
"${release[@]}" digest /tmp/export/code
"${release[@]}" digest /tmp/export/data
root=/tmp/quant-drill
pub="$root/sim/paper-main/publication"
account=(--root "$root" --manifest "$HOME/.config/quant/instances.toml")
"${release[@]}" install programs /tmp/export/code "${account[@]}" --sha256 "${CODE:?}"
"${release[@]}" install snapshots /tmp/export/data "${account[@]}" --sha256 "${DATA:?}"
```

在独立的临时构建副本中运行锁定安装，避免构建缓存写进已校验程序。激活前核对目标机依赖、模型预测、运行权限及实例环境。下例中临时构建目录可在构建结束后清理。

```bash
work=$(mktemp -d)
cp -R "$pub/programs/$CODE/bundle/." "$work/"
envdir="$pub/programs/$CODE/.venv"
(cd "$work/project" && UV_PROJECT_ENVIRONMENT="$envdir" uv sync --locked --no-editable --no-dev --python 3.12)
(cd "$pub/programs/$CODE/bundle/project" && "$envdir/bin/python" -B -c 'import scripts.trading_schedule, scripts.attack_husky_daily, scripts.small_cap_v5_daily')
"${release[@]}" activate "${account[@]}" --sha256 "$CODE"
"${release[@]}" publish "${account[@]}" --sha256 "$DATA"
.venv/bin/python -m scripts.trading_schedule render --release-home "$pub" --output "$work/units"
```

程序和快照分别原子切换。启动时复查程序、解释器、清单和输入。快照异常会阻断新交易，清理仍受撤单授权约束，对账可继续，Husky 跳过批次整理。程序损坏时先恢复可校验版本。

### 程序回退

先[停发](#运行控制)，核对柜台与账本，确认在途阶段已退出。

```bash
"${release[@]}" rollback "${account[@]}" --sha256 "${OLD:?}"
```

回退校验本机历史程序与现有快照、环境、清单、账本结构、钱包及授权版本的兼容性。成功只切换 `current`，失败保留原指针。核对当日批次后按[恢复流程](#运行控制)解除限制。
