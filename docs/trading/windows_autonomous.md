# Acer 自治节点运行手册

**截至 2026-12-30 盘后，正式端仅 Acer 运行 M1 影子。** 应用没有下单和撤单路径。100 万元为虚拟参考资金，正式账户的持仓和未归属委托均受保护。节点的 `blocked` 状态对应未解除的跨日复核标记。

[架构与迁移目标](arch_01.md) · [日频接入和竞价复验](examples/acer-data-20261230.json) · [单节点迁移](examples/acer-20261230.json) · [迁移前记录](examples/autonomous-20261230.json)

截至 2026-12-30 晚，Acer 已安装 7 月 8 日起的 120 日日频和 12 月 3 日起的 20 日竞价历史。已验证近两日日频在 Acer 独立取数、逐日增量和重复跳过。12 月 31 日盘前显示 `closed` 是年末禁新开规则，数据截止 12 月 30 日。当前仍用 `published` 日包。实时全市场竞价完整性、2027 年度正式模型和未决委托复核仍是独立条件。

| 机器 | 当前职责 | 失联影响 |
| --- | --- | --- |
| Linux，192.168.2.100 | 调度 Small Cap V5、M1、M2 模拟实例，独占程序化模拟写权。负责训练、归档、程序和低频输入发布、异机观察 | 模拟停发，网页和异机观察过期。过渡期若尚未发布当日包，Acer 跳过对应竞价 |
| Dell，192.168.0.100 | 运行模拟 QMT 和 Valkey DB5 桥接。已注销自治及旧演练观察任务，私有对账资料留在原机归档 | Linux 不再向不可用的模拟端提交 |
| Acer，192.168.0.200 | 登录会话内的 Python 3.12 节点通过本机共享内存查询正式 QMT，管理影子日程、SQLite、备份和本地告警 | 正式端无人接管。恢复登录及 QMT 后先检查心跳、时钟、账户、未决和时间窗 |

Dell 长期保留桥接。Acer 现有桥接仍在，节点直接使用本机 SHM，发布和回传使用 SSH。正式侧没有启用 Valkey DB0。待旧查询和归档依赖核清后，再单独安排仅 SHM 的维护窗口。

## 查看、启动和停止

Linux 使用 `sbw-node`。Acer 本机可双击 `%LOCALAPPDATA%\sbw-node\node_control.cmd`，网络断开时仍能查看状态和停发。以下 Windows 相对路径均以该目录为根。

| 操作 | Linux 命令 | 结果 |
| --- | --- | --- |
| 核对心跳 | `sbw-node status` | 显示会话状态、校时、输入来源、滚动准备和复核标记 |
| 检查回传 | `sbw-node sync` | 先校验新鲜心跳，随后按连续事件编号和日包清单补传 |
| 核对独立日频 | `sbw-node check-daily acer --day 2026-12-30` | 维护时段使用 Acer 本地鉴权，隔离重取指定交易日及上一交易日，与已安装分区逐列核对并验证重复跳过。两天都必须已有基准 |
| 持久停发 | `sbw-node stop acer` | 写入 `state/STOP`，停止新计划，继续查询、观察和盘后核对。不会撤单或清仓 |
| 正常退出 | `sbw-node shutdown acer` | 结束当前进程，登录任务仍保留。观察端会提示失联 |
| 启动 | `sbw-node start acer` | 启动已登记任务，保留停发与复核标记 |
| 修改策略模式 | `sbw-node mode acer --strategy M1 --mode observe` | 先正常退出，设为 `disabled`、`observe` 或 `shadow`，再启动。账户核对独立于买入计划 |

### 复核告警

