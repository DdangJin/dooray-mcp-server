"""Dispatch: B19-1 id checks, B22 errors as results, B23 argument handling, output rendering, B25 listing."""

import json

import mcp.types as types
import pytest
from conftest import call_tool, make_ctx, texts
from pydantic import Field

from dooray_mcp.app import build_server, tool_listing
from dooray_mcp.errors import GuardRefusal
from dooray_mcp.instructions import SERVER_INSTRUCTIONS
from dooray_mcp.registry import REGISTRY, Args, NoArgs, input_schema, tool
from dooray_mcp.reply import Reply


class Body(Args):
    mimeType: str | None = None  # noqa: N815 - API body objects keep camelCase keys
    content: str


class EchoArgs(Args):
    url_params = frozenset({"task_id"})
    skip_id_check = frozenset({"mail_id"})

    task_id: str = Field(description="Task id or URL.")
    channel_id: str | None = None
    mail_id: str | None = None
    member_ids: list[str] | None = None
    changes: dict | None = None
    items: list[str] | None = None
    body: Body | None = None
    note: str | None = None
    choice: dict | str | None = None


class BadNameArgs(Args):
    taskId: str  # noqa: N815


CALLS: list = []


async def echo(ctx, args: EchoArgs) -> Reply:
    CALLS.append(args)
    return Reply(data=args.model_dump(exclude_none=True), notices=["first notice", "second notice"])


async def boom(ctx, args: NoArgs) -> Reply:
    raise KeyError("x")


async def refuse(ctx, args: NoArgs) -> Reply:
    raise GuardRefusal("t_refuse: read the thing first with t_echo(task_id='1').")


async def plain(ctx, args: NoArgs) -> Reply:
    return Reply(data={"이름": "값"}, text="custom text")


async def nothing(ctx, args: NoArgs) -> Reply:
    return Reply()


async def wrong_type(ctx, args: NoArgs):
    return {"not": "a reply"}


@pytest.fixture(autouse=True)
def tools():
    names = []
    for name, fn, kind, idem in [
        ("t_echo", echo, "write", False),
        ("t_boom", boom, "read", False),
        ("t_refuse", refuse, "destructive", True),
        ("t_plain", plain, "read", False),
        ("t_nothing", nothing, "write", True),
        ("t_wrong", wrong_type, "read", False),
    ]:
        tool(name, kind=kind, description=f"Test tool {name}.", idempotent=idem)(fn)
        names.append(name)
    CALLS.clear()
    yield
    for name in names:
        REGISTRY.pop(name, None)


def ctx_for(tmp_path, **kw):
    return make_ctx(lambda r: pytest.fail(f"unexpected HTTP {r.url}"), tmp_path, **kw)


def test_unknown_tool(tmp_path):
    result = call_tool(ctx_for(tmp_path), "no_such_tool", {})
    expected = "Unknown tool 'no_such_tool'. Call list_tools to see the available tools."
    assert result.is_error and texts(result) == [expected]


def test_success_renders_json_and_prefixed_notices(tmp_path):
    result = call_tool(ctx_for(tmp_path), "t_echo", {"task_id": "9000000000000000001", "note": "한글"})
    assert not result.is_error
    body, *notices = texts(result)
    assert json.loads(body) == {"task_id": "9000000000000000001", "note": "한글"}
    assert "한글" in body
    assert notices == ["[dooray-mcp] first notice", "[dooray-mcp] second notice"]


def test_text_overrides_data_and_none_gives_ok(tmp_path):
    assert texts(call_tool(ctx_for(tmp_path), "t_plain", {})) == ["custom text"]
    assert texts(call_tool(ctx_for(tmp_path), "t_nothing", None)) == ["OK"]


def test_unknown_key_is_refused_without_running(tmp_path):
    result = call_tool(ctx_for(tmp_path), "t_echo", {"task_id": "1", "chnages": {"subject": "x"}})
    text = texts(result)[0]
    assert result.is_error and "Unknown: ['chnages']" in text and "'changes'" in text and "'task_id'" in text
    assert CALLS == []


