"""Generate the README tool table from the registry.

    uv run python scripts/gen_tools_table.py          # print the table
    uv run python scripts/gen_tools_table.py --write  # replace the block between the README markers
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

import dooray_mcp.tools  # noqa: F401  (registers every tool)
from dooray_mcp.registry import REGISTRY

README = Path(__file__).resolve().parent.parent / "README.md"
START = "<!-- tools:start -->"
END = "<!-- tools:end -->"
KIND_LABEL = {"read": "읽기", "write": "쓰기", "destructive": "삭제·교체"}
SECTION = {
    "common": "공통·주소록",
    "calendar": "캘린더",
    "mail": "메일",
    "tasks": "업무",
    "task_comments": "업무 댓글",
    "task_files": "업무 첨부",
    "projects": "프로젝트",
    "drive": "드라이브",
    "wiki": "위키",
    "reservation": "자원 예약",
    "messenger": "메신저",
}
_SENTENCE_END = re.compile(r"(?<=[.!?])\s")


def _summary(description: str) -> str:
    first = _SENTENCE_END.split(description.strip(), maxsplit=1)[0]
    return first.replace("|", "\\|")


def render() -> str:
    groups: dict[str, list[str]] = {}
    for name in sorted(REGISTRY):
        defn = REGISTRY[name]
        module = defn.handler.__module__.rsplit(".", 1)[-1]
        groups.setdefault(module, []).append(f"| `{name}` | {KIND_LABEL[defn.kind]} | {_summary(defn.description)} |")
    order = [m for m in SECTION if m in groups] + sorted(m for m in groups if m not in SECTION)
    parts = [f"도구 {len(REGISTRY)}개."]
    for module in order:
        title = SECTION.get(module, module)
        parts += ["", f"#### {title}", "", "| 도구 | 종류 | 설명 |", "|---|---|---|", *groups[module]]
    return "\n".join(parts)


def block() -> str:
    return f"{START}\n{render()}\n{END}"


def main(argv: list[str]) -> int:
    if "--write" not in argv:
        print(render())
        return 0
    text = README.read_text()
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END), re.S)
    if not pattern.search(text):
        print(f"{README} has no {START} ... {END} block", file=sys.stderr)
        return 1
    README.write_text(pattern.sub(lambda _m: block(), text))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
