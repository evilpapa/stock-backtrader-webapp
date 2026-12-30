# 交易架构

## 1. 执行主机

| 主机 | 职责 | 失联处理 |
| --- | --- | --- |
| Linux · 192.168.2.100 | 独占模拟账户的程序化写权，运行[模拟调度](simulation_schedule.md)，负责训练、发布、归档和集中监控 | 模拟执行与集中监控暂停。Acer 缓存结果，恢复连接后补传 |
| Dell · 192.168.0.100 | 承载模拟 QMT 与 [Valkey 桥接](bridge_binding.md) | 模拟端停发，恢复后先核对柜台 |
| Acer · 192.168.0.200 | 在 Windows 登录会话内通过本机 SHM 查询正式 QMT。仅运行 M1 影子，按虚拟资金 100 万元生成 `dispatch=false` 的计划，无下单、撤单通道 | 由本机恢复登录及 QMT，按[节点手册](windows_autonomous.md)复核。其他主机无接管权 |

## 2. 数据流

```mermaid
flowchart LR
    subgraph Linux
        Sim[模拟策略与账本] <--> VK[(Valkey DB5)]
        Sim --> Web[交易监控]
        Replica[脱敏副本] --> Web
        Release[程序、模型、日历与输入]
    end
    subgraph Dell
        Bridge[Bridge] <-->|SHM| Paper[模拟 QMT]
    end
    VK <--> Bridge
    subgraph Acer
        Prep[输入校验] --> Worker[M1 影子计算]
        Worker <--> Manager[账户与日程管理]
        Live[正式 QMT] -->|SHM| Manager
        Manager --> Ledger[(本地账本)]
    end
    Release -.->|SSH 发布| Prep
    Ledger -.->|SSH 拉取| Replica
```

正式侧以本机柜台回报核实成交，以 Acer 账本追溯批次和处理记录。Linux 副本仅供查询。Acer 原有桥接的查询和归档依赖仍需核清，节点运行无需正式 Valkey。

## 3. 策略对照

同版本策略复用候选生成、特征、模型和目标计算，各节点独立提供时钟、行情和账户。核对决策与执行差异时使用[同版本日文件](daily_comparison.md#输入与配对)。[监控摘要](trading_monitor.md)只提供运行状态，缺少逐笔决策证据。

## 4. Acer 独立换日

当前输入源为 `published`。Linux 离线前若当日包尚未送达，Acer 跳过该次竞价。切换到 [`local`](windows_autonomous.md#输入来源与切换) 后，节点须在模型和日历有效期内独立更新[滚动数据](../../deploy/trading/windows/rolling.py)。

多日自治仍待实测。验收时 Linux 从首日开盘前离线至第二个交易日收盘后，Acer 用首日新增数据生成次日输入，完成本地停发、核对和备份。重连后检查事件连续、日包齐全且无重复。已有[双日合成演练与断点恢复记录](examples/acer-20261230.json)和[日频与历史竞价复验记录](examples/acer-data-20261230.json)。
