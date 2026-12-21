"""Calendar tools (spec 20-calendar): wire shape of every tool plus the guards B1, B2, B6, B9, B11, B18, B27, B28."""

from __future__ import annotations

import json
from copy import deepcopy
from pathlib import Path

import httpx
from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, texts

import dooray_mcp.tools  # noqa: F401  (registers every tool)

CAL = "9000000000000000601"
EID = "9000000000000000701"
OWNER = "9000000000000000031"
OTHER = "9000000000000000032"
UPDATED = "2026-12-01T09:00:00+09:00"
EVENT_PATH = f"/calendar/v1/calendars/{CAL}/events/{EID}"
CAL_PATH = f"/calendar/v1/calendars/{CAL}"


def event_body(**over):
    event = {
        "subject": "Planning",
        "body": {"mimeType": "text/x-markdown", "content": "Agenda"},
        "startedAt": "2026-12-21T10:00:00+09:00",
        "endedAt": "2026-12-21T11:00:00+09:00",
        "wholeDayFlag": False,
        "location": "",
        "users": {"to": [{"type": "member", "member": {"organizationMemberId": OWNER, "name": "X"}}], "cc": []},
        "personalSettings": {"busy": True, "class": "public"},
    }
    event.update(over)
    return event


def detail(**over):
    result = {
        "id": EID,
        "updatedAt": UPDATED,
        "recurrenceType": "none",
        "subject": "Planning",
        "body": {"mimeType": "text/x-markdown", "content": "Agenda"},
    }
    result.update(over)
    return result


def members(*pairs):
    return [{"type": "member", "member": {"organizationMemberId": i, "name": "n"}, "role": r} for i, r in pairs]


def entry(member_id, role):
    return {"type": "member", "member": {"organizationMemberId": member_id}, "role": role}


def body_of(request: httpx.Request):
    return json.loads(request.content)


def errored(result) -> str:
    assert result.is_error, texts(result)
    return texts(result)[0]


# ---------------------------------------------------------------------------
# calendars

def test_calendar_list_reads_all_calendars(tmp_path):
    rec = Recorder({"GET /calendar/v1/calendars": api_ok([{"id": CAL, "name": "Mine", "me": {"role": "owner"}}])})
    res = call_tool(make_ctx(rec, tmp_path), "calendar_list", {})
    assert not res.is_error
    assert rec.calls() == ["GET /calendar/v1/calendars"]
    assert not rec.requests[0].url.query
    assert json.loads(texts(res)[0])[0]["id"] == CAL


def test_calendar_list_rejects_unknown_argument(tmp_path):
    rec = Recorder()
    assert call_tool(make_ctx(rec, tmp_path), "calendar_list", {"page": 0}).is_error
    assert rec.requests == []


def test_calendar_list_non_list_result_is_error(tmp_path):
    rec = Recorder({"GET /calendar/v1/calendars": api_ok({"x": 1})})
    assert "calendar list" in errored(call_tool(make_ctx(rec, tmp_path), "calendar_list", {}))


def test_calendar_get_reads_and_remembers_member_fingerprint(tmp_path):
    rec = Recorder({f"GET {CAL_PATH}": api_ok({"id": CAL, "calendarMemberList": members((OWNER, "owner"))})})
    ctx = make_ctx(rec, tmp_path)
    res = call_tool(ctx, "calendar_get", {"calendar_id": CAL})
    assert not res.is_error
    assert rec.calls() == [f"GET {CAL_PATH}"]
    assert json.loads(texts(res)[0])["calendarMemberList"][0]["role"] == "owner"
    assert ctx.ledger.recall("calendar_members", CAL) is not None


def test_calendar_get_without_member_list_records_empty_fingerprint(tmp_path):
    rec = Recorder({f"GET {CAL_PATH}": api_ok({"id": CAL})})
    ctx = make_ctx(rec, tmp_path)
    assert not call_tool(ctx, "calendar_get", {"calendar_id": CAL}).is_error
    assert ctx.ledger.recall("calendar_members", CAL) == ""


def test_calendar_get_rejects_path_unsafe_id(tmp_path):
    rec = Recorder()
    assert call_tool(make_ctx(rec, tmp_path), "calendar_get", {"calendar_id": "../x"}).is_error
    assert rec.requests == []


def test_calendar_create_posts_private_calendar_with_color(tmp_path):
    rec = Recorder({"POST /calendar/v1/calendars": api_ok({"id": CAL})})
    res = call_tool(make_ctx(rec, tmp_path), "calendar_create", {"name": "Team", "color": "#1E88E5"})
    assert not res.is_error
    assert rec.calls() == ["POST /calendar/v1/calendars"]
    assert body_of(rec.requests[0]) == {"name": "Team", "type": "private", "me": {"color": "#1E88E5"}}


