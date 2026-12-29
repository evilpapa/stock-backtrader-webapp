# D15 · 模拟程序发布、每日快照与回滚

[实施计划](live_sim_plan.md) · [本地命令](../../scripts/trading_release.py) · [校验与切换](../../src/trading/release.py) · [独立授权](simulation_risk.md) · [定时调度](simulation_schedule.md)

仅用于已登记两个稳定钱包且已初始化 D14 的模拟账户。正式环境仍关闭。首次导入前完成旧调度互斥和迁移，停止在途任务。首次导入会建立 publication，此后实例入口要求已选程序，不能继续使用开发目录下的解释器。当前运行环境尚未切换。

## 目录与身份

在 `<root>/sim/<account_alias>/publication/` 下存放发布内容。与账本和实例状态同级，切换指针不会复制或覆盖它们。

| 路径 | 用途 |
| --- | --- |
| programs/摘要/bundle/ | 固定程序、两个同级依赖、锁文件、部署清单与冻结模型 |
| programs/摘要/.venv/ | 目标机为该程序单独构建的 Python 3.12 环境 |
| snapshots/摘要/bundle/ | 已生成的盘前决策输入与历史日线 |
| current | 原子指向本地 programs/摘要 |
| daily | 独立指向本地 snapshots/摘要，程序回退时保持原值 |

每次导入比对可信发布渠道提供的 SHA-256。摘要覆盖排序后的相对路径及各文件内容摘要。接收方另建临时副本、复核并在同一文件系统内改名。包不能含软链接、硬链接、隐藏目录、缓存、账本或私有配置。只从干净的发布导出目录组包，审核导出列表，不复制整个工作区。摘要用于比对内容，提交号由构建方记录，仍需在构建端确认来源可信。运行用户应隔离和保护本地解释器及包目录。

### 程序包

- `project/` 存放主项目运行源码、资源、pyproject.toml 和 uv.lock。另附 `bigqmt-adapter/` 与 `qmt-parser/python/` 的固定版本源码及项目描述。两个相对依赖必须与主项目声明和锁文件一致。
- `instances.toml` 与主机清单一致。稳定实例的 release 表示已登记的策略版本。程序 build 单独标识可回退的运行版本。改变策略、决策参数或预算时必须重新评审绑定与授权，不通过更改 build 偷换策略。
- `models/` 沿用 [MODEL_SPECS](../../src/utils/attack_husky_live.py) 的缓存相对路径。导入时加载全部 17 个 LightGBM 模型，检查可用性及已有冻结摘要。每次启动重新比对整个程序包。
- `release.json` 如下。示例提交号须替换为三个实际导出版本。账本摘要对应 D13 及 D14 已建表后的 SQLite 结构。risk_version 必须与当前授权版本相同，模式变更不影响该版本。更新风控版本需同步发布匹配的程序清单。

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

### 每日快照

盘前上游按原准备管道生成两套输入，提前安排至 08:20 前完成传输、校验和发布。股票日频数据只用上一交易日收盘及以前的内容。接收端使用上海时间，拒绝未收盘、未来可用、时区缺失、日期错配、缺项、摘要漂移和快照倒退。启动交易阶段还要核对当日及交易所上一交易日。盘中行情、账户和时钟检查仍由原入口执行。

1. 小市值使用 `targets_YYYYMMDD.csv`，只含指定策略、信号日和交易日。
2. Husky 使用同一交易日的 `premarket_YYYYMMDD.duckdb` 与配套 JSON。沿用上游共享候选池的策略标识和格式 22，核对生成时点、日期、记录数和模型数。交易仍由 milestone-1 实例执行。
3. `raw/daily/YYYYMMDD.duckdb` 至少覆盖信号日，同时应覆盖所有在持批次自建仓日起需要的交易日。分区内保留 ts_code、trade_date、close，交付方负责核对区间完整性。
4. `snapshot.json` 记录数据来源、版本、日期和带时区的时点。inputs_sha256 填写程序包 digest 输出中同名值，绑定部署清单和模型。示例值不可用于实际发布。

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

## 切换步骤

以下只展示隔离演练目录的命令。构建端分别运行 digest，将核准的摘要通过可信渠道交给目标机。预先设置 CODE、DATA 和 OLD 为核准的新程序、数据及回退程序摘要。私有配置与账户凭据不随包传递。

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

工作日 08:20 至 16:20 前禁止切换。阶段持有共享锁，切换须取得独占锁。程序和快照分别原子切换，有一项缺失或不匹配即阻止新交易。渲染不会安装或启动服务。发布模式下 prepare 校验本地快照与日历，不重新拉取研发数据。快照异常时清理仍走原有撤单授权，对账可继续，Husky 缺少有效快照时跳过批次整理。程序本身损坏时须先恢复可校验版本。

## 程序回退

先按 D14 停发，核对柜台及账本，确认没有在途阶段。使用已核准的本机历史程序摘要，禁止拿旧数据库覆盖当前账本。

```bash
"${release[@]}" rollback "${account[@]}" --sha256 "${OLD:?}"
```

回退检查目标程序、当前模型与清单约束、Python 环境、账本结构、钱包和授权版本。失败保留原指针及停发状态。成功也不会解除停发。重新核对最新成交、持仓、冻结、未决单、日内批次和控制修订号，经人工确认后再按 D14 恢复。

## 验证边界

[离线演练](../../tests/trading_release_test.py) 删除临时发布源，从本地发布副本启动独立进程，使用合成模型、临时账本、模拟日历和模拟柜台。验证小市值委托与对账、Husky 输入与模型加载、快照篡改拦截及部分成交后的回退。测试复用本机已安装的第三方依赖。未在 Mac 上执行全新依赖安装、完整竞价推理或真实断网测试。目标机仍需本地独立的日历凭据与模拟桥接，告警联动留给 D16。
