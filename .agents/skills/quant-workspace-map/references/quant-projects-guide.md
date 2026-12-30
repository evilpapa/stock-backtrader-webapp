# 个人量化项目体系总览手册（跨 Agent 通用）

> **定位**：面向 AI Agent 的第一份只读总览与导航手册。新 Agent 接手任何量化研发、数据运维、仿真/实盘适配或研报检索任务前，先读本文确定仓库边界、数据资产、工具入口与硬约束。
>
> **盘点日期**：2026-12-06（本地实证盘点，不含任何密钥或个人账户敏感明文）

---

## 1. 体系总览与架构图

本机个人量化体系由 **9 个核心量化项目/知识库** 组成，形成两条并行主线与五个清晰分层：

- **主生产与策略研发线**：`QMT / Tushare / 汇总历史数据` → `qmt-parser` & `qmt-sync` & `bigqmt-adapter` → `stock-backtrader-webapp`（DataHub + Backtrader/面板回测 + 账本/风控 + 交易 + 监控）
- **AI 因子研究线**：`Dolt 公共镜像` → `investment_data`（周频构建 Qlib bin）→ `qlib`（特征/Alpha158/回测）→ `RD-Agent`（LLM 驱动因子与模型自主研发）
- **外围支撑**：`fin-quant-reports`（本地券商量化研报 FTS5 知识库）提供策略与因子灵感/原文证据；`stock-monitor`（KDE Plasma 6 桌面组件）提供收盘自选行情监控。

```mermaid
flowchart TB
    subgraph SRC["1. 数据源与外部通道"]
        QMT_WIN["Windows Big QMT 终端<br/>(券商限制: 禁文件读写/禁Socket)"]
        QMT_DAT["本地挂载 QMT /mnt/gjzqqmt_ceshi/datadir<br/> (.DAT / LevelDB)"]
        TS["Tushare Pro API / MCP"]
        EXT["外购历史高频数据<br/>/data3/stock_data (1m / 竞价Tick)"]
        DOLT["Dolt 上游镜像<br/>/data3/dolt/investment_data"]
        THS["同花顺投资账本 MCP"]
    end

    subgraph ADAPT["2. 适配、解析与同步层"]
        BIGQMT["/data1/bigqmt-adapter<br/>BigQMT 桥接 + Valkey RPC<br/>+ MiniQMT 兼容层 (xtquant)"]
        PARSER["/data1/qmt-parser<br/>Rust + Python 离线二进制解析"]
        SYNC["/data1/qmt-sync<br/>1m 每日归档 + DuckDB/KDB-X 同步<br/>(systemd 每日 16:00 CST)"]
        INVD["/data1/investment_data<br/>Dolt → Qlib bin 构建<br/>(systemd 每周六 06:00 CST)"]
    end

    subgraph STORE["3. 存储与特征层"]
        PARQ["1m / 竞价 Parquet<br/>/data3/stock_data & tick_auction_parquet"]
        DUCK["分策略 DuckDB 缓存<br/>stock-backtrader-webapp/data/*<br/>& /data1/duckdb"]
        KDB["KDB-X 常驻库<br/>/data1/kdb (:5000, active)"]
        QLIB_DATA["Qlib 二进制库<br/>~/.qlib/qlib_data/cn_data"]
        LEDGER["执行与资产账本 SQLite<br/>data/trading/portfolios.sqlite<br/>data/asset_management/accounts.sqlite3"]
    end

    subgraph RESEARCH["4. 策略回测、AI 因子研发与实盘/模拟执行"]
        SBW["/data1/stock-backtrader-webapp<br/>核心应用: DataHub + Backtrader<br/>+ Streamlit UI + 风控/账本<br/>+ Small5 V05 自动模拟调仓 (5 timers)"]
        QLIB["/data1/qlib<br/>Qlib 框架 + Alpha158 Parquet 导出"]
        RDA["/data1/RD-Agent<br/>自主 R&D 因子/模型框架<br/>(qlib / etf_rotation 场景)"]
        MON["/data1/stock-monitor<br/>KDE Plasma 6 收盘自选监控组件"]
    end

    subgraph KB["5. 研报知识库"]
        FIN["/data3/smb/fin-quant-reports<br/>(-> /data2/nutstore/fin-quant/)<br/>675 篇 PDF / SQLite FTS5 (fin-kb)"]
    end

    QMT_WIN -->|"SHM/Pipe/WM_COPYDATA/Serial -> Bridge -> Valkey"| BIGQMT
    QMT_DAT --> PARSER
    BIGQMT --> SYNC
    TS --> SYNC
    TS --> SBW
    TS --> MON
    THS --> SBW
    DOLT --> INVD

    SYNC --> PARQ
    SYNC --> DUCK
    SYNC --> KDB
    EXT --> PARQ
    INVD --> QLIB_DATA

    PARSER -.->|"editable 依赖 / CLI"| SBW
    BIGQMT -->|"editable 依赖 (行情/模拟委托)"| SBW
    PARQ --> SBW
    DUCK --> SBW
    SBW <--> LEDGER

    QLIB_DATA --> QLIB
    QLIB --> RDA
    FIN -.->|"因子构造与实证引证"| SBW
    FIN -.->|"研报解析与假设生成"| RDA
```

---

## 2. 仓库清单与职责边界表