- `state/review.json` 会跨日保留。2026-12-30 正式端有一笔状态码 86 的未核委托。先在柜台核实状态、冻结、成交和归属，记录处置结果。只有获得解除授权的本机负责人可以在服务退出期间归档相应标记。次日查询为空、程序重启或补传成功均不会解除。
- `account=idle` 表示当前没有新鲜的账户快照。未知数为 null 时不能读作零。已存在的持仓不会自动认领。影子计划留在 Acer，所有逐笔记录为 `dispatch=false`。
- Acer 每 10 秒发布心跳，每 30 秒写本地观察结果。Linux 的 `sbw-node-status.timer` 每 25 秒采集，超过 60 秒或时间倒退拒绝更新。两端都在本机 `watch/status.json` 和 `watch/events.jsonl` 记录告警与恢复。没有向外部发送消息。Linux 离线期间只能依赖 Acer 本地记录。
- Linux 的 `sbw-node-sync.timer` 每 75 秒拉取已提交的脱敏事件和日终统计。接收库为 `~/.local/share/sbw-node/node_sync.sqlite`，进度为同目录的 `sync-progress.json`。校验主机、包名、大小、SHA-256 和序号。重复已验包跳过，冲突和回退停止推进。历史副本不会覆盖当前心跳，也不承载控制命令。

### 时钟与盘后恢复

节点全天读取 Windows 时间服务状态，正常时约 5 分钟一次，异常时约 1 分钟一次，竞价预热前再检查。2026-12-30 晚原时间源抽测 4 次有 3 次超时。三源试用 1,200 秒固定轮询时，Windows 在两次更新之间报告过旧样本错误 2。Acer 现用 `ntp.aliyun.com`、`ntp.tencent.com` 和 `time.cloudflare.com`，均用客户端模式 `0x8`，由 Windows 在 128 至 512 秒之间自适应轮询。节点也识别原有 `time.windows.com`，便于回退。

用 `w32tm /query /status /verbose` 检查实际同步来源、最后一次成功时间、相位偏差和错误。节点要求闰秒标志正常、层级 1 至 15、最近同步无错误且在 12 小时内、绝对相位偏差至多 0.5 秒。相位偏差来自 Windows 的报告，不代表交易所时钟精度。节点只读时间服务，时钟恢复后仍保留业务复核和停发标记。

若 16:30 后才恢复登录，节点在当天补建本地一致性备份。检查记录按实际次数保存，缺失的柜台核对和竞价均不补跑。

### 2026-12-31 竞价专项

[部署与盘后短测记录](examples/acer-auction-20261231.json) · [Windows 任务注册](../../deploy/trading/windows/install_auction.ps1) · [只读采集程序](../../deploy/trading/windows/auction_probe.py)

保持 Acer 接电、已登录、正式 QMT 和本机共享内存运行。允许锁屏。计划任务能请求唤醒，但无法替用户登录或解锁券商。无需切换桥接方式。采集使用独立订阅标识，退出时只释放自己的订阅。任务固定使用已验程序，采集结束前避免换版。整个窗口按北京时间执行。

| 时间 | 安排 |
| --- | --- |
| 08:35、09:01 | `SBW-Auction-Clock-20261231` 由系统账户运行内联命令。服务停用时尝试启动。上次同步超过一小时或状态异常时请求重新发现并复核。当天 09:06 起不再发起主动校时 |
| 09:09 | `SBW-Auction-Capture-20261231` 随 QMT 同一用户在交互会话启动。09:13、09:16、09:19、09:22、09:24 及窗口内重新登录可补启动。忽略并发实例并持有独占文件锁。重启后保留早先分片且标明中断 |
| 09:13 至 09:26:10 | 核验主机、账户绑定及禁委托、禁撮合状态，订阅沪深京。按交易所时间保留 09:15 至 09:26:05 的 A 股记录。09:25 前长时间无有效行会重新订阅。时钟异常只作诊断，不会生成交易计划 |
| 09:28、09:35 | Linux 临时用户定时器 `sbw-auction-readback-20261231.timer` 尝试回读脱敏摘要。Linux 关机或用户管理器重启会影响临时定时器，Acer 独立保存结果 |

Linux 上用 `sbw-node auction acer` 查看当次进度并在结束后存到 `~/.local/share/sbw-node/auction-20261231.json`。加 `--smoke` 只看前一晚的连通短测。Windows 本地根目录为 `%LOCALAPPDATA%\sbw-node`，摘要在 `public\auction-20261231.json`，分批行情、每秒环头与各轮诊断在 `diagnostics\20261231`。另建空文件 `state\auction-20261231.stop` 可单独停采。节点 STOP 或已启用常规采集的标记也会阻止重复订阅。

