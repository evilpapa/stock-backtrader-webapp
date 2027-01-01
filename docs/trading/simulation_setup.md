# Linux 模拟环境部署与迁移

本文说明模拟环境的首次配置、实例目录与权限，以及旧模拟账本的离线迁移和恢复。上线定时任务、授权风控和版本发布见[Linux 模拟日常运维与发布](simulation_operations.md)。

## 桥接绑定

### 端点与凭据

[实例入口](../../scripts/trading_instance.py)从仓库外的 `~/.config/quant/sim.toml` 加载私有参数。各模拟工具使用的私有 TOML 均为当前用户独占的普通文件（建议权限 0600），拒绝软链接。下例使用虚构账户和凭据。

```toml
environment = "sim"
account_alias = "paper-main"
qmt_host = "192.168.0.100"
channel = "sim-vk"
valkey_port = 6379
valkey_db = 5
account_id = "fake-sim"
username = "mock-user"
password = "dummy-credential"
```

前六项必须与[部署清单](../../deploy/trading/instances.example.toml)一致。`qmt_host` 指向终端，DataHub 连接本机 `127.0.0.1` 的 Valkey，Windows Bridge 连接 Linux 的局域网地址。`channel` 标识部署，`account_alias` 标识本地目录，队列按私有 `account_id` 路由。后三项禁止进入清单或日志。

客户端和 Bridge 分配独立用户，按下表限制键、订阅、发布权限及网络来源。跨环境使用独立服务，仅分 DB 无法隔离访问。清单的 `live` 字段用于离线校验，正式节点路径见[交易架构](architecture.md)。

### 身份与行情

[桥接客户端](../../src/datahub/providers/qmt_bridge.py)与[适配器补丁](../../deploy/trading/bridge_identity.patch)约定每个应答携带终端本地 `BIGQMT_CONFIG.bridge_identity`，包含 `environment`、`qmt_host` 和 `channel`。部署前核实适配器版本与中继能原样返回这些字段。

| 方向 | Valkey 键 | 核验 |
| --- | --- | --- |
| 请求 | `bigqmt:rpc:queue:{account_id}` | 首次 ping 核对账户、STOCK 类型和 pong。`sim_enabled` 仅表示内置撮合器 |
| 应答 | `bigqmt:rpc:resp:{account_id}:{request_id}` 或同结构的 `respq` | 检查账户、方法、请求号及身份标签。身份缺失或漂移使会话失效 |
| 行情 | `bigqmt:quote_push:{account_id}:{topic}` | 推送无 RPC 身份标签，依赖订阅绑定和发布权限。逐条过滤标的及时效，丢弃空推送 |

[DataHub](../../src/datahub/bootstrap.py)的绑定通道共用显式 Valkey 客户端，禁用其他行情源与账户缓存兜底。指定标的须全部返回新鲜报价，缺票禁止扩大市场重查。`time` 为整数毫秒，最多滞后 30 秒或超前 2 秒。竞价另查[交易所时间窗](open_auction_execution.md)。

### 模拟委托

`open_instance_bridge` 默认只读。指定 `order_stage` 后核验账户、策略、阶段和方向，要求握手 `allow_order_methods=true`，每个应答顶层 `sim_dispatch_v1=true`。

