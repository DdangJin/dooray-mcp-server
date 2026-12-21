"""Messenger tools (B15, B16, B19, B21-B23, D11)."""

from __future__ import annotations

import json

import httpx
from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, pem_block, texts

import dooray_mcp.tools  # noqa: F401  registers every tool
from dooray_mcp.registry import REGISTRY

BASE = "/messenger/v1"
CH = "9000000000000000010"
LOG = "9000000000000000020"
MEMBER = "9000000000000000030"

MESSENGER_TOOLS = [
    "channel_list",
    "channel_create",
    "channel_join",
    "channel_leave",
    "message_list",
    "message_send",
    "message_update",
    "message_delete",
]


def run(tmp_path, routes, name, args, **settings):
    rec = Recorder(routes)
    ctx = make_ctx(rec, tmp_path, **settings)
    return rec, call_tool(ctx, name, args)


def body_of(result):
    return json.loads(texts(result)[0])


def query_of(request):
    return dict(request.url.params)


def msg(log_id, member=None, text="hi"):
    item = {"id": str(log_id), "type": "NORMAL", "text": text}
    if member:
        item["sender"] = {"type": "member", "member": {"organizationMemberId": member}}
    return item


def sequence(*answers):
    """Route handler that answers successive calls with successive responses."""
    queue = list(answers)

    def handler(request: httpx.Request) -> httpx.Response:
        return queue.pop(0)

    return handler


def test_kinds_and_message_list_sentence():
    kinds = {n: REGISTRY[n].kind for n in MESSENGER_TOOLS}
    assert kinds == {
        "channel_list": "read",
        "channel_create": "write",
        "channel_join": "write",
        "channel_leave": "destructive",
        "message_list": "read",
        "message_send": "write",
        "message_update": "write",
        "message_delete": "destructive",
    }
    assert "This read path is not listed in the official API documentation and may change." in (
        REGISTRY["message_list"].description
    )
    for name in MESSENGER_TOOLS:
        assert "mermaid" not in REGISTRY[name].description.lower()  # B24: messenger is plain text


# ---------------------------------------------------------------------------
# channels


def test_channel_list_slims_users_into_participants(tmp_path):
    channels = [
        {
            "id": CH,
            "title": "",
            "type": "direct",
            "users": {"participants": [{"organizationMemberId": MEMBER, "name": "Kim", "extra": 1}, {"id": "7"}, "x"]},
            "me": {"role": "member"},
        },
        {"id": "2", "users": {}},
        {"id": "3", "users": None},
        {"id": "4"},
        {"id": "5", "users": {"participants": [{"foo": "bar"}]}},
    ]
    rec, res = run(tmp_path, {f"GET {BASE}/channels": api_ok(channels)}, "channel_list", {})
    assert rec.calls() == [f"GET {BASE}/channels"] and not rec.requests[0].url.params
    data = body_of(res)
    assert data[0] == {
        "id": CH,
        "title": "",
        "type": "direct",
        "me": {"role": "member"},
        "participants": [{"organizationMemberId": MEMBER, "name": "Kim"}, {"organizationMemberId": "7"}, "x"],
    }
    assert data[1] == {"id": "2", "participants": []}
    assert data[2] == {"id": "3"}
    assert data[3] == {"id": "4", "participants": []}
    assert data[4]["participants"] == [{"foo": "bar"}]


def test_channel_list_non_list_result(tmp_path):
    _, res = run(tmp_path, {f"GET {BASE}/channels": api_ok({})}, "channel_list", {})
    assert res.is_error and "expected a list of channels" in texts(res)[0]


def test_channel_create_with_member_ids_and_text(tmp_path):
    rec, res = run(
        tmp_path,
        {f"POST {BASE}/channels": api_ok({"id": CH})},
        "channel_create",
        {"member_ids": [MEMBER, "9000000000000000031"], "text": "hello"},
    )
    assert not res.is_error
    assert query_of(rec.requests[0]) == {"idType": "member-id"}
    assert json.loads(rec.requests[0].content) == {"memberIds": [MEMBER, "9000000000000000031"], "text": "hello"}
    assert body_of(res) == {"id": CH}


