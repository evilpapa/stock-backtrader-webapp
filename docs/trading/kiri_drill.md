# Mac Kiri 隔离演练与恢复

2026-12-26 已在 Linux 部署备用副本。日常操作请用[本机一键启停与切换](kiri_standby.md)，避免手工拉起另一端日程。

2026-12-24 在 Mac M3 Max `192.168.2.200` 的 Kiri 0.3.4 部署。验收范围为 D06 的容器运行和 D18 的合成演练。Linux 原调度继续运行。模拟 QMT `192.168.0.100` 和正式 QMT `192.168.0.200` 只作为清单中的身份字段，未建立连接。未部署实盘服务或迁移任何账户。

2026-12-24 22 时后新增 [Mac 独立模拟日程与 Windows 常驻告警](independent_drill.md)。下方重启记录对应新增服务之前的三个容器。

## 当前服务

Mac 用户目录 `~/.local/share/sbw-drill` 下保留 `app-20261224-r3`（执行端）、`app-20261224-r2`（观察端和回退副本）、`runtime-20261224`、隔离状态和重建脚本。四个容器均以非 root 运行，根文件系统只读，无宿主端口，重启策略为 `unless-stopped`。

| 服务 | 网络与挂载 | 实际职责 |
| --- | --- | --- |
| sbw-valkey | 内部网络 sbw-drill，容器端口 6379，仅 data 可写，配置和健康口令只读 | 私有演练队列，AOF 和 RDB 持久化。关闭默认用户。健康用户仅可 PING。sbw-app 可管理临时 ACL，限一次性桥接演练使用 |
| sbw-executor | 禁网，ledger 只读，public 可写 | 每 10 秒核对回放账本哈希、绑定、现金、持仓、成交及急停，再发布 sim.json。未启动每日调度，不执行新委托 |
| sbw-daily | 禁网，独立 daily-v1/state 可写 | 17 阶段合成日程，仅用独立 PaperBroker 账本，状态另由 Mac 用户级发布程序提供给 Windows |
| sbw-watch | 禁网，public 只读，watch 可写，无账本或 Valkey 凭据 | 每 5 秒执行 D16 检查，30 秒过期。通知仅写本机 alerts.jsonl，保留去重状态。进程心跳正常仍可能存在风险告警 |

`seed` 只允许在全新目录运行一次。合成账本使用 PaperBroker，回放结束后登记绑定并急停。后续重启仅读取，快照不匹配、未完成初始化、存在未决单或急停发生变化均停止发布。请勿删除账本或重跑初始化来清除告警。

## 版本与结果

- 应用基线 `be63940bab03040463f6b1e8dec1e5ce0cbd7742` 加工作区改动。打包仅复制白名单文件，并在副本中将默认模拟账号替换为 synthetic。[发布文件哈希](examples/d18/kiri/app-files.sha256)在展开的应用目录校验。首轮 r2 应用压缩包 SHA-256 为 `517cfe9a56a3aa6b493f063b5993b1efeeac5ef00ccf98ecfda3446d1921165c`，运行依赖包为 `71af283e7eb4467dda997097b5f448a1b7720cc3599b3c560a9fffc95a17735e`。重新构建时计时与归档时间会变化。
- Python 镜像清单 `python@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76`，执行脚本固定本机 ARM64 镜像 ID。Valkey 镜像由[部署脚本](../../deploy/trading/docker/deploy_valkey.sh)固定。两本地库提交和 libgomp 校验值见[依赖构建](../../deploy/trading/docker/arm_runtime.sh)。[原生检查](examples/d18/kiri/deps.json)实际加载 9 个关键包，Debian 13、ARM64、Python 3.12.16 通过，systemd 为 false。完整 D05 主机检查保留失败状态。
- [输入](../../deploy/trading/docker/synthetic_market.py)固定模拟交易日 2026-12-18。Small Cap 用 57 个交易日、16 个标的和缩小的测试参数。Attack Husky 用 6 个主池和 2 个深低开候选，17 个模型位共用[同一合成 LightGBM 模型](examples/d18/kiri/fixture.txt)。[比较器](../../deploy/trading/docker/strategy_drill.py)要求得分和权重绝对差不超过 `1e-10`，排序、模型哈希、日期与全部委托字段一致。5 轮均通过，留存末轮两侧决策完全相同。临界排序还可复查[首轮 12 选 5](debian13_docker.md)。
- 先用独立模拟时钟验证 09:25:00 跳过全部 5 笔且未提交，再用 09:24:57 的合成报价走正常批量委托。两钱包各从 100 万元起步。[账本核对](examples/d18/kiri/seed.json)显示 Husky 成交 5 笔、现金 517456.794329 元，Small Cap 成交 14 笔、现金 504929.3636 元。上述金额只属于演练。