def test_calendar_create_without_color_omits_me(tmp_path):
    rec = Recorder({"POST /calendar/v1/calendars": api_ok(None)})
    res = call_tool(make_ctx(rec, tmp_path), "calendar_create", {"name": "Team"})
    assert body_of(rec.requests[0]) == {"name": "Team", "type": "private"}
    assert json.loads(texts(res)[0]) == {"ok": True}


def test_calendar_create_rejects_empty_name_without_http(tmp_path):
    rec = Recorder()
    assert "name must not be empty" in errored(call_tool(make_ctx(rec, tmp_path), "calendar_create", {"name": " "}))
    assert rec.requests == []


def test_calendar_create_rejects_calendar_type_argument(tmp_path):
    rec = Recorder()
    res = call_tool(make_ctx(rec, tmp_path), "calendar_create", {"name": "T", "calendar_type": "subscription"})
    assert res.is_error
    assert rec.requests == []


# ---------------------------------------------------------------------------
# calendar_members_set (B1, B2, B15, B28)

def members_ctx(tmp_path, current):
    """Context whose calendar detail answers from the mutable list ``current``."""
    rec = Recorder({
        f"GET {CAL_PATH}": lambda r: api_ok({"id": CAL, "calendarMemberList": deepcopy(current)}),
        f"PUT {CAL_PATH}/members": api_ok(None),
    })
    return rec, make_ctx(rec, tmp_path)


def test_members_set_replaces_full_list_and_announces_removed_member(tmp_path):
    current = members((OWNER, "owner"), (OTHER, "all"))
    rec, ctx = members_ctx(tmp_path, current)
    assert not call_tool(ctx, "calendar_get", {"calendar_id": CAL}).is_error
    res = call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": [entry(OWNER, "owner")]})
    assert not res.is_error, texts(res)
    assert rec.calls() == [f"GET {CAL_PATH}", f"GET {CAL_PATH}", f"PUT {CAL_PATH}/members"]
    assert body_of(rec.requests[2]) == {"calendarMemberList": [entry(OWNER, "owner")]}
    assert any(f"removed [{OTHER} (all)]" in t and "full member list" in t for t in texts(res)[1:])
    # one read permits one write
    again = call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": [entry(OWNER, "owner")]})
    assert "calendar_get" in errored(again)


def test_members_set_announces_added_and_role_change(tmp_path):
    rec, ctx = members_ctx(tmp_path, members((OWNER, "owner"), (OTHER, "view")))
    call_tool(ctx, "calendar_get", {"calendar_id": CAL})
    new = "9000000000000000033"
    res = call_tool(ctx, "calendar_members_set", {
        "calendar_id": CAL, "members": [entry(OWNER, "owner"), entry(OTHER, "read_write"), entry(new, "view")],
    })
    notice = " ".join(texts(res)[1:])
    assert f"added [{new} (view)]" in notice
    assert f"role changed [{OTHER}: view -> read_write]" in notice


