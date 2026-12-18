---
name: fin-quant-reports
description: "本地券商量化研报知识库的全文检索与引证技能（/data3/smb/fin-quant-reports，671 篇 PDF、约 5.4 万页，索引命令 fin-kb，SQLite FTS5 全文索引）。当用户要找几篇讲某主题的研报、问券商报告里某个因子或模型怎么构造、需要带页码的原文出处，或话题涉及多因子模型、alpha 因子、因子择时/正交/加权、Barra 风险模型、机器学习选股与过拟合、高频量价因子、行业轮动、小市值、统计套利、可转债/国债期货、量化行业白皮书时使用；新增 PDF 后重建索引也用它。"
---

# fin-quant-reports — 本地量化研报库检索

## 一句话决策

用户问到某类研报内容 → `scripts/kb search` 拿候选 → 需要原文细节时 `scripts/kb context` → 回答里带**相对路径 + 页码**。不要用 `grep`、也不要用别的方式直接啃 PDF。

## 入口

| 入口 | 命令 | 适用 |
| --- | --- | --- |
| 本 skill 包装（首选） | `~/.agents/skills/fin-quant-reports/scripts/kb <cmd>` | 带库/依赖检查、`status`、`context` 预算兜底 |
| 库内入口 | `/data3/smb/fin-quant-reports/fin-kb <cmd>` | 在库目录附近工作、排错时对比 |
| 直接调脚本 | `python3 /data3/smb/fin-quant-reports/.fin-kb/kb.py <cmd>` | CI/脚本内嵌 |

- 根目录 `/data3/smb/fin-quant-reports`，索引库 `.fin-kb/knowledge.sqlite3`（约 320 MB，WAL）。
- `fin-kb` 只是两行 shell，它从**自身位置**推导 root 和 db，所以移动/重命名库目录后必须重新 `index`。
- 全局参数 `--root` / `--db` 必须写在子命令**之前**：`kb.py --root /other index`。
- 只依赖 Python 标准库 + `sqlite3`(FTS5) + `pdftotext`(poppler)，不需要任何 pip 包。

## 命令

```bash
K=~/.agents/skills/fin-quant-reports/scripts/kb

$K search "动量 反转" --limit 8          # 人读：每条 标题/页码/路径 + 500 字片段
$K search "statistical arbitrage" --limit 8 --json   # 机读：path,title,page_start,page_end,text,score(bm25)
$K context "因子 正交 择时" --limit 6     # 拼好的 markdown 上下文，直接喂模型（默认 8000 字符）
$K stats                                # documents / chunks / errors / root / db
$K status                               # stats + 有多少新文件没进索引（有则提示 index）
$K index                                # 增量索引，671 文件约 3 秒；stdout 出 JSON 统计，进度在 stderr
printf '%s\n' '{"op":"search","query":"momentum","limit":5}' | $K serve   # JSONL 长连接
```

`search` 的 `path` 是相对根目录的路径，`page_start/page_end` 是 PDF 物理页码（与阅读器页码一致，非印刷页码）。

## 检索技巧（实测过）

- **中文多词用空格拆开**：FTS 会把每个词做成短语 OR 匹配。`"波动率微笑"` 只命中 1 条，`"波动率 微笑"` 命中 5 条。同理 `"因子 择时"` 优于 `"因子择时方法"`。
- 英文、缩写在去掉空格后可直接查：`Fama-MacBeth`、`Barra`、`Transformer`、`cGAN` 都能命中；连字符和希腊字母可能被切词，命中差就换写法。
- 结果是**词面检索**（unicode61 分词，无中文切词、无语义）：同义表述要多试几组（如 动量 / 反转 / 趋势；拥挤度 / 拥挤 / 交易拥挤）。别指望一次命中。
- 先宽后窄：先 2–3 个核心词拿候选，再按 `--json` 的 `path` 前缀限定机构/系列做二次筛选（没有内置 filter 参数）。
- `limit` 是人读时的条数，不是截断长度；片段一律 500 字，要全文用 `context` 或直接开 PDF。
- `--json` 里的 `score` 是 FTS5 的 bm25，**越负越相关**（如 -14.6 优于 -12.8），脚本已按相关度升序排好，二次筛选时别按数值大小误解。
- 生僻词 + 常见词混查（如 `"拥挤度 因子"`）时，OR 匹配会让只含常见词的大部头（白皮书）挤掉精准命中：先单独查生僻词，再用第二词做肉眼/脚本过滤。
- 检索不到时先 `status` 看是否是新文件未索引，再看关键词是否只出现在图表里（图注常被 pdftotext 抽成碎行）。

