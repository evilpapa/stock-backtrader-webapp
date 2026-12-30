# 模拟 QMT 桥接

## 端点与凭据

[实例入口](simulation_instance.md)从仓库外的 `~/.config/quant/sim.toml` 加载私有参数。本文各模拟工具的私有 TOML 均使用当前用户独占的普通文件（建议 0600），拒绝软链接。下例使用虚构账户和凭据。

```toml
environment = "sim"
account_alias = "paper-main"
qmt_host = "192.168.0.100"
channel = "sim-vk"
valkey_port = 6379
valkey_db = 5
account_id = "fake-sim"
username = "mock-user"
password = "dummy-credential"
```

前六项必须与[部署清单](../../deploy/trading/instances.example.toml)一致。`qmt_host` 指向终端，DataHub 连接本机 `127.0.0.1` 的 Valkey，Windows Bridge 连接 Linux 的局域网地址。`channel` 标识部署，`account_alias` 标识本地目录，队列按私有 `account_id` 路由。后三项禁止进入清单或日志。

客户端和 Bridge 分配独立用户，按下表限制键、订阅、发布权限及网络来源。跨环境使用独立服务，仅分 DB 无法隔离访问。清单的 `live` 字段用于离线校验，正式节点路径见[交易架构](arch_01.md)。

## 身份与行情

[桥接客户端](../../src/datahub/providers/qmt_bridge.py)与[适配器补丁](../../deploy/trading/bridge_identity.patch)约定每个应答携带终端本地 `BIGQMT_CONFIG.bridge_identity`，包含 `environment`、`qmt_host` 和 `channel`。部署前核实适配器版本与中继能原样返回这些字段。

| 方向 | Valkey 键 | 核验 |
| --- | --- | --- |
| 请求 | `bigqmt:rpc:queue:{account_id}` | 首次 ping 核对账户、STOCK 类型和 pong。`sim_enabled` 仅表示内置撮合器 |
| 应答 | `bigqmt:rpc:resp:{account_id}:{request_id}` 或同结构的 `respq` | 检查账户、方法、请求号及身份标签。身份缺失或漂移使会话失效 |
| 行情 | `bigqmt:quote_push:{account_id}:{topic}` | 推送无 RPC 身份标签，依赖订阅绑定和发布权限。逐条过滤标的及时效，丢弃空推送 |

[DataHub](../../src/datahub/bootstrap.py)的绑定通道共用显式 Valkey 客户端，禁用其他行情源与账户缓存兜底。指定标的须全部返回新鲜报价，缺票禁止扩大市场重查。`time` 为整数毫秒，最多滞后 30 秒或超前 2 秒。竞价另查[交易所时间窗](open_auction_execution.md)。

## 模拟委托

`open_instance_bridge` 默认只读。指定 `order_stage` 后核验账户、策略、阶段和方向，要求握手 `allow_order_methods=true`，每个应答顶层 `sim_dispatch_v1=true`。

写入使用 `sim_order_stock` 和 `sim_cancel_order_stock_sysid`。服务端核对 `expected_bridge` 与本地模拟终端身份，并比对服务、请求和参数中的账户，再转交原生方法执行权限、去重、过期与审计检查。原生 RPC 仍需独立限制访问。超时按[未知委托](order_lifecycle.md#故障恢复)处理。

## 离线核验

```bash
git -C ../bigqmt-adapter apply --check "$PWD/deploy/trading/bridge_identity.patch"
.venv/bin/python -m pytest -q tests/trading_bridge_test.py tests/trading_deployment_test.py
```
