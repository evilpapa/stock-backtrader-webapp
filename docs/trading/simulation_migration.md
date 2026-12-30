# 模拟账本离线迁移与恢复

[迁移工具](../../scripts/trading_migrate.py)只读本地文件，适用于同一模拟账户的 Small Cap V5 和 Husky M1（均为 `stable + auto`）。按[调度切换顺序](simulation_schedule.md#本机配置与切换)停用任务并核对柜台。已建立混合基线或运行风控的账本需保留完整数据库及最新流水，超出旧账本导入器的恢复范围。

## 输入与目录

在源数据和日志之外选择独立、用户独占的目标根目录，禁止嵌套和软链接。预演使用临时副本，正式迁移另需备份空间。目标的账本及绑定结构见[配置和目录](simulation_instance.md#配置和目录)。

| 旧位置 | 处理 |
| --- | --- |
| `<source>/portfolios.sqlite` 及 WAL | 在副本上执行检查点与完整性检查，保留已提交记录 |
| `<source>/small_cap_v05_blend50/` 或 `small_cap_v5_blend50/` | 迁入小市值实例，两者并存时拒绝选择 |
| `<source>/attack_husky_milestone_1/` | 迁入 M1 实例，按证券核对 `lots.json` 和账本股数 |
| `<logs>/small_cap/` 和 `<logs>/attack_husky/` | 迁入对应实例的 `logs/`，缺失项列入 `missing_log_dirs` |
| 策略 `.lock` | 独占已有源锁，目标使用新锁 |

## 预演和迁移

先用[私有配置](bridge_binding.md#端点与凭据)和核实过的实例名、版本、预算预演。以下为隔离目录示例。

```bash
base="$HOME/quant-rehearsal"
common=(--manifest deploy/trading/instances.example.toml --private "$base/sim.toml")
inputs=(--source "$base/legacy/data/trading" --logs "$base/legacy/logs" --root "$base/new")
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${inputs[@]}" --dry-run
```

检查输出中的 counts、wallets、missing_log_dirs 和 backup_id。分别核对各策略的现金、初始资金、持仓股数、可卖数量、未决状态、文件数及实例归属。确认预演记录后，可用 `--expect-backup-id` 限定只接受该份快照。输入、日志或绑定发生变化时重新预演。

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

[账本核验](../../src/trading/ledger_migration.py)拒绝未知或新旧并存的钱包、孤立成交和撤单记录。仅在副本转换小市值策略 ID，覆盖归属表、复权去重键、状态、信号、目标和净值，保留批次、备注、合同、成交号与原始事件。归一化允许变更的字段后比对八张表的行数与摘要。

发布前复查源文件，保留原策略目录、日志、检查点后的账本和绑定，再同文件系统改名发布。中断后可从原样源目录重跑，或用下列命令将已校验备份恢复到另一独立目录。

```bash
backup="$base/new/backups/sim/paper-main/$id"
recovery=(--restore-from "$backup" --root "$base/recovery" --expect-backup-id "$id")
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${recovery[@]}" --dry-run
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${recovery[@]}" --apply
```

恢复要求使用匹配的清单与账户绑定。恢复后先通过 status 复核两个实例。若已经发生新成交、调仓或账本变化，禁止直接切回旧快照，保留最新数据并按柜台凭证核账。工具拒绝覆盖内容不同的目标目录。
