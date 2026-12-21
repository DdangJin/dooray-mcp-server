"""Shared test helpers. Import them with ``from conftest import make_ctx, api_ok, ...``.

No test touches the network: every Context is built on ``httpx.MockTransport``."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from dooray_mcp.app import dispatch
from dooray_mcp.context import Context
from dooray_mcp.files import FileGate
from dooray_mcp.http import DoorayHttp
from dooray_mcp.ledger import Ledger
from dooray_mcp.settings import Settings

Handler = Callable[[httpx.Request], httpx.Response]

# Key-like test data is assembled at run time so secret scanners never see a literal key block.
KEY_MATERIAL = "A" * 30 + "b/+" * 10


def pem_block(kind: str = "RSA ", *, label: str = "PRIVATE KEY", material: bool = True) -> str:
    """A PEM-shaped block: ``-----BEGIN <kind><label>-----`` plus (optionally) base64-like lines."""
    dashes = "-" * 5
    lines = [f"{dashes}BEGIN {kind}{label}{dashes}"]
    if material:
        lines += [KEY_MATERIAL, KEY_MATERIAL]
    lines.append(f"{dashes}END {kind}{label}{dashes}")
    return "\n".join(lines)


def make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "token": "test-token",
        "scratch_dir": tmp_path / "scratch",
    }
    values.update(overrides)
    return Settings(**values)


def make_ctx(handler: Handler, tmp_path: Path, *, imap: Any = None, ledger: Ledger | None = None,
             **settings_overrides: Any) -> Context:
    """A Context whose HTTP goes to ``handler``. Keyword arguments other than ``imap``/``ledger`` override
    Settings fields (e.g. ``inline_max_chars=100``, ``output_roots=(tmp_path,)``)."""
    settings = make_settings(tmp_path, **settings_overrides)
    http = DoorayHttp(settings, transport=httpx.MockTransport(handler))
    return Context(settings=settings, http=http, ledger=ledger or Ledger(), files=FileGate(settings), imap=imap)


def api_ok(result: Any = None, total_count: int | None = None, **headers: str) -> httpx.Response:
    body: dict[str, Any] = {"header": {"isSuccessful": True, "resultCode": 0, "resultMessage": ""}, "result": result}
    if total_count is not None:
        body["totalCount"] = total_count
    return httpx.Response(200, json=body, headers=headers or None)


def api_fail(status: int = 404, code: int = -1, message: str = "error", result: Any = None) -> httpx.Response:
    """A Dooray failure envelope: non-2xx, or (status 200) a soft failure with isSuccessful=false."""
    body = {"header": {"isSuccessful": False, "resultCode": code, "resultMessage": message}, "result": result}
    return httpx.Response(status, json=body)


class Recorder:
    """Callable MockTransport handler that records requests and answers from ``routes``.

    ``routes`` maps ``"METHOD /path"`` (path without query) to a Response or to a callable
    ``(request) -> Response``. Unmatched requests answer 599 so a test notices them."""

    def __init__(self, routes: dict[str, Any] | None = None) -> None:
        self.routes = dict(routes or {})
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        answer = self.routes.get(f"{request.method} {request.url.path}")
        if answer is None:
            return httpx.Response(599, text=f"no route for {request.method} {request.url}")
        return answer(request) if callable(answer) else answer

    def calls(self) -> list[str]:
        return [f"{r.method} {r.url.path}" for r in self.requests]


def call_tool(ctx: Context, name: str, arguments: dict[str, Any] | None = None):
    """Synchronously run ``dispatch`` (the same path an MCP client takes)."""
    return asyncio.run(dispatch(ctx, name, arguments))


def texts(result) -> list[str]:
    """Text of every content block of a CallToolResult (body first, then notices)."""
    return [block.text for block in result.content]
