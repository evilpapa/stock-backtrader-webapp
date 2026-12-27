# Kiri 本机备用与一键启停

2026-12-26 在 Linux AMD64 的 Kiri 0.3.0 部署。主机仍为 Mac `192.168.2.200`。本机四个容器均已建立，四项均已停止待机。Mac 四个服务健康。两端均为 [D06 与 D18 合成演练](kiri_drill.md)，只使用 PaperBroker。当前没有可交接的实盘运行栈。

## 带走 Mac 前

在本机桌面或应用菜单搜索「策略演练」。操作窗口会保留结果。只有一台 Linux 控制机。命令行入口为 `~/.local/bin/sbw-env`，与桌面按钮使用同一份程序。

| 操作 | 命令 | 效果 |
| --- | --- | --- |
| 查看状态 | `sbw-env status` | 检查两端四个容器的身份与健康状态。created 和 exited 表示未运行 |
| 本机接管 | `sbw-env local` | 验证本机基础服务，停 Mac，核验并接收归档，最后启动本机日程 |
| 切回 Mac | `sbw-env mac` | Mac 已回到原网络且 Kiri 可用时反向交接。也可在两端均停后选择 Mac 启动 |
| 全部停止 | `sbw-env stop` | 先停本机，再停 Mac，各端均先停日程。保留目录和容器。Mac 不可达时会明确报告远端未确认 |

1. **先交接，再带走。** Linux、Mac 和 Windows 观察机同时在线，确认已完成最近一个登记日的归档。登记日按北京时间 07:25 前或 16:45 起切换。非登记日可提前交接。点击本机接管，等窗口确认四个服务均健康，再用查看状态确认 Mac 待机、本机运行正常、Windows 观察源为 local 且没有活动告警。切换需要等待容器健康检查。
2. 本机接管成功后需保持本机供电、联网管理可用和 Kiri 运行。日程本身禁网。Mac 无网络时，Windows 观察机仍需在线，只有本次已交接的同一本机日程容器可以凭本机交接记录重新启动。SSH 身份或认证失败、没有交接记录、记录失配时拒绝启动。远端离线期间状态和全部停止均无法确认 Mac。恢复连接后重新检查。
3. 回来后在同样的交接窗口点击切回 Mac。没有自动抢占。禁止绕开控制器单独启动另一端，尤其不要手动恢复已停的 Mac 容器。交接记录只约束此控制器，无法防止管理员在离线设备上手动启动服务。
4. 需要停机时可随时点击全部停止。进行中的控制操作会先结束。若在阶段中断时留下启动标记，禁止补跑或手删标记。保存现场，检查双方 `daily-v1/state` 的阶段文件与账本。部分失败时查看状态，查清原因后再选目标主机。新日程启动失败会尝试停掉目标，不自动回切。

