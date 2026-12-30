# D16 · 只读交易监控、独立告警与停发

[交易架构 v1](arch_01.md) · [风控与停发](simulation_risk.md) · [摘要协议](../../src/monitor_summary.py) · [执行端](../../src/trading/operations.py) · [定时器模板](../../deploy/trading/monitoring/)

[Acer 自治节点](windows_autonomous.md)使用独立的只读监控区。Linux 已启用 SSH 心跳与增量回传。页面读取 `~/.local/share/sbw-node/acer.json` 与 `sync-progress.json`，可通过 `QUANT_NODE_MONITOR_DIR` 指定副本目录。心跳超过 60 秒显示失联，回传超过 180 秒单独标记过期。同步日期只表示已收到日包，审批、未决和停发须另行核对。

以下为通用账本监控接口，命令使用示例目录和别名。尚未配置外部通知。

## 数据路径

| 位置 | 本地职责 | 失联时的行为 |
| --- | --- | --- |
| 执行主机 | 从已登记账本采集摘要，另设受控停发命令 | 研发机关闭后仍能采集和处理停发。停发无需等待 Web 或观察端 |
| 独立观察主机 | 接收一份摘要，按本机时钟检查并调用通知程序 | 执行主机或传输中断后，副本超时即告警。观察主机要独立于执行端和研发机 |
| 研发机 Web | 只读另一份摘要，在顶部导航选择「交易监控」 | 本地失联不影响另两端。读不到有效文件时显示不可用，已有会话副本强制标记过期 |

从执行主机分别向两个接收端单向传输，不能经 Web 中转。传输层须认证对端、保护机密性并固定来源与接收参数，例如分别限制 SSH 密钥只能执行对应接收命令。接收器只校验内容与身份字段，不认证发送者。跨机通道与收件人留给部署阶段配置。观察端和 Web 不需要生产私钥、操作令牌、数据库、桥接或 Valkey 访问权限。

## 采集与接收

执行端将以下三项保存为 `~/.config/quant/summary-sim.toml`，文件属于运行用户且权限为 0600。要求已有 `<root>/sim/paper-main/portfolios.sqlite` 和同目录的 `bindings.json`。发布目录必须与账本根目录互不包含，均使用不经过软链接的绝对路径。

```toml
root = "/srv/quant-drill"
environment = "sim"
account_alias = "paper-main"
```

```bash
.venv/bin/python -m scripts.trading_monitor show --config "$HOME/.config/quant/summary-sim.toml"
.venv/bin/python -m scripts.trading_monitor publish --config "$HOME/.config/quant/summary-sim.toml" \
  --output "$HOME/.local/state/quant/outbox"
```

接收端在各自本地运行下列命令，标准输入为传输通道送来的一份原始 JSON，输入结束后关闭写端。

```bash
.venv/bin/python -m scripts.trading_receive --environment sim --account-alias paper-main \
  --output "$HOME/.local/state/quant/inbox"
```

每个目录按环境各保留一份 `sim.json` 或 `live.json`，单份上限 128 KiB。按账户别名核对，拒绝额外字段、未来采集时间、时间或修订号回退。重复接收相同副本不延长时效。写入使用目录锁与原子替换，文件权限 0600。已有副本损坏、切换别名或时钟错误时先独立核实来源、备份及校时，再恢复接收。不要手工改采集时间。

摘要取自同一账本快照，展示账户停发状态、风控版本、授权时窗、修订号、未决数、未知数和实例信息。未知数包括派发或撤单结果待确认以及尚未归属的回报。实例展示账户与实例两者中更严的状态，缺钱包的正式演练实例以空值表示数量。最近 20 条风控拒绝、控制与控制拒绝事件仅保留标识、时间、类型、已知实例及公开规则。不要把账号或密钥写进别名、版本、实例标识及原因。

Web 设置 `QUANT_MONITOR_DIR` 指向本地接收目录，按需设置 `QUANT_MONITOR_SIM_ALIAS=paper-main` 和 `QUANT_MONITOR_LIVE_ALIAS`。页面每 15 秒重新读取，按北京时间显示。超过 120 秒或采集时间异常显示过期，缺失数量显示横线。会话缓存按来源、环境、别名隔离。摘要新鲜只说明账本采集与传输近期成功，不能推断 QMT 在线、行情新鲜、完成对账或已有交易授权。

### 运行中增删模拟来源

交易监控每 15 秒重新读取当前用户的 `~/.config/quant/monitor-web.env`。文件中的 `QUANT_MONITOR_DIR` 须与进程中的监控目录相同，此时使用文件内的 `QUANT_MONITOR_SIM_SOURCES` 覆盖启动时的模拟来源清单。删除清单项会移除该目录与别名的模拟缓存，其他模拟来源、实盘副本和 Acer 心跳保持独立。更新清单无需重启 Streamlit。