| # | 仓库与绝对路径                                                                                       | 核心定位                                                                    | 技术栈 / 实测运行环境                                                                                                                       | 核心目录与入口                                                                                                                                                                                                                                                       | 上下游依赖                                                                                                                                                                                                                      | 当前分支 / 活跃研究线                                                                                                                                                                                                                                                                                                                                       |
| - | ---------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| 1 | **`stock-backtrader-webapp`**<br>`/data1/stock-backtrader-webapp`                                    | **核心策略回测、Web 交互、账本风控与模拟盘自动执行中枢**                    | Python`>=3.12`（`.venv` 为 `3.12.15`，`uv` 管理）；Backtrader、Streamlit、DuckDB、Pyecharts、PyKX、Tushare                                  | `app.py`（Streamlit 主入口）<br>`src/datahub/`（统一数据路由）<br>`src/strategy/`、`src/trading/`、`src/risk/`<br>`scripts/small_cap_v05_daily.py`（模拟盘自动调度 CLI）<br>`qb/`（独立旧框架快照）<br>`r/`（R 脚本）                                                | **上游**：`bigqmt-adapter`（editable）、`qmt-parser/python`（editable）、Tushare、外购 Parquet（软链 `/data3/stock_data`）、同花顺 MCP<br>**下游**：systemd 每日 5 个 `small-cap-v05-*` 任务                                    | 主仓`main`（`fb03664`，领先 `github/main` 9 commits，聚焦 Small3/V04/V05/V3.1 研发与自动模拟盘上线）。<br>**活跃 Orca worktree**：<br>• `sbw-small-cap`（`/home/lijing/orca/workspaces/stock-backtrader-webapp/sbw-small-cap`，分支 `sbw-small-cap`，有未提交改动：Small5 实盘执行/订单生命周期/QMT 交易适配）                                             |
| 2 | **`bigqmt-adapter`**<br>`/data1/bigqmt-adapter`                                                      | **Big QMT 远程 RPC 桥接与 MiniQMT (`xtquant`) 兼容层**                      | Python`>=3.12`（注：主仓 `.venv` 为 `3.15.0`，worktree `.venv` 为 `3.12.15`，README 声明要求 3.12）；Valkey、pyserial、cryptography、pytest | `src/bigqmt_signal_trader/`（RPC 服务、桥接与适配器）<br>`src/xtquant/`（`xtdata`/`xttrader`/`xtconstant` 兼容接口）<br>`src/bigqmt_backtest/`<br>`tools/build_single_file.py`（单文件策略构建器）<br>CLI：`bigqmt-init`、`bigqmt-{serial,pipe,copydata,shm}-bridge` | **上游**：Windows 侧 Big QMT + 独立桥接程序 + Valkey 服务<br>**下游**：被 `stock-backtrader-webapp` 和 `qmt-sync` 以 editable 源码方式直接依赖                                                                                  | 主仓`main`（`aee0655`，tag `0.7.0` 之后）。<br>**活跃 Orca worktree**：<br>• `bigqmt-strategy-query-fix`（`/home/lijing/orca/workspaces/bigqmt-adapter/bigqmt-strategy-query-fix`，分支 `evilpapa/bigqmt-strategy-query-fix`，未提交改动 11 文件 + 新增 `order_audit.py`：修复 `query_orders`/`query_trades` 按账号与 `strategy_name` 精确归属恢复与过滤） |
| 3 | **`qmt-parser`**<br>`/data1/qmt-parser`                                                              | **QMT / MiniQMT 本地二进制 `.dat` 与元数据离线解析库**（免 QMT 客户端 API） | Rust`1.100.1`（edition 2024，Polars/memmap2/rusty-leveldb）+ 纯 Python 3.10+ 实现（`python/qmt_parser/`，主仓 `.venv` 为 `3.15.0`）         | `src/`（Rust crate：`tick`/`min`/`day`/`finance`/`dividend`/`metadata`/`datadir`）<br>`python/qmt_parser/`（纯 Python 解析库，可选 `pandas`/`plyvel`）<br>`skill/scripts/qmt_parser_cli.py`（CLI）                                                                   | **上游**：本地挂载 QMT `datadir`（`/mnt/gjzqqmt_ceshi/datadir`）<br>**下游**：被 `stock-backtrader-webapp` 的 `qmt-tools` 依赖组及全局 `qmt-parser` skill 调用                                                                  | `main`（`1db0508`，已含 Rust + Python 双版本）                                                                                                                                                                                                                                                                                                              |
| 4 | **`qmt-sync`**<br>`/data1/qmt-sync`                                                                  | **独立的 Big QMT 1 分钟收盘归档与 DuckDB / KDB-X 行情同步器**               | Python`>=3.12,<3.14`（`.venv` 为 `3.13.15`，`uv` 管理）；DuckDB、PyArrow、PyYAML，可选 `tushare`/`pykx`/`tables`                            | `src/qmt_sync/minute_archive.py`（`qmt-minute-sync`）<br>`src/qmt_sync/duckdb/sync.py`（`qmt-market-sync`，含 KDB-X 同步）<br>`src/qmt_sync/duckdb/universe.yaml`<br>`src/qmt_sync/tutor/`（单标的查询 CLI）<br>`deploy/systemd/`                                    | **上游**：`../bigqmt-adapter`（editable）、软链共享 `bigqmt_signal_trader_client_config.py`、可选 Tushare<br>**下游**：写入 `/data3/stock_data/stk_mins_1m/`（经 `data/tick_1m_parquet` 软链）、DuckDB 或 KDB-X                 | `main`（`bc2bd14`，已从 `stock-backtrader-webapp` 独立拆出，通过 systemd 每日 16:00 CST 自动归档 1m 数据）                                                                                                                                                                                                                                                  |
| 5 | **`stock-monitor`**<br>`/data1/stock-monitor`                                                        | **KDE Plasma 6 桌面收盘行情自选监控小组件**                                 | QML / JS + Python 3.11+（零第三方包，标准库直连 Tushare 官方 MCP）                                                                          | `plasmoid/contents/ui/main.qml`<br>`plasmoid/contents/code/quotes.py`（可终端单独测试）                                                                                                                                                                              | **上游**：Tushare 官方 MCP（复用 `TUSHARE_TOKEN` / `~/.config/tushare-stock-monitor/token` / Codex MCP 配置）<br>**下游**：KDE Plasma 桌面展示（每 15 分钟刷新收盘行情，非实时）                                                | 非 Git 仓库（`.git` 为空目录）；独立轻工具                                                                                                                                                                                                                                                                                                                  |
| 6 | **`investment_data`**<br>`/data1/investment_data`                                                    | **Dolt 股票数据库镜像同步与 Qlib 二进制数据包自动化构建器**                 | Bash + Dolt`2.7.9` + Python `3.12.15`（`.venv-export`，含编译好的 `pyqlib`、pandas/numpy/pymysql）                                          | `daily_dolt_export.sh`（本机主调度脚本，只读镜像不 push）<br>`dump_qlib_bin.sh`（导出脚本）<br>`README-LIJING.md`（本机部署备忘）                                                                                                                                    | **上游**：`chenditc/investment_data` + Dolt `/data3/dolt/investment_data`（经 `/data1/dolt` 软链），读取 `~/.env` 中 `TUSHARE_TOKEN`<br>**下游**：原子更新 `~/.qlib/qlib_data/cn_data` 与 `/data1/qlib_bin_out/qlib_bin.tar.gz` | `main`（`7ef9904`，跟踪上游）；每周六 06:00 CST 由 systemd 自动执行                                                                                                                                                                                                                                                                                         |
| 7 | **`qlib`**<br>`/data1/qlib`                                                                          | **微软 Qlib 量化研究平台本地源码库**                                        | Python`>=3.8`（搭配 conda `rdagent4qlib` `3.10.22` 或 `investment_data/.venv-export` `3.12.15`）；LightGBM、MLflow、PyArrow                 | `qlib/`（核心引擎）<br>`qrun`（CLI）<br>`scripts/build_alpha158.py`（**本地新增自定义脚本**：导出按年分区的 Alpha158 Parquet 特征集）                                                                                                                                | **上游**：`~/.qlib/qlib_data/cn_data`<br>**下游**：供 `RD-Agent` 与因子研究使用                                                                                                                                                 | detached HEAD（`b87a2c29`，浅克隆上游）；含未跟踪的本地脚本 `scripts/build_alpha158.py`                                                                                                                                                                                                                                                                     |
| 8 | **`RD-Agent`**<br>`/data1/RD-Agent`                                                                  | **微软自主 R&D 智能体框架（AI 自动因子挖掘与策略实验闭环）**                | Python`3.10`（conda 环境 `rdagent` `3.10.21` / `rdagent4qlib` `3.10.22`）；LiteLLM/OpenAI、Docker、Streamlit UI                             | `rdagent/app/cli.py`（`rdagent` CLI）<br>`rdagent/scenarios/qlib/`<br>`rdagent/scenarios/etf_rotation/`（**本地新增场景**，含 `report_parser.py`）<br>`runui.sh`（`:8090` 监控 UI）                                                                                  | **上游**：LLM API（见 `.env.example` 变量）、Docker、`qlib` 与 `~/.qlib/qlib_data/cn_data`<br>**下游**：输出实验日志（`log/`）与候选因子/模型代码                                                                               | `main`（`484776c2`，v1.0.0）；有本地未提交改动：LiteLLM 兼容补丁、`factor_coder` 配置、Qlib 模板微调、新增 `etf_rotation` 场景与 `.agents/skills/qmt-trader`                                                                                                                                                                                                |
| 9 | **`fin-quant-reports`**<br>`/data3/smb/fin-quant-reports`<br>（软链至 `/data2/nutstore/fin-quant/`） | **本地券商量化研报与英文金融书籍全文知识库**                                | Python 标准库 + SQLite FTS5 +`pdftotext`（poppler）                                                                                         | `fin-kb` / `.fin-kb/kb.py`（索引与检索 CLI）<br>`.fin-kb/knowledge.sqlite3`（396 MB，WAL）<br>推荐通过 `~/.agents/skills/fin-quant-reports/scripts/kb` 调用                                                                                                          | **上游**：675 篇 PDF（华泰/广发/海通/中信/国盛/长江/德邦等券商研报 + 85 本英文书籍，约 5.4 万页）<br>**下游**：为策略研发与因子构造提供带物理页码的原文引证                                                                     | 非 Git 仓库；当前索引统计：`documents=675`, `chunks=65138`, `errors=1`（已知 1 份损坏 PDF）                                                                                                                                                                                                                                                                 |

