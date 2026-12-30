# 正式环境配置试跑与 2027-01-04 上线准备

截至 2026-12-30，已按授权启用双机独立缓存、正式账户按需只读和 Attack Husky milestone-1 事后逐笔影子计划。Small Cap、milestone-2、真实下单、撤单、自动交易日程和正式资金分配均未开启。2027-01-04 是上线检查目标，日期到达不变更权限。

## 正式只读与 M1 影子开关

在 Linux 控制机使用 [sbw-live](../../deploy/trading/live/control.py)。表中每条命令独立运行。开关只控制今后按需运行的范围，不会启动定时任务。身份核验固定必经，影子复算依赖本次快照。

| 操作 | 命令 |
| --- | --- |
| 查看开关，不访问 QMT | `sbw-live status` |
| 两端独立缓存和观察源自检，不访问 QMT | `sbw-live check` |
| 仅允许真实只读 | `sbw-live enable --only snapshot` |
| 允许只读和 M1 复算，当前选择 | `sbw-live enable --only snapshot husky` |
| 核验一次身份、资产、持仓、委托和成交 | `sbw-live snapshot` |
| 当日 09:26 后，基于归档生成不可执行的逐笔计划 | `sbw-live shadow --date 2026-12-30`，日期替换为上海当天 |
| 关闭后续正式试跑，保留报告和独立缓存 | `sbw-live off` |

[12 月 30 日脱敏记录](examples/readonly-20261230.json)保留验收时的代码指纹。10:31:04 主机为 Mac，10:32:29 再次只读核对。两次账户绑定一致，远程委托和内置撮合均关闭，持仓各 8 行，当日委托、成交均 0 行。终端校验资产数值和可卖量，全部现有持仓按未分配保护，不建立可卖策略仓位。当日任何委托或成交涉及的证券也按保护处理。多个查询不是柜台原子快照，未完成归属和资金对账。

原模拟定时任务于 09:25:24 结束采集，两批 52,485 条记录中有效数为 0，09:25:28 以状态 5 结束。未补单。独立归档有 103,290 条记录，盘前 17 个模型校验通过。[影子试算](../../deploy/trading/live/shadow.py)使用同日盘前快照、上一交易日信号及归档，复用[独立回放沙盒](../../src/utils/auction_replay.py)与 M1 整手计划函数。按虚构 100 万元空仓、半仓上限测算，5 笔买入限价合计 492,068 元，估计含费 492,110.02 元。与隔离回放逐笔证券、数量和限价一致，持仓同股冲突 0，卖单 0。全部标记不可执行。该结果仅用于事后核对，不能证明实时竞价达标或可用预算获批。

Linux 的 `~/.local/share/sbw-live/` 为私有目录。一次成功运行生成一个 0600 的 `snapshot-*.json` 或 `shadow-*.json`，命令打印实际路径。逐笔记录包括影子编号、排名、证券、方向、股数、限价、费用、保护及阻断原因。真实账号、余额和持仓明细留在 Windows。失败时不得使用历史回包作为本次结果。

12 月 30 日回归通过 1,011 项测试和 14 个子测试，另有 5 条第三方弃用警告。范围为[模拟验收回归](simulation_acceptance.md)加上合成试跑、只读联调的离线替身和竞价回放。新增 [35 项测试](../../tests/trading_live_readonly_test.py)使用临时状态与模拟账户验证异常回包、账户错配、主机交接和关闭开关。Windows 重新安装脚本通过语法核验，未在已安装的机器重复注册。

## 双机缓存与正式终端

1. Linux 和 Mac 各执行一次 [install_cache.py](../../deploy/trading/live/install_cache.py)，各自保留 Kiri 的 sbw-live-valkey。端口 6380、DB 5 仅在禁网容器内可达。各端独立生成凭据，禁用默认用户、持久化和宿主端口。只读中继使用专用键前缀、60 秒过期、首次写入和取后删除。两端均已验证健康、回读、重复写入拒绝、一次性取走及跨前缀拒绝。
2. 在 Linux 项目根运行 `bash deploy/trading/live/install_control.sh`，入口绑定该工作区和虚拟环境。只读前后用 [sbw-env](kiri_standby.md) 同一交接锁验证唯一健康主机、容器身份及 Windows 观察源。Mac 已离线时只接受事先交接给本机的有效记录。日程停机、两端同开、观察异常、主机变化和过期响应都阻断本次试跑。切换后下一次请求使用新主机，不复制旧响应或凭据。当前实测 Mac 主、Linux 备，交易时段没有切换主机。两端缓存均常驻。异机观察核实的是演练服务，尚未覆盖正式只读任务故障。
3. 正式机 192.168.0.200 已部署 [terminal_read.py](../../deploy/trading/live/terminal_read.py) 和无触发器的 SBW-Live-ReadOnly 任务，当前登录用户普通权限运行。首次重建可在确认授权账户后用同目录 [install_terminal.ps1](../../deploy/trading/live/install_terminal.ps1)，已有目录或任务时拒绝覆盖。脚本哈希固定，入口先检查任务动作、路径、权限和触发器。终端绑定本地账户，校验本机 IP、STOCK、每个回包的账户和请求身份。固定方法只有 ping 和四类查询。身份漂移、权限变化、错误回包直接失败。
4. [只读中继](../../deploy/trading/live/readonly.py)从 Linux 控制机经严格主机校验的 SSH 发起。活动主机 Valkey 只中转本次核对请求和脱敏响应。正式机在登录会话内用本机共享内存读取 QMT。没有更改旧桥接的 192.168.2.100 端口 6379、DB 5，也没有经过它读取账户。此链路依赖 Linux 控制机和已登录的正式终端。未部署 Windows 直连正式 Valkey 的通用交易桥接。