def test_channel_create_with_emails_and_no_text(tmp_path):
    rec, res = run(
        tmp_path,
        {f"POST {BASE}/channels": api_ok({"id": CH})},
        "channel_create",
        {"member_ids": ["first.last+x@example.com"], "id_type": "email"},
    )
    assert not res.is_error  # B19: '@', '.', '+' are fine in a body value
    assert query_of(rec.requests[0]) == {"idType": "email"}
    assert json.loads(rec.requests[0].content) == {"memberIds": ["first.last+x@example.com"]}


def test_channel_create_rejects_unknown_id_type_and_secret(tmp_path):
    rec, res = run(tmp_path, {}, "channel_create", {"member_ids": [MEMBER], "id_type": "name"})
    assert res.is_error and "id_type must be 'member-id' or 'email'." in texts(res)[0] and rec.requests == []
    rec, res = run(tmp_path, {}, "channel_create", {"member_ids": [MEMBER], "text": pem_block()})  # B15
    assert res.is_error and rec.requests == []


def test_channel_join_and_leave(tmp_path):
    rec, res = run(
        tmp_path, {f"POST {BASE}/channels/{CH}/members/join": api_ok(None)}, "channel_join", {"channel_id": CH}
    )
    assert not res.is_error and rec.calls() == [f"POST {BASE}/channels/{CH}/members/join"]
    assert rec.requests[0].content == b""
    assert body_of(res) == {"ok": True}
    rec, res = run(
        tmp_path, {f"POST {BASE}/channels/{CH}/members/leave": api_ok(None)}, "channel_leave", {"channel_id": CH}
    )
    assert not res.is_error and rec.calls() == [f"POST {BASE}/channels/{CH}/members/leave"]


def test_channel_join_api_error_is_in_band(tmp_path):  # B21/B22
    _, res = run(
        tmp_path,
        {f"POST {BASE}/channels/{CH}/members/join": api_fail(401, -1, "nope")},
        "channel_join",
        {"channel_id": CH},
    )
    assert res.is_error


# ---------------------------------------------------------------------------
# message_list


LOGS = f"GET {BASE}/channels/{CH}/logs"


def test_message_list_default_is_newest_first_single_request(tmp_path):
    items = [msg(30), msg(29), msg(28)]
    rec, res = run(tmp_path, {LOGS: api_ok(items)}, "message_list", {"channel_id": CH, "size": 3})
    assert not res.is_error
    assert query_of(rec.requests[0]) == {"size": "3"}
    data = body_of(res)
    assert data["logs"] == items
    assert data["order"] == "newest_first"
    assert data["next_before_log_id"] == "28" and data["next_after_log_id"] is None
    assert data["reached_end"] is False
    assert texts(res)[1] == "[dooray-mcp] next_before_log_id=28: pass it as before_log_id to read older messages."


def test_message_list_default_size_is_50(tmp_path):
    rec, _ = run(tmp_path, {LOGS: api_ok([msg(1)])}, "message_list", {"channel_id": CH, "size": None})
    assert query_of(rec.requests[0])["size"] == "50"


def test_message_list_older_cursor_and_end(tmp_path):
    rec, res = run(tmp_path, {LOGS: api_ok([])}, "message_list", {"channel_id": CH, "before_log_id": "28"})
    assert query_of(rec.requests[0]) == {"size": "50", "logId": "28"}
    data = body_of(res)
    assert data["logs"] == [] and data["reached_end"] is True and data["next_before_log_id"] is None
    assert texts(res)[1] == "[dooray-mcp] reached_end=true: the API returned no older messages; paging stops here."
    assert len(rec.requests) == 1


def test_message_list_empty_cursor_means_no_cursor(tmp_path):
    rec, res = run(tmp_path, {LOGS: api_ok([msg(1)])}, "message_list", {"channel_id": CH, "before_log_id": ""})
    assert not res.is_error
    assert query_of(rec.requests[0]) == {"size": "50"}