---

## 3. 数据资产与调度总表

### 3.1 本地核心数据资产清单


| 资产类别                                        | 物理路径 / 软链关系                                                                                                                                                                                                  | 格式 / 存储引擎                                                                      | 覆盖范围与更新状态（实测）                                                                                          | 写入方 / 主要消费方                                                                           |
| ----------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------- |
| **每日归档 1 分钟 K 线**                        | `/data3/stock_data/stk_mins_1m/`<br>软链：`stock-backtrader-webapp/data/tick_1m_parquet`、`qmt-sync/data/tick_1m_parquet`                                                                                            | 按`year=YYYY/month=MM` 分区的 Parquet                                                | `2017` – `2026-12`（外购覆盖至 `2026-11-30`，之后由 `qmt-minute-sync` 每日追加不复权 1m）                          | 写：`qmt-sync`（`qmt-minute-sync`）<br>读：`stock-backtrader-webapp`（LocalMinuteRepository） |
| **开盘集合竞价 Tick（3s 汇总）**                | `/data3/stock_data/stk_open_auction/`<br>软链：`stock-backtrader-webapp/data/tick_auction`<br>整理后：`stock-backtrader-webapp/data/tick_auction_parquet/`                                                           | 原始按月目录 + 整理后 Parquet +`daily_index.duckdb`                                  | `202001` – `202611`（85 个条目，含字段说明文档）                                                                   | 写：外购 +`organize_auction_ticks.py`<br>读：`stock-backtrader-webapp`（高频研究）            |
| **QMT 终端本地二进制缓存**                      | `/mnt/gjzqqmt_ceshi/datadir`（活跃，2026-12-06 有更新）                                                                                                                                                              | QMT 二进制`.DAT`（`0` Tick / `60` 1m / `86400` 1d / `7001-7008` 财务）+ LevelDB 分红 | Windows QMT 目录挂载到 Linux                                                                                        | 写：Windows QMT 客户端<br>读：`qmt-parser`、`stock-backtrader-webapp`                         |
| **分策略研究缓存（DuckDB / Parquet / Pickle）** | `/data1/stock-backtrader-webapp/data/` 下按策略分子目录：`micro_cap_timing_plus/`、`small_cap/`、`free_cash_flow/`、`intraday_factors/`、`index_timing_replication/`、`turnover_stability/`、`sector_rotation_dual/` | DuckDB（分表/分日文件）、Parquet、SQLite、CSV                                        | `micro_cap_timing_plus/reference/*.duckdb` 与 `small_cap/reference/etf_513520.SH.duckdb` 在 `2026-12-06` 盘前已刷新 | 写/读：`stock-backtrader-webapp` 各策略脚本与 `small_cap_v05_daily.py`                        |
| **模拟盘执行账本与资产快照**                    | `/data1/stock-backtrader-webapp/data/trading/portfolios.sqlite`<br>`.../data/trading/small_cap_v05_blend50/`（信号、目标权重、每日净值日志）<br>`.../data/asset_management/accounts.sqlite3`                         | SQLite + JSON/CSV                                                                    | `2026-12-06` 实时运行中（已生成 `20261207` 目标权重与当日对账日志）                                                 | 写：`small_cap_v05_daily.py`、Streamlit 资产/策略管理页<br>读：Streamlit UI、风控与对账模块   |
| **1m 归档断点状态库**                           | `/data1/qmt-sync/data/qmt_minute_sync/state.sqlite3`（56 MB，活跃）<br>`/data1/stock-backtrader-webapp/data/qmt_minute_sync/state.sqlite3`（18 MB，11-24 旧遗留）                                                    | SQLite                                                                               | `qmt-sync` 下为当前活跃状态库（`2026-12-06` 更新）                                                                  | 写/读：`qmt-minute-sync`                                                                      |
| **独立 DuckDB / KDB-X 库**                      | `/data1/duckdb/data.duckdb`（12 KB，仅初始化占位）<br>`/data1/kdb/`（空目录，KDB-X 服务运行于 `:5000`）                                                                                                              | DuckDB / KDB-X (`q`)                                                                 | `kdb-x.service` 处于 `active (enabled)`；`duckdb-ui.service` (`:8000`) 处于 `inactive (disabled)`                   | 写：`qmt-market-sync`（按需）<br>读：`pykx` / DuckDB UI                                       |
| **Dolt 镜像与 Qlib 二进制库**                   | Dolt：`/data3/dolt/investment_data`（软链 `/data1/dolt`）<br>归档：`/data1/qlib_bin_out/qlib_bin.tar.gz`（548 MB + manifest）<br>运行库：`~/.qlib/qlib_data/cn_data/`                                                | Dolt Git-SQL → Qlib binary (`calendars`/`features`/`instruments`)                   | 最新快照日：`2026-12-04`（由 `qlib_bin.manifest.json` 与 `day.txt` 实测确认）                                       | 写：`investment_data/daily_dolt_export.sh`<br>读：`qlib`、`RD-Agent`                          |
| **券商量化研报全文索引**                        | `/data2/nutstore/fin-quant/.fin-kb/knowledge.sqlite3`（经 `/data3/smb/fin-quant-reports` 访问）                                                                                                                      | SQLite FTS5（WAL，396 MB）                                                           | 675 篇 PDF，65,138 个文本分块，1 个已知损坏 PDF                                                                     | 写/读：`fin-kb` / `fin-quant-reports` skill                                                   |