def test_missing_required_key(tmp_path):
    result = call_tool(ctx_for(tmp_path), "t_echo", {"note": "x"})
    assert result.is_error and "missing required parameters: ['task_id']" in texts(result)[0]


def test_json_text_for_object_argument_is_restored(tmp_path):
    result = call_tool(ctx_for(tmp_path), "t_echo",
                       {"task_id": "1", "changes": ' {"subject": "x"} ', "body": '{"content": "c"}', "items": '["a"]'})
    assert not result.is_error
    assert CALLS[0].changes == {"subject": "x"} and CALLS[0].body.content == "c" and CALLS[0].items == ["a"]


@pytest.mark.parametrize(
    "value, reason",
    [
        ("[1,2]", "decodes to a JSON array, not a JSON object"),
        ('{"a": NaN}', "NaN is not valid JSON"),
        ('{"a": 1e400}', "does not fit a float"),
        ('{"a": 1} trailing', "extra text after the first JSON value at char 8"),
        ("not json", "not valid JSON"),
        ("[" * 100000, "nested too deeply"),
    ],
)
def test_bad_json_text_is_refused(tmp_path, value, reason):
    result = call_tool(ctx_for(tmp_path), "t_echo", {"task_id": "1", "changes": value})
    text = texts(result)[0]
    assert result.is_error and '"changes"' in text and "a JSON object" in text and reason in text
    assert CALLS == []


def test_string_properties_are_never_decoded(tmp_path):
    result = call_tool(ctx_for(tmp_path), "t_echo", {"task_id": "1", "note": '{"a":1}', "choice": '{"a":1}'})
    assert not result.is_error and CALLS[0].note == '{"a":1}' and CALLS[0].choice == '{"a":1}'


def test_id_with_path_characters_is_refused(tmp_path):
    result = call_tool(ctx_for(tmp_path), "t_echo", {"task_id": "1", "channel_id": "../x"})
    text = texts(result)[0]
    assert result.is_error and "channel_id" in text and "'/'" in text and text.startswith("t_echo: ")
    assert CALLS == []


def test_url_param_skips_check_but_others_refuse_urls(tmp_path):
    url = "https://example.dooray.com/project/tasks/9000000000000000001"
    assert not call_tool(ctx_for(tmp_path), "t_echo", {"task_id": url}).is_error
    result = call_tool(ctx_for(tmp_path), "t_echo", {"task_id": "1", "channel_id": url})
    assert result.is_error and "does not take a URL" in texts(result)[0]
    result = call_tool(ctx_for(tmp_path), "t_echo", {"task_id": "a/b"})
    assert result.is_error and "full Dooray URL" in texts(result)[0]


def test_id_types_and_skip_list(tmp_path):
    result = call_tool(ctx_for(tmp_path), "t_echo", {"task_id": True})
    assert result.is_error and "got bool" in texts(result)[0]
    assert not call_tool(ctx_for(tmp_path), "t_echo", {"task_id": 9000000000000000001, "mail_id": "a/b"}).is_error
    assert CALLS[-1].task_id == "9000000000000000001"


def test_validation_error_names_path_not_value(tmp_path):
    secret_value = "do-not-echo-this-value"
    result = call_tool(ctx_for(tmp_path), "t_echo", {"task_id": "1", "body": {"contentt": secret_value}})
    text = texts(result)[0]
    assert result.is_error and "body.contentt" in text and "body.content" in text
    assert secret_value not in text


def test_exceptions_become_error_results(tmp_path):
    ctx = ctx_for(tmp_path)
    boom = texts(call_tool(ctx, "t_boom", {}))
    assert boom[0] == "KeyError: 'x'" and len(boom) == 2 and boom[1].startswith("[dooray-mcp] This failure looks like")
    refused = call_tool(ctx, "t_refuse", {})
    assert refused.is_error and texts(refused) == ["t_refuse: read the thing first with t_echo(task_id='1')."]
    wrong = call_tool(ctx, "t_wrong", {})
    assert wrong.is_error and texts(wrong)[0].startswith("TypeError:")
    assert not call_tool(ctx, "t_plain", {}).is_error


