# QMT 桥接身份与只读通道

[交易架构 v1](arch_01.md) · [配置样例](../../deploy/trading/instances.example.toml) · [桥接客户端](../../src/datahub/providers/qmt_bridge.py)

模拟任务沿用模拟桥接，正式侧在 v1 架构中暂缓 Valkey DB 并改用同机 SHM。以下设计与验证不授予正式接入权限。

## 端点与凭据

| 配置 | 模拟侧 | 正式侧 |
| --- | --- | --- |
| 运行主机 | Linux 控制机 | 192.168.0.200 上待验收的正式环境 |
| environment | sim | live |
| qmt_host | 192.168.0.100 | 192.168.0.200 |
| channel 示例 | sim-vk | live-vk |
| DataHub 连接地址示例 | 本机 127.0.0.1，6379，DB 5 | 正式执行主机本地 127.0.0.1，6380，DB 5 |
| Windows Bridge 连接方向 | 192.168.0.100 → Linux 的模拟 Valkey | 192.168.0.200 → 未来独立的正式 Valkey |

- 表中是通道隔离目标。若未来正式侧启用独立 Valkey，接入前须核验受控的本地通道与独立访问控制。
- 端口和 DB 是[清单样例](../../deploy/trading/instances.example.toml)的建议值。qmt_host 表示 QMT 终端。DataHub 固定连接部署主机本地的 Valkey，Windows 端使用对应服务器可达的局域网地址。Linux 和目标节点各运行独立实例，禁止跨环境连接及自动接管。
- 每套环境分别为 DataHub 客户端和 Windows Bridge 配置独立的 Valkey 用户及密码。按下表分配所需队列、回复键、事件和订阅权限，其他环境不得访问。连接密码仅由各自的私有配置提供。主机访问控制还需独立限制来源，禁止把同一个 Valkey 的不同 DB 当作环境隔离。
- [实例入口](../../src/trading/deployment.py)接收部署清单、实例名和本机独立提供的私有字典。私有字典必须显式给出 environment、account_alias、qmt_host、channel、valkey_port、valkey_db、account_id、username、password。前六项与实例绑定逐项比对，后三项不进入清单、预检输出或配置对象的常规打印。禁止记录原始字典。D08 从当前用户独占的 TOML 加载私有配置。
- channel 是部署标识。SDK 的队列按账户命名，私有 account_id 绑定真实的券商账户，公开 account_alias 只用于本地配置及目录。凭据、网络路由及终端身份标签须分别核实。

## 消息方向与身份检查

| 步骤 | 方向 | 约束 |
| --- | --- | --- |
| 请求 | DataHub → Valkey → Windows Bridge → QMT | SDK 向 `bigqmt:rpc:queue:{account_id}` 投递。只开放握手、部署查询、账户查询、执行行情和订阅维护。 |
| 应答 | QMT → Windows Bridge → Valkey → DataHub | 按请求读取 `bigqmt:rpc:resp:{account_id}:{request_id}` 或 `bigqmt:rpc:respq:{account_id}:{request_id}`。每次核验账户、方法、请求号和 bridge_identity。 |
| 行情推送 | Bridge → Valkey → 订阅者 | 订阅建立时核对 RPC 回包。推送按 `bigqmt:quote_push:{account_id}:{topic}` 路由，按标的及时间过滤。推送本身不含 RPC 身份标签，依赖独立 Valkey、发布权限和订阅绑定。 |
| 订单与持仓 | DataHub 只读查询，结果经原通道返回 | 资产、持仓、委托和成交在 SDK 转换账户字段前检查显式账户冲突。订单状态推送不能代替查询与对账。 |

首次 ping 必须返回匹配的账户、STOCK 账户类型和明确的 pong。正式只读侧还要求 allow_order_methods 与 sim_enabled 均为 false。sim_enabled 表示适配器内置撮合器，无法据此判断是否为券商模拟账户。身份缺失或漂移时使会话失效，后续调用不能复用该会话。

[DataHub 组装入口](../../src/datahub/bootstrap.py)仅挂载绑定的 XtQuant Provider。行情和交易查询共用同一个显式 Valkey 客户端。直接使用适配器的队列 RPC，保留完整回包供核验。禁用账户缓存兜底，不使用 SDK 全局客户端、FormulaServer、其他行情源或本地行情缓存。无论清单中的模式为何，D07 的委托和撤单均关闭。

指定股票的行情请求必须全部有新鲜结果，禁止缺票后扩大市场重读。全市场快照和增量推送逐条过滤，快照无有效行时报错，空推送不交给策略。首版接受 QMT 的整数毫秒 time，时效与当前执行引擎对齐，最多滞后 30 秒或超前 2 秒。竞价策略仍需执行自身时间窗检查。

## 桥接端配套改动

当前适配器源码的原始 ping 没有环境、主机和通道标签。仅客户端填写预期值无法核对另一端。[配套补丁](../../deploy/trading/bridge_identity.patch)面向 bigqmt-adapter 的 4bcf894 源码，尚未部署。它将 QMT 端 BIGQMT_CONFIG 中的 bridge_identity 传递给 RPC 服务，并在每个回复的顶层加入该字段。只从终端本地配置中提取三项，禁止从客户端请求复制。

模拟终端本地配置中的字段示例如下。正式终端使用 live、192.168.0.200 及独立的正式通道标识。

```json
{
  "bridge_identity": {
    "environment": "sim",
    "qmt_host": "192.168.0.100",
    "channel": "sim-vk"
  }
}
```

身份标签用于识别部署错配，不能独立证明网络对端 IP 或防止恶意伪造。旧版或未提供标签的回包会被新入口拒绝。切换前需在对应适配器版本合入或移植补丁、重新构建实际部署包，确认 Windows 中继完整保留回复字段，验证来源限制与独立凭据。当前没有改写相邻仓库、终端程序、认证设置或服务。

## 模拟复验

在本仓库根目录执行。第一条仅检查补丁兼容性，不会应用补丁。测试以内存传输替身运行已安装 SDK 的队列编解码，不连接 Valkey、QMT 或账户。

```bash
git -C ../bigqmt-adapter apply --check "$PWD/deploy/trading/bridge_identity.patch"
.venv/bin/python -m pytest -q tests/trading_bridge_test.py tests/trading_deployment_test.py
```

## D08 模拟委托扩展

[模拟实例入口](simulation_instance.md)默认以只读方式调用 `open_instance_bridge`。仅稳定模拟实例显式授权的委托阶段传入 order_stage。客户端核验账户、策略、阶段和方向，清理阶段不允许买卖。每次握手要求 allow_order_methods 为 true，且所有应答的顶层 sim_dispatch_v1 必须为 true。旧版只读补丁缺少该字段时，握手直接失败。

模拟写请求使用独立方法 `sim_order_stock`、`sim_cancel_order_stock_sysid`，携带 expected_bridge 和账户。服务端必须从本地配置取得 sim 和 192.168.0.100，核对完整身份、服务账户、请求账户和参数账户后才能转为原生方法。继续沿用原方法的服务端权限、去重、过期检查和审计。未安装补丁的桥接不识别这两个方法。回包缺失或超时时按结果未知处理，不自动重发。

此扩展只限制新入口，不会禁用旧客户端的原生 RPC。实际部署还需独立核对原生通道访问权限、部署包版本和调度互斥，禁止将模拟写权限配置到正式终端。
