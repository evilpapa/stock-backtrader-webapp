---
name: quant-workspace-map
description: 本机个人量化项目体系总览与跨仓库导航地图。凡涉及本机量化项目架构、跨仓库协作、路径/数据流/定时任务查询，或提到 stock-backtrader-webapp、bigqmt-adapter、qmt-parser、qmt-sync、stock-monitor、investment_data、qlib、RD-Agent、fin-quant-reports、Small5 模拟盘、DuckDB/KDB-X/1m Parquet/Qlib 数据与避坑红线时使用，先按本技能快速定位目标仓库与共享工具。
---

# 个人量化项目跨 Agent 导航

本机量化体系由 **9 个核心项目** 组成（`/data1/harnession` 为非量化多 Agent 会话管理工具，不属本体系）。

- **完整权威手册（优先读取最新真源）**：`/data1/QUANT_PROJECTS_GUIDE.md`（软链指向 `/home/lijing/.orca/bots/bot-3/memory/quant-projects-guide.md`）
- **随 Skill 附带副本（若受沙箱限制无法读取 `/data1/`）**：`references/quant-projects-guide.md`

## 快速任务路由

| 任务类型 | 目标仓库 / 入口 | 优先复用工具 / Skill | 关键红线 |
|---|---|---|---|
| 策略研发、回测、评分、账本与风控 | `/data1/stock-backtrader-webapp`（注意活跃 worktree `sbw-small-cap`、`sbw-oversold`） | `aoci-stock-backtrader-webapp` MCP、`quant-strategy-research` skill、`fin-quant-reports` skill | 禁止绕过 `src/datahub` 直连数据源；财务回测严格 PIT；遵守 `tests/architecture_test.py` 门禁 |
| Small5 自动模拟盘调仓排查 | `/data1/stock-backtrader-webapp`（`small-cap-v05-*.timer`） | `journalctl --user -u small-cap-v05-*.service` | 宿主机 PST 时区，所有调度按 `Asia/Shanghai`（08:30–15:10）；交易时段勿盲目重放 `--enable-orders` |
| 1m 收盘归档 / DuckDB & KDB-X 同步 | `/data1/qmt-sync`（`qmt-minute-sync`、`qmt-market-sync`） | 每日 16:00 CST systemd timer | 已从 `stock-backtrader-webapp` 独立拆出；`xtquant` 与 `tushare` 库双向防混源；默认 `--preserve-existing` |
| Big QMT 远程桥接 / RPC / 委托查询 | `/data1/bigqmt-adapter`（含 `bigqmt-strategy-query-fix`） | `xtquant-xtdata`、`xtquant-xttrade`、AOCI MCP | **大 QMT 侧禁文件读写、禁 Socket/HTTP**；默认禁远程下单；注意确认 Python 3.12 环境 |
| 本地 QMT `.dat` / LevelDB 离线解析 | `/data1/qmt-parser` | `qmt-parser` skill | 存在 `/mnt/gjzq_qmt` 与 `/mnt/gjzq_qmt_ceshi_new` 多挂载目录，读取前先确认目标 `datadir` |
| Qlib 数据构建与 AI 因子挖掘 | `/data1/investment_data` → `/data1/qlib` → `/data1/RD-Agent` | 每周六 06:00 CST systemd timer、conda `rdagent`/`rdagent4qlib` | `daily_dolt_export.sh` 默认只读镜像，勿随意开 `UPDATE_FROM_TUSHARE=1`；`qlib`/`RD-Agent` 有未提交本地定制 |
| 券商量化研报检索与带页码引证 | `/data3/smb/fin-quant-reports` | `fin-quant-reports` skill（`kb search`/`context`） | 勿手啃 PDF 或 grep；中文多词空格拆开；引用须附标题、路径与页码 |
| 个股/ETF/指数/场外基金轻量查询 | 无需进业务仓库 | `tushare-data`、`etf-fund-query`、`index-query`、`open-fund-query` | 区分场内 ETF、场外指数基金与指数本身 |
| 桌面收盘自选行情监控 | `/data1/stock-monitor` | `quotes.py` CLI | 零第三方依赖，经 Tushare 官方 MCP 15 分钟轮询收盘行情 |

## 查阅深入细节

需要架构图、完整仓库职责与分支状态、本地数据路径、systemd 定时器表、环境变量名或常用 CLI 命令时，直接读取 `/data1/QUANT_PROJECTS_GUIDE.md`（或本目录 `references/quant-projects-guide.md`）。