评估时先看 `phase`、`full_window`、`clock_ok`、`errors`、`released` 和 `longest_silence`。随后查看环代次变化、覆盖 `overwritten`、跳帧估计 `skipped`、结束未读 `unread`。环内还可能有其他主题。退出码 0 只说明取到数据且订阅数回到基线。当前适配器未向客户端暴露生产端入环前的丢弃计数，`verified` 始终为假，任何结果都不会自动写入滚动分区。

按上一交易日日线证券池重建 09:24:54 与 09:24:57 两个截面。`both_on_time` 按各自截止时刻前已经取到的有效报价取交集，门槛为至少 3,000 只且覆盖 90%。`both_final` 纳入后续到达的报价，`changed_54` 和 `changed_57` 统计补到或修正的证券数。`p50_ms`、`p95_ms` 和 `p99_ms` 是 09:24:39 至 09:24:57 报价时间到 Acer 解码返回的观测时差，含上游耗时与本机时差。

若需回退时间源，在维护窗口以管理员身份按以下命令恢复原配置并复核。

```powershell
$cfg = 'HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\Config'
Set-ItemProperty $cfg -Name MaxPollInterval -Value 15
Set-ItemProperty $cfg -Name MinPollInterval -Value 10
Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\TimeProviders\NtpClient' -Name SpecialPollInterval -Value 32768
w32tm.exe /config '/manualpeerlist:time.windows.com,0x9' /syncfromflags:manual /update
w32tm.exe /resync /rediscover
w32tm.exe /query /status /verbose
```

## 盘前发布与本地日程

程序随包日历覆盖 2026-12-28 至 2027-12-31，首日仅作前序日期。以北京时间计算，逾期不补跑。2026-12-31 禁开 Husky 新仓。2027-01-04 起 M1 需要核准的 2027 年包，预览包不可用。

