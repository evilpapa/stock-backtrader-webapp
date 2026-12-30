# D06 与 D18 独立模拟日程和异机告警

2026-12-24 晚部署。Mac 沿用 [Kiri 演练](kiri_drill.md) 的 r3 只读应用、Debian 13 ARM64 运行库与合成数据。原三个容器和 Linux 旧模拟定时器不变。没有连接任一 QMT 进程、复用交易凭据、发送外部通知或启用正式日程。

## 运行边界

| 设备 | 常驻程序 | 职责 |
| --- | --- | --- |
| Mac 192.168.2.200 | Kiri 容器 sbw-daily | 禁网、只读根、无交易配置挂载。只写独立目录 daily-v1/state 和临时内存盘，重启策略 unless-stopped |
| 同一 Mac | 用户 LaunchAgent local.sbw.drill.status | 登录后启动。只读原公开摘要及日程心跳，监听 192.168.2.200 端口 19443，限定来源 192.168.0.100，双向 TLS 验证并固定对端证书 |
| Linux 192.168.2.100 | 用户服务 sbw-drill-status | 双向 TLS 只读发布备用机摘要，固定 19443 端口和 Windows 观察机来源 |
| 模拟机 dell-pc 192.168.0.100 | Windows 任务 SBW-Drill-Observer | 使用已有 Python 3.14，受限 S4U 身份，系统启动时触发，避免重复实例，异常退出后每分钟重试。与模拟终端共用硬件，独立于 Mac 和 Linux |

设备间直接传输固定来源标志、两个心跳和发送时间、阶段数及两个布尔检查结果。Windows 无交易权限需求，既不读本机 QMT 目录也不接收订单明细。此通道针对固定合成场景，原演练账本应始终急停。实际账户监控仍按 [D16](trading_monitor.md) 另行部署。

## 双机观察与切换

2026-12-30 复查发现 Windows 默认路由选中了虚拟网卡，导致发布端拒绝连接。已在观察客户端显式绑定 192.168.0.100，保留发布端地址限制、双向 TLS 和证书固定。两个发布端探测通过。Windows 任务记录于北京时间 09:27:05 恢复 Mac 观察，断开期间的状态不能据此补证。

2026-12-26 加入 Linux 备用发布端。两端只读各自的公开摘要和日程心跳，Windows 根据 [交接控制器](../../deploy/trading/docker/sbw_env.py) 的显式指令选源。Windows 不自行选举主机。Mac 离开局域网前，先依照[交接步骤](kiri_standby.md)完成切换。

- Linux 使用[用户服务](../../deploy/trading/docker/sbw-drill-status.service)，随用户管理器自启，已核实 Linger 开启。发布端只绑定 `192.168.2.100:19443`，仅允许 `192.168.0.100`，双向 TLS 并固定证书。与 Mac 共用协议，主机名和服务器证书分别验证。
- Linux 控制器通过已校验的 SSH 连接向 Windows 写入目标选择。Windows 先验证计划任务在运行、目标执行端心跳新鲜、模拟账本安全和证书身份。失败时原主机仍运行。成功后在 `target.json` 原子记录目标和签发时间。切换完成后观察任务独立运行，不依赖 Linux 发布端持续在线观察 Mac。
- 交接时先保留原观察源，等目标执行端和日程均产生交接请求之后的心跳。最长 90 秒内仅延迟新出现的过期告警，既有告警保持，风险状态仍评估。超时后对目标按常规阈值检查，避免无限静默。控制器要求回执主机正确、没有待切换状态、两项心跳都新鲜、安全且没有活动告警，才宣布成功。
- `observer.json` 的 host 表示当前选择，pending 表示待切换目标。检查时同时看 connected、checked 和 active。事件日志含 host 字段。每次来源改变追加到 `handover.jsonl`，重启后沿用目标文件。点击全部停止仍保留观察任务，超过阈值后会按实际状态报告过期。
- 现场部署时保留 Mac 原发布程序。Linux 在 `~/.local/share/sbw-drill/daily-v1/tls` 下独立生成 local.key 和 local.crt，服务器证书须含 DNS 名 sbw-local 和 serverAuth，目录权限 0700，私钥权限 0600。将已核验的 dell.crt 放在同一目录，仅把 local.crt 传至 Windows 的 sbw-observer，禁止复制私钥。最早到期的是 2027-12-24 的原证书，应在此前完成轮换。
- 将新版 drill_observer.py 分别放入 Linux 的 daily-v1 与 Windows 的 sbw-observer。Linux 把用户服务文件放入 `~/.config/systemd/user/`，执行 `systemctl --user enable --now sbw-drill-status.service`。Windows 分别执行 `probe mac` 和 `probe local` 校验连接，再重启原观察任务。原程序已备份为 drill_observer.pre-dual.py。回退旧版前须先将日程和观察源都切回 Mac。

## 时间与状态

[日程程序](../../deploy/trading/docker/daily_drill.py) 固定北京时间，运行日仅为 2026-12-25、28、29、30、31。每天新建按运行日区分的目录，重复使用 2026-12-18 合成样本和一次性 PaperBroker 钱包，不继承前日仓位。固定样本内的交易日期与启动日期分开保存。未接入真实交易日历。跨年自动停止推进并报错，延长前复核模型、样本、授权及运行日期。

