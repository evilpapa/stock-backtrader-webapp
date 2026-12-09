import re
from pathlib import Path
from urllib.parse import unquote, urlsplit


ROOT = Path(__file__).resolve().parents[1]
INLINE_LINK = re.compile(r"\[[^\]\n]+\]\((?:<([^>\n]+)>|([^\s)]+))\)")
FENCED_BLOCK = re.compile(r"^ {0,3}(`{3,}|~{3,})")


def test_project_documentation_links_resolve_inside_repository():
    documents = [ROOT / "AGENTS.md", ROOT / "README.md", *(ROOT / "docs").rglob("*.md")]
    broken = []
    for document in sorted(documents):
        fence = None
        for number, line in enumerate(document.read_text(encoding="utf-8").splitlines(), 1):
            marker = FENCED_BLOCK.match(line)
            if marker:
                delimiter = marker[1]
                if fence is None:
                    fence = delimiter
                elif delimiter.startswith(fence):
                    fence = None
                continue
            if fence:
                continue
            for match in INLINE_LINK.finditer(line):
                target = match[1] or match[2]
                url = urlsplit(target)
                if not url.path or url.netloc or (url.scheme and url.scheme != "file"):
                    continue
                destination = (document.parent / unquote(url.path)).resolve()
                if url.scheme == "file" or not destination.is_relative_to(ROOT) or not destination.exists():
                    broken.append(f"{document.relative_to(ROOT)}:{number}: {target}")
    assert not broken, "\n".join(broken)