每项配置单独一行，可带 `export`。使用绝对目录和字面值，来源数组用单引号包住 JSON。只读取当前用户所有、组及其他人不可写的普通文件和父目录，文件建议权限 `0600`。页面不执行配置脚本。目录不同、文件不安全或含插值时沿用进程配置。匹配目录的来源 JSON 损坏时显示未配置，避免显示过期来源。保留其他模拟来源时直接从数组中删去退役项，清空清单时显式写 `[]`。

## 独立告警

```bash
.venv/bin/python -m scripts.trading_watch --environment sim --account-alias paper-main \
  --summary "$HOME/.local/state/quant/inbox/sim.json" \
  --state "$HOME/.local/state/quant/watch/sim.json" --max-age-seconds 120 \
  --notifier "$HOME/.local/bin/quant-alert" --timeout-seconds 10
```

通知程序由观察端提供，必须是绝对路径的可执行文件。每次从标准输入读取单条脱敏 JSON，按 `action` 区分 alert 和 recovery，通过 `code`、`severity`、`environment`、`account_alias` 与 `detail` 定位。返回 0 表示已接收。观察端不经过 shell，不转发通知程序输出。独立保存告警状态和锁，避免并发重复发送。投递失败或超时返回非零，后续运行重试，通知端也应允许重复投递。

- 监测缺失、损坏、身份不符、未来时间、过期、账户或实例暂停与急停、未知单。摘要不可用时不发风险恢复，停发实例消失也不作为解除证据。
- 风控拒绝与控制失败是一次性事件，不发恢复。两次采集之间若事件超过窗口，可能漏掉较早记录，完整审计以执行端账本为准。
- 观察端自身宕机、通知程序持续失败或状态文件达到 256 KiB 上限需要独立巡检。应检查服务退出码、磁盘和通知链路，保留状态再处置。不要直接删除状态消除告警。

## 受控管理

在执行端单独创建私有的 `control-sim.toml`，含与采集配置相同的三项和下列操作人表。每人独立生成 `secrets.token_hex(32)`，保存其 64 个小写十六进制字符组成的令牌，配置只存对该 ASCII 文本计算的 SHA-256 小写十六进制摘要。占位符需替换。

```toml
[operators.duty]
role = "stop"
token_sha256 = "<令牌摘要>"
```

通过受限本地入口运行 `.venv/bin/python -m scripts.trading_monitor control --config "$HOME/.config/quant/control-sim.toml"`。固定解释器、程序版本、工作目录和配置路径，仅允许操作人写标准输入。不得暴露任意 shell、命令行参数、配置写权限、账本或旧管理命令。远程调用需另设独立认证的受限通道，禁止从 Web 调用。令牌不进命令行、日志或原因。

每次输入一份不超过 4096 字节的 JSON 并关闭输入。下表为请求字段。

| 字段 | 要求 |
| --- | --- |
| environment、account_alias、operator、token | 与目标主机和操作人绑定，令牌为原始文本 |
| request_id、issued_at | 新的 UUID 十六进制串（32 位小写），带时区的当前 ISO 8601 时间。拒绝未来、超过 120 秒或重复已接受的请求 |
| action、instance | normal、sell_only、paused 或 emergency_stop。省略 instance 作用于账户，指定时只改对应实例 |
| revision、reason | 除急停外需当前修订号。原因必填，最长 200 字符 |

`stop` 只允许维持或收紧限制。恢复 normal 或放宽限制需 `manage`，且不得有未决委托、待归属回报或在途人工单。账户和实例分别恢复。成功退出 0，返回新修订号。业务拒绝退出 2。有效主机上接受和拒绝都记入 `risk_events`，状态与成功审计同事务提交，未认证请求只记录拒绝规则和修订号。配置、登记或存储不可用时退出 1，可能无法落审计，立即核实主机日志与账本，禁止推断操作生效。

急停只阻断后续受风控约束的新预留，无法撤回已经预留或到达柜台的委托。该接口不能下单、撤单、清仓、划拨、安装授权或发布程序。先核对在途与人工订单，再按最新修订号恢复。D14 仍仅允许模拟环境进入授权流程。

## 定时与复验

执行端使用 `quant-summary@sim.timer`，观察端使用 `quant-watch@sim.timer`，各配同名 service。用户级模板要求程序与虚拟环境位于 `~/.local/share/quant/monitor`，观察端另备 `~/.config/quant/watch-sim.env`，写入 `ACCOUNT_ALIAS=paper-main`。模板在用户管理器启动后 15 秒触发，随后每次结束约 30 秒再运行。持续运行须验证无人登录时的用户管理器、校时、单向传输和独立通知。模板只负责本地采集和检查。

```bash
.venv/bin/python -m pytest -q tests/trading_{operations,watch,monitor_ui}_test.py
```

离线测试使用临时账本、假通知程序和 Streamlit AppTest。实机验收还需关闭研发机、从独立入口急停、核验审计与拒单，再中断摘要传输并确认观察端收到过期通知。恢复传输后核对停发仍在，最后按权限解除。实际浏览器刷新、跨机故障和真实通知送达仍待部署验证。