每端 5 轮计时，单位毫秒，按最小值、中位数、最大值列出。竞价计时从已加载模型开始，包含合成快照构建。模拟成交列还包括拒绝超期委托的检查、批量提交、同步和成交核对。网络、真实数据准备与 QMT 往返未计入。

| 平台 | Small Cap 信号 | Husky 竞价计划 | Husky 至模拟成交 |
| --- | ---: | ---: | ---: |
| [Linux x86](examples/d18/kiri/x86.json) | 184.235 / 189.485 / 239.375 | 60.518 / 61.394 / 71.966 | 63.263 / 64.063 / 74.768 |
| [Mac ARM64](examples/d18/kiri/arm64.json) | 108.835 / 120.570 / 132.614 | 36.952 / 37.799 / 40.986 | 38.942 / 39.841 / 43.475 |

## 故障与复核

1. [双消费者](../../deploy/trading/docker/bridge_drill.py)用两组临时 ACL 和账户队列运行 SDK 请求协议。首轮消费者把字节当成字符串，解码失败。修正 UTF-8 解码，补充队列回收和过期，清理首轮两个孤立停止标记，复查临时用户与队列均为 0。[实测](examples/d18/kiri/bridge.json)拒绝交叉密码、跨队列写入、身份错配、账户覆盖、缺少权限、过期行情。注入 60 秒偏差后拦截，恢复时间后复测成功。两侧委托数均为 0。两模拟身份共享演练服务器，正式侧必须独立隔离。
2. Valkey 容器重启时长连接出现一次 BrokenPipeError，重连后读取持久化键成功。进程自行退出能重启。显式 docker kill 后需要人工 start。宿主机未发布服务端口。不要把该内部网络接到 Windows 终端。
3. [重启记录](examples/d18/kiri/restart.txt)中停止 sbw-executor 38 秒，摘要时龄达到 32 秒触发过期，重新启动后仅恢复时效。[告警](examples/d18/kiri/alerts.jsonl)共 5 条，重启监控后仍为 5 条。账本 SHA-256 前后一致，[重启后摘要](examples/d18/kiri/sim.json)仍为急停，无授权、未决单或未知单。
4. 在禁网 ARM64 临时容器内复验 clock_sync、trading_deployment、trading_watch、trading_account_execution、trading_kiri 五组测试，133 项通过，3 条第三方警告。排除依赖本地 valkey-server 的一个套接字测试，该项已在 Linux 执行。Mac 单独运行真实隔离 Valkey 的双队列演练。本机[复验命令](simulation_acceptance.md#复验与版本)也会重算归档模型决策和钱包。

## 进程中断与自动恢复

2026-12-24 晚复查，发现原执行端发生过一次自动重启。日志显示摘要替换后，Python 清理挂载目录中的临时子目录时报错，未确定底层文件系统原因。r3 基于校验通过的 r2，仅更新 [摘要发布器](../../src/monitor_summary.py)并重新计算文件清单。发布仍持有目录锁，改用同目录私有临时文件，刷新、同步后原子替换。注入同步或替换失败时保留上一份有效文件。在 Mac 挂载目录实测 2,000 次连续写入及回读，未残留临时文件。切换只读执行端后，原账本哈希、急停和 5 条本机通知均未变。旧观察端只读摘要，无需写入新格式。

本轮使用[启动脚本](../../deploy/trading/docker/recovery_drill.sh)和[模拟柜台](../../deploy/trading/docker/recovery_drill.py)。两容器均禁网，挂载本机发布目录，无开发机共享目录。启动命令返回后 SSH 会话结束。执行端延迟 12 秒开始，输入和参考模型已在 Mac。成交和时间均为合成数据。仅在单独的新目录内允许首次回放，恢复过程不调用新委托。

1. 柜台接收第 19 笔后保存独立回报，执行端在最后一笔应答到达前以退出码 75 立即退出。Kiri 按失败重启一次。重开 SQLite 后仍有 14 笔待核对，其中 1 笔状态未知，冻结 495070.6364 元。独立观察进程未重启，收到未知单告警。
2. 注入断线和回报延迟，验证新委托被拒。时钟偏差 60 秒触发校时保护，恢复后复查。逆序投递并重复投递成交及状态，另注入少 100 元的柜台现金，验证对账异常阻止新单。模拟 10 时重跑竞价检查，5 笔全部跳过。
3. 按独立回报核对持仓、总现金和已成交数量。未决归零，总现金 1022386.157929 元，未发生重复派单。以合成成交价估值，Husky 与 Small Cap 的单位净值分别为 0.999959 和 0.999929。写入一次性收盘记录，保持急停。观察端收到未知单恢复和三条急停告警，单次演练结束停更后出现预期的过期告警。两只临时容器已移除，结果保留在 Mac 的 `recovery-trial01`。
4. Linux 临时观察端另用 SSH 接收常驻执行端的公开摘要。暂停传输 17 秒后，摘要时龄 21 秒超过 15 秒阈值。恢复传输后仅恢复时效，重复调用未重发。[脱敏记录](examples/d18/kiri/recovery.json)保留两次实验的不同告警来源、版本、重启次数和收盘数据。

### 复跑中断场景

现有 Mac 目录 `acceptance-24` 已包含两个脚本。新机器需从仓库复制 `recovery_drill.sh` 和 `recovery_drill.py` 到该目录，先完成下方部署。运行标识使用新值，目录已存在时拒绝覆盖。先在 Mac 执行启动命令，退出 SSH 后再连接查看。通常约 30 秒出结果。

```bash
cd "$HOME/.local/share/sbw-drill"
bash acceptance-24/recovery_drill.sh trial02
```

```bash
set -eu
export PATH="$HOME/.kiri/bin:$PATH"
cd "$HOME/.local/share/sbw-drill"
for role in recover observe; do
    test "$(docker inspect -f '{{index .Config.Labels "sbw.recovery"}}' sbw-$role-trial02)" = trial02
done
test "$(docker inspect -f '{{.State.Status}} {{.State.ExitCode}} {{.RestartCount}}' sbw-recover-trial02)" = 'exited 0 1'
cat recovery-trial02/ledger/close.json
cat recovery-trial02/watch/alerts.jsonl
docker stop sbw-observe-trial02
docker rm sbw-observe-trial02 sbw-recover-trial02
```

缺少柜台回报、基准变化、重复成交或恢复中再次中断时保留目录排查，禁止清空重试。这里模拟了进程故障和时钟偏差，未强制关闭 Linux、重启 Mac 或改变系统时间。收盘记录由演练程序写入，正式定时器和归档流程仍待完整交易日验证。

## 整机重启验收

2026-12-24 晚（北京时间）完成[整机重启与登录后恢复](examples/d18/kiri/host-reboot.json)。Mac 启动时间和启动会话标识均已变化。登录前没有观察到 Kiri 进程或新摘要。登录后未执行任何手动启动命令，先通过 SSH 读取原始摘要，取得三个新心跳后才调用 Docker。未记录 FileVault 解锁的确切时间。

| 时间 | 现场证据 |
| --- | --- |
| 22:13:10 | 盘上最后一份重启前摘要。Linux 上一段观察结束时收到的最后一份为 22:12:50 |
| 22:13:32 | macOS 新的内核启动时间。此前为 12 月 22 日 13:00:48 |
| 22:13:50 | Linux 临时观察端重新启动，沿用上一次去重状态，立即记录过期。缓存时龄 60 秒，阈值 30 秒。采样有间断，不能用此数值推断告警延迟 |
| 22:14:10 | 首次 SSH 采样成功，桌面尚未登录，仍是重启前摘要 |
| 22:15:25 至 22:15:29 | 控制台从未登录变为部署用户登录。两个 Kiri 进程的启动时间分别为 22:15:29 和 22:15:32 |
| 22:15:33 | 三个常驻容器均在这一秒启动。事后核实全部健康，重启策略均为 unless-stopped，当前重启计数均为 0 |
| 22:15:34 | Mac 本地观察端重新开始检查，补报过期。该端在宿主机离线期间不能发出告警 |
| 22:15:40 至 22:16:00 | 首三次心跳间隔均为 10 秒。首份距上次落盘相隔 150 秒，距首次观察到登录约 11 秒。两端在 22:15:44 各记录一次时效恢复，未重复报告急停 |

重启后 SQLite 只读完整性检查通过，文件哈希与[初始账本](examples/d18/kiri/seed.json)一致。逐笔核对两套策略的 19 笔委托、成交、持仓和扣费后现金，未见新增订单或撤单。容器内再次核验绑定和基准，急停版本仍为 1，无授权、未知单或未决单。三次 SSH 采样以 Linux 请求前后时刻夹住 Mac 读数，时差区间均落在 ±200 毫秒内。此测量仅用于相对比较，未核验外部授时源。

重启后另用私有 Valkey 复测两套合成终端，断线重连和偏时恢复通过，均未派单。两套策略各跑五轮，与 x86 决策完全一致。另建禁网演练目录 `recovery-boot2213` 复跑进程中断，结果与[原演练](examples/d18/kiri/recovery.json)的 close 字段完全一致。已删除本轮两个临时容器，保留独立证据。常驻账本全程只读。

### 首次请求中止

首次正常重启请求因 Opera 退出失败中止，未强制退出。重启前 Valkey、执行端和观察端均健康。主机接电，FileVault 已开启。

| 时间 | 现场证据 |
| --- | --- |
| 21:55:48 | 通过 macOS 正常流程请求重启一次。系统接受请求，命令返回 0 |
| 21:56:34 | loginwindow 报告 Opera 退出失败，重启中断。后续正常退出 Opera 返回取消错误 `-128`，未强制退出或再次请求重启 |
| 21:55:59 至 22:05:59 | Linux 分两段采集 131 个样本，均为同一次启动。观察到 55 个不同的摘要时间，采样时龄最长 10 秒。账户保持急停，版本 1，无授权，未知单和未决单均为 0 |

首次请求中止后复核时启动会话标识未变，内核启动时间仍为 2026-12-22 13:00:48。模拟账本 SHA-256 仍为 `bea6ec342b661eedf71a646c47a74a40c1cfb29d92a893227da9caf1e4780931`。异机临时记录器仅收到两条实例急停和一条账户急停，没有观察到过期或恢复。

### 现场续验

1. 在 Linux 先启动异机观察并记录基线。Mac 现场保存工作、正常退出 Opera，确认阻止退出的问题已解除后从苹果菜单重新启动一次。记录人工解锁 FileVault 和登录时间。
2. 登录后暂不打开 Kiri 或运行 Docker 命令，避免主动唤醒干扰观察。先读取 `sysctl -n kern.boottime kern.bootsessionuuid`，确认启动时间晚于基线且启动会话已更换。记录原始 `public/sim.json` 是否自行更新，至少取得三次不同的新心跳，时间均晚于本次启动。没有新心跳时先记录等待时长和守护进程状态，再单独记录人工恢复动作。
3. 按下节检查四项服务的健康状态、启动时间、原账本哈希及急停，跳过 benchmark。对照异机告警与实际中断时长。超过 30 秒时效阈值应有过期和恢复记录，恢复时效不能解除急停。自动恢复与人工恢复分开判定，冷启动与合盖另测。

## 查看与恢复

在 Mac 上以部署用户检查。若进程异常，先检查最近日志、摘要时效和磁盘。仅对已确认属于演练且停止的容器执行 `docker start 容器名`，按 Valkey、执行、监控顺序恢复。健康检查不会自动解除急停。校验失败时保留现场，核对已发布文件和只读账本，禁止覆盖或从其他环境复制状态。

```bash
export PATH="$HOME/.kiri/bin:$PATH"
cd "$HOME/.local/share/sbw-drill"
docker inspect -f '{{.Name}} {{.State.Status}} {{.State.Health.Status}} {{.State.StartedAt}} {{.HostConfig.NetworkMode}}' sbw-valkey sbw-executor sbw-watch sbw-daily
cat public/sim.json
tail -5 watch/alerts.jsonl
shasum -a 256 ledger/sim/paper-main/portfolios.sqlite
(cd app-20261224-r3 && shasum -a 256 -c --quiet files.sha256)
bash app-20261224-r3/deploy/trading/docker/kiri.sh benchmark
```

## 从空目录搭建

仅用于新的隔离部署。在 Linux 仓库根目录用 uv 0.14.0、项目 Python 3.12 和已核对指向 Mac 的 SSH 别名。使用新目录，避免覆盖已有服务。

```bash
set -eu
out=$(mktemp -d)
bash deploy/trading/docker/arm_runtime.sh "$out/runtime"
bash deploy/trading/docker/pack_drill.sh "$out/app"
ssh -o StrictHostKeyChecking=yes mac 'umask 077; mkdir -p ~/.local/share; mkdir ~/.local/share/sbw-drill'
scp -o StrictHostKeyChecking=yes deploy/trading/docker/deploy_valkey.sh "$out"/runtime/runtime.* "$out"/app/{app.tar.gz,app.sha256,files.sha256} mac:.local/share/sbw-drill/
```

在 Mac 执行下列命令。应用及依赖成功校验后才能启动。每个常驻服务名唯一，已有容器时不要重复创建。

```bash
set -eu
umask 077
export PATH="$HOME/.kiri/bin:$PATH"
cd "$HOME/.local/share/sbw-drill"
shasum -a 256 -c runtime.sha256
shasum -a 256 -c app.sha256
mkdir runtime-20261224 app-20261224-r3
tar -xzf runtime.tar.gz -C runtime-20261224
tar -xzf app.tar.gz -C app-20261224-r3
mv files.sha256 app-20261224-r3/
(cd app-20261224-r3 && shasum -a 256 -c --quiet files.sha256)
docker pull --platform linux/arm64 python@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
bash deploy_valkey.sh
run=app-20261224-r3/deploy/trading/docker/kiri.sh
bash "$run" benchmark
bash "$run" bridge
bash "$run" seed
bash "$run" executor
for i in {1..30}; do test -s public/sim.json && break; sleep 1; done
test -s public/sim.json
bash "$run" watch
```

## 尚未放行

Mac 当前接电自动睡眠为 0，电池供电为 1 分钟，FileVault 已开启。只读检查确认用户级 dev.kiri.daemon 设置 RunAtLoad，异常退出时由 KeepAlive 拉起。未修改配置。此次恢复依赖桌面登录。合盖与唤醒、断电冷启、FileVault 解锁流程、外部授时及实际调度恢复仍待验证。不能假设无人到场时服务会恢复。还需在研发机实际离线时验证完整日内调度及盘后归档。当前容器无 systemd，原 systemd 定时器未部署。拟上线模型与参数的全链路延迟、正式限额和恢复审批见 [D18](simulation_acceptance.md#放行前决策)。
