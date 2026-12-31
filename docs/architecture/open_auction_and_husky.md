# 集合竞价 + husky 冷热分离优雅架构

利用 bigqmt-adapter 已有的 Valkey Pub/Sub + msgpack 全推多播总线，构建「单总线 · 双专职进程 · 在线流式状态机 · 异步派单」的冷热分离架构。



## 一、总体拓扑：单总线 · 双专职进程 · 冷热彻底解耦

```plaintext
                                Windows Big QMT
                                        │
                       bigqmt-adapter（按市场组合复用订阅）
                                        │
                        Valkey Pub/Sub + msgpack 多播总线
                         ┌──────────────┴──────────────┐
                         ▼                             ▼
        【冷路径：数据录制专职进程】             【热路径：哈士奇交易专职进程】
         market-data-open-auction                 attack-husky-auction / M2
         订阅 SH、SZ、BJ                          订阅 SH、SZ
         09:14:00 ──► 09:26:00                    M1 09:19:30 起，M2 09:18:30 起
         • 全市场 5,500+ 只全量落盘               • M1 只留主池，M2 还需替补及市场广度
         • 09:25:20 兜底补开盘终值                • 在线流式增量状态机（零 DataFrame/排序）
         • 唯一真源产出：                         • 09:24:40 预热时钟与对账
           1) stk_open_auction/YYYYMMDD.csv       • 09:24:51 / 54 分段预计算
           2) auction_history/YYYYMMDD.duckdb     • 09:24:57.05 NumPy 推理 (<40ms)
         • 策略进程彻底不再写全市场归档           • 09:24:57.40 5 笔报单全部送达柜台

```

## 热路径极致性能设计（哈士奇 09:24:57 < 400 ms 完单）