def test_large_output_spills_to_scratch_with_notices_after_pointer(tmp_path):
    ctx = ctx_for(tmp_path, inline_max_chars=60)
    result = call_tool(ctx, "t_echo", {"task_id": "1", "note": "x" * 100})
    pointer, *notices = texts(result)
    assert pointer.startswith("Output of 't_echo' was large (") and "Preview: {" in pointer
    path = pointer.split("saved to: ")[1].split(". Bytes:")[0]
    assert path.startswith(str(tmp_path / "scratch" / "t_echo-")) and path.endswith(".json")
    with open(path, encoding="utf-8") as fh:
        assert json.loads(fh.read())["note"] == "x" * 100
    assert notices == ["[dooray-mcp] first notice", "[dooray-mcp] second notice"]
    second = texts(call_tool(ctx, "t_echo", {"task_id": "1", "note": "x" * 100}))[0]
    assert second.split("saved to: ")[1].split(". Bytes:")[0] != path


def test_notices_count_toward_the_spill_limit(tmp_path):
    body_len = len(json.dumps({"task_id": "1"}))
    ctx = ctx_for(tmp_path, inline_max_chars=body_len + 10)
    assert texts(call_tool(ctx, "t_echo", {"task_id": "1"}))[0].startswith("Output of 't_echo'")
    ctx = ctx_for(tmp_path, inline_max_chars=0)
    assert texts(call_tool(ctx, "t_echo", {"task_id": "1", "note": "x" * 5000}))[0].startswith("{")


def test_listing_annotations_and_flat_schema():
    listing = {t.name: t for t in tool_listing()}
    boom_hints = listing["t_boom"].annotations
    assert (boom_hints.read_only_hint, boom_hints.destructive_hint, boom_hints.idempotent_hint) == (True, False, True)
    refuse_hints = listing["t_refuse"].annotations
    assert (refuse_hints.read_only_hint, refuse_hints.destructive_hint, refuse_hints.idempotent_hint) == (
        False, True, True)
    echo_hints = listing["t_echo"].annotations
    assert (echo_hints.read_only_hint, echo_hints.destructive_hint, echo_hints.idempotent_hint) == (
        False, False, False)
    assert all(t.annotations.open_world_hint is True for t in listing.values())
    schema = listing["t_echo"].input_schema
    dumped = json.dumps(schema)
    assert "$ref" not in dumped and "$defs" not in dumped
    assert schema["required"] == ["task_id"]
    assert schema["properties"]["task_id"]["description"] == "Task id or URL."
    assert "title" not in schema["properties"]["task_id"]
    body_branch = next(b for b in schema["properties"]["body"]["anyOf"] if b.get("type") == "object")
    assert body_branch["properties"]["content"]["type"] == "string"
    wire = types.ListToolsResult(tools=list(listing.values())).model_dump(by_alias=True, exclude_none=True)
    first = wire["tools"][0]
    assert "inputSchema" in first and "readOnlyHint" in first["annotations"]


def test_registration_guards():
    with pytest.raises(ValueError, match="snake_case"):
        tool("t_bad", kind="read", description="x")(_bad_name_handler)
    with pytest.raises(ValueError, match="duplicate"):
        tool("t_echo", kind="write", description="x")(echo)
    with pytest.raises(ValueError, match="snake_case"):
        tool("tBad", kind="read", description="x")
    assert input_schema(REGISTRY["t_boom"]) == {"type": "object", "properties": {}, "additionalProperties": False}


async def _bad_name_handler(ctx, args: BadNameArgs) -> Reply:
    return Reply()


def test_build_server_identity(tmp_path):
    server = build_server(ctx_for(tmp_path))
    assert server.name == "dooray-mcp" and server.title == "Dooray MCP"
    assert server.instructions == SERVER_INSTRUCTIONS
    assert "mermaid" in SERVER_INSTRUCTIONS and "flowchart LR" in SERVER_INSTRUCTIONS
    assert len(SERVER_INSTRUCTIONS) <= 4000
    assert server.version
