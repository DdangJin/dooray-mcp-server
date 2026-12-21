"""Resource reservation tools (B11, B15, B19, B21-B23, B34)."""

from __future__ import annotations

import json

from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, pem_block, texts

import dooray_mcp.tools  # noqa: F401  registers every tool
from dooray_mcp.registry import REGISTRY

BASE = "/reservation/v1"
RES_ID = "9000000000000000001"
CAT_ID = "9000000000000000002"
RSV_ID = "9000000000000000003"

RESERVATION_TOOLS = [
    "resource_category_list",
    "resource_list",
    "resource_get",
    "reservation_list",
    "reservation_get",
    "reservation_create",
    "reservation_update",
    "reservation_delete",
]


def run(tmp_path, routes, name, args, **settings):
    rec = Recorder(routes)
    ctx = make_ctx(rec, tmp_path, **settings)
    return rec, call_tool(ctx, name, args)


def body_of(result):
    return json.loads(texts(result)[0])


def query_of(request):
    return dict(request.url.params)


# ---------------------------------------------------------------------------
# registration


def test_kinds_and_acl_note():
    kinds = {n: REGISTRY[n].kind for n in RESERVATION_TOOLS}
    assert kinds == {
        "resource_category_list": "read",
        "resource_list": "read",
        "resource_get": "read",
        "reservation_list": "read",
        "reservation_get": "read",
        "reservation_create": "write",
        "reservation_update": "write",
        "reservation_delete": "destructive",
    }
    for name in RESERVATION_TOOLS:
        assert "403" in REGISTRY[name].description, name  # B34


# ---------------------------------------------------------------------------
# reads


def test_category_list_request_and_paging(tmp_path):
    rec, res = run(
        tmp_path,
        {f"GET {BASE}/resource-categories": api_ok([{"id": CAT_ID, "type": "meetingRoom", "name": "Rooms"}], 1)},
        "resource_category_list",
        {"page": 1, "size": 5},
    )
    assert not res.is_error
    assert query_of(rec.requests[0]) == {"page": "1", "size": "5"}
    assert body_of(res) == {"totalCount": 1, "items": [{"id": CAT_ID, "type": "meetingRoom", "name": "Rooms"}]}


def test_category_list_defaults_and_non_list_result(tmp_path):
    rec, res = run(tmp_path, {f"GET {BASE}/resource-categories": api_ok(None)}, "resource_category_list", {})
    assert query_of(rec.requests[0]) == {"page": "0", "size": "20"}
    assert res.is_error
    assert "expected a list of resource categories" in texts(res)[0]


def test_resource_list_all_resources(tmp_path):
    rec, res = run(
        tmp_path,
        {f"GET {BASE}/resources": api_ok([{"id": RES_ID, "name": "Room A", "use": True}])},
        "resource_list",
        {"category_id": CAT_ID, "page": 2, "size": 10},
    )
    assert not res.is_error
    assert query_of(rec.requests[0]) == {"page": "2", "size": "10", "resourceCategoryId": CAT_ID}
    assert body_of(res) == [{"id": RES_ID, "name": "Room A", "use": True}]


def test_resource_list_without_category_sends_no_filter(tmp_path):
    rec, _ = run(tmp_path, {f"GET {BASE}/resources": api_ok([])}, "resource_list", {"category_id": ""})
    assert query_of(rec.requests[0]) == {"page": "0", "size": "20"}


def test_resource_list_reservable_only_is_not_paged_and_says_so(tmp_path):
    rec, res = run(
        tmp_path,
        {f"GET {BASE}/reservable-resources": api_ok([{"id": RES_ID}])},
        "resource_list",
        {"reservable_only": True, "category_id": CAT_ID, "page": 3},
    )
    assert rec.calls() == [f"GET {BASE}/reservable-resources"]
    assert query_of(rec.requests[0]) == {"resourceCategoryId": CAT_ID}
    assert any("page and size are ignored" in t for t in texts(res)[1:])