### 3.2 定时任务与常驻服务总表（`~/.config/systemd/user/`）

> 注：用户 `crontab -l` 当前全为注释，原 Qlib 更新任务已迁移至 systemd timer；以下均已通过 `systemctl --user` 实证核对。


| Unit 名称                                 | 类型与状态                   | 触发时间（`Asia/Shanghai`）                  | 对应宿主机 PST 时间（参考） | 执行入口与职责                                                                                                                         |
| ----------------------------------------- | ---------------------------- | -------------------------------------------- | --------------------------- | -------------------------------------------------------------------------------------------------------------------------------------- |
| `kdb-x.service`                           | 常驻 (`active / enabled`)    | 开机随`default.target` 启动                  | 常驻                        | `/data1/.kx/bin/q /data1/kdb -p 5000`（KDB-X 行情库服务）                                                                              |
| `duckdb-ui.service`                       | 常驻 (`inactive / disabled`) | 手动按需启动                                 | —                          | DuckDB Web UI（`:8000`，指向 `/data1/duckdb/data.duckdb`）                                                                             |
| `small-cap-v05-prepare.timer`             | 定时 (`enabled`)             | 交易日（Mon..Fri）**08:30**                  | 前一日 16:30 PST            | `small_cap_v05_daily.py prepare`：盘前增量数据同步与当日目标权重生成（失败 3min 重试）                                                 |
| `small-cap-v05-execute.timer`             | 定时 (`enabled`)             | 交易日（Mon..Fri）**09:31**                  | 前一日 17:31 PST            | `small_cap_v05_daily.py execute --enable-orders`：Small5 (`V05_Blend50_QE`) QMT 模拟盘自动调仓执行                                     |
| `small-cap-v05-resume.timer`              | 定时 (`enabled`)             | 交易日（Mon..Fri）**10:00、13:30**           | 前一日 18:00、21:30 PST     | `small_cap_v05_daily.py execute --enable-orders`：盘中幂等续跑（推进未完成的卖→买调仓）                                               |
| `small-cap-v05-cleanup.timer`             | 定时 (`enabled`)             | 交易日（Mon..Fri）**14:50**                  | 前一日 22:50 PST            | `small_cap_v05_daily.py cleanup --cancel-unfilled --enable-orders`：盘尾撤未成交挂单并同步终态                                         |
| `small-cap-v05-reconcile.timer`           | 定时 (`enabled`)             | 交易日（Mon..Fri）**15:10**                  | 前一日 23:10 PST            | `small_cap_v05_daily.py reconcile`：盘后最终对账与每日净值归档                                                                         |
| `qmt-minute-sync@data1-qmt\x2dsync.timer` | 定时 (`enabled`)             | 每日**16:00**（已配置 drop-in 禁用开机补跑） | 00:00 PST                   | `/data1/qmt-sync/.venv/bin/qmt-minute-sync --preserve-existing`：收盘后通过 Big QMT 归档沪深京 A 股不复权 1m Parquet（失败 5min 重试） |
| `investment-data-daily.timer`             | 定时 (`enabled`)             | 每周六**06:00**                              | 周五 14:00 PST              | `/bin/bash /data1/investment_data/daily_dolt_export.sh`：拉取 Dolt 最新镜像并原子重建 `~/.qlib/qlib_data/cn_data`（`Persistent=true`） |

