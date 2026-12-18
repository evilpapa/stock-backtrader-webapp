#!/usr/bin/env python3
"""Regenerate references/library-map.md from the fin-kb SQLite index.

Counts, sizes and the directory list drift whenever documents are added or
removed, so re-run this after a bulk `kb index` instead of hand-editing the map.

  python3 scripts/library_map.py            # print the markdown to stdout
  python3 scripts/library_map.py --write    # overwrite references/library-map.md
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from pathlib import Path

DEFAULT_DB = Path("/data3/smb/fin-quant-reports/.fin-kb/knowledge.sqlite3")
SKILL_DIR = Path(__file__).resolve().parent.parent
DEFAULT_OUT = SKILL_DIR / "references" / "library-map.md"

# Brokers stored without a 证券/期货 suffix.
BROKER_EXTRA = {"国泰君安", "中国银河", "申万宏源", "太平洋", "Wind金融", "证券其他"}


def is_broker(name: str) -> bool:
    return name in BROKER_EXTRA or (
        (name.endswith("证券") or name.endswith("期货"))
        and not re.match(r"^\d+\.", name)
    )


def table(title: str, items: list[tuple[str, int]]) -> list[str]:
    out = [f"## {title}", "", "| 目录 | 文档数 |", "| --- | --- |"]
    out += [f"| {k} | {v} |" for k, v in items]
    out.append("")
    return out


def build(db: Path) -> str:
    conn = sqlite3.connect(str(db))
    rows = dict(conn.execute(
        "select substr(path,1,instr(path||'/','/')-1) d, count(*) n "
        "from documents group by d"
    ).fetchall())
    ok = conn.execute("select count(*) from documents where status='ok'").fetchone()[0]
    err = conn.execute("select count(*) from documents where status='error'").fetchone()[0]
    pages = conn.execute("select sum(pages) from documents").fetchone()[0] or 0
    chunks = conn.execute("select count(*) from chunks").fetchone()[0]

    series = sorted((kv for kv in rows.items() if re.match(r"^\d+\.", kv[0])),
                    key=lambda kv: int(kv[0].split(".")[0]))
    books = [kv for kv in rows.items() if "英文书籍" in kv[0]]
    brokers = sorted((kv for kv in rows.items() if is_broker(kv[0])),
                     key=lambda kv: (-kv[1], kv[0]))
    used = {k for k, _ in series + books + brokers}
    others = sorted((kv for kv in rows.items() if kv[0] not in used),
                    key=lambda kv: (-kv[1], kv[0]))

    out = [
        "# 研报库地图（自动生成，勿手改）",
        "",
        "由 `scripts/library_map.py` 统计索引库生成；新增/删除文档后重跑它，不要手改本篇。",
        "",
        f"根目录 `/data3/smb/fin-quant-reports`：**{ok}** 篇可检索文档，"
        f"{chunks:,} 个文本块，约 {pages:,} 页，{len(rows)} 个顶层条目"
        f"（另有 {err} 篇损坏 PDF 无法抽取）。",
        "",
    ]
    out += table("编号系列（因子/机器学习方法论主力）", series)
    out += table("券商研究（按机构存放的专题报告）", brokers)
    out += ["## 英文书籍 / 文献", ""]
    out += [f"- {k} — {v} 篇（金融工程、组合优化、Reinforcement Learning "
            f"for Finance 等教材与 NBER 论文）" for k, v in books]
    out += [""]
    out += table("其他条目", others)
    out += [
        "## 常用定位",
        "",
        "- 多因子模型体系：`1.华泰多因子系列`、`3.渤海多因子模型研究系列`、`4.中信因子深度研究系列`、"
        "`5.星火多因子专题报告`、`6.广发多因子系列`、`9.国盛多因子系列`、`10/11.海通选股因子系列`、"
        "`12.长江证券-基础因子研究`",
        "- 机器学习 / AI 选股：`2.华泰人工智能系列`（含过拟合、GAN、树模型等）、"
        "`8.广发深度学习研究报告`、`7.广发高频数据因子研究系列`",
        "- Alpha / 小市值 / 行业轮动专题：`13.逐鹿Alpha专题报告`、`德邦小市值专题`、"
        "`14.国债期货研究框架`（利率与国债期货框架）",
        "- 市场年度综述：根目录 `2021~2026 年度中国量化投资/量化科技白皮书`、`IC指增白皮书`",
        "- 英文原典：`📚英文书籍`（其中 *A Primer for the Mathematics of Financial "
        "Engineering* 的 xref 已损坏，无法抽取）",
        "- 无关研究内容：`0.个人证券`（个人账户材料）、`币`（稳定币报告）",
        "",
        "> 命名习惯：新入库多为 `YYYY-MM-DD_券商_标题.pdf`，早期系列报告只有标题；按关键词检索，不要按文件名猜。",
    ]
    return "\n".join(out) + "\n"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--write", action="store_true",
                    help="覆盖 references/library-map.md（默认只打印到 stdout）")
    a = ap.parse_args()
    if not a.db.is_file():
        print(f"索引库不存在：{a.db}（先跑 kb index）", file=sys.stderr)
        return 2
    md = build(a.db)
    if a.write:
        a.out.parent.mkdir(parents=True, exist_ok=True)
        a.out.write_text(md, encoding="utf-8")
        print(f"已写入 {a.out}（{len(md)} 字符）")
    else:
        sys.stdout.write(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