def test_resource_list_reservable_only_defaults_give_no_notice(tmp_path):
    _, res = run(
        tmp_path, {f"GET {BASE}/reservable-resources": api_ok([])}, "resource_list", {"reservable_only": True}
    )
    assert len(texts(res)) == 1


def test_resource_get(tmp_path):
    detail = {"id": RES_ID, "name": "Room A", "users": {"users": [], "managers": []}, "reservationUnit": "hour"}
    routes = {f"GET {BASE}/resources/{RES_ID}": api_ok(detail)}
    rec, res = run(tmp_path, routes, "resource_get", {"resource_id": RES_ID})
    assert rec.calls() == [f"GET {BASE}/resources/{RES_ID}"]
    assert body_of(res) == detail


def test_resource_get_rejects_non_object(tmp_path):
    _, res = run(tmp_path, {f"GET {BASE}/resources/{RES_ID}": api_ok([])}, "resource_get", {"resource_id": RES_ID})
    assert res.is_error and "expected a resource object" in texts(res)[0]


def test_reservation_list_joins_resource_ids(tmp_path):
    other = "9000000000000000004"
    rec, res = run(
        tmp_path,
        {f"GET {BASE}/resource-reservations": api_ok([{"id": RSV_ID}])},
        "reservation_list",
        {
            "time_min": "2024-01-01T00:00:00+09:00",
            "time_max": "2024-01-02T00:00:00+09:00",
            "resource_ids": [RES_ID, other],
            "size": 7,
        },
    )
    assert not res.is_error
    assert query_of(rec.requests[0]) == {
        "timeMin": "2024-01-01T00:00:00+09:00",
        "timeMax": "2024-01-02T00:00:00+09:00",
        "resourceIds": f"{RES_ID},{other}",
        "page": "0",
        "size": "7",
    }


def test_reservation_list_without_resource_ids_omits_filter(tmp_path):
    rec, _ = run(
        tmp_path,
        {f"GET {BASE}/resource-reservations": api_ok([])},
        "reservation_list",
        {"time_min": "2024-01-01T00:00:00+09:00", "time_max": "2024-01-02T00:00:00+09:00", "resource_ids": []},
    )
    assert "resourceIds" not in query_of(rec.requests[0])


def test_reservation_get_plain_and_occurrence_id(tmp_path):
    occurrence = f"{RSV_ID}-20230202T090000Z"  # B19: '-' and letters pass
    rec, res = run(
        tmp_path,
        {f"GET {BASE}/resource-reservations/{occurrence}": api_ok({"id": occurrence, "subject": "Sync"})},
        "reservation_get",
        {"reservation_id": occurrence},
    )
    assert not res.is_error
    assert rec.calls() == [f"GET {BASE}/resource-reservations/{occurrence}"]
    assert body_of(res)["subject"] == "Sync"


def test_reservation_get_rejects_non_object(tmp_path):
    routes = {f"GET {BASE}/resource-reservations/{RSV_ID}": api_ok(None)}
    _, res = run(tmp_path, routes, "reservation_get", {"reservation_id": RSV_ID})
    assert res.is_error and "expected a reservation object" in texts(res)[0]


def test_forbidden_acl_error_is_in_band(tmp_path):
    _, res = run(
        tmp_path,
        {f"GET {BASE}/resource-categories": api_fail(403, -1, "AUTH_FORBIDDEN_ACL_SERVICE_ERROR")},
        "resource_category_list",
        {},
    )
    assert res.is_error  # B21/B22


# ---------------------------------------------------------------------------
# create


FULL_CREATE = {
    "resourceId": RES_ID,
    "subject": "Planning",
    "startedAt": "2024-03-04T10:00:00+09:00",
    "endedAt": "2024-03-04T11:00:00+09:00",
}