## 合成试跑选择项目

本机桌面或应用菜单有「正式环境试跑 · Mac」和「正式环境试跑 · 本机」。打开后勾选项目，确认即运行一次。通过后保存选择，取消对话框保持原设置，全部取消勾选并确认会关闭该机试跑。与[原 Kiri 四项服务控制器](kiri_standby.md)分开，操作不切换主机，不停原模拟任务。即便两端同时试跑，也没有真实账户连接。

| 开关 | 内容 | 限制 |
| --- | --- | --- |
| identity | 桥接身份、STOCK 账户绑定、禁止远程委托及禁用内置撮合 | 桌面仅用内存响应与适配器协议校验 |
| snapshot | 账户资产字段、持仓与当日委托结构 | 必选 identity。只报告校验结果和行数 |
| small | Small Cap V5 Blend50 影子计划 | 在隔离样本上复算信号、权重与整手数量 |
| husky | Attack Husky milestone-1 影子计划 | 合成模型、竞价排序与限价计划。未接入 milestone-2 |

[配置上限](../../deploy/trading/live-trial.toml)由发布包固定。每台主机通过自己的 selection.json 保存选项。命令行默认操作 Mac，附加 --local 只操作本机。run --only 只能缩小已保存范围，save 显式更改范围。示例命令相互独立。

```bash
sbw-trial status
sbw-trial choose
sbw-trial run --only small
sbw-trial save --only identity snapshot small husky
sbw-trial --local run --json
sbw-trial off
```

## 早期合成试跑记录

[12 月 30 日试跑记录与校验值](examples/trial-20261230.json)包含两端脱敏结果。当时两台主机均选中四项。样本为 2026-12-18 的固定输入，每个实例使用虚构的 100 万元预算和空仓。程序只生成计划，不启动交易引擎或写入正式钱包。Small Cap 得到 14 笔，计划金额 495000 元，Husky M1 得到 5 笔，计划金额 495383 元。两端逐证券代码、股数和价格核对通过。数字不代表真实成交、正式资金建议或 1 月 4 日交易信号。

Mac 单选 small、本机单选 husky、两端全关、缺少身份时拒绝快照均已验证。最新两端合成选择均已改为 identity、snapshot、husky。原监控发现 Windows 选错源网卡，已[修复并恢复异机观察](independent_drill.md#双机观察与切换)。本轮回归 974 项和 14 个子测试通过。原 D18 历史 SHA256SUMS 在当前工作区有 26 项差异，包括后续策略标识变化和本轮修改，保留其原始清单。当前试跑证据独立留存。

## 上线前待验收

- D19 继续核对人工资产、持仓和委托归属。原生 [D07 正式通道](bridge_binding.md)仍需单独隔离和回包身份验收。现有共享内存只读结果不能替代通用交易桥接验收。
- D20 需在真实竞价窗口验证采集、延迟、过期拒绝与零派送，连续核对策略偏差。先完成 D06、D18 剩余实机与研发机离线验收。
- 复核 M1 的 12 月 31 日标签、2027 年模型发布、开仓截止日和交易日历。旧合成日程仅登记至 12 月 31 日，之后缺少健康主机证明会阻断试跑。正式预算、账户和实例限额、最低现金、观察期、告警和恢复责任人仍待确认。

## D07 独立通道的后续核验

仅使用带完整依赖的受控检出和 [D07](bridge_binding.md) 私有配置。私有 TOML 属于执行用户，权限 0600，不能是链接。正式目标为运行环境本地回环端口 6380。需要单独核验通道的实际物理隔离。桌面和禁网容器没有这条连接。

```bash
.venv/bin/python -m scripts.trading_trial --only identity --private "$HOME/.config/quant/live.toml" --confirm-readonly production-main
```

若获准核对资产、持仓和委托结构，可将 --only identity 改为 --only identity snapshot。没有样本回退。真实只读与合成策略禁止同次执行，身份、权限或私有文件不合要求立即失败。脚本没有买卖和撤单参数。

## 合成试跑部署与回退

- [打包脚本](../../deploy/trading/docker/pack_trial.sh)在仓库根目录用 Bash 运行，提供全新绝对输出目录。复用已验收的 Kiri 运行库和同一版依赖锁，按源文件白名单打包。将 trial.tar.gz 和 trial.sha256 通过严格主机校验传到各端的 ~/.local/share/sbw-trial 新目录，按发布侧哈希校验，解包后将 ~/.local/bin/sbw-trial 链接到该目录的 control.py。Linux 再执行 bash deploy/trading/docker/install_trial.sh 安装桌面入口。
- [控制器](../../deploy/trading/docker/trial_control.py)在本机校验清单并启动独立、禁网、只读根的临时容器。只有合成发布包与运行库只读挂载。选择、锁和最后一次成功报告由宿主保存在试跑目录，last.json 不代表当前启用状态。禁用后会保留上次记录。
- 如需回退，先分别执行 sbw-trial off 和 sbw-trial --local off。保留历史结果，使用已校验的上一版程序与配套校验清单恢复。试跑目录与 sbw-drill 隔离。