> **安全说明**：`small-cap-v05-*.service` 的命令行参数与 `EnvironmentFile=-/data1/stock-backtrader-webapp/.env` 包含模拟盘账号及资金起点等本地运行参数，排查时请直接查看对应 unit 文件，勿在共享文档或对外汇报中明文透出账号/密钥。

### 3.3 关键环境变量名称（仅列变量名与配置位置，不含值）

- **`stock-backtrader-webapp`**（`.env` / `src/datahub/config/datahub.yaml` / `bigqmt_signal_trader_client_config.py`）：
  `TUSHARE_TOKEN`、`QMT_PATH`、`ASSET_THS_MCP_TOKEN`、`ASSET_QMT_TEST_ACCOUNT_ID`、`ASSET_QMT_TEST_ORDER_ACCOUNT_ID`、`ASSET_QMT_TEST_VK_URL`、`STRATEGY_LEDGER_PATH`
- **`bigqmt-adapter`**（`.env`，模板见 `.env.example`）：
  `BIGQMT_ACCOUNT_ID`、`BIGQMT_RPC_ALLOW_ORDER_METHODS`、`BIGQMT_QMT_SERIAL_PORT`（及 Valkey 连接参数）
- **`qmt-sync`**（`.env` + 软链至 `stock-backtrader-webapp/bigqmt_signal_trader_client_config.py`）：
  `SYNC_DATA_SOURCE`、`QMT_DUCKDB_DIR`、`QMT_TIMEOUT_SECONDS`、`QMT_SYNC_*`、`TUSHARE_TOKEN`、`TUSHARE_DUCKDB_DIR`、`TUSHARE_TIMEOUT_SECONDS`、`TUSHARE_SYNC_*`
- **`investment_data`**（读取 `~/.env`）：
  `TUSHARE_TOKEN`（脚本内同时导出为 `TUSHARE`）；可选运行开关 `UPDATE_FROM_TUSHARE`、`DUMP_QLIB_MAX_WORKERS`、`QLIB_DATA_DIR`