def test_create_fills_documented_defaults(tmp_path):
    rec, res = run(
        tmp_path,
        {f"POST {BASE}/resource-reservations": api_ok({"id": RSV_ID})},
        "reservation_create",
        {"reservation": FULL_CREATE},
    )
    assert not res.is_error
    assert rec.calls() == [f"POST {BASE}/resource-reservations"]
    assert json.loads(rec.requests[0].content) == {**FULL_CREATE, "wholeDayFlag": False, "class": "public"}
    assert body_of(res) == {"id": RSV_ID}


def test_create_sends_recurrence_and_alarms_with_defaults(tmp_path):
    reservation = {
        **FULL_CREATE,
        "wholeDayFlag": True,
        "class": "private",
        "recurrenceRule": {"frequency": "weekly", "until": "2024-04-04T00:00:00+09:00", "byday": "MO,TU"},
        "alarms": [{"trigger": "TRIGGER:-PT10M"}],
    }
    rec, res = run(
        tmp_path,
        {f"POST {BASE}/resource-reservations": api_ok({"id": RSV_ID, "masterResourceReservationId": RSV_ID})},
        "reservation_create",
        {"reservation": reservation},
    )
    assert not res.is_error
    sent = json.loads(rec.requests[0].content)
    assert sent["wholeDayFlag"] is True and sent["class"] == "private"
    assert sent["recurrenceRule"] == {
        "frequency": "weekly",
        "interval": 1,
        "until": "2024-04-04T00:00:00+09:00",
        "byday": "MO,TU",
        "timezoneName": "Asia/Seoul",
    }
    assert sent["alarms"] == [{"action": "mail", "trigger": "TRIGGER:-PT10M"}]


def test_create_accepts_json_text_object(tmp_path):  # B23
    rec, res = run(
        tmp_path,
        {f"POST {BASE}/resource-reservations": api_ok({"id": RSV_ID})},
        "reservation_create",
        {"reservation": json.dumps(FULL_CREATE)},
    )
    assert not res.is_error and len(rec.requests) == 1


def test_create_missing_key_and_bad_values_are_refused_without_http(tmp_path):
    cases = [
        ({k: v for k, v in FULL_CREATE.items() if k != "startedAt"}, "reservation.startedAt is required."),
        ({**FULL_CREATE, "class": "secret"}, "reservation.class must be 'public' or 'private'."),
        (
            {**FULL_CREATE, "recurrenceRule": {"frequency": "hourly", "until": "x"}},
            "reservation.recurrenceRule.frequency must be",
        ),
        ({**FULL_CREATE, "alarms": [{"action": "sms", "trigger": "t"}]}, "reservation.alarms[0].action must be"),
    ]
    for reservation, expected in cases:
        rec, res = run(tmp_path, {}, "reservation_create", {"reservation": reservation})
        assert res.is_error and expected in texts(res)[0], expected
        assert rec.requests == []


def test_create_unknown_keys_are_named(tmp_path):
    rec, res = run(tmp_path, {}, "reservation_create", {"reservation": {**FULL_CREATE, "color": "red"}})
    assert res.is_error
    assert (
        "Unknown key 'color' in reservation; allowed keys are resourceId, subject, startedAt, endedAt, wholeDayFlag, "
        "class, recurrenceRule, alarms." in texts(res)[0]
    )
    assert rec.requests == []
    _, res = run(
        tmp_path,
        {},
        "reservation_create",
        {"reservation": {**FULL_CREATE, "recurrenceRule": {"frequency": "daily", "until": "u", "oops": 1}}},
    )
    assert "Unknown key 'oops' in reservation.recurrenceRule" in texts(res)[0]


def test_create_refuses_secret_in_subject(tmp_path):  # B15
    rec, res = run(
        tmp_path, {}, "reservation_create", {"reservation": {**FULL_CREATE, "subject": pem_block()}}
    )
    assert res.is_error
    assert rec.requests == []


def test_create_rejects_unknown_top_level_argument(tmp_path):  # B23
    rec, res = run(tmp_path, {}, "reservation_create", {"reservation": FULL_CREATE, "resource_id": RES_ID})
    assert res.is_error and rec.requests == []


