# Acer 影子节点运行手册

[主机分工与自治验收](arch_01.md) · [节点管理器](../../deploy/trading/windows/autonomous.py) · [控制命令](../../deploy/trading/windows/node_control.py)

## 查看、启动和停止

Linux 使用 `sbw-node`。离线时在 Acer 打开 `%LOCALAPPDATA%\sbw-node\node_control.cmd`。以下 Windows 路径均相对该目录。

| 命令 | 用途 |
| --- | --- |
| `sbw-node status` | 核对会话、时钟、账户、输入来源、准备进度与复核标记 |
| `sbw-node sync` | 校验心跳并按连续事件编号和日包清单补传 |
| `sbw-node stop acer` | 写入 `state/STOP`，持久停止新计划，继续观察与核对 |
| `sbw-node shutdown acer` | 退出当前进程，保留登录任务 |
| `sbw-node start acer` | 启动已登记任务，沿用停发和复核标记 |
| `sbw-node mode acer --strategy M1 --mode observe` | 退出后选择 `disabled`、`observe` 或 `shadow`，再启动 |

### 状态与复核

- `blocked` 可能源于校时失败、账户离线、未知委托、冻结或 `state/review.json`。`account=idle` 表示没有新鲜快照，`null` 表示数量未知。
- 2026-12-30 留有一笔状态码 86 的待复核委托。以最新柜台凭证核实状态、冻结、成交和归属，记录处置结果。复核标记跨日保留，只有获准的本机负责人可在服务退出后归档。次日查询为空不能解除复核。
- Windows 重启后恢复用户登录和 QMT，检查上述状态及当日时间窗。[心跳与回传](trading_monitor.md#acer-节点)分开检查。

### 时钟检查

用 `w32tm /query /status /verbose` 核对时间源、闰秒标志正常、层级 1–15、最近 12 小时同步成功、最后错误为 0、绝对相位偏差不超过 0.5 秒。节点只读检查，正常每 5 分钟一次，异常每分钟重试。Windows 报告的偏差以本机时间源为基准。

Acer 使用 `ntp.aliyun.com`、`ntp.tencent.com` 和 `time.cloudflare.com`（`0x8`，128–512 秒自适应轮询）。若需回退至原时间源，在维护窗口以管理员身份执行并复核。

```powershell
$cfg = 'HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\Config'
Set-ItemProperty $cfg -Name MaxPollInterval -Value 15
Set-ItemProperty $cfg -Name MinPollInterval -Value 10
Set-ItemProperty 'HKLM:\SYSTEM\CurrentControlSet\Services\W32Time\TimeProviders\NtpClient' -Name SpecialPollInterval -Value 32768
w32tm.exe /config '/manualpeerlist:time.windows.com,0x9' /syncfromflags:manual /update
w32tm.exe /resync /rediscover
w32tm.exe /query /status /verbose
```

## 每日日程

[随包日历](../../deploy/trading/windows/sessions.json)首日仅用于推导上一交易日。`calendar` 表示超出可用范围，`closed` 表示当日不生成买入计划，含[年末禁开日](simulation_schedule.md#husky-跨年)。

| 时段 | 动作 |
| --- | --- |
| 盘后 17:30、19:30，盘前 08:30、09:08 | 独立进程更新滚动数据、生成候选并检查输入。`daily` 查用户权限和日频分区，`auction` 查信号日双截面 |
| 08:30 至 16:30 前 | 每 5 分钟查询资产、持仓、委托与成交，掉线每分钟重试 |
| 09:16 至 09:18:30 前 | 复查账户和时钟，登记当日唯一批次，预热 16 个买入模型。错过窗口记 `missed` |
| 09:19:20 起 | [竞价会话](../../deploy/trading/windows/node_session.py)建立 SHM 订阅，09:24:54.5 预计算，09:24:57 冻结，09:25 截止 |
| 15:15、16:05 | 只读核对，记录实际次数 |
| 16:10 起 | 生成 SQLite 一致性备份并导出日终摘要。16:30 后恢复登录可补建当日备份，错过的核对和竞价不补跑 |

## 输入来源与切换

- `published` 由 Linux 在 08:53、09:06 尝试发布 M1 日包。[接收端](../../deploy/trading/windows/node_inputs.py)逐项检查来源、程序版本、交易日、信号日、文件清单和摘要。每个交易日每个策略只接受一份输入。
- `local` 由 Acer 用本地滚动历史与模型生成输入，Linux 跳过日包。切换前核对同日候选、特征、模型、排名及逐笔计划，确认采集与缺口补齐能力。节点检查 `state/matched.json` 的同版本对照记录和 `rolling` 目录。
- 在 08:30 至 16:30 之外退出任务，执行 `sbw-node source acer --source local` 后重启。回退时改用 `--source published`。既有日包保留原来源。

### 安装历史与模型

[历史包](../../deploy/trading/windows/seed_rolling.py)需要截至信号日的 120 个交易日日频和 20 日全市场竞价。日历为严格递增的 ISO 日期 JSON 数组。下面用 2027 年首个交易日及其信号日示例，两项摘要各取自对应构建输出。

```bash
sbw-node build-seed --day 2026-12-31 --calendar /path/sessions.json --archive /path/seed.zip
sbw-node seed acer --archive /path/seed.zip --sha256 "$SEED_SHA256"
sbw-node build-models --day 2027-01-04 --archive /path/models.zip
sbw-node models acer --archive /path/models.zip --sha256 "$MODEL_SHA256"
```

常规打包读取本地缓存和全市场归档，排除策略子集。若仅缺末日日频且已有当日完整竞价 CSV，经授权可给 `build-seed` 加 `--refresh-last`，在临时目录补取末日并重建竞价。复验按 Parquet 分区摘要比对。接收端拒绝覆盖已有 `rolling` 或冲突的[年度包](../../deploy/trading/windows/annual_models.py)。

### 首次配置与复验日频

安装历史后，在维护时段用节点任务所属的 Windows 用户执行。日期替换为历史截止日，凭据仅在本机隐藏提示中输入。

```powershell
$release = (Get-Content .\active.txt -Raw).Trim()
& .\venv\Scripts\python.exe -IB ".\releases\$release\deploy\trading\windows\autonomous.py" setup-daily --host acer --day 2026-12-30
```

[日频接口](../../deploy/trading/windows/daily_source.py)通过 DataHub 访问 Tushare HTTPS 的 `daily`、`daily_basic`、`moneyflow`、`stock_st` 和 `index_daily`（中证 500）。拒绝重定向、截断、缺日和指数缺项。历史 ST 空分区须有依据，自动增量返回空 ST 时阻断更新。

连续两日逐列比对通过后，凭据用当前用户 DPAPI 写入 `private/datahub.dpapi`，换机须重新配置。后续用 `sbw-node check-daily acer --day 2026-12-30` 隔离复验指定日及前一交易日，要求两日已有基准。再检查登录任务实际回执。

### 竞价完整性

常规全市场采集须单独获准，在本机建立 `state/collect-auction.enabled`。以上一交易日日线证券池为基准，09:24:54 和 09:24:57 均有有效报价的证券须达到 90% 且至少 3,000 只。SHM 缺少生产端入环前丢弃计数，`verified=false` 的结果仅供诊断。滚动分区须由经核验的同口径来源补齐。

### 2026-12-31 竞价专项

[任务与短测记录](examples/acer-auction-20261231.json) · [任务注册](../../deploy/trading/windows/install_auction.ps1) · [只读采集](../../deploy/trading/windows/auction_probe.py)

保持 Acer 接电、用户登录、正式 QMT 和 SHM 运行，允许锁屏。任务可请求唤醒。采集期间使用已验版本，独立订阅，退出时仅释放自身订阅。

| 时间 | 安排 |
| --- | --- |
| 08:35、09:01 | `SBW-Auction-Clock-20261231` 由系统账户运行内联命令。服务停用时尝试启动。上次同步超过一小时或状态异常时请求重新发现并复核。当天 09:06 起不再发起主动校时 |
| 09:09 | `SBW-Auction-Capture-20261231` 随 QMT 同一用户在交互会话启动。09:13、09:16、09:19、09:22、09:24 及窗口内重新登录可补启动。忽略并发实例并持有独占文件锁。重启后保留早先分片且标明中断 |
| 09:13 至 09:26:10 | 核验主机、账户绑定及禁委托、禁撮合状态，订阅沪深京。按交易所时间保留 09:15 至 09:26:05 的 A 股记录。09:25 前长时间无有效行会重新订阅。时钟异常只作诊断，不会生成交易计划 |
| 09:28、09:35 | Linux 临时用户定时器 `sbw-auction-readback-20261231.timer` 尝试回读脱敏摘要。Linux 关机或用户管理器重启会影响临时定时器，Acer 独立保存结果 |

`sbw-node auction acer` 读取 `public/auction-20261231.json`，结束后存至 Linux 的 `~/.local/share/sbw-node/`。`--smoke` 查看盘后短测。原始分片与诊断在 Acer 的 `diagnostics/20261231`。创建空文件 `state/auction-20261231.stop` 可单独停采。节点停发或常规采集已启用也会阻止专项订阅。

1. 查 `phase`、`full_window`、`clock_ok`、`errors`、`released` 和 `longest_silence`。退出码 0 只说明有订阅、样本且已释放。
2. 查环代次、覆盖 `overwritten`、估计跳帧 `skipped` 和剩余未读 `unread`。环内可能混有其他主题。
3. `both_on_time` 只计两个截点各自按时收到的有效报价交集。`both_final` 包含迟到报价，`changed_54` 和 `changed_57` 统计修正数。`p50_ms`、`p95_ms` 和 `p99_ms` 衡量 09:24:39–09:24:57 报价至本机解码返回的时差，包含上游延迟与本机钟差。

#### 2026-12-31 实测结论与剩余缺口

- **已验证（客户端 SHM 链路与窗口）**：`phase=finished`、`full_window=true`、`clock_ok=true`（17 次采样，0 次跳变）、单次订阅零报错（`attempts=1`、`errors=0`、`faults=0`、`released=true`）、最长静默 `0.208s`。共收 `13,171` 包、`358,387` 原始事件、`186,130` 条有效入库记录（42 个分片，5,587 证券，覆盖上日池 5,577/5,577 即 100%）。环头单代次（`2829521362`），`consumer_seq=write_seq=13,171`，`overwritten=0`、`skipped=0`、`sequence_gaps=0`、`unread=0`（`max_unread=18`，`busy=2`）。与 Linux 独立录制的 `20261231.csv`（186,016 行、5,587 证券、双截面 4,664）量级一致。
- **未通过项（覆盖门槛与截点时效）**：按同一批证券双截面 `>=3,000` 且覆盖上日池 `90%`（`5,020/5,577`）判定未通过（`coverage_ok=false`）：实时按时 `both_on_time=4,422`（79.29%），事后最终 `both_final=4,659`（83.54%）。结构性原因有三：北交所 `347/360` 缺有效双截面；严格 15 秒回看窗排除仅 57 秒有效（309 只）和 09:20–09:24:38 已有有效报价但末窗静默（112 只）的证券（跨 09:20 沿用可达 5,072 即 90.94%）；到达延迟 `P50=668.9ms`、`P95=1,686.2ms`、`P99=2,948.2ms`（沪 P95 `1.04s`、深 P95 `1.69s`、京 P50 `2.95s`），导致 `09:24:57.000` 实时截点出现 `3,574` 条迟到与 `3,477` 只事后修正（延后 `+2s` 仅余 5 只京股修正，`+3s` 归零）。
- **未验证边界与伴生异常**：SHM 环头仍无生产端入环前丢弃计数（`producer_counters_available=false`、`verified=false`），结果仅供诊断，不发布滚动分区。同日复核发现 `SBW-Autonomous-Node` 于 `2026-12-31 00:35:35+08:00` 异常退出（退出码 1，`phase=shutdown`，`review=true` 保留，`event-00000027` 待回传），致 `sbw-node status` 报告离线。盘后维护窗须人工完成：部署离线修复包、重启节点守护并核对 2026-12-30 状态码 86 待复核项、评估覆盖门槛与缓存截点延后方案，以及为 SHM 生产端补齐入环前计数。完整脱敏明细见[任务与实测记录](examples/acer-auction-20261231.json)。

## 部署和回退

1. Linux 用 `.venv/bin/python -m deploy.trading.windows.runtime /tmp/runtime.zip` 按锁文件构建离线依赖。Acer 的节点目录仅授权本机用户、SYSTEM 与管理员。在独立 Python 3.12 venv 用 `python -IB -m pip --isolated install --no-index --find-links wheels --require-hashes -r wheels/requirements.txt` 安装并执行 `pip check`。
2. Linux 用 `.venv/bin/python -m deploy.trading.windows.pack_node /tmp/node.zip` 创建新包。通过严格校验主机密钥的 SSH 分发压缩包、[安装器](../../deploy/trading/windows/install_node.ps1)和[本机菜单](../../deploy/trading/windows/node_control.cmd)。盘后退出任务，确认 Ready，在节点目录执行 `.\install_node.ps1 -HostId acer -Bundle (Resolve-Path .\node.zip).Path -Sha256 <实际摘要>`。登录任务使用 Interactive/Limited 普通权限，安装后单独启动。
3. 首次绑定要求已有本机正式只读绑定。用 `.\venv\Scripts\python.exe -IB .\releases\<SHA256>\deploy\trading\windows\autonomous.py bind --host acer` 校验。Linux 执行 `.venv/bin/python -m deploy.trading.windows.install_control` 安装命令及三项用户定时器。
4. 回退先退出任务，用已核验的兼容程序包重新注册。保留本地账户绑定、账本、输入、复核、停发和回传序号。升级后核对新心跳、当日检查、备份和同步进度。