| 时间 | 任务 |
| --- | --- |
| 07:30 | 校验基准与模型，初始化两个模拟钱包。最迟须在 08:20 前启动 |
| 08:30、08:35、09:00 | Small Cap 信号、Husky 输入检查、两钱包资金检查 |
| 09:19:30、09:24:57 | 载入合成模型、计算竞价计划。09:25 前逐单复核时窗，错过不追发 |
| 09:30:30、09:31 | 核对 Husky 无可卖持仓，执行 Small Cap 纸面调仓 |
| 10:00、13:30、14:50、14:53 | 续跑和清理检查。固定样本已全成交，核对独立回报、持仓和现金，无需重发或撤单 |
| 15:10、15:15、16:00、16:05 | 两策略各两轮核账，各阶段记录两个钱包的权益及净值 |
| 16:30 | 完成急停登记、净值存档、SQLite 在线备份和完整性校验 |

单一容器持有排他锁。每阶段先独占写入 started 文件，成功后原子发布结果。阶段过期、回拨、执行中中断、缺少前次归档或账目不符时停在异常状态。先保留当日目录、检查容器日志与模拟回报，不要删除标记或重跑初始化。健康检查只报告故障。原 sbw-executor 继续只读此前账本，对本日新目录无写入权限。

## 告警与现场检查

[观察程序](../../deploy/trading/docker/drill_observer.py) 每 5 秒轮询，心跳超过 30 秒告警。失联只新增 link_stale，保留已知风险，收到有效新状态再判恢复。连通时分别检查 daily_stale、executor_stale、schedule_failed 与 ledger_unsafe。Windows 用 observer.json 保留状态并去重，alerts.jsonl 记录告警和恢复，progress.jsonl 记录阶段数改变。日志达约 1 MiB 后轮换一份，时间采用 Unix 秒。仅本机文件落地，未配置值班人员外部投递。若该机也关机或网络不可用，需另行核对观察端本身的可用性。

Mac 部署用户可执行以下只读检查。整机重启验收应先被动观察心跳，再调用 Docker。

```bash
cd "$HOME/.local/share/sbw-drill"
cat daily-v1/state/heartbeat.json
launchctl print gui/$(id -u)/local.sbw.drill.status
~/.kiri/bin/docker inspect -f '{{.State.Status}} {{.State.Health.Status}} {{.HostConfig.NetworkMode}}' sbw-daily
~/.kiri/bin/docker logs --tail 15 sbw-daily
```

Windows 在部署用户的 PowerShell 检查任务和最近事件。

```powershell
Get-ScheduledTask -TaskName SBW-Drill-Observer
Set-Location "$env:USERPROFILE\sbw-observer"
Get-Content observer.json
Get-Content alerts.jsonl -Tail 10
Get-Content progress.jsonl -Tail 10
```

## 安装与回退

1. 先按 Kiri 手册验证应用和依赖。将 [启动脚本](../../deploy/trading/docker/daily_drill.sh)、[状态发布安装器](../../deploy/trading/docker/install_publisher.py) 和 drill_observer.py 放在 Mac 部署根下的 daily-v1，私有权限 0700。在其中创建空 state、tls 和 jobs/deploy/trading/docker。把 daily_drill.py 与 recovery_drill.py 放到最后一个目录。核对仓库 [SHA256SUMS](examples/d18/SHA256SUMS) 后从 daily-v1 生成 jobs.sha256，使用相对路径 jobs/deploy/trading/docker 下的两份程序。
2. Windows 部署目录为用户主目录下的 sbw-observer，权限限当前用户与 SYSTEM。放入同版 drill_observer.py 和 [任务安装器](../../deploy/trading/docker/install_observer.ps1)。两端各生成独立的自签名 RSA 3072 证书，Mac 在 tls 中使用 mac.key、mac.crt，通用名 sbw-mac，Windows 使用 dell.key、dell.crt，通用名 sbw-dell。仅经已核验主机身份的 SSH 互换公有证书，私钥不离机。本轮有效期 365 天，2027-12-24 前须双端协调换证并重新验证。
3. Mac 登录用户在 daily-v1 下运行 python3 install_publisher.py，再用 bash daily_drill.sh smoke 验证独立临时目录，确认后用 bash daily_drill.sh run 首次启动。Windows 使用 PowerShell 执行安装器，连通检查通过后注册任务。现有部署无需重复安装。新部署前应核对固定设备地址、应用版本和证书。
4. 回退时仅停用 SBW-Drill-Observer、用 launchctl bootout 卸载上述用户任务并移走对应 plist、用 docker stop 停止 sbw-daily。保留原有三个服务、状态目录、证书和演练证据。停用期间无异机覆盖。

## 2026-12-24 实测

[部署与故障记录](examples/d18/kiri/daily.json)保存了脱敏状态和各次试验结果。Mac 加速演练使用临时目录和注入时钟，17 个阶段通过，19 笔成交，未决为零，净值与原合成基准相同，备份哈希复核一致。加速演练没有改变操作系统时间或提前写入常驻日程。

- 首次停发布端时，缓存摘要先于传输状态过期，产生多余的服务告警。修正为断链期间保持先前状态。复测停传输约 44 秒，Windows 仅于 22:46:17 报链路过期，22:46:29 恢复。
- 仅停 sbw-daily 后传输仍通，Windows 在 22:47:30 单独报告日程过期。临时演练脚本误用发布端加载命令恢复容器，已运行的发布端拒绝重复加载。直接启动 sbw-daily 后，22:48:15 日程告警恢复。未重启其他三个服务。
- Linux 回归 936 项和 14 个子测试通过。新容器已经过停止与启动，Windows 任务已核验开机触发配置和手动重启。两台主机均未为本次部署再次重启。

[D18 第 3 项](simulation_acceptance.md#第-3-项现场验收)仍待真实时间跨度下完成。须在约定窗口确保旧模拟任务有安排，再关闭研发机。保存两端时间线、归档校验、阶段进度及当日故障和恢复证据。
