"""What a tool handler returns; ``dispatch`` renders it into a CallToolResult."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class Reply:
    """``text`` (if set) is the body verbatim; otherwise ``data`` is rendered as compact JSON
    (``None`` and no text gives "OK"). Each notice becomes its own "[dooray-mcp] "-prefixed block."""

    data: Any = None
    notices: list[str] = field(default_factory=list)
    text: str | None = None


def list_reply(result: Any, total_count: int | None, notices: list[str] | None = None) -> Reply:
    """D1 list shape: ``{"totalCount": N, "items": result}`` when the API sent totalCount, else ``result`` as is.
    Pair with ``DoorayHttp.get_page``."""
    data = result if total_count is None else {"totalCount": total_count, "items": result if result is not None else []}
    return Reply(data=data, notices=list(notices or []))
