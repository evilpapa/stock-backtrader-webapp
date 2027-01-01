# Acer 影子节点运行手册

[主机分工与自治验收](architecture.md) · [节点管理器](../../deploy/trading/windows/autonomous.py) · [控制命令](../../deploy/trading/windows/node_control.py)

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
- 出现待复核委托或未知状态时，以最新柜台凭证核实状态、冻结、成交和归属并记录处置结果。复核标记跨日保留，只有获准的本机负责人可在服务退出后归档。次日查询为空或历史补收完成均不能解除复核。
- Windows 重启后恢复用户登录和 QMT，检查上述状态及当日时间窗。[心跳与回传](trading_monitor.md#acer-节点)分开检查。
- 遇到心跳文件持续占用时，保留旧时间戳，最多连续尝试三轮。`state/last-failure.json` 记录最近一次异常的类型、代码行、版本和系统错误号，省略异常文本。核查时一并比较当前进程状态与心跳时间。

### 时钟检查

用 `w32tm /query /status /verbose` 核对时间源、闰秒标志正常、层级 1 至 15、最近 12 小时同步成功、最后错误为 0、绝对相位偏差不超过 0.5 秒。节点只读检查，正常每 5 分钟一次，异常每分钟重试。Windows 报告的偏差以本机时间源为基准。

Acer 使用 `ntp.aliyun.com`、`ntp.tencent.com` 和 `time.cloudflare.com`（`0x8`，128 至 512 秒自适应轮询）。若需回退至原时间源，在维护窗口以管理员身份执行并复核。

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

[随包日历](../../deploy/trading/windows/sessions.json)首日仅用于推导上一交易日。`calendar` 表示超出可用范围，`closed` 表示当日不生成买入计划，含[年末禁开日](simulation_operations.md#husky-跨年)。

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

M1 新开仓、订阅与滚动缓存限沪深。已有持仓的核对与退出不按市场过滤。常规缓存采集须单独获准后在本机建立 `state/collect-auction.enabled`。

策略仍于 09:24:57 截止接收，完成打分后仅缓存继续接收至 09:25 前，拒绝交易所时间晚于 09:24:57 的行。以上一交易日沪深日线证券池为基准，09:24:54 和 09:24:57 均有有效报价的证券须达到 90% 且至少 3,000 只。SHM 缺少生产端入环前丢弃计数时，`verified=false` 的结果仅供诊断。滚动分区须由经核验的同口径来源补齐。

## 部署和回退

1. Linux 用 `.venv/bin/python -m deploy.trading.windows.runtime /tmp/runtime.zip` 按锁文件构建离线依赖。Acer 的节点目录仅授权本机用户、SYSTEM 与管理员。在独立 Python 3.12 venv 用 `python -IB -m pip --isolated install --no-index --find-links wheels --require-hashes -r wheels/requirements.txt` 安装并执行 `pip check`。
2. Linux 用 `.venv/bin/python -m deploy.trading.windows.pack_node /tmp/node.zip` 创建新包。通过严格校验主机密钥的 SSH 分发压缩包、[安装器](../../deploy/trading/windows/install_node.ps1)和[本机菜单](../../deploy/trading/windows/node_control.cmd)。盘后退出任务，确认 Ready，在节点目录执行 `.\install_node.ps1 -HostId acer -Bundle (Resolve-Path .\node.zip).Path -Sha256 <实际摘要>`。登录任务使用 Interactive/Limited 普通权限，安装后单独启动。
3. 首次绑定要求已有本机正式只读绑定。用 `.\venv\Scripts\python.exe -IB .\releases\<SHA256>\deploy\trading\windows\autonomous.py bind --host acer` 校验。Linux 执行 `.venv/bin/python -m deploy.trading.windows.install_control` 安装命令及三项用户定时器。
4. 回退先退出任务，用已核验的兼容程序包重新注册。保留本地账户绑定、账本、输入、复核、停发和回传序号。升级后核对新心跳、当日检查、备份和同步进度。
