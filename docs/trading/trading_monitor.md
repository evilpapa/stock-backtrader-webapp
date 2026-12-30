# 交易监控与告警

## Acer 节点

[节点手册](windows_autonomous.md#状态与复核)说明状态含义。Linux 通过 SSH 拉取脱敏副本，Web 默认读取 `~/.local/share/sbw-node/`，可用 `QUANT_NODE_MONITOR_DIR` 改目录。

| 文件 | 采集与判读 |
| --- | --- |
| `acer.json` | Acer 每 10 秒发布心跳，Linux 的 `sbw-node-status.timer` 每 25 秒采集。拒绝时间倒退，超过 60 秒显示失联 |
| `node_sync.sqlite`、`sync-progress.json` | `sbw-node-sync.timer` 每 75 秒拉取事件和日终统计。进度超过 180 秒单独标记过期，日期表示已收到的日包 |

[同步器](../../deploy/trading/windows/node_sync.py)校验主机、包名、大小、SHA-256 和连续序号。已验同包跳过，冲突或回退停止推进。Acer 每 30 秒写观察结果。两端告警与恢复记录仅落在各自的 `watch/status.json` 和 `watch/events.jsonl`，Linux 离线时查 Acer 本地记录。

## 账本摘要

[执行端](../../src/trading/operations.py)从已登记账本取一致快照，经各自认证的单向通道分别送至 Web 和独立观察端。接收器检查内容和身份字段，传输层负责认证发送者。接收端只需[脱敏摘要](../../src/monitor_summary.py)。

摘要含停发状态、授权版本与时窗、修订号、未决和未知数量、各实例状态及最近 20 条风控或控制事件。未知数包括派发或撤单待确认及未归属回报。标识字段须排除账号、密钥等私有信息。

### 采集与接收

执行端用 `~/.config/quant/summary-sim.toml` 指定[账户根目录](simulation_instance.md#配置和目录)。发布与账本目录须为互不嵌套的绝对路径，拒绝软链接。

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

按环境保存 `sim.json` 或 `live.json`，单份上限 128 KiB，权限 0600。接收端比对别名，拒绝额外字段、未来时间、时间或修订号回退。重复副本不延长时效。副本损坏时先核实来源、备份与时钟。

### Web 来源

[交易监控页](../../src/frames/trading_monitor.py)每 15 秒重读 `QUANT_MONITOR_DIR` 下的摘要和 `~/.config/quant/monitor-web.env`。按需设置 `QUANT_MONITOR_SIM_ALIAS` 与 `QUANT_MONITOR_LIVE_ALIAS`。摘要超 120 秒、时间异常或只能读取会话缓存时显示过期，缺失数量显示横线。时效反映采集和传输时间，QMT 连接与对账另查执行端。

文件内 `QUANT_MONITOR_DIR` 与进程目录一致时，`QUANT_MONITOR_SIM_SOURCES` 覆盖启动清单。每行一个字面值，来源用单引号包住 JSON 数组，目录用绝对路径。删除项同步移除对应缓存，`[]` 清空模拟来源。文件及父目录须归当前用户且组和其他人不可写。目录不符、权限异常或含插值时沿用进程配置，匹配目录但 JSON 损坏时显示未配置。

## 独立告警

[定时器模板](../../deploy/trading/monitoring/)在执行端使用 `quant-summary@sim.timer`，观察端使用 `quant-watch@sim.timer`。程序和虚拟环境位于 `~/.local/share/quant/monitor`，观察端的 `~/.config/quant/watch-sim.env` 设置 `ACCOUNT_ALIAS=paper-main`。用户管理器启动 15 秒后首次触发，每轮结束约 30 秒后再运行。

```bash
.venv/bin/python -m scripts.trading_watch --environment sim --account-alias paper-main \
  --summary "$HOME/.local/state/quant/inbox/sim.json" \
  --state "$HOME/.local/state/quant/watch/sim.json" --max-age-seconds 120 \
  --notifier "$HOME/.local/bin/quant-alert" --timeout-seconds 10
```

- 通知程序使用可执行文件绝对路径，每次从标准输入接收一条脱敏 JSON，以 `action` 区分 `alert` 和 `recovery`。退出 0 表示接收，失败或超时后续重试，接收方须允许重复投递。
- 监测文件缺失、损坏、身份或时间异常、暂停、急停及未知单。摘要不可用或停发实例消失时不能判定恢复。风控拒绝和控制失败仅提示一次，完整记录查账本。
- 独立检查观察端退出码、通知链路和状态文件（上限 256 KiB）。保留状态与锁，避免重复发送。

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
| action、instance | 取值和作用范围见[运行控制](simulation_risk.md#运行控制) |
| revision、reason | 修订号沿用账本控制规则。原因必填，最长 200 字符 |

`stop` 只允许维持或收紧限制。恢复 normal 或放宽限制需 `manage`，且不得有未决委托、待归属回报或在途人工单。成功退出 0，返回新修订号。业务拒绝退出 2。有效主机上接受和拒绝都记入 `risk_events`，状态与成功审计同事务提交，未认证请求只记录拒绝规则和修订号。配置、登记或存储不可用时退出 1，可能无法落审计，立即核实主机日志与账本，禁止推断操作生效。