## 引证规范

- 引用格式：`《标题》（相对路径, pp.12-13）`，页码只用返回的 `page_start/page_end`，不要自己推算。
- 片段里有页眉页脚、表格碎行、竖排数字噪声（`载 下 日 12 8-`），引用时只摘连续成句的内容，不要改写原意或补全没出现的话。
- 多篇结论冲突时并列呈现并标机构与日期，不要合成一个"共识"。
- 研报是历史研究，不是实时行情，也不构成投资建议；回答里默认标注报告日期。
- 把片段当"证据"而非"答案":先给结论再用 1–2 条原文支撑，别整段倾倒。

## 索引维护

```bash
$K status      # 先看 stale 数
$K index       # 增量：按 size+mtime 短路，再用 SHA-256 判重；删除源文件会同步移除
```

- 新增 PDF 后**先 `index` 再检索**，否则新文件不可见（本 skill 建立时已补录 2026-10-23 的两篇）。
- 已知 1 篇坏文件：`📚英文书籍/Dan Stefanica - A Primer for the Mathematics of Financial Engineering...pdf`（xref 损坏），`index` 后 `failed=1`、`errors=1` 属正常，不要试图"修索引"。
- 删 `.fin-kb/knowledge.sqlite3` 后 `index` 会全量重建（几分钟，5.4 万页），原始 PDF 不受影响。
- 索引进程可安全重跑；中途 Ctrl-C 已提交的分片有效，重跑会继续补齐。

## 常见坑

1. **`context --max-chars` 太小 → 输出 0 字节**：单块约 2200 字符，脚本在"首块超预算"时直接 `break`，什么都不打印（实测 `--max-chars 1200` 输出为空）。保持 ≥ 3000，本 skill 的 `kb` 已兜底（默认 8000，传小了会提示并提到 3000）。
2. `--max-chars` 是**总预算**，不是每块大小；想要更多篇就调大同时限制 `--limit`。
3. `serve` 的返回是**单行 JSON 数组**（不是 JSONL 逐条），只有 `search` / `stats` 两个 op；长驻进程查询共享一个 sqlite 连接，适合反复查。
4. `search` 在 FTS 命中不足 `limit` 时用 `LIKE '%整串%'` 补，所以**整串带空格时补不到**（含空格即匹配失败）；这也解释了为什么短词更稳。
5. 库在 btrfs 本地盘（`/data3`），不是 SMB，但 `/data3` 是 systemd automount，长时间空闲后首次访问会有秒级挂载延迟；`kb` 包装脚本会明确报"找不到 kb.py"。
6. 别对 `knowledge.sqlite3` 做 `VACUUM` 或并发写；需要清理就删库重建。
7. 不要把研报 PDF 复制进 skill 目录或 git 仓库（版权 + 体积），引用一律用相对路径。

## 库地图

完整目录清单（84 个顶层条目 + 各系列文档数）见 `references/library-map.md`；它由 `scripts/library_map.py` 从索引库统计生成，大批新增/删除后跑 `python3 scripts/library_map.py --write` 刷新（不带 `--write` 只打到 stdout），别手改。速记：

- 因子方法论主力：`1.华泰多因子系列`(13)、`2.华泰人工智能系列`(64)、`3.渤海`(14)、`4.中信`(14)、`5.星火`(14)、`6.广发多因子`(46)、`9.国盛`(20)、`10/11.海通选股因子`(83+24)、`12.长江基础因子`(12)。
- 高频/深度学习：`7.广发高频数据因子`(7)、`8.广发深度学习`(6)。
- 专题：`13.逐鹿Alpha`(19)、`德邦小市值专题`(5)、`14.国债期货研究框架`(6)。
- 综述：根目录 2021–2026 各年度《中国量化投资/量化科技白皮书》、《IC指增白皮书》。
- 英文书与 NBER 论文：`📚英文书籍`(85)。
- 与选股无关：`0.个人证券`、`币`。

## 不做什么

- 不修改、移动、重命名任何 PDF；不在库内写笔记（索引目录 `.fin-kb` 除外）。
- 不把研报结论包装成投资建议或实时数据。
- 不编造页码、标题或未检索到的观点；检索为空就如实说"库里没找到"，并给出换词建议。