# ---------------------------------------------------------------------------
# update (B11)

UPDATE_BASE = {
    "subject": "Planning v2",
    "startedAt": "2024-03-04T10:00:00+09:00",
    "endedAt": "2024-03-04T12:00:00+09:00",
}
RSV_PATH = f"{BASE}/resource-reservations/{RSV_ID}"


def test_update_with_both_fields_skips_the_read(tmp_path):
    rec, res = run(
        tmp_path,
        {f"PUT {RSV_PATH}": api_ok(None)},
        "reservation_update",
        {"reservation_id": RSV_ID, "reservation": {**UPDATE_BASE, "wholeDayFlag": False, "class": "public"}},
    )
    assert not res.is_error
    assert rec.calls() == [f"PUT {RSV_PATH}"]
    assert json.loads(rec.requests[0].content) == {
        **UPDATE_BASE,
        "wholeDayFlag": False,
        "class": "public",
        "updateType": "this",
    }
    assert body_of(res) == {"ok": True}
    assert len(texts(res)) == 1


def test_update_fills_omitted_fields_from_stored_reservation(tmp_path):
    rec, res = run(
        tmp_path,
        {
            f"GET {RSV_PATH}": api_ok({"id": RSV_ID, "wholeDayFlag": True, "class": "private"}),
            f"PUT {RSV_PATH}": api_ok(None),
        },
        "reservation_update",
        {"reservation_id": RSV_ID, "reservation": {**UPDATE_BASE, "updateType": "whole"}},
    )
    assert not res.is_error
    assert rec.calls() == [f"GET {RSV_PATH}", f"PUT {RSV_PATH}"]
    assert json.loads(rec.requests[1].content) == {
        **UPDATE_BASE,
        "wholeDayFlag": True,
        "class": "private",
        "updateType": "whole",
    }
    assert (
        "[dooray-mcp] Omitted fields were filled from the stored reservation before saving: "
        "wholeDayFlag=true, class='private'." in texts(res)
    )


def test_update_keeps_explicit_value_and_fills_only_the_missing_one(tmp_path):
    rec, res = run(
        tmp_path,
        {
            f"GET {RSV_PATH}": api_ok({"wholeDayFlag": True, "class": "private"}),
            f"PUT {RSV_PATH}": api_ok(None),
        },
        "reservation_update",
        {"reservation_id": RSV_ID, "reservation": {**UPDATE_BASE, "class": "public"}},
    )
    sent = json.loads(rec.requests[1].content)
    assert sent["class"] == "public" and sent["wholeDayFlag"] is True
    assert any("wholeDayFlag=true." in t and "class=" not in t for t in texts(res)[1:])


def test_update_drops_keys_the_stored_reservation_does_not_report(tmp_path):
    rec, res = run(
        tmp_path,
        {f"GET {RSV_PATH}": api_ok({"id": RSV_ID, "wholeDayFlag": "yes"}), f"PUT {RSV_PATH}": api_ok(None)},
        "reservation_update",
        {"reservation_id": RSV_ID, "reservation": UPDATE_BASE},
    )
    sent = json.loads(rec.requests[1].content)
    assert "wholeDayFlag" not in sent and "class" not in sent
    notes = " ".join(texts(res)[1:])
    assert "No wholeDayFlag was sent" in notes and "No class was sent" in notes


def test_update_read_failure_stops_before_put(tmp_path):
    rec, res = run(
        tmp_path,
        {f"GET {RSV_PATH}": api_fail(404, -1, "gone"), f"PUT {RSV_PATH}": api_ok(None)},
        "reservation_update",
        {"reservation_id": RSV_ID, "reservation": UPDATE_BASE},
    )
    assert res.is_error
    assert "the current reservation could not be read (gone), so nothing was changed" in texts(res)[0]
    assert rec.calls() == [f"GET {RSV_PATH}"]


