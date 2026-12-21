"""Tool registry: the ``@tool`` decorator, argument model base class and input schemas."""

from __future__ import annotations

import copy
import inspect
import re
import typing
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, ClassVar, Literal

from pydantic import BaseModel, ConfigDict

Kind = Literal["read", "write", "destructive"]
_KINDS = ("read", "write", "destructive")
_SNAKE = re.compile(r"^[a-z][a-z0-9]*(?:_[a-z0-9]+)*$")


class Args(BaseModel):
    """Base for every argument model, nested ones included (each needs extra="forbid" itself).

    ``url_params``: top-level ``*_id`` arguments that may carry a Dooray URL; dispatch skips its
    id character check for a value containing "://" and the tool must unwrap the URL and call
    ``safety.check_id`` on the extracted id. ``skip_id_check``: ``*_id`` arguments that are not
    put into a URL path at all (dispatch never checks them)."""

    model_config = ConfigDict(extra="forbid", coerce_numbers_to_str=True)

    url_params: ClassVar[frozenset[str]] = frozenset()
    skip_id_check: ClassVar[frozenset[str]] = frozenset()


# Argument model for tools that take no arguments (no docstring: it would become a schema description).
class NoArgs(Args):
    pass


Handler = Callable[[Any, Any], Awaitable[Any]]


@dataclass(frozen=True)
class ToolDef:
    name: str
    description: str
    args_model: type[Args]
    handler: Handler
    kind: Kind
    idempotent: bool
    _schema: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


REGISTRY: dict[str, ToolDef] = {}


def _args_model_of(fn: Handler) -> type[Args]:
    params = list(inspect.signature(fn).parameters.values())
    if len(params) != 2:
        raise ValueError(f"tool handler {fn.__qualname__} must take exactly (ctx, args)")
    annotation = params[1].annotation
    if isinstance(annotation, str):
        try:
            annotation = typing.get_type_hints(fn).get(params[1].name)
        except NameError:
            annotation = eval(annotation, fn.__globals__)  # noqa: S307 - the handler's own annotation
    model = annotation
    if not (inspect.isclass(model) and issubclass(model, Args)):
        raise ValueError(f"tool handler {fn.__qualname__}: the args parameter must be annotated with an Args subclass")
    return model


def tool(name: str, *, kind: Kind, description: str, idempotent: bool = False) -> Callable[[Handler], Handler]:
    """Register ``async def handler(ctx: Context, args: SomeArgs) -> Reply`` under ``name``.

    Read tools are always idempotent; for write/destructive tools pass ``idempotent`` explicitly."""
    if not _SNAKE.match(name):
        raise ValueError(f"tool name {name!r} must be snake_case")
    if kind not in _KINDS:
        raise ValueError(f"tool {name!r}: kind must be one of {_KINDS}")
    if not description or not description.strip():
        raise ValueError(f"tool {name!r} needs a description")

    def decorator(fn: Handler) -> Handler:
        if name in REGISTRY:
            raise ValueError(f"duplicate tool name {name!r}")
        model = _args_model_of(fn)
        defn = ToolDef(
            name=name,
            description=description.strip(),
            args_model=model,
            handler=fn,
            kind=kind,
            idempotent=True if kind == "read" else idempotent,
        )
        schema = input_schema(defn)
        bad = [p for p in schema.get("properties", {}) if not _SNAKE.match(p)]
        if bad:
            raise ValueError(f"tool {name!r}: argument names must be snake_case: {bad}")
        REGISTRY[name] = defn
        return fn

    return decorator


# ---------------------------------------------------------------------------
# schemas

_SCHEMA_MAPS = ("properties", "patternProperties", "dependentSchemas")
_SCHEMA_LISTS = ("anyOf", "oneOf", "allOf", "prefixItems")
_SCHEMA_ONE = ("items", "additionalProperties", "not", "contains", "propertyNames", "if", "then", "else")


def _inline(node: Any, defs: dict[str, Any], stack: tuple[str, ...]) -> Any:
    if not isinstance(node, dict):
        return node
    ref = node.get("$ref")
    if isinstance(ref, str):
        name = ref.rsplit("/", 1)[-1]
        if name in stack:
            raise ValueError(f"recursive schema reference {ref!r} cannot be inlined")
        target = _inline(defs[name], defs, (*stack, name))
        merged = {k: v for k, v in node.items() if k != "$ref"}
        return {**target, **_inline(merged, defs, stack)} if merged else target
    out: dict[str, Any] = {}
    for key, value in node.items():
        if key == "$defs":
            continue
        if key == "title" and isinstance(value, str):
            continue
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            out[key] = {k: _inline(v, defs, stack) for k, v in value.items()}
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            out[key] = [_inline(v, defs, stack) for v in value]
        elif key in _SCHEMA_ONE and isinstance(value, dict):
            out[key] = _inline(value, defs, stack)
        else:
            out[key] = copy.deepcopy(value)
    return out


def flatten_schema(schema: dict[str, Any]) -> dict[str, Any]:
    """Inline every ``$ref`` from ``$defs`` and drop generated titles; no ``$ref`` remains."""
    defs = schema.get("$defs", {})
    flat = _inline(schema, defs, ())
    flat.setdefault("type", "object")
    flat.setdefault("properties", {})
    return flat


def input_schema(defn: ToolDef) -> dict[str, Any]:
    """The tool's JSON input schema with all ``$ref`` inlined (cached per tool)."""
    if not defn._schema:
        defn._schema.update(flatten_schema(defn.args_model.model_json_schema()))
    return defn._schema