- **`RD-Agent`**（`.env`，模板见 `.env.example`）：
  `OPENAI_API_KEY`、`OPENAI_API_BASE`、`CHAT_MODEL`、`LITELLM_PROXY_API_KEY`、`LITELLM_PROXY_API_BASE`、`EMBEDDING_MODEL`、`MAX_RETRY`、`RETRY_WAIT_SECONDS`
- **`stock-monitor`**：
  依次读取桌面会话 `TUSHARE_TOKEN` → `~/.config/tushare-stock-monitor/token` → Codex Tushare MCP 配置

---

## 4. 跨 Agent 共享工具与能力矩阵

### 4.1 全局共享量化 Skills（`~/.agents/skills/`，由 `skills-manager` 软链维护）


| Skill 名称          | 用途定位                                                            | 主要入口 / 依赖                                                                                            |
| ------------------- | ------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------- |
| `fin-quant-reports` | 本地 675 篇券商量化研报 FTS5 全文检索与带页码引证                   | `~/.agents/skills/fin-quant-reports/scripts/kb {search|context|stats|status|index}`                        |
| `qmt-parser`        | 免 QMT 客户端直接解析本地`.dat` 行情/财务与分红 LevelDB             | `~/.agents/skills/qmt-parser/scripts/qmt_parser_cli.py`（底层源码 `/data1/qmt-parser/python/qmt_parser/`） |
| `tushare-data`      | 面向中文自然语言的 Tushare 数据研究（个股/财务/板块/资金流/宏观）   | 依赖`TUSHARE_TOKEN` 与 `tushare` 包                                                                        |
| `xtquant-xtdata`    | 官方 XtQuant`xtdata` 行情/财务/板块/订阅 API 权威文档参考           | `references/00-index.md` 及分卷（离线查函数签名与字段字典）                                                |
| `xtquant-xttrade`   | 官方 XtQuant`xttrader` 交易/委托/持仓/回调 API 权威文档参考         | `references/00-index.md` 及分卷                                                                            |
| `etf-fund-query`    | 场内 ETF 基础信息、规模费率、持仓、IOPV、溢折率与实时行情查询       | 易方达指数直通车 AI Skills（v2.1.0）                                                                       |
| `index-query`       | 证券指数成分股、估值分位（PE/PB/PS）、股息率与行情查询              | 易方达指数直通车 AI Skills（v2.1.0）                                                                       |
| `open-fund-query`   | 场外指数基金（OEF）与 ETF 联接基金信息、费率与跟踪误差查询          | 易方达指数直通车 AI Skills（v2.1.0）                                                                       |
| `codebase-memory`   | 代码库知识图谱结构化查询（调用链/影响分析，配合`.codebase-memory`） | `stock-backtrader-webapp` 与 `RD-Agent` 目录均存在 `.codebase-memory/`                                     |

### 4.2 仓库专属 Skills 与规则


| 所在路径                                                                                                                             | 名称与作用                                                                                                         |
| ------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------ |
| `/data1/stock-backtrader-webapp/.agents/skills/quant-strategy-research/`                                                             | **量化策略研发 SOP**：策略拆解 → 研报定向检索 → 数据可行性核查 → 最小策略 → 预登记/样本外/消融审计             |
| `/data1/stock-backtrader-webapp/.agents/rules/worktree-auto-merge.md`                                                                | **隔离 Worktree 自动合回规则**：验证通过后自动 ff-only 合并回主仓并在主目录跑测试与 AOCI 对齐（不主动 `git push`） |
| `/data1/bigqmt-adapter/skill/`（及 `stock-backtrader-webapp/.agents/skills/bigqmt-adapter/`、`RD-Agent/.agents/skills/qmt-trader/`） | Big QMT 桥接查询与交易辅助脚本（`scripts/qmt.py` + `references/api_reference.md`）                                 |

### 4.3 MCP 服务与代码认知索引（AOCI）

- **`stock-backtrader-webapp` AOCI MCP**：配置见 `/data1/stock-backtrader-webapp/.mcp.json`（使用 `/home/lijing/.local/opt/aoci/0.2.0-rc7/aoci --repo /data1/stock-backtrader-webapp mcp`，在 Antigravity 中注册为 `aoci-stock-backtrader-webapp`）。
- **`bigqmt-adapter` AOCI MCP**：配置见 `/data1/bigqmt-adapter/.mcp.json`（`/home/lijing/.local/bin/aoci --repo /data1/bigqmt-adapter mcp`；Antigravity 历史目录名曾为 `aoci-xtquant-big-convert`）。
- **使用原则**：进入 `stock-backtrader-webapp` 或 `bigqmt-adapter` 做开发/改动时，先通过 `aoci_rules` → `aoci_overview` 建立仓库级结构认知；改动稳定后调用一次 `aoci_maintain` 对齐索引；**纯只读审计/问答不得写入或维护索引**。

### 4.4 常用可直接复用的 CLI 入口速查