def test_message_list_forward_uses_direction_next(tmp_path):
    rec, res = run(
        tmp_path,
        {LOGS: api_ok([msg(31), msg(32)])},
        "message_list",
        {"channel_id": CH, "after_log_id": "30", "size": 2},
    )
    assert query_of(rec.requests[0]) == {"size": "2", "logId": "30", "direction": "next"}
    data = body_of(res)
    assert data["order"] == "oldest_first"
    assert data["next_after_log_id"] == "32" and data["next_before_log_id"] is None
    assert texts(res)[1] == "[dooray-mcp] next_after_log_id=32: pass it as after_log_id to read newer messages."


def test_message_list_forward_at_end_keeps_the_given_cursor(tmp_path):
    _, res = run(tmp_path, {LOGS: api_ok([])}, "message_list", {"channel_id": CH, "after_log_id": "30"})
    data = body_of(res)
    assert data["reached_end"] is True and data["next_after_log_id"] == "30"
    assert texts(res)[1] == (
        "[dooray-mcp] reached_end=true: the API returned no newer messages; poll again later with after_log_id=30."
    )


def test_message_list_short_page_is_continued_from_the_last_id(tmp_path):
    rec, res = run(
        tmp_path,
        {LOGS: sequence(api_ok([msg(30)]), api_ok([msg(29), msg(28), msg(27)]))},
        "message_list",
        {"channel_id": CH, "size": 3},
    )
    assert [query_of(r) for r in rec.requests] == [{"size": "3"}, {"size": "2", "logId": "30"}]
    assert [m["id"] for m in body_of(res)["logs"]] == ["30", "29", "28"]  # trimmed to size


def test_message_list_request_count_is_capped(tmp_path):
    answers = [api_ok([msg(100 - i)]) for i in range(10)]
    rec, res = run(tmp_path, {LOGS: sequence(*answers)}, "message_list", {"channel_id": CH, "size": 20})
    assert len(rec.requests) == 5
    assert len(body_of(res)["logs"]) == 5


def test_message_list_partial_result_when_a_follow_up_fails(tmp_path):
    rec, res = run(
        tmp_path,
        {LOGS: sequence(api_ok([msg(30)]), api_fail(500, -400000, "boom"))},
        "message_list",
        {"channel_id": CH, "size": 3},
    )
    assert not res.is_error
    data = body_of(res)
    assert [m["id"] for m in data["logs"]] == ["30"] and data["next_before_log_id"] == "30"
    notices = texts(res)[1:]
    assert any("A follow-up request failed, so this page holds 1 of 3 messages" in t and "(boom)" in t for t in notices)


