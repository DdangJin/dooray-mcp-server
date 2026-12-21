"""The issue-report notice: only for this server's own defects, and its link carries allowlisted fields only."""

from urllib.parse import parse_qs, urlsplit

import pytest
from conftest import Recorder, api_fail, call_tool, make_ctx, texts

from dooray_mcp import registry
from dooray_mcp.errors import GuardRefusal, InputError, ResponseShapeError
from dooray_mcp.registry import NoArgs, tool
from dooray_mcp.report import DIAGNOSTIC_CODES, ISSUE_URL, diagnostic_code

SECRET_BITS = [
    "dooray-api abcd1234efgh5678",
    "someone@example.com",
    "https://intranet.example.internal/wiki/42",
    "9000000000000000777",
    "/Users/someone/private/notes.md",
]
LEAKY = " ".join(SECRET_BITS)


class _Weird(Exception):
    pass


def _register(name, exc):
    async def handler(ctx, args: NoArgs):
        raise exc

    tool(name, kind="read", description="test tool")(handler)


@pytest.fixture
def raising_tool():
    added = []

    def make(exc):
        name = f"zz_test_raise_{len(added)}"
        _register(name, exc)
        added.append(name)
        return name

    yield make
    for name in added:
        registry.REGISTRY.pop(name, None)


def _link(result):
    notice = next(t for t in texts(result)[1:] if ISSUE_URL in t)
    url = notice[notice.index(ISSUE_URL):].split()[0].rstrip(".)")
    return notice, url


@pytest.mark.parametrize(
    "exc, code",
    [
        (KeyError(LEAKY), "E-INTERNAL-KeyError"),
        (TypeError(LEAKY), "E-INTERNAL-TypeError"),
        (_Weird(LEAKY), "E-INTERNAL-other"),
        (ResponseShapeError(LEAKY), "E-SHAPE"),
    ],
)
def test_a_defect_gets_a_notice_whose_link_holds_no_error_text(tmp_path, raising_tool, exc, code):
    name = raising_tool(exc)
    result = call_tool(make_ctx(Recorder(), tmp_path), name, {})
    assert result.is_error
    notice, url = _link(result)
    assert "Ask the user" in notice
    for bit in SECRET_BITS:
        assert bit not in url and bit.replace(" ", "+") not in url
    query = parse_qs(urlsplit(url).query)
    body = query["body"][0]
    assert code in body and name in body and code in query["title"][0]
    assert code in DIAGNOSTIC_CODES


def test_the_link_carries_only_the_allowlisted_fields(tmp_path, raising_tool):
    name = raising_tool(ValueError(LEAKY))
    _, url = _link(call_tool(make_ctx(Recorder(), tmp_path), name, {}))
    query = parse_qs(urlsplit(url).query)
    assert set(query) == {"title", "body", "labels"}
    fields = [line.split(":", 1)[0].strip("- ") for line in query["body"][0].splitlines() if line.startswith("- ")]
    assert fields == ["server", "tool", "code", "python", "mcp", "os"]


@pytest.mark.parametrize(
    "exc",
    [GuardRefusal(LEAKY), InputError(LEAKY)],
)
def test_guards_and_bad_arguments_get_no_notice(tmp_path, raising_tool, exc):
    result = call_tool(make_ctx(Recorder(), tmp_path), raising_tool(exc), {})
    assert result.is_error and not any(ISSUE_URL in t for t in texts(result))


def test_dooray_api_failures_get_no_notice(tmp_path):
    rec = Recorder({"GET /project/v1/projects/9000000000000000100": api_fail(500, -1, "busy")})
    result = call_tool(make_ctx(rec, tmp_path), "project_get", {"project_id": "9000000000000000100"})
    assert result.is_error and not any(ISSUE_URL in t for t in texts(result))


def test_unknown_tool_gets_no_notice(tmp_path):
    result = call_tool(make_ctx(Recorder(), tmp_path), "no_such_tool", {})
    assert result.is_error and not any(ISSUE_URL in t for t in texts(result))


def test_the_operator_can_turn_the_notice_off(tmp_path, raising_tool):
    name = raising_tool(KeyError("x"))
    result = call_tool(make_ctx(Recorder(), tmp_path, issue_prompt=False), name, {})
    assert result.is_error and len(texts(result)) == 1


def test_the_error_text_itself_still_reaches_the_caller(tmp_path, raising_tool):
    result = call_tool(make_ctx(Recorder(), tmp_path), raising_tool(KeyError("missing-key")), {})
    assert "missing-key" in texts(result)[0]


def test_settings_read_the_opt_out():
    from dooray_mcp.settings import Settings

    assert Settings.from_env({}, "t").issue_prompt is True
    assert Settings.from_env({"DOORAY_MCP_ISSUE_PROMPT": "0"}, "t").issue_prompt is False
    assert Settings.from_env({"DOORAY_MCP_ISSUE_PROMPT": "false"}, "t").issue_prompt is False


def test_diagnostic_code_never_echoes_an_unlisted_class_name():
    class SecretLookingName_ab12cd34(Exception):  # noqa: N801
        pass

    assert diagnostic_code(SecretLookingName_ab12cd34("x")) == "E-INTERNAL-other"
