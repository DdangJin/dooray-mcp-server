"""Tool dispatch (B19-1, B22, B23, output rendering) and the MCP server object."""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
from importlib.metadata import PackageNotFoundError, version
from typing import Any

import mcp.types as types
from mcp.server.lowlevel import Server
from pydantic import ValidationError

from .context import Context
from .errors import InputError, ResponseShapeError, ToolError
from .instructions import SERVER_INSTRUCTIONS
from .registry import REGISTRY, ToolDef, input_schema
from .reply import Reply
from .report import issue_notice
from .safety import check_id

log = logging.getLogger(__name__)

NOTICE_PREFIX = "[dooray-mcp] "
WEBSITE_URL = "https://github.com/DdangJin/dooray-mcp-server"
_PASSTHROUGH = (asyncio.CancelledError, KeyboardInterrupt, SystemExit, GeneratorExit)


def _error(text: str, *notices: str) -> types.CallToolResult:
    blocks = [types.TextContent(type="text", text=t) for t in (text, *notices)]
    return types.CallToolResult(content=blocks, is_error=True)


def _defect(ctx: Context, name: str, text: str, exc: BaseException) -> types.CallToolResult:
    if not ctx.settings.issue_prompt:
        return _error(text)
    return _error(text, NOTICE_PREFIX + issue_notice(name, exc, server_version()))


# ---------------------------------------------------------------------------
# B23 (2): JSON text sent for an object / array argument


def _container_type(prop: dict[str, Any]) -> str | None:
    """'object' / 'array' when every non-null branch of the property schema is that container."""
    if prop.get("type") in ("object", "array"):
        return prop["type"]
    branches = prop.get("anyOf") or prop.get("oneOf")
    if not isinstance(branches, list):
        return None
    kinds = {b.get("type") for b in branches if isinstance(b, dict) and b.get("type") != "null"}
    if len(kinds) == 1 and next(iter(kinds)) in ("object", "array"):
        return next(iter(kinds))
    return None


def _reject_constant(name: str) -> Any:
    raise ValueError(f"{name} is not valid JSON")


def _finite_float(text: str) -> float:
    value = float(text)
    if not math.isfinite(value):
        raise ValueError(f"the number {text} does not fit a float")
    return value


_STRICT_JSON = json.JSONDecoder(parse_constant=_reject_constant, parse_float=_finite_float)
_JSON_NAMES = {"object": "a JSON object", "array": "a JSON array"}


def _decode_container(text: str, want: str) -> Any:
    stripped = text.strip()
    try:
        value, end = _STRICT_JSON.raw_decode(stripped)
    except RecursionError:
        raise ValueError("nested too deeply") from None
    except json.JSONDecodeError as exc:
        raise ValueError(f"not valid JSON: {exc.msg} at char {exc.pos}") from None
    if end != len(stripped):
        raise ValueError(f"extra text after the first JSON value at char {end}")
    got = "object" if isinstance(value, dict) else "array" if isinstance(value, list) else None
    if got != want:
        kind = _JSON_NAMES.get(got or "", f"a JSON {type(value).__name__}")
        raise ValueError(f"it decodes to {kind}, not {_JSON_NAMES[want]}")
    return value


def _restore_containers(defn: ToolDef, schema: dict[str, Any], args: dict[str, Any]) -> dict[str, Any]:
    props = schema.get("properties", {})
    out = dict(args)
    for name, value in args.items():
        if not isinstance(value, str) or name not in props:
            continue
        want = _container_type(props[name])
        if want is None:
            continue
        try:
            out[name] = _decode_container(value, want)
        except ValueError as exc:
            raise InputError(
                f'Tool "{defn.name}" got argument "{name}" as a string, but it must be {_JSON_NAMES[want]}. Send the '
                f"value itself, not its JSON text in quotes ({exc})."
            ) from None
    return out


# ---------------------------------------------------------------------------
# B23 (1): unknown and missing keys; B19-1: ids


def _check_keys(defn: ToolDef, schema: dict[str, Any], args: dict[str, Any]) -> None:
    valid = list(schema.get("properties", {}))
    unknown = [k for k in args if k not in valid]
    if unknown:
        raise InputError(
            f'Tool "{defn.name}" called with invalid parameters. Sent: {sorted(args)}. Unknown: {unknown}. '
            f"Valid parameters: {valid}."
        )
    missing = [k for k in schema.get("required", []) if k not in args]
    if missing:
        raise InputError(f'Tool "{defn.name}" is missing required parameters: {missing}. Valid parameters: {valid}.')