def test_message_list_fills_sender_names_once_per_member(tmp_path):
    other = "9000000000000000031"
    calls: list[str] = []

    def member(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return api_ok({"name": "Kim" if request.url.path.endswith(MEMBER) else ""})

    items = [msg(3, MEMBER), msg(2, MEMBER), msg(1, other), {"id": "0", "type": "SYSTEM"}]
    rec, res = run(
        tmp_path,
        {
            LOGS: api_ok(items),
            f"GET /common/v1/members/{MEMBER}": member,
            f"GET /common/v1/members/{other}": member,
        },
        "message_list",
        {"channel_id": CH, "size": 4},
    )
    assert not res.is_error
    logs = body_of(res)["logs"]
    assert logs[0]["sender"]["member"] == {"organizationMemberId": MEMBER, "name": "Kim"}
    assert logs[1]["sender"]["member"]["name"] == "Kim"
    assert logs[2]["sender"]["member"] == {"organizationMemberId": other}  # empty name is not filled
    assert sorted(calls) == sorted([f"/common/v1/members/{MEMBER}", f"/common/v1/members/{other}"])


def test_message_list_name_lookup_failure_does_not_fail_the_call(tmp_path):
    _, res = run(
        tmp_path,
        {LOGS: api_ok([msg(1, MEMBER)]), f"GET /common/v1/members/{MEMBER}": api_fail(403, -1, "no")},
        "message_list",
        {"channel_id": CH, "size": 1},
    )
    assert not res.is_error
    assert body_of(res)["logs"][0]["sender"]["member"] == {"organizationMemberId": MEMBER}


def test_message_list_argument_refusals_send_nothing(tmp_path):
    cases = [
        ({"channel_id": "abc"}, "channel_id must be a numeric channel id"),
        ({"channel_id": CH, "size": 0}, "size must be an integer from 1 to 1000"),
        ({"channel_id": CH, "size": 1001}, "size must be an integer from 1 to 1000"),
        ({"channel_id": CH, "before_log_id": "x1"}, "must be a numeric message id"),
        ({"channel_id": CH, "after_log_id": "1.5"}, "must be a numeric message id"),
        ({"channel_id": CH, "before_log_id": "1", "after_log_id": "2"}, "not both"),
    ]
    for args, expected in cases:
        rec, res = run(tmp_path, {}, "message_list", args)
        assert res.is_error and expected in texts(res)[0], args
        assert rec.requests == []
    rec, res = run(tmp_path, {}, "message_list", {"channel_id": CH, "size": True})
    assert res.is_error and rec.requests == []


def test_message_list_first_request_errors_are_mapped(tmp_path):
    _, res = run(tmp_path, {LOGS: api_fail(404, -1, "gone")}, "message_list", {"channel_id": CH, "before_log_id": "5"})
    text = texts(res)[0]
    assert res.is_error
    assert f"failed for channel {CH} at message id 5" in text and "(gone)" in text
    assert "message id comes from this channel's message_list output" in text
    _, res = run(tmp_path, {LOGS: api_fail(500, -400000, "oops")}, "message_list", {"channel_id": CH})
    assert f"failed for channel {CH}." in texts(res)[0]
    assert "at message id" not in texts(res)[0]
    _, res = run(
        tmp_path, {LOGS: api_fail(200, -300308, "bad cursor")}, "message_list", {"channel_id": CH, "after_log_id": "5"}
    )
    assert f"Message id 5 is not in channel {CH}" in texts(res)[0] and "(bad cursor)" in texts(res)[0]
    _, res = run(tmp_path, {LOGS: api_fail(200, -300211, "no channel")}, "message_list", {"channel_id": CH})
    assert f"Channel {CH} was not found or cannot be read" in texts(res)[0]
    _, res = run(tmp_path, {LOGS: api_fail(429, -1, "slow down")}, "message_list", {"channel_id": CH})
    assert res.is_error and "429" in texts(res)[0]


def test_message_list_non_list_result(tmp_path):
    _, res = run(tmp_path, {LOGS: api_ok({"a": 1})}, "message_list", {"channel_id": CH})
    assert res.is_error and "expected a list of messages" in texts(res)[0]


def test_message_list_large_output_is_offloaded_but_keeps_cursor_notice(tmp_path):  # B16
    items = [msg(100 - i, text="x" * 80) for i in range(5)]
    _, res = run(tmp_path, {LOGS: api_ok(items)}, "message_list", {"channel_id": CH, "size": 5}, inline_max_chars=100)
    assert not res.is_error
    assert "saved to:" in texts(res)[0]
    assert any("next_before_log_id=96" in t for t in texts(res)[1:])


# ---------------------------------------------------------------------------
# message_send / update / delete


def test_send_to_channel(tmp_path):
    rec, res = run(
        tmp_path,
        {f"POST {BASE}/channels/{CH}/logs": api_ok({"id": LOG, "channelId": CH})},
        "message_send",
        {"target_type": "channel", "channel_id": CH, "text": "hello"},
    )
    assert not res.is_error
    assert json.loads(rec.requests[0].content) == {"text": "hello"}
    assert body_of(res) == {"id": LOG, "channelId": CH}


def test_send_direct_message_keeps_numeric_ids_exact(tmp_path):
    answer = httpx.Response(
        200,
        content=b'{"header":{"isSuccessful":true,"resultCode":0,"resultMessage":""},'
        b'"result":{"id":9000000000000000020,"channelId":9000000000000000010}}',
        headers={"content-type": "application/json"},
    )
    rec, res = run(
        tmp_path,
        {f"POST {BASE}/channels/direct-send": answer},
        "message_send",
        {"target_type": "member", "member_id": MEMBER, "text": "psst", "channel_id": CH},  # channel_id is ignored
    )
    assert json.loads(rec.requests[0].content) == {"text": "psst", "organizationMemberId": MEMBER}
    assert body_of(res) == {"id": 9000000000000000020, "channelId": 9000000000000000010}


def test_send_starts_a_thread(tmp_path):
    rec, res = run(
        tmp_path,
        {f"POST {BASE}/channels/{CH}/threads/create-and-send": api_ok({"id": LOG, "channelId": "9000000000000000011"})},
        "message_send",
        {"target_type": "thread", "channel_id": CH, "text": "start"},
    )
    assert not res.is_error
    assert json.loads(rec.requests[0].content) == {"text": "start"}
    assert body_of(res)["channelId"] == "9000000000000000011"


def test_send_missing_destination_ids_are_refused(tmp_path):
    cases = [
        ({"target_type": "channel", "text": "x"}, "channel_id is required when target_type is 'channel'."),
        ({"target_type": "thread", "text": "x"}, "channel_id is required when target_type is 'thread'."),
        ({"target_type": "member", "text": "x"}, "member_id is required when target_type is 'member'."),
        (
            {"target_type": "group", "text": "x", "channel_id": CH},
            "target_type must be 'channel', 'member' or 'thread'.",
        ),
    ]
    for args, expected in cases:
        rec, res = run(tmp_path, {}, "message_send", args)
        assert res.is_error and expected in texts(res)[0], args
        assert rec.requests == []


def test_send_path_traversal_channel_id_is_refused_without_http(tmp_path):  # B19
    rec, res = run(tmp_path, {}, "message_send", {"target_type": "channel", "channel_id": "../x", "text": "hi"})
    assert res.is_error
    assert rec.requests == []


def test_send_refuses_secret_text(tmp_path):  # B15
    rec, res = run(
        tmp_path, {}, "message_send", {"target_type": "channel", "channel_id": CH, "text": pem_block()}
    )
    assert res.is_error and rec.requests == []


def test_send_rejects_unknown_argument(tmp_path):  # B23
    rec, res = run(
        tmp_path,
        {},
        "message_send",
        {"target_type": "channel", "channel_id": CH, "text": "x", "organization_member_id": "1"},
    )
    assert res.is_error and rec.requests == []


def test_update_replaces_the_text(tmp_path):
    rec, res = run(
        tmp_path,
        {f"PUT {BASE}/channels/{CH}/logs/{LOG}": api_ok(None)},
        "message_update",
        {"channel_id": CH, "log_id": LOG, "text": "new text"},
    )
    assert not res.is_error
    assert json.loads(rec.requests[0].content) == {"text": "new text"}
    assert body_of(res) == {"ok": True}


def test_delete_message(tmp_path):
    rec, res = run(
        tmp_path,
        {f"DELETE {BASE}/channels/{CH}/logs/{LOG}": api_ok(None)},
        "message_delete",
        {"channel_id": CH, "log_id": LOG},
    )
    assert not res.is_error
    assert rec.calls() == [f"DELETE {BASE}/channels/{CH}/logs/{LOG}"]
    assert rec.requests[0].content == b""


def test_unsafe_ids_are_refused_before_any_request(tmp_path):  # B19
    for name, args in [
        ("channel_join", {"channel_id": "1/2"}),
        ("channel_leave", {"channel_id": "a b"}),
        ("message_update", {"channel_id": CH, "log_id": "..", "text": "x"}),
        ("message_delete", {"channel_id": CH, "log_id": "1?x=2"}),
        ("message_list", {"channel_id": CH, "before_log_id": "1#2"}),
    ]:
        rec, res = run(tmp_path, {}, name, args)
        assert res.is_error and rec.requests == [], name


def test_write_api_error_is_in_band(tmp_path):  # B21/B22
    _, res = run(
        tmp_path,
        {f"DELETE {BASE}/channels/{CH}/logs/{LOG}": api_fail(401, -1, "unknown log")},
        "message_delete",
        {"channel_id": CH, "log_id": LOG},
    )
    assert res.is_error