```bash
# 1. stock-backtrader-webapp（测试 / 架构门禁 / 启动 UI）
cd /data1/stock-backtrader-webapp
uv run python -m pytest -q --ignore=tests/integration
uv run --no-sync python -m pytest -q tests/architecture_test.py
uv run streamlit run app.py

# 2. qmt-sync（检查连通性 / 查板块 / 补归档单日 1m / 同步 DuckDB）
cd /data1/qmt-sync
uv run qmt-market-sync check
uv run qmt-market-sync list-sectors
# 注意：手动覆盖历史分区时需确认后再去掉 --preserve-existing
.venv/bin/qmt-minute-sync --date YYYY-MM-DD --preserve-existing

# 3. bigqmt-adapter（验证串口桥接 / 全量测试）
cd /data1/bigqmt-adapter
pytest -q tests/bigqmt_signal_trader/test_serial_bridge.py

# 4. fin-quant-reports（研报检索与上下文提取，中文多词用空格拆开）
~/.agents/skills/fin-quant-reports/scripts/kb search "小市值 反转 拥挤度" --limit 8
~/.agents/skills/fin-quant-reports/scripts/kb context "因子 正交 择时" --limit 6
~/.agents/skills/fin-quant-reports/scripts/kb status

# 5. investment_data（手动触发 Dolt -> Qlib 构建，约 10-11 分钟）
bash /data1/investment_data/daily_dolt_export.sh

# 6. RD-Agent（激活 conda 环境 & 启动日志 UI）
conda activate rdagent
cd /data1/RD-Agent && ./runui.sh   # 监听 8090

# 7. stock-monitor（终端无桌面依赖排查 Tushare MCP 连通性）
python3 -B /data1/stock-monitor/plasmoid/contents/code/quotes.py --watchlist='stock 600519.SH 贵州茅台'
```

---

## 5. 任务路由与协作避坑指南


| 典型任务场景                                                     | 目标仓库 / 目录                                                                | 先读什么文档                                                                                              | 优先复用工具 / Skill                                                                                                        | 关键边界与避坑要点                                                                                                                                                                                                                                                                                                                                                              |
| ---------------------------------------------------------------- | ------------------------------------------------------------------------------ | --------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **A. 查个股/指数/ETF 行情、估值与财报**                          | 无需进业务仓库（轻量查询）；若要写进策略则进`stock-backtrader-webapp`          | 对应 Skill 的`SKILL.md`                                                                                   | 场内 ETF →`etf-fund-query`<br>指数 → `index-query`<br>场外基金 → `open-fund-query`<br>A 股/财报/资金流 → `tushare-data` | 区分场内 ETF、场外指数基金与指数本身；在`stock-backtrader-webapp` 内写代码时**严禁绕过 `src/datahub` 直接调 Tushare/XtQuant SDK**。                                                                                                                                                                                                                                             |
| **B. 离线解析本地 QMT `.dat` 行情/财务/分红**                    | `/data1/qmt-parser`                                                            | `README.md`、`FINANCE.md`、`AGENTS.md`                                                                    | `qmt-parser` skill（`qmt_parser_cli.py`）或 Rust/Python 库                                                                  | 注意本机存在`/mnt/gjzqqmt_ceshi` 读取前先确认目标 `datadir`；Tick 价格按 `1000.0`、日线成交额按 `100.0` 缩放；`preClose` 为库内重算值。                                                                                                                                                                                                                                         |
| **C. 排查/修改 1m 收盘归档或 DuckDB/KDB-X 同步**                 | `/data1/qmt-sync`                                                              | `README.md`、`src/qmt_sync/duckdb/universe.yaml`                                                          | `qmt-minute-sync`、`qmt-market-sync`、`systemctl --user status`                                                             | **数据同步模块已从 `stock-backtrader-webapp` 剥离**，切勿回旧仓修改；`xtquant` 与 `tushare` 历史库**双向防混源**（互拒写入）；`qmt-minute-sync` 默认 `--preserve-existing` 不覆盖已有分区；注意 `qmt-sync` 依赖软链的 `bigqmt_signal_trader_client_config.py`。                                                                                                                 |
| **D. 策略研发、回测、评分与新增策略**                            | `/data1/stock-backtrader-webapp`（用 `git worktree list` 确认当前工作树）      | `AGENTS.md`、`GOAL.txt`、`STOP_LOSS_RULES.md`、`docs/architecture/README.md`、`docs/strategies/<策略名>/` | `aoci-stock-backtrader-webapp` MCP、`quant-strategy-research` skill、`fin-quant-reports` skill                              | 1. 证券代码统一`000001.SZ`/`600000.SH`/`430047.BJ`，用 `TickerMapper`；<br>2. 财务回测必须严格 PIT（设 `as_of` / `vis_date = max(ann_date, f_ann_date)`），防未来函数；<br>3. 单元测试严禁连真实账号，放 Mock；真实集成测试放 `tests/integration/`；<br>4. 1m/竞价数据优先读本地 `data/tick_1m_parquet` 与 `data/tick_auction`；<br>5. 遵守 `tests/architecture_test.py` 门禁。 |
| **E. 调试 Big QMT 桥接、串口/SHM/Pipe 传输或委托/撤单/查询 RPC** | `/data1/bigqmt-adapter`（当前查询修复在 `bigqmt-strategy-query-fix` worktree） | `AGENTS.md`、`README.md`、`docs/RPC_API_REFERENCE.md`、`docs/RPC_TRANSPORTS.md`                           | `xtquant-xtdata`、`xtquant-xttrade`、AOCI MCP                                                                               | **最高红线（券商 QMT 侧沙箱限制）**：大 QMT 内置 Python 侧**禁止运行期间主动读写文件**、**禁止 Socket/TCP/HTTP 联网**（即使被 `try/except` 捕获也不行）；默认关闭远程下单（`rpc_allow_order_methods=False`）；修改构建器需同步更新 `build_single_file.py.txt`；注意确认 Python 3.12 运行环境。                                                                                  |
| **F. 排查 Small5 每日模拟盘自动调仓**                            | `/data1/stock-backtrader-webapp`                                               | `docs/strategies/small_cap/`、`docs/trading/order_lifecycle.md`                                           | `journalctl --user -u small-cap-v05-*.service`、`data/trading/small_cap_v05_blend50/`                                       | 5 个定时器按`Asia/Shanghai` 串联（08:30 prepare → 09:31 execute → 10:00/13:30 resume → 14:50 cleanup → 15:10 reconcile）；排查下单/对账异常时先查 `bigqmt-adapter` 桥接连通性与 `order_lifecycle.md`，严禁在交易时段盲目重放 `--enable-orders`。                                                                                                                            |
| **G. Qlib 数据更新、Alpha158 特征导出或 RD-Agent 自动因子研发**  | `/data1/investment_data` → `/data1/qlib` → `/data1/RD-Agent`                 | `investment_data/README-LIJING.md`、`RD-Agent/AGENTS.md`                                                  | `conda activate rdagent` / `rdagent4qlib`、`rdagent health_check`                                                           | 1.`daily_dolt_export.sh` 默认只读镜像，**切勿随意开启 `UPDATE_FROM_TUSHARE=1`**（会 `dolt push --force` 到公共仓库）；<br>2. `RD-Agent` 会执行生成代码，必须遵守其安全边界（`FBWorkspace.inject_files`、安全解压、禁止 `eval`）；<br>3. `qlib` 与 `RD-Agent` 均有未提交本地定制代码，勿随意 `git reset`。                                                                       |
| **H. 检索券商研报、核对因子公式或文献出处**                      | `/data3/smb/fin-quant-reports`                                                 | `~/.agents/skills/fin-quant-reports/SKILL.md`                                                             | `~/.agents/skills/fin-quant-reports/scripts/kb`                                                                             | **不要 `grep` 或直接手啃 PDF**；中文查询拆成空格分隔短词；`--json` 的 `score` 为 BM25 负值（越负越相关）；`context --max-chars` 不得低于 3000；引用必须标明《标题》（相对路径, pp.起-止）与报告日期；`/data3` 为 systemd automount，首次访问可能有秒级延迟。                                                                                                                    |