写入使用 `sim_order_stock` 和 `sim_cancel_order_stock_sysid`。服务端核对 `expected_bridge` 与本地模拟终端身份，并比对服务、请求和参数中的账户，再转交原生方法执行权限、去重、过期与审计检查。原生 RPC 仍需独立限制访问。超时按[未知委托](order_lifecycle.md#故障恢复)处理。

### 离线核验

```bash
git -C ../bigqmt-adapter apply --check "$PWD/deploy/trading/bridge_identity.patch"
.venv/bin/python -m pytest -q tests/trading_bridge_test.py tests/trading_deployment_test.py
```

## 实例与钱包

[trading_instance](../../scripts/trading_instance.py) 每次运行[清单](../../deploy/trading/instances.example.toml)中一个模拟实例的一个阶段，按本机上海日期选取输入。账户、资金、版本和目录由绑定决定。接入定时任务前先核对[调度互斥](simulation_operations.md#本机配置与切换)。

### 配置和目录

使用[私有桥接配置](#端点与凭据)查询本地状态。新目录返回 `registered=false`。

```bash
.venv/bin/python -m scripts.trading_instance status \
  --manifest deploy/trading/instances.example.toml --instance sim-small \
  --private "$HOME/.config/quant/sim.toml" --root "$HOME/quant-sandbox"
```

运行用户独占 `<root>/sim/<account_alias>/`。`portfolios.sqlite` 保存各策略钱包，`instances/<instance_id>/` 存放状态、锁、快照和净值。影子输入使用 `shadow/<instance_id>/`。

首次手工 `prepare` 在账户目录锁内登记钱包，`bindings.json`（0600）保存账户、端点、实例、版本和预算。盘前处理失败可按原参数重跑。定时入口要求已有钱包。遇到账本来源不明、旧状态或绑定冲突，先[核验迁移](#旧账本迁移与恢复)，禁止删除绑定重建钱包。

### 阶段与权限

| 模式 | 阶段 | 输入与结果 |
| --- | --- | --- |
| `observe` | status、holdings | 只读查询物理账户现金与持仓 |
| `shadow` | status、holdings、plan | 查看隔离目录或物理持仓。预览以空仓和独立预算起算，须备好本实例当日目标或评分文件 |
| `auto` | status、holdings、plan | 从已登记钱包读取状态，持仓查询另列策略外持仓。小市值按 `targets_YYYYMMDD.csv` 和新鲜行情测算股数，Husky 按 `picks_YYYYMMDD.csv`、半仓预算和整手规则计算 |
| `stable + auto` | prepare、reconcile | 生成盘前输入或按[发布模式](simulation_operations.md#程序发布与回退)核验快照。对账同步回报并归档净值 |
| Small Cap V5 | execute、resume | 首次执行 600 秒。续跑 300 秒，须有当日调仓批次，沿用原目标股数和委托身份 |
| Husky M1 | auction、sell | [竞价](open_auction_execution.md)只买，卖出阶段只卖 |
| 两个策略 | cleanup | 清理本策略挂单，小市值 180 秒，M1 120 秒 |

最后三行仅限 `stable + auto`，必须显式传入 `--enable-orders`，同时通过[桥接写权限](#模拟委托)和[账户与实例授权](simulation_operations.md#授权与停发)。其余阶段拒绝该参数。只卖使用运行控制，清单中的 `disabled` 和静态 `sell_only` 均无法启动。

查询与预览输出到标准输出。活动账本通过 SQLite 只读事务读取已提交的 WAL。关闭的账本在无 WAL 时以不可变方式读取，期间发生变化则拒绝结果。

## 旧账本迁移与恢复

[迁移工具](../../scripts/trading_migrate.py)只读本地文件，适用于同一模拟账户的 Small Cap V5 和 Husky M1（均为 `stable + auto`）。按[调度切换顺序](simulation_operations.md#本机配置与切换)停用任务并核对柜台。已建立混合基线或运行风控的账本需保留完整数据库及最新流水，超出旧账本导入器的恢复范围。

### 输入与目录

在源数据和日志之外选择独立、用户独占的目标根目录，禁止嵌套和软链接。预演使用临时副本，正式迁移另需备份空间。目标的账本及绑定结构见[配置和目录](#配置和目录)。

| 旧位置 | 处理 |
| --- | --- |
| `<source>/portfolios.sqlite` 及 WAL | 在副本上执行检查点与完整性检查，保留已提交记录 |
| `<source>/small_cap_v05_blend50/` 或 `small_cap_v5_blend50/` | 迁入小市值实例，两者并存时拒绝选择 |
| `<source>/attack_husky_milestone_1/` | 迁入 M1 实例，按证券核对 `lots.json` 和账本股数 |
| `<logs>/small_cap/` 和 `<logs>/attack_husky/` | 迁入对应实例的 `logs/`，缺失项列入 `missing_log_dirs` |
| 策略 `.lock` | 独占已有源锁，目标使用新锁 |

### 预演和迁移

先用[私有配置](#端点与凭据)和核实过的实例名、版本、预算预演。以下为隔离目录示例。

```bash
base="$HOME/quant-rehearsal"
common=(--manifest deploy/trading/instances.example.toml --private "$base/sim.toml")
inputs=(--source "$base/legacy/data/trading" --logs "$base/legacy/logs" --root "$base/new")
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${inputs[@]}" --dry-run
```

检查输出中的 `counts`、`wallets`、`missing_log_dirs` 和 `backup_id`。分别核对各策略的现金、初始资金、持仓股数、可卖数量、未决状态、文件数及实例归属。确认预演记录后，可用 `--expect-backup-id` 限定只接受该份快照。输入、日志或绑定发生变化时重新预演。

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

### 核验和故障恢复

[账本核验](../../src/trading/ledger_migration.py)拒绝未知或新旧并存的钱包、孤立成交和撤单记录。仅在副本转换小市值策略 ID，覆盖归属表、复权去重键、状态、信号、目标和净值，保留批次、备注、合同、成交号与原始事件。归一化允许变更的字段后比对八张表的行数与摘要。

发布前复查源文件，保留原策略目录、日志、检查点后的账本和绑定，再同文件系统改名发布。中断后可从原样源目录重跑，或用下列命令将已校验备份恢复到另一独立目录。

```bash
backup="$base/new/backups/sim/paper-main/$id"
recovery=(--restore-from "$backup" --root "$base/recovery" --expect-backup-id "$id")
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${recovery[@]}" --dry-run
.venv/bin/python -m scripts.trading_migrate "${common[@]}" "${recovery[@]}" --apply
```

恢复要求使用匹配的清单与账户绑定。恢复后先通过 `status` 复核两个实例。若已经发生新成交、调仓或账本变化，禁止直接切回旧快照，保留最新数据并按柜台凭证核账。工具拒绝覆盖内容不同的目标目录。