def test_members_set_requires_prior_calendar_get(tmp_path):
    rec, ctx = members_ctx(tmp_path, members((OWNER, "owner")))
    msg = errored(call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": [entry(OWNER, "owner")]}))
    assert "calendar_get" in msg
    assert rec.requests == []


def test_members_set_refuses_stale_list_and_clears_the_read(tmp_path):
    current = members((OWNER, "owner"), (OTHER, "view"))
    rec, ctx = members_ctx(tmp_path, current)
    call_tool(ctx, "calendar_get", {"calendar_id": CAL})
    current.append(members(("9000000000000000034", "all"))[0])  # someone else added a member
    msg = errored(call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": [entry(OWNER, "owner")]}))
    assert "changed after you read it" in msg and "calendar_get" in msg
    assert "PUT" not in " ".join(rec.calls())
    assert ctx.ledger.recall("calendar_members", CAL) is None
    # even with an unchanged list the cleared read means calendar_get is required again
    assert "calendar_get" in errored(
        call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": [entry(OWNER, "owner")]})
    )


def test_members_set_role_change_by_others_is_stale_regardless_of_order(tmp_path):
    current = members((OWNER, "owner"), (OTHER, "view"))
    rec, ctx = members_ctx(tmp_path, current)
    call_tool(ctx, "calendar_get", {"calendar_id": CAL})
    current[:] = list(reversed(members((OWNER, "owner"), (OTHER, "view"))))  # same pairs, reordered: fine
    ok = call_tool(ctx, "calendar_members_set", {
        "calendar_id": CAL, "members": [entry(OWNER, "owner"), entry(OTHER, "view")],
    })
    assert not ok.is_error, texts(ok)
    call_tool(ctx, "calendar_get", {"calendar_id": CAL})
    current[1]["role"] = "all"  # role changed by someone else
    bad = call_tool(ctx, "calendar_members_set", {
        "calendar_id": CAL, "members": [entry(OWNER, "owner"), entry(OTHER, "view")],
    })
    assert "changed after you read it" in errored(bad)


def test_members_set_refuses_to_drop_or_demote_owner_and_keeps_read(tmp_path):
    rec, ctx = members_ctx(tmp_path, members((OWNER, "owner"), (OTHER, "all")))
    call_tool(ctx, "calendar_get", {"calendar_id": CAL})
    for sent in ([entry(OTHER, "all")], [entry(OWNER, "all"), entry(OTHER, "all")], []):
        msg = errored(call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": sent}))
        assert OWNER in msg and "owner" in msg
    assert "PUT" not in " ".join(rec.calls())
    assert ctx.ledger.recall("calendar_members", CAL) is not None


def test_members_set_refuses_flat_shape_without_http(tmp_path):
    rec, ctx = members_ctx(tmp_path, members((OWNER, "owner")))
    msg = errored(call_tool(ctx, "calendar_members_set", {
        "calendar_id": CAL, "members": [{"organizationMemberId": OWNER, "role": "owner"}],
    }))
    assert "flat shape" in msg
    assert rec.requests == []


def test_members_set_rejects_bad_entries_without_http(tmp_path):
    rec, ctx = members_ctx(tmp_path, members((OWNER, "owner")))
    cases = {
        "must be an object": ["x"],
        "has no member object": [{"type": "member", "role": "owner"}],
        "only 'member' is supported": [{"type": "group", "member": {"organizationMemberId": OWNER}, "role": "all"}],
        "no organizationMemberId": [{"type": "member", "member": {}, "role": "all"}],
        "not a known role": [entry(OWNER, "boss")],
        "more than once": [entry(OWNER, "owner"), entry(OWNER, "view")],
    }
    for fragment, sent in cases.items():
        res = call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": sent})
        assert fragment in errored(res), fragment
    assert rec.requests == []


def test_members_set_without_current_list_refuses(tmp_path):
    rec = Recorder({f"GET {CAL_PATH}": api_ok({"id": CAL})})
    ctx = make_ctx(rec, tmp_path)
    call_tool(ctx, "calendar_get", {"calendar_id": CAL})
    msg = errored(call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": [entry(OWNER, "owner")]}))
    assert "calendarMemberList" in msg
    assert "PUT" not in " ".join(rec.calls())


def test_members_set_failed_put_keeps_the_read(tmp_path):
    rec = Recorder({
        f"GET {CAL_PATH}": api_ok({"id": CAL, "calendarMemberList": members((OWNER, "owner"))}),
        f"PUT {CAL_PATH}/members": api_fail(500, -17500001, "bad"),
    })
    ctx = make_ctx(rec, tmp_path)
    call_tool(ctx, "calendar_get", {"calendar_id": CAL})
    assert call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": [entry(OWNER, "owner")]}).is_error
    assert ctx.ledger.recall("calendar_members", CAL) is not None


def test_members_set_outbound_secret_scan_blocks_put(tmp_path):
    from conftest import pem_block

    rec, ctx = members_ctx(tmp_path, members((OWNER, "owner")))
    call_tool(ctx, "calendar_get", {"calendar_id": CAL})
    sent = [entry(OWNER, "owner"), entry(pem_block(), "view")]  # the secret rides in a second member's id
    res = call_tool(ctx, "calendar_members_set", {"calendar_id": CAL, "members": sent})
    assert res.is_error
    assert "PUT" not in " ".join(rec.calls())


# ---------------------------------------------------------------------------
# event_list (B27)

LIST_PATH = "/calendar/v1/calendars/*/events"


def test_event_list_queries_all_calendars_without_calendars_key(tmp_path):
    rec = Recorder({f"GET {LIST_PATH}": api_ok([{"id": EID}])})
    res = call_tool(make_ctx(rec, tmp_path), "event_list", {
        "time_min": "2026-12-01T00:00:00+09:00", "time_max": "2026-12-31T00:00:00+09:00",
    })
    assert not res.is_error, texts(res)
    req = rec.requests[0]
    assert req.url.params["timeMin"] == "2026-12-01T00:00:00+09:00"
    assert req.url.params["timeMax"] == "2026-12-31T00:00:00+09:00"
    assert "calendars" not in req.url.params
    assert "%2B09" in str(req.url)  # the offset's plus sign is percent-encoded
    assert json.loads(texts(res)[0]) == [{"id": EID}]


def test_event_list_joins_calendar_ids_and_treats_empty_list_as_all(tmp_path):
    rec = Recorder({f"GET {LIST_PATH}": api_ok([])})
    ctx = make_ctx(rec, tmp_path)
    times = {"time_min": "2026-12-01T00:00:00+09:00", "time_max": "2026-12-05T00:00:00+09:00"}
    call_tool(ctx, "event_list", {**times, "calendar_ids": [CAL, "9000000000000000602"]})
    call_tool(ctx, "event_list", {**times, "calendar_ids": []})
    assert rec.requests[0].url.params["calendars"] == f"{CAL},9000000000000000602"
    assert "calendars" not in rec.requests[1].url.params


def test_event_list_refuses_51_days_without_http(tmp_path):
    rec = Recorder()
    res = call_tool(make_ctx(rec, tmp_path), "event_list", {
        "time_min": "2026-01-01T00:00:00+09:00", "time_max": "2026-02-21T00:00:00+09:00",
    })
    assert "Split" in errored(res)
    assert rec.requests == []


def test_event_list_allows_just_under_51_days_and_counts_real_elapsed_time(tmp_path):
    rec = Recorder({f"GET {LIST_PATH}": api_ok([])})
    ctx = make_ctx(rec, tmp_path)
    ok = call_tool(ctx, "event_list", {
        "time_min": "2026-01-01T00:00:00+09:00", "time_max": "2026-02-20T23:59:00+09:00",
    })
    assert not ok.is_error
    # 50 calendar days apart by clock, but a different offset makes it 51 days of real time
    over = call_tool(ctx, "event_list", {
        "time_min": "2026-01-01T00:00:00+09:00", "time_max": "2026-02-21T00:00:00+09:00".replace("+09:00", "+00:00"),
    })
    assert over.is_error
    assert len(rec.requests) == 1


def test_event_list_rejects_bad_dates_and_comma_ids_without_http(tmp_path):
    rec = Recorder()
    ctx = make_ctx(rec, tmp_path)
    good = {"time_min": "2026-12-01T00:00:00+09:00", "time_max": "2026-12-02T00:00:00+09:00"}
    assert "ISO 8601" in errored(call_tool(ctx, "event_list", {**good, "time_min": "tomorrow"}))
    assert "ISO 8601" in errored(call_tool(ctx, "event_list", {**good, "time_max": "2026-12-02+09:00"}))
    assert "calendar_ids[1]" in errored(call_tool(ctx, "event_list", {**good, "calendar_ids": [CAL, "a,b"]}))
    assert call_tool(ctx, "event_list", {**good, "calendar_ids": ["../x"]}).is_error
    assert rec.requests == []


# ---------------------------------------------------------------------------
# event_get (B1 read side, B9 read direction)

def test_event_get_reads_event_and_records_a_stable_read_mark(tmp_path):
    rec = Recorder({f"GET {EVENT_PATH}": lambda r: api_ok(detail())})
    ctx = make_ctx(rec, tmp_path)
    res = call_tool(ctx, "event_get", {"calendar_id": CAL, "event_id": EID})
    assert not res.is_error
    assert rec.calls() == [f"GET {EVENT_PATH}"]
    first = ctx.ledger.recall("event", f"{CAL}:{EID}")
    call_tool(ctx, "event_get", {"calendar_id": CAL, "event_id": EID})
    assert first and ctx.ledger.recall("event", f"{CAL}:{EID}") == first


def test_event_get_accepts_recurring_occurrence_id(tmp_path):
    occurrence = f"{EID}-20261221T010000Z"
    rec = Recorder({f"GET {CAL_PATH}/events/{occurrence}": api_ok(detail(id=occurrence))})
    res = call_tool(make_ctx(rec, tmp_path), "event_get", {"calendar_id": CAL, "event_id": occurrence})
    assert not res.is_error, texts(res)


def test_event_get_restores_escaped_tildes_but_keeps_the_raw_mark(tmp_path):
    rec = Recorder({f"GET {EVENT_PATH}": api_ok(detail(body={"mimeType": "text/x-markdown", "content": r"1\~10"}))})
    res = call_tool(make_ctx(rec, tmp_path), "event_get", {"calendar_id": CAL, "event_id": EID})
    assert json.loads(texts(res)[0])["body"]["content"] == "1~10"


def test_event_get_leaves_html_body_untouched(tmp_path):
    rec = Recorder({f"GET {EVENT_PATH}": api_ok(detail(body={"mimeType": "text/html", "content": r"<p>1\~10</p>"}))})
    res = call_tool(make_ctx(rec, tmp_path), "event_get", {"calendar_id": CAL, "event_id": EID})
    assert json.loads(texts(res)[0])["body"]["content"] == r"<p>1\~10</p>"


def test_event_get_empty_result_is_error_and_records_nothing(tmp_path):
    rec = Recorder({f"GET {EVENT_PATH}": api_ok(None)})
    ctx = make_ctx(rec, tmp_path)
    assert call_tool(ctx, "event_get", {"calendar_id": CAL, "event_id": EID}).is_error
    assert ctx.ledger.recall("event", f"{CAL}:{EID}") is None


def test_event_get_without_updated_at_still_counts_as_read(tmp_path):
    rec = Recorder({f"GET {EVENT_PATH}": api_ok({"id": EID, "subject": "S"})})
    ctx = make_ctx(rec, tmp_path)
    call_tool(ctx, "event_get", {"calendar_id": CAL, "event_id": EID})
    assert ctx.ledger.recall("event", f"{CAL}:{EID}") is not None


# ---------------------------------------------------------------------------
# event_create (B9, B11, B15)

def test_event_create_posts_event_with_default_alarms_and_trimmed_attendees(tmp_path):
    rec = Recorder({f"POST {CAL_PATH}/events": api_ok({"id": EID})})
    res = call_tool(make_ctx(rec, tmp_path), "event_create", {"calendar_id": CAL, "event": event_body()})
    assert not res.is_error, texts(res)
    assert rec.calls() == [f"POST {CAL_PATH}/events"]
    sent = body_of(rec.requests[0])
    assert sent["personalSettings"] == {
        "busy": True,
        "class": "public",
        "alarms": [{"action": "app", "trigger": "TRIGGER:-PT10M"}, {"action": "mail", "trigger": "TRIGGER:-PT10M"}],
    }
    assert sent["startedAt"] == "2026-12-21T10:00:00+09:00"
    assert sent["users"]["to"] == [{"type": "member", "member": {"organizationMemberId": OWNER}}]
    assert "recurrenceRule" not in sent
    assert json.loads(texts(res)[0]) == {"id": EID}


def test_event_create_keeps_explicit_alarms_including_empty_list(tmp_path):
    rec = Recorder({f"POST {CAL_PATH}/events": api_ok({"id": EID})})
    ctx = make_ctx(rec, tmp_path)
    call_tool(ctx, "event_create", {"calendar_id": CAL, "event": event_body(
        personalSettings={"busy": False, "class": "private", "alarms": []})})
    assert body_of(rec.requests[0])["personalSettings"]["alarms"] == []
    call_tool(ctx, "event_create", {"calendar_id": CAL, "event": event_body(
        personalSettings={
            "busy": False, "class": "private", "alarms": [{"action": "app", "trigger": "TRIGGER:-PT5M"}],
        })})
    assert body_of(rec.requests[1])["personalSettings"]["alarms"] == [{"action": "app", "trigger": "TRIGGER:-PT5M"}]


def test_event_create_escapes_lone_tildes_only_for_markdown(tmp_path):
    rec = Recorder({f"POST {CAL_PATH}/events": api_ok({"id": EID})})
    ctx = make_ctx(rec, tmp_path)
    md = {"mimeType": "text/x-markdown", "content": "1~10 and ~~gone~~ and `a~b`"}
    call_tool(ctx, "event_create", {"calendar_id": CAL, "event": event_body(body=md)})
    assert body_of(rec.requests[0])["body"]["content"] == r"1\~10 and ~~gone~~ and `a~b`"
    html_body = {"mimeType": "text/html", "content": "<p>1~10</p>"}
    call_tool(ctx, "event_create", {"calendar_id": CAL, "event": event_body(body=html_body)})
    assert body_of(rec.requests[1])["body"]["content"] == "<p>1~10</p>"


def test_event_create_sends_recurrence_rule_with_defaults_filled(tmp_path):
    rec = Recorder({f"POST {CAL_PATH}/events": api_ok({"id": EID})})
    rule = {"frequency": "weekly", "byday": "MO,WE", "timezoneName": "Asia/Seoul"}
    call_tool(make_ctx(rec, tmp_path), "event_create", {"calendar_id": CAL, "event": event_body(recurrenceRule=rule)})
    assert body_of(rec.requests[0])["recurrenceRule"] == {
        "frequency": "weekly", "interval": None, "until": "", "byday": "MO,WE", "bymonth": "", "bymonthday": "",
        "timezoneName": "Asia/Seoul",
    }


def test_event_create_attendee_variants(tmp_path):
    rec = Recorder({f"POST {CAL_PATH}/events": api_ok({"id": EID})})
    users = {
        "to": [
            {"type": "emailUser", "emailUser": {"emailAddress": "a@example.com", "name": "A", "status": "x"}},
            {"type": "department", "department": {"departmentId": "9000000000000000041"}},
        ],
        "cc": [{"type": "group", "group": {"projectMemberGroupId": "9000000000000000042"}}],
    }
    call_tool(make_ctx(rec, tmp_path), "event_create", {"calendar_id": CAL, "event": event_body(users=users)})
    sent = body_of(rec.requests[0])["users"]
    assert sent["to"][0] == {"type": "emailUser", "emailUser": {"emailAddress": "a@example.com", "name": "A"}}
    assert sent["to"][1] == {"type": "department", "department": {"departmentId": "9000000000000000041"}}
    assert sent["cc"] == [{"type": "group", "group": {"projectMemberGroupId": "9000000000000000042"}}]


def test_event_create_input_errors_send_nothing(tmp_path):
    rec = Recorder()
    ctx = make_ctx(rec, tmp_path)

    def err(event):
        return errored(call_tool(ctx, "event_create", {"calendar_id": CAL, "event": event}))

    missing = event_body()
    del missing["location"]
    assert "missing required key 'location'" in err(missing)
    no_settings = event_body()
    del no_settings["personalSettings"]
    assert "missing required key 'personalSettings'" in err(no_settings)
    assert "unknown key 'id'" in err(event_body(id="x"))
    assert "has type 'member' but no 'member' object" in err(
        event_body(users={"to": [{"type": "member"}], "cc": []}))
    assert "users.cc" in err(event_body(users={"to": []}))
    assert "recurrenceRule.frequency" in err(event_body(recurrenceRule={"frequency": "", "timezoneName": "Asia/Seoul"}))
    assert "ISO 8601" in err(event_body(startedAt="2026-12-21+09:00"))
    assert "wholeDayFlag" in err(event_body(wholeDayFlag="yes"))
    assert "class" in err(event_body(personalSettings={"busy": True, "class": "secret"}))
    assert "alarms" in err(event_body(personalSettings={"busy": True, "class": "public", "alarms": None}))
    assert rec.requests == []


def test_event_create_accepts_event_as_json_text(tmp_path):
    rec = Recorder({f"POST {CAL_PATH}/events": api_ok({"id": EID})})
    res = call_tool(make_ctx(rec, tmp_path), "event_create", {"calendar_id": CAL, "event": json.dumps(event_body())})
    assert not res.is_error, texts(res)
    assert body_of(rec.requests[0])["subject"] == "Planning"


def test_event_create_blocks_secret_in_body(tmp_path):
    from conftest import pem_block

    rec = Recorder()
    res = call_tool(make_ctx(rec, tmp_path), "event_create", {
        "calendar_id": CAL, "event": event_body(body={"mimeType": "text/x-markdown", "content": pem_block()}),
    })
    assert res.is_error
    assert rec.requests == []


# ---------------------------------------------------------------------------
# event_update (B1, B2, B6, B9, B11, B18)

class EventServer:
    """A MockTransport routing for one event whose stored state tests can change."""

    def __init__(self, **state):
        self.state = detail(**state)
        self.rec = Recorder({
            f"GET {EVENT_PATH}": lambda r: api_ok(deepcopy(self.state)),
            f"PUT {EVENT_PATH}": api_ok(None),
            f"POST {EVENT_PATH}/delete": api_ok(None),
        })

    def ctx(self, tmp_path):
        return make_ctx(self.rec, tmp_path)

    def writes(self):
        return [c for c in self.rec.calls() if not c.startswith("GET")]


def read(ctx):
    assert not call_tool(ctx, "event_get", {"calendar_id": CAL, "event_id": EID}).is_error


def update_event(**over):
    """An update payload without personalSettings (the alarm-preserving form)."""
    event = event_body(**over)
    del event["personalSettings"]
    return event


def update(ctx, event=None, **extra):
    event = event or update_event()
    return call_tool(ctx, "event_update", {"calendar_id": CAL, "event_id": EID, "event": event, **extra})


def test_event_update_puts_after_fresh_read_and_consumes_the_read(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    event = event_body(subject="Renamed")
    del event["personalSettings"]
    res = update(ctx, event)
    assert not res.is_error, texts(res)
    assert srv.rec.calls() == [f"GET {EVENT_PATH}", f"GET {EVENT_PATH}", f"PUT {EVENT_PATH}"]
    put = srv.rec.requests[2]
    assert put.url.params["updateType"] == "this"
    sent = body_of(put)
    assert sent["subject"] == "Renamed"
    assert "personalSettings" not in sent and "version" not in sent
    assert json.loads(texts(res)[0]) == {"ok": True}
    assert "event_get" in errored(update(ctx, event))  # one read, one write


def test_event_update_without_prior_event_get_is_refused_with_no_http(tmp_path):
    srv = EventServer()
    msg = errored(update(srv.ctx(tmp_path)))
    assert "event_get" in msg and EID in msg
    assert srv.rec.requests == []


def test_event_update_refuses_stale_event_clears_read_and_blocks_resend(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.state["updatedAt"] = "2026-12-01T09:30:00+09:00"
    first = errored(update(ctx))
    assert "modified by someone else" in first and "force=true" in first
    assert srv.writes() == []
    assert ctx.ledger.recall("event", f"{CAL}:{EID}") is None
    # force without a read is still refused (B1)
    assert "event_get" in errored(update(ctx, force=True))
    # re-read, then resend the SAME event unmerged: replay refusal
    read(ctx)
    assert "same event that was just rejected" in errored(update(ctx))
    assert srv.writes() == []
    # a merged (different) event passes
    assert not update(ctx, update_event(subject="Merged")).is_error
    assert srv.writes() == [f"PUT {EVENT_PATH}"]


def test_an_edit_within_the_same_second_is_still_stale(tmp_path):
    # Dooray's updatedAt has one-second resolution: two writes in the same second leave it unchanged.
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.state["subject"] = "Changed by someone else in the same second"
    assert "modified by someone else" in errored(update(ctx, update_event(subject="Mine")))
    read(ctx)
    srv.state["location"] = "moved in the same second"
    msg = errored(call_tool(ctx, "event_delete", {"calendar_id": CAL, "event_id": EID}))
    assert "modified by someone else" in msg
    assert srv.writes() == []


def test_event_update_force_skips_checks_and_saves_snapshot(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.state["updatedAt"] = "2026-12-01T09:30:00+09:00"
    res = update(ctx, force=True)
    assert not res.is_error, texts(res)
    assert srv.writes() == [f"PUT {EVENT_PATH}"]
    snaps = list(Path(ctx.settings.scratch_dir).glob("force-snapshot-calendar-event-*.json"))
    assert len(snaps) == 1
    assert json.loads(snaps[0].read_text())["updatedAt"] == "2026-12-01T09:30:00+09:00"
    notice = " ".join(texts(res)[1:])
    assert "force=true" in notice and str(snaps[0]) in notice


def test_event_update_force_survives_failed_reread_without_snapshot(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.rec.routes[f"GET {EVENT_PATH}"] = api_fail(500, -1, "boom")
    res = update(ctx, force=True)
    assert not res.is_error, texts(res)
    assert srv.writes() == [f"PUT {EVENT_PATH}"]
    assert "No snapshot could be saved" in " ".join(texts(res)[1:])
    assert not list(Path(ctx.settings.scratch_dir).glob("force-snapshot-*"))


def test_event_update_without_force_propagates_failed_reread(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.rec.routes[f"GET {EVENT_PATH}"] = api_fail(500, -1, "boom")
    assert update(ctx).is_error
    assert srv.writes() == []


def test_event_update_personal_settings_without_alarms_is_refused_keeping_the_read(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    calls_before = len(srv.rec.requests)
    msg = errored(update(ctx, event_body(), force=True))  # personalSettings {busy, class} without alarms
    assert "alarms" in msg and "force does not skip" in msg
    assert len(srv.rec.requests) == calls_before  # decided before any HTTP
    assert ctx.ledger.recall("event", f"{CAL}:{EID}") is not None
    ok = event_body(personalSettings={"busy": False, "class": "private", "alarms": []})
    assert not update(ctx, ok).is_error
    assert body_of(srv.rec.requests[-1])["personalSettings"] == {"busy": False, "class": "private", "alarms": []}


def test_event_update_whole_from_this_without_rule_refused_on_series_allowed_on_single(tmp_path):
    srv = EventServer(recurrenceType="weekly")
    ctx = srv.ctx(tmp_path)
    read(ctx)
    event = event_body()
    del event["personalSettings"]
    msg = errored(update(ctx, event, update_type="wholeFromThis", force=True))
    assert "recurrenceRule" in msg and "force does not skip" in msg
    assert srv.writes() == []
    assert ctx.ledger.recall("event", f"{CAL}:{EID}") is not None
    # the same call is fine on a single event (recurrenceType none), read again after that change
    srv.state["recurrenceType"] = "none"
    read(ctx)
    res = update(ctx, event, update_type="wholeFromThis")
    assert not res.is_error, texts(res)
    assert srv.rec.requests[-1].url.params["updateType"] == "wholeFromThis"
    assert any("splits a recurring series" in t for t in texts(res)[1:])


def test_event_update_whole_from_this_with_rule_passes_on_series(tmp_path):
    srv = EventServer(recurrenceType="weekly")
    ctx = srv.ctx(tmp_path)
    read(ctx)
    event = event_body(recurrenceRule={"frequency": "weekly", "interval": 1, "timezoneName": "Asia/Seoul"})
    del event["personalSettings"]
    res = update(ctx, event, update_type="wholeFromThis")
    assert not res.is_error, texts(res)
    assert body_of(srv.rec.requests[-1])["recurrenceRule"]["frequency"] == "weekly"
    assert any("splits a recurring series" in t for t in texts(res)[1:])


def test_event_update_missing_recurrence_type_counts_as_series(tmp_path):
    srv = EventServer()
    del srv.state["recurrenceType"]
    ctx = srv.ctx(tmp_path)
    read(ctx)
    event = event_body()
    del event["personalSettings"]
    assert "recurrenceRule" in errored(update(ctx, event, update_type="wholeFromThis"))


def test_event_update_announces_unchanged_body_and_escapes_tildes(tmp_path):
    srv = EventServer(body={"mimeType": "text/x-markdown", "content": r"1\~10"})
    ctx = srv.ctx(tmp_path)
    read(ctx)
    event = event_body(body={"mimeType": "text/x-markdown", "content": "1~10\n"})
    del event["personalSettings"]
    res = update(ctx, event)
    assert not res.is_error, texts(res)
    assert body_of(srv.rec.requests[-1])["body"]["content"] == "1\\~10\n"
    assert any("identical to the event's current body" in t for t in texts(res)[1:])


def test_event_update_changed_body_has_no_unchanged_notice(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    event = event_body(body={"mimeType": "text/x-markdown", "content": "New agenda"})
    del event["personalSettings"]
    res = update(ctx, event)
    assert len(texts(res)) == 1


def test_event_update_rejects_bad_scope_and_shape_without_http(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    before = len(srv.rec.requests)
    assert "update_type must be one of" in errored(update(ctx, update_type="all"))
    bad = event_body()
    del bad["subject"]
    assert "missing required key 'subject'" in errored(update(ctx, bad))
    assert len(srv.rec.requests) == before


def test_event_update_failed_put_keeps_the_read(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.rec.routes[f"PUT {EVENT_PATH}"] = api_fail(500, -1, "boom")
    event = event_body()
    del event["personalSettings"]
    assert update(ctx, event).is_error
    assert ctx.ledger.recall("event", f"{CAL}:{EID}") is not None


# ---------------------------------------------------------------------------
# event_delete (B1, B2, B18)

def delete(ctx, **extra):
    return call_tool(ctx, "event_delete", {"calendar_id": CAL, "event_id": EID, **extra})


def test_event_delete_posts_delete_type_after_read(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    res = delete(ctx, delete_type="whole")
    assert not res.is_error, texts(res)
    assert srv.rec.calls() == [f"GET {EVENT_PATH}", f"GET {EVENT_PATH}", f"POST {EVENT_PATH}/delete"]
    assert body_of(srv.rec.requests[2]) == {"deleteType": "whole"}
    assert len(texts(res)) == 1
    assert "event_get" in errored(delete(ctx))  # the read was consumed


def test_event_delete_default_scope_is_this(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    delete(ctx)
    assert body_of(srv.rec.requests[-1]) == {"deleteType": "this"}


def test_event_delete_requires_read_first_with_no_http(tmp_path):
    srv = EventServer()
    msg = errored(delete(srv.ctx(tmp_path)))
    assert "event_get" in msg
    assert srv.rec.requests == []


def test_event_delete_refuses_modified_event_and_clears_read(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.state["updatedAt"] = "2026-12-01T09:30:00+09:00"
    msg = errored(delete(ctx))
    assert "modified by someone else" in msg and "force=true" in msg
    assert srv.writes() == []
    assert ctx.ledger.recall("event", f"{CAL}:{EID}") is None
    assert "event_get" in errored(delete(ctx, force=True))
    assert srv.writes() == []


def test_event_delete_force_saves_snapshot_and_announces(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.state["updatedAt"] = "2026-12-01T09:30:00+09:00"
    res = delete(ctx, force=True)
    assert not res.is_error, texts(res)
    assert srv.writes() == [f"POST {EVENT_PATH}/delete"]
    snaps = list(Path(ctx.settings.scratch_dir).glob("force-snapshot-calendar-event-*.json"))
    assert len(snaps) == 1
    assert str(snaps[0]) in " ".join(texts(res)[1:])


def test_event_delete_force_proceeds_when_reread_fails(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.rec.routes[f"GET {EVENT_PATH}"] = api_fail(500, -1, "boom")
    res = delete(ctx, force=True)
    assert not res.is_error, texts(res)
    assert srv.writes() == [f"POST {EVENT_PATH}/delete"]
    assert "No snapshot could be saved" in " ".join(texts(res)[1:])


def test_event_delete_without_force_propagates_failed_reread(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.rec.routes[f"GET {EVENT_PATH}"] = api_fail(500, -1, "boom")
    assert delete(ctx).is_error
    assert srv.writes() == []


def test_event_delete_rejects_bad_scope_without_http(tmp_path):
    srv = EventServer()
    msg = errored(delete(srv.ctx(tmp_path), delete_type="everything"))
    assert "delete_type must be one of" in msg
    assert srv.rec.requests == []


def test_event_delete_soft_failure_is_an_error_and_keeps_the_read(tmp_path):
    srv = EventServer()
    ctx = srv.ctx(tmp_path)
    read(ctx)
    srv.rec.routes[f"POST {EVENT_PATH}/delete"] = api_fail(200, -100201, "not found")
    assert delete(ctx).is_error
    assert ctx.ledger.recall("event", f"{CAL}:{EID}") is not None


def test_all_nine_calendar_tools_are_registered_with_expected_kinds():
    from dooray_mcp.registry import REGISTRY

    expected = {
        "calendar_list": "read", "calendar_get": "read", "calendar_create": "write",
        "calendar_members_set": "destructive", "event_list": "read", "event_get": "read",
        "event_create": "write", "event_update": "write", "event_delete": "destructive",
    }
    assert {n: REGISTRY[n].kind for n in expected} == expected
