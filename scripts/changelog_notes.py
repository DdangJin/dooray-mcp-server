"""Print the CHANGELOG.md section of one version (the release notes).

    uv run python scripts/changelog_notes.py 0.2.0      # or v0.2.0

Exit code 1 when CHANGELOG.md has no '## [<version>]' section or the section is empty.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

CHANGELOG = Path(__file__).resolve().parent.parent / "CHANGELOG.md"


def section(text: str, version: str) -> str | None:
    """Body under '## [version]' (any trailing date allowed) up to the next '## [' heading, trimmed."""
    version = version.removeprefix("v")
    heading = re.compile(rf"^## \[{re.escape(version)}\](?:\s.*)?$", re.MULTILINE)
    found = heading.search(text)
    if found is None:
        return None
    rest = text[found.end():]
    nxt = re.search(r"^## \[", rest, re.MULTILINE)
    body = (rest[: nxt.start()] if nxt else rest).strip()
    return body or None


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__, file=sys.stderr)
        return 2
    body = section(CHANGELOG.read_text(encoding="utf-8"), argv[1])
    if body is None:
        print(f"CHANGELOG.md has no notes for {argv[1]}", file=sys.stderr)
        return 1
    print(body)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