**范围**仅含 sbw-daily、sbw-watch、sbw-executor、sbw-valkey。按钮不撤单、不解急停、不操作 QMT、不修改 Linux 原有模拟定时器、Mac 发布任务或 Windows 观察任务。[Windows 告警](independent_drill.md#双机观察与切换)跟随目标主机。全部停止不会关闭告警。启动前要求观察机可访问目标发布端，完成后要求 Windows 回执确认来源、双心跳及健康状态。异机告警仅写入 Windows 本地文件。仍须另行验收正式交易的互斥、对账、告警和风控。

## 日程与数据

- 登记日为 2026-12-25、28、29、30、31。超过最后一天按原设计过期，控制器也拒绝启动新日程。每天使用同一合成样本及独立钱包。
- [控制器](../../deploy/trading/docker/sbw_env.py)固定本机 Kiri socket 和 Mac SSH 主机地址。检查镜像、标签、启动命令、挂载、网络、只读根、端口与重启策略，按容器 ID 启停。敏感操作使用本机文件锁。目标基础服务可预热，两端日程禁止同时开启。
- [历史同步](../../deploy/trading/docker/standby_history.py)仅传输每个完整模拟日的 17 对阶段记录和 backup.sqlite。核对程序清单、模型基准、日期、急停、零未决、备份哈希、SQLite 完整性与 5 加 14 笔合成成交。只接受连续归档，逐日校验后原子落盘，拒绝覆盖冲突或部分归档。原始活动库、密钥、口令、Valkey 数据和实时持仓均不跨机复制。
- 首次安装和 Mac 值守时可执行 `sbw-env prepare`，要求 Mac 健康、本机日程未运行。会停本机基础服务，同步已完成日程并保持待机，不授予离线接管权。

## 全新本机部署

现有机器无需重装。以下命令用于同一版本的全新 Linux x86_64 用户目录，需要已校验身份的 SSH 别名 mac、Kiri socket、KDE Konsole、desktop-file-utils、Python 3.12 以上、uv、shasum 和两个相邻依赖仓库。Mac 使用既有 r3、r2 与 daily-v1 版本。按[观察机部署说明](independent_drill.md#双机观察与切换)配置三端证书和服务，确认 Linux 可通过 SSH 别名 dell-pc 管理观察任务。[发布脚本](../../deploy/trading/docker/stage_standby.sh)只取固定哈希清单列出的脱敏文件。本机覆盖架构检查和容器启动脚本，本机 watch 与执行端共用 r3。版本变更需复验清单。

```bash
set -euo pipefail
umask 077
base="$HOME/.local/share/sbw-drill"
dir=deploy/trading/docker
mkdir "$base"
export DOCKER_HOST=unix:///run/kiri/docker.sock
unset DOCKER_CONTEXT
docker pull python@sha256:df5f432ededef71dda688441d1e57f631b2427541ac6cce5cf65da41745d3f76
docker pull valkey/valkey@sha256:082126f460d612af52b7266ca1b20e870a2f03487c680fabd1d6c053f6d2d6b1
bash "$dir/arm_runtime.sh" "$base/runtime-20261224" amd64
(cd "$base/runtime-20261224" && sha256sum -c runtime.sha256 && tar -xzf runtime.tar.gz)
bash "$dir/stage_standby.sh"
bash "$dir/deploy_valkey.sh"
launch="$base/app-20261224-r3/deploy/trading/docker/kiri.sh"
bash "$launch" bridge
bash "$launch" seed
bash "$dir/daily_drill.sh" smoke
bash "$launch" executor
for i in {1..30}; do
    if [[ -s "$base/public/sim.json" ]]; then break; fi
    sleep 1
done
bash "$launch" watch
bash "$dir/daily_drill.sh" standby
bash "$dir/install_control.sh"
"$HOME/.local/bin/sbw-env" prepare
"$HOME/.local/bin/sbw-env" status
```

## 本轮实测

2026-12-26 本机 Debian 13 AMD64 隔离回放通过全部 17 个阶段，Husky 5 笔、Small Cap 14 笔，未决 0，净值分别为 0.999959 和 0.999929。两条内部模拟桥接队列的委托数均为 0。12 月 25 日 Mac 归档备份校验为 `025fc814c39fd5e774359beeb1df6e125871344e3ed4039a229755c3c8c86a75`。两次同步一致。

三个基础服务启动、停止、再启动均实测健康，停后保留数据。执行端、监控端在 Kiri 停止超时后退出码为 137，复启后只读账本 SHA-256 仍为 `60705a07a6166cd75264132e14cd119139a65d22eddec63c32463f8d913b1d5d`。独立临时容器使用常驻日程相同的镜像、命令与归档副本，连续两个心跳为 waiting，未生成周末交易。桌面文件通过格式校验，命令行验证了状态、备份准备和重复选择在运行的 Mac。失联与冲突另有[模拟对端测试](../../tests/trading_standby_test.py)。

## 真实双向切换

2026-12-26 晚通过与桌面共用的 sbw-env 命令完成实机双向交接，未点击桌面图标。Windows [事件与采样记录](examples/d18/kiri/handover.json)使用北京时间。两端基础服务在预热期可以重叠。42 次采样中没有同时运行的两个日程，采样为顺序读取，控制器另外在启用目标日程前后确认原机已停。

| 时间 | 结果 |
| --- | --- |
| 21:55:50 | Mac 四个容器停稳，Windows 确认观察源为 local。本机日程在周末等待 |
| 21:56:19 | 主动暂停本机只读发布端，日程和账本服务保持健康 |
| 21:56:50 | Windows 只新增 local 的 link_stale |
| 21:56:55 | 恢复发布，Windows 记录对应恢复 |
| 21:58:01 | Windows 确认观察源回到 mac，Mac 四项恢复健康，本机四项全部停止，离线交接记录已撤销 |

两台机器各自账本与演练前一致，归档备份仍相同。未创建周末交易日目录，未调用 QMT。本机日程、监控和执行容器在停止超时后均以 137 退出，Valkey 正常退出。优雅退出、本机整机重启和完整交易日仍待验证。