---

## 6. 跨 Agent 共享与维护方式（已落地：方案 C+B）

本手册采用「**单一真源 + `/data1/` 软链 + Skills Manager 共享导航 Skill**」方式跨 Agent 共享：

1. **单一权威真源**：`/home/lijing/.orca/bots/bot-3/memory/quant-projects-guide.md`（由 `量化先生` 维护更新）。
2. **工作区入口软链**：`/data1/QUANT_PROJECTS_GUIDE.md` → 指向上述权威真源，供人工与任意打开 `/data1/` 的 IDE / Agent 直接查阅。
3. **跨 Agent 自动触发 Skill**：`quant-workspace-map`（源码位于 `/home/lijing/.orca/bots/bot-3/skills/quant-workspace-map/`，经 `skills-manager-cli` 纳入中央技能库并部署到 Claude Code、Codex、Antigravity、Pi、Gemini CLI、OpenCode、Hermes、DeepSeek Harness 等已安装 Agent；因 `~/.agents/skills` 与 `~/.claude/skills` 均指向 `~/.mirasim/skills`，自动全局可见）。
4. **后续更新同步**：修改权威真源后，如同步更新 `skills/quant-workspace-map/references/quant-projects-guide.md` 并执行 `skills-manager-cli skills update quant-workspace-map`，即可保持所有 Agent 的 Skill 副本一致。

---

## 附录 A：盘点中发现的待确认项（需人工核实）

1. **QMT 本地挂载目录**：`qmt-parser/AGENTS.md` 指向 `/mnt/gjzqqmt_ceshi/datadir`，另有 `/mnt/gjzqqmt`，建议明确各目录对应的券商账号/实盘 vs 仿真角色，统一文档口径。
2. **`bigqmt-adapter` 与 `qmt-parser` 主仓 `.venv` 的 Python 版本**：两仓主目录 `.venv/bin/python` 实测为 **Python 3.15.0**，而 `bigqmt-adapter/README.md` 明确要求 **Python 3.12**（其 worktree `bigqmt-strategy-query-fix/.venv` 为 `3.12.15`）。需确认主仓 3.15 环境是否为临时测试环境，避免生产桥接兼容风险。
3. **`/data1/duckdb/data.duckdb` 与 `/data1/kdb` 的当前使用状态**：`/data1/duckdb/data.duckdb` 仅 12 KB（2026-09-19 创建，`duckdb-ui.service` 已禁用）；`/data1/kdb/` 目录为空，但 `kdb-x.service` 仍常驻运行于 `:5000`。需确认 KDB-X 是否仍在用或仅为预留。
4. **`stock-backtrader-webapp/data/etf.duckdb` 与旧版 `data/qmt_minute_sync`**：`README.md`/`AGENTS.md` 示例引用了 `data/etf.duckdb`，当前目录未见顶层 `*.duckdb`；同时 `stock-backtrader-webapp/data/qmt_minute_sync/state.sqlite3`（11-24）疑为拆出 `qmt-sync` 前的历史遗留，确认是否可归档清理。
