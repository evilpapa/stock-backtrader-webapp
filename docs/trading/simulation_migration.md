# D09 · 模拟账户离线迁移与恢复

[实施计划](live_sim_plan.md) · [D08 实例入口](simulation_instance.md) · [迁移命令](../../scripts/trading_migrate.py) · [账本核验](../../src/trading/ledger_migration.py)

本工具只处理同一模拟账户下的 Small Cap V5 和 Attack Husky milestone-1。两者必须在清单中登记为 stable + auto。候选和正式实例不参与。工具不启动服务，不连接 QMT、Valkey、行情或券商，不修改源文件。

**本次只做合成数据演练。** 切换现有账户前还需完成 D10。届时先停止旧调度，确认没有在途进程、未决委托或未入账成交。工具只检查本地记录，没有查询柜台，也无法阻止旧定时器在迁移后重启。

## 输入与目录

| 旧位置 | 迁移结果 |
| --- | --- |
| `<source>/portfolios.sqlite` 和配套 WAL | `<root>/sim/<account_alias>/portfolios.sqlite`，两个钱包共用 |
| `<source>/small_cap_v05_blend50/` 或 `<source>/small_cap_v5_blend50/` | 账户目录下的 `instances/<小市值实例>/`，两者同时存在时拒绝自动选择 |
| `<source>/attack_husky_milestone_1/` | 账户目录下的 `instances/<Husky 实例>/`，不把 R22 当作同一版本 |
| `<logs>/small_cap/` 和 `<logs>/attack_husky/` | 对应实例目录下的 `logs/`，缺失目录在 missing_log_dirs 中报告 |
| 两个策略目录中的 `.lock` | 迁移期间尝试独占已有锁，目标创建全新的空锁。源锁文件不存在时不补写 |
| 清单和私有配置 | 生成 D08 使用的 bindings.json，权限 0600，保存账户标识和绑定信息，排除 Valkey 用户名和密码 |

使用单独的数据根目录，不能与源目录、日志根目录或恢复输入互相包含。拒绝软链接。备份和目标含账户标识与交易记录，放在当前运行用户独占的本机目录。需为备份和迁移副本预留足够空间。预演也会在系统临时目录建立隔离副本，退出后清理。

## 预演和迁移

以下为 Bash 示例，路径均指向独立的模拟演练目录。私有 TOML 格式见[配置和目录](simulation_instance.md#配置和目录)。示例清单用于模拟验证。既有账户迁移需要使用核实过的实例名、版本和预算。

```bash
base="$HOME/quant-rehearsal"
common=(--manifest deploy/trading/instances.example.toml --private "$base/sim.toml")
inputs=(--source "$base/legacy/data/trading" --logs "$base/legacy/logs" --root "$base/new")
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${inputs[@]}" --dry-run
```

默认只预演。检查输出中的 counts、wallets、missing_log_dirs 和 backup_id。分别核对各策略的现金、初始资金、持仓股数、可卖数量、未决状态、文件数及实例归属。确认预演记录后，可用 `--expect-backup-id` 限定只接受该份快照。输入、日志或绑定发生变化时重新预演。

```bash
id='<预演返回的 backup_id>'
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${inputs[@]}" --apply --expect-backup-id "$id"
.venv/bin/python -m scripts.trading_instance status "${common[@]}" --root "$base/new" --instance sim-small
.venv/bin/python -m scripts.trading_instance status "${common[@]}" --root "$base/new" --instance sim-husky
```

| 退出码 | 结果 | 处理 |
| --- | --- | --- |
| 0 | dry_run、migrated、restored 或 unchanged | 预演通过、已迁移、已恢复或内容已一致。均不会自动切换调度 |
| 3 | blocked，原因 unresolved_orders | 未发布。先通过原账本和柜台核对委托与成交，再重新预演。即使委托已撤，报告成交量超过入账量时仍阻断 |
| 2 | 输入、权限、锁、数据或目录冲突 | 核查具体报错。不得删除已有目标账本来绕过冲突 |

## 核验和故障恢复

1. 对源文件取摘要，复制主库和 WAL，使用 SQLite 在私有副本上完成检查点和完整性检查。已提交的 WAL 记录会进入备份。检查账户、预算和策略归属，拒绝未知钱包、旧新钱包并存、孤立成交或撤单记录。
2. 仅在工作副本上转换小市值旧 ID。范围包括五张策略归属表、复权调整去重键、state.json、signal JSON、目标 CSV 和净值历史。保留启动日、批次号、委托备注、合同号、成交号、原始事件、历史运行归档及日志。Husky 的 lots.json 按证券汇总后必须与账本股数相符。
3. 对八张表按原行顺序、仅归一化允许变更的标识后计算摘要，比对迁移前后行数和内容。再次检查源文件。发布时先保留迁移前的快照，再将完整账户目录通过同文件系统重命名发布。目标与迁移结果完全一致且备份完好时，重复运行返回 unchanged。
4. 备份位于 `<root>/backups/sim/<account_alias>/<backup_id>/`。目录名为快照摘要。备份包含原始策略目录、日志、检查点后的原账本及本次实例绑定。中途失败但备份已落盘时，可从不变的源重跑，也可校验备份后在另一独立根目录重建 D08 账户。

```bash
backup="$base/new/backups/sim/paper-main/$id"
recovery=(--restore-from "$backup" --root "$base/recovery" --expect-backup-id "$id")
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${recovery[@]}" --dry-run
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${recovery[@]}" --apply
```

恢复要求使用匹配的清单与账户绑定。恢复后先通过 status 复核两个实例。若已经发生新成交、调仓或账本变化，禁止直接切回旧快照，保留最新数据并按柜台凭证核账。工具拒绝覆盖内容不同的目标目录。

## 模拟验收记录

2026-12-23 在临时目录用独立进程依次运行预演、迁移、重复迁移和恢复，得到 dry_run、migrated、unchanged、restored。样本含 2 个钱包、2 条持仓、2 笔委托、1 笔成交、1 个批次、1 条调整、1 条事件和 1 条撤单声明。恢复后的两个实例均通过 D08 状态查询，未决数为 0。

| 模拟实例 | 恢复后现金（元） | 持仓（股） | 可卖（股） |
| --- | ---: | ---: | ---: |
| sim-small | 998,995 | 200 | 200 |
| sim-husky | 1,000,000 | 300 | 200 |

用以下命令复验合成样本，包含旧锁占用、源文件变动、未决阻断、已提交与未提交 WAL、发布中断、损坏备份、重复记账和目标冲突。

```bash
.venv/bin/python -m pytest -q tests/trading_migration_test.py
```