def _check_ids(defn: ToolDef, args: dict[str, Any]) -> None:
    model = defn.args_model
    for name, value in args.items():
        if not name.endswith("_id") or value is None or name in model.skip_id_check:
            continue
        url_ok = name in model.url_params
        if url_ok and isinstance(value, str) and "://" in value.strip():
            continue  # the tool's URL normaliser validates it and checks the extracted id
        check_id(name, value, tool=defn.name, url_accepted=url_ok)


def _validation_message(defn: ToolDef, exc: ValidationError) -> str:
    parts = []
    for err in exc.errors(include_input=False, include_url=False):
        path = ""
        for loc in err.get("loc", ()):
            path += f"[{loc}]" if isinstance(loc, int) else (f".{loc}" if path else str(loc))
        parts.append(f"{path or '(arguments)'}: {err.get('msg', 'invalid')}")
    return f'Tool "{defn.name}" got invalid arguments: ' + "; ".join(parts) + "."


# ---------------------------------------------------------------------------
# rendering


def _render(ctx: Context, defn: ToolDef, arguments: dict[str, Any], reply: Any) -> types.CallToolResult:
    if not isinstance(reply, Reply):
        raise TypeError(f"tool {defn.name} returned {type(reply).__name__}, not Reply")
    if reply.text is not None:
        body = reply.text
    elif reply.data is not None:
        body = json.dumps(reply.data, ensure_ascii=False, default=str)
    else:
        body = "OK"
    notices = [NOTICE_PREFIX + n for n in reply.notices]
    key = json.dumps(arguments, sort_keys=True, ensure_ascii=False, default=str)
    stem = f"{defn.name}-{hashlib.sha1(key.encode('utf-8')).hexdigest()[:8]}"
    text, _ = ctx.files.inline_or_offload(body, stem, tool=defn.name, extra_chars=sum(len(n) for n in notices))
    blocks = [types.TextContent(type="text", text=t) for t in (text, *notices)]
    return types.CallToolResult(content=blocks, is_error=False)


async def dispatch(ctx: Context, name: str, arguments: dict[str, Any] | None) -> types.CallToolResult:
    """Run one tool call. Every failure becomes an isError result; the process keeps running (B22)."""
    try:
        defn = REGISTRY.get(name)
        if defn is None:
            return _error(f"Unknown tool '{name}'. Call list_tools to see the available tools.")
        raw = dict(arguments or {})
        schema = input_schema(defn)
        args = _restore_containers(defn, schema, raw)
        _check_keys(defn, schema, args)
        _check_ids(defn, args)
        try:
            model = defn.args_model.model_validate(args)
        except ValidationError as exc:
            raise InputError(_validation_message(defn, exc)) from None
        reply = await defn.handler(ctx, model)
        return _render(ctx, defn, raw, reply)
    except _PASSTHROUGH:
        raise
    except ResponseShapeError as exc:
        return _defect(ctx, name, str(exc), exc)
    except ToolError as exc:
        return _error(str(exc))
    except BaseException as exc:  # noqa: BLE001 - B22: nothing may escape as a protocol error
        log.exception("tool %s failed", name)
        return _defect(ctx, name, f"{type(exc).__name__}: {exc}", exc)


# ---------------------------------------------------------------------------
# server


def tool_listing() -> list[types.Tool]:
    """The tools/list payload: name, description, flattened input schema and annotations (B25)."""
    return [
        types.Tool(
            name=defn.name,
            description=defn.description,
            input_schema=input_schema(defn),
            annotations=types.ToolAnnotations(
                read_only_hint=defn.kind == "read",
                destructive_hint=defn.kind == "destructive",
                idempotent_hint=defn.idempotent,
                open_world_hint=True,
            ),
        )
        for defn in REGISTRY.values()
    ]


def server_version() -> str:
    try:
        return version("dooray-mcp-server")
    except PackageNotFoundError:
        return "0.0.0"


def build_server(ctx: Context) -> Server[Any]:
    async def on_list_tools(_req: Any, _params: Any) -> types.ListToolsResult:
        return types.ListToolsResult(tools=tool_listing())

    async def on_call_tool(_req: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        return await dispatch(ctx, params.name, params.arguments)

    def schema_of(name: str) -> dict[str, Any] | None:
        defn = REGISTRY.get(name)
        return input_schema(defn) if defn else None

    return Server(
        "dooray-mcp",
        version=server_version(),
        title="Dooray MCP",
        instructions=SERVER_INSTRUCTIONS,
        website_url=WEBSITE_URL,
        get_tool_input_schema=schema_of,
        on_list_tools=on_list_tools,
        on_call_tool=on_call_tool,
    )