| 时间 | Acer 行为 |
| --- | --- |
| 盘后 17:30、19:30，盘前 08:30、09:08 | 在独立进程维护滚动数据或报告缺口。盘前首次生成候选，稍后核对已发布候选和模型。处理有超时限制 |
| 08:30 至 16:30 | 检查账户和系统校时。读取资产、持仓、委托、成交，保留未知单标记。盘中正常间隔 5 分钟，掉线约 1 分钟重试 |
| 09:16 至 09:18:30 前 | 占用当日唯一批次，预热 16 个买入模型，复查账户和系统时钟。按[时钟检查](#时钟与盘后恢复)核对时间源及同步状态 |
| 09:19:20 至 09:25 | 单次 SHM 订阅，09:24:54.5 预计算，09:24:57 冻结，09:25 截止。故障、中断和错过窗口均留痕 |
| 15:15、16:05、16:10 起 | 只读核对，生成当天 SQLite 一致性备份并提交日终摘要。缺核对时按实际次数展示 |

### 两种输入来源

1. 当前为 `published`。Linux 在 08:53 和 09:06 尝试向 Acer 发布当日 M1 包。收齐后节点本地运行。程序版本、交易日、信号日、文件清单或摘要不符时拒绝。每日同一策略只允许一份输入。
2. 首次历史包从经过授权的 Linux 日频缓存、竞价归档和完整交易所日历导出。日历文件为按日期递增、无重复的 ISO 交易日 JSON 数组，须覆盖截止日之前及当日共 120 个交易日。日频包括日线、每日指标、资金流、ST 和中证 500。竞价需最近 20 日的 54、57 秒截面。ST 空分区须有确认依据，缺文件无法替代。自动增量接口返回空 ST、缺少交易日或缺少指数代码时阻断更新。竞价覆盖按两个截点都有有效报价的同一批证券计算。接收端不覆盖已存在的 `rolling`。
3. Acer 通过 DataHub 直连 Tushare 的 HTTPS 日频接口。启用全市场采集须单独确认，在本机建立 `state/collect-auction.enabled`。前一交易日全市场日线定义采集集合。两个截点均有效的证券要达到集合的 90% 且至少 3000 只。当前 SHM 缺少生产端完整计数，采集结果只能作诊断，须由经核验的同口径来源补齐后才能滚动。历史归档的双截面回放不能证明实时推送完整。
4. 过渡期用同一天的候选、特征和模型核对差异。仅在对照成功、排名及逐笔计划人工复核通过、已确认采集及补齐能力后，在维护窗口正常退出，执行 `sbw-node source acer --source local`，再启动。节点要求同一程序版本有候选对照通过记录。次日 Linux 自动跳过日包，节点在本机准备。回退同样先退出并选择 `published`。切换不会重写既有日包。

首次历史和年度包分开构建、核对后分发。以下命令仅在具备相应授权和输入后使用。示例日期为 2027 年首个交易日和它的信号日。变量中的摘要取自各自的构建输出。

```bash
sbw-node build-seed --day 2026-12-31 --calendar /path/sessions.json --archive /path/seed.zip
sbw-node seed acer --archive /path/seed.zip --sha256 "$SEED_SHA256"
sbw-node build-models --day 2027-01-04 --archive /path/models.zip
sbw-node models acer --archive /path/models.zip --sha256 "$MODEL_SHA256"
```

日频和竞价的常规历史打包仅使用本地缓存，优先读取市场归档，排除模拟账户候选子集。若末日日频缓存尚未更新，本地已有该日完整原始竞价 CSV，可在盘后经授权给 `build-seed` 增加 `--refresh-last`。它只为末日请求五类日频数据并用 AuctionCollector 重建竞价，在临时目录内验证后打包，保留 Linux 模拟缓存原状。新包不得覆盖现存 Acer 数据。各次导出的时间戳和来源记录可能不同，复验按每个 Parquet 分区的摘要比较。

### 首次配置与复验日频

当前机器已配置。全新节点须先安装历史，使用节点任务所属的 Windows 用户，在 08:30 至 16:30 之外，从节点根目录运行下列 PowerShell 命令。把日期替换为首批历史截止日。仅在本机隐藏输入提示中提供获准的行情凭据，避免写入命令、截图和发布包。

```powershell
$release = (Get-Content .\active.txt -Raw).Trim()
& .\venv\Scripts\python.exe -IB ".\releases\$release\deploy\trading\windows\autonomous.py" setup-daily --host acer --day 2026-12-30
```

程序只访问 `daily`、`daily_basic`、`moneyflow`、`stock_st` 和 `index_daily`，拒绝重定向和截断响应。两天数据对照通过后才创建 Windows 当前用户 DPAPI 加密的 `private/datahub.dpapi`。凭据与登录用户绑定，文件继承节点私有目录权限，禁止覆盖既有配置。换机时在新机单独配置。核验时关注心跳中的准备阶段和数据日期，SSH 自检通过后仍须核对登录任务的实际回执。出现 `daily` 时检查用户权限、数据源和分区，出现 `auction` 时单独核对上一交易日的双截面。

## 部署和回退

1. Linux 用 `.venv/bin/python -m deploy.trading.windows.runtime /tmp/runtime.zip` 按锁文件构建离线依赖。Acer 的节点目录仅授权本机用户、SYSTEM 与管理员。在独立 Python 3.12 venv 用 `python -IB -m pip --isolated install --no-index --find-links wheels --require-hashes -r wheels/requirements.txt` 安装并执行 `pip check`。
2. Linux 用 `.venv/bin/python -m deploy.trading.windows.pack_node /tmp/node.zip` 创建新包。通过严格校验主机密钥的 SSH 分发压缩包、[安装器](../../deploy/trading/windows/install_node.ps1)和[本机菜单](../../deploy/trading/windows/node_control.cmd)。盘后退出任务，确认 Ready，在节点目录执行 `.\install_node.ps1 -HostId acer -Bundle (Resolve-Path .\node.zip).Path -Sha256 <实际摘要>`。登录任务使用 Interactive/Limited 普通权限，安装后单独启动。
3. 首次绑定要求已有本机正式只读绑定。用 `.\venv\Scripts\python.exe -IB .\releases\<SHA256>\deploy\trading\windows\autonomous.py bind --host acer` 校验。Windows 重启后需恢复用户登录和 QMT 会话。Linux 执行 `.venv/bin/python -m deploy.trading.windows.install_control` 安装命令及三项用户定时器。
4. 回退先退出任务，用已核验的兼容程序包重新注册。保留本地账户绑定、账本、输入、复核、停发和回传序号。原双机版依赖已退役的观察端，不能直接恢复旧观察拓扑。升级后核对新心跳、当日检查、备份和同步进度。