def test_update_sends_recurrence_and_alarms(tmp_path):
    reservation = {
        **UPDATE_BASE,
        "wholeDayFlag": False,
        "class": "public",
        "updateType": "wholeFromThis",
        "recurrenceRule": {"frequency": "daily", "until": "2024-05-01T00:00:00+09:00", "interval": 2},
        "alarms": [{"action": "mail", "trigger": "TRIGGER:-PT30M"}],
    }
    rec, _ = run(
        tmp_path,
        {f"PUT {RSV_PATH}": api_ok(None)},
        "reservation_update",
        {"reservation_id": RSV_ID, "reservation": reservation},
    )
    sent = json.loads(rec.requests[0].content)
    assert sent["updateType"] == "wholeFromThis"
    assert sent["recurrenceRule"]["interval"] == 2 and sent["recurrenceRule"]["timezoneName"] == "Asia/Seoul"
    assert sent["alarms"] == [{"action": "mail", "trigger": "TRIGGER:-PT30M"}]


def test_update_validation_refusals_send_nothing(tmp_path):
    cases = [
        ({k: v for k, v in UPDATE_BASE.items() if k != "subject"}, "reservation.subject is required."),
        ({**UPDATE_BASE, "updateType": "all"}, "reservation.updateType must be 'whole', 'this' or 'wholeFromThis'."),
        ({**UPDATE_BASE, "class": "x"}, "reservation.class must be 'public' or 'private'."),
        (
            {**UPDATE_BASE, "resourceId": RES_ID},
            "Unknown key 'resourceId' in reservation; allowed keys are subject, startedAt, endedAt, wholeDayFlag, "
            "class, updateType, recurrenceRule, alarms.",
        ),
    ]
    for reservation, expected in cases:
        rec, res = run(tmp_path, {}, "reservation_update", {"reservation_id": RSV_ID, "reservation": reservation})
        assert res.is_error and expected in texts(res)[0], expected
        assert rec.requests == []


def test_update_refuses_secret(tmp_path):  # B15
    rec, res = run(
        tmp_path,
        {},
        "reservation_update",
        {
            "reservation_id": RSV_ID,
            "reservation": {**UPDATE_BASE, "subject": pem_block(), "wholeDayFlag": False, "class": "public"},
        },
    )
    assert res.is_error and rec.requests == []


# ---------------------------------------------------------------------------
# delete and ids


def test_delete_sends_delete_type_body(tmp_path):
    rec, res = run(
        tmp_path,
        {f"DELETE {RSV_PATH}": api_ok(None)},
        "reservation_delete",
        {"reservation_id": RSV_ID, "delete_type": "wholeFromThis"},
    )
    assert not res.is_error
    assert json.loads(rec.requests[0].content) == {"deleteType": "wholeFromThis"}


def test_delete_default_sends_empty_delete_type(tmp_path):
    rec, res = run(tmp_path, {f"DELETE {RSV_PATH}": api_ok(None)}, "reservation_delete", {"reservation_id": RSV_ID})
    assert json.loads(rec.requests[0].content) == {"deleteType": ""}
    assert body_of(res) == {"ok": True}


def test_delete_rejects_unknown_scope(tmp_path):
    rec, res = run(
        tmp_path, {}, "reservation_delete", {"reservation_id": RSV_ID, "delete_type": "everything"}
    )
    assert res.is_error
    assert "delete_type must be 'whole', 'this', 'wholeFromThis' or an empty string." in texts(res)[0]
    assert rec.requests == []


def test_path_unsafe_ids_are_refused_before_any_request(tmp_path):  # B19
    for name, args in [
        ("resource_get", {"resource_id": "../x"}),
        ("reservation_get", {"reservation_id": "1/2"}),
        ("reservation_delete", {"reservation_id": "a?b"}),
        ("reservation_update", {"reservation_id": "..", "reservation": UPDATE_BASE}),
    ]:
        rec, res = run(tmp_path, {}, name, args)
        assert res.is_error and rec.requests == [], name
