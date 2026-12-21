"""Project domain tools: projects, categories, workflows, members, member groups, templates, tags, milestones."""

import json

import httpx
import pytest
from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, pem_block, texts

import dooray_mcp.tools.projects  # noqa: F401  (registers the project tools)

PID = "9000000000000000100"
TPL = "9000000000000000500"
WF = "9000000000000000601"
WF2 = "9000000000000000602"
M1 = "9000000000000000031"
M2 = "9000000000000000032"
TAG1 = "9000000000000000011"
TAG2 = "9000000000000000012"
MS = "9000000000000000020"
BASE = f"/project/v1/projects/{PID}"


def body_of(result):
    return json.loads(texts(result)[0])


def sent(rec: Recorder):
    """JSON body of the last request that carried one (the write)."""
    return json.loads([r for r in rec.requests if r.content][-1].content)


def run(tmp_path, routes, name, args, **settings):
    rec = Recorder(routes)
    result = call_tool(make_ctx(rec, tmp_path, **settings), name, args)
    return rec, result


# -- project_list / project_find -----------------------------------------------------


def _project(n, code, **extra):
    return {
        "id": f"9{n:018d}",
        "code": code,
        "wiki": {"id": None},
        "drive": {"id": "9000000000000000999"},
        **extra,
    }


def _combo_handler(data):
    """data: {(type, scope): [page0_rows, page1_rows, ...]}; records nothing, answers by query."""

    def handler(request):
        p = request.url.params
        pages = data.get((p.get("type"), p.get("scope")), [])
        page = int(p["page"])
        return api_ok(pages[page] if page < len(pages) else [])

    return handler


def test_project_list_walks_all_three_combinations(tmp_path):
    full_page = [_project(100 + i, f"p{i}") for i in range(100)]
    data = {
        (None, None): [full_page, [_project(300, "tail")]],
        ("private", None): [[_project(400, "@me"), _project(100, "dup")]],
        ("private", "public"): [],
    }
    rec = Recorder({"GET /project/v1/projects": _combo_handler(data)})
    result = call_tool(make_ctx(rec, tmp_path), "project_list", {})
    assert not result.is_error
    rows = body_of(result)
    assert [r["code"] for r in rows][-2:] == ["tail", "@me"]
    assert len(rows) == 102  # 100 + 1 + 1, the duplicate id is skipped
    assert rows[0]["wiki"] is None and rows[0]["drive"] == {"id": "9000000000000000999"}
    queries = [dict(r.url.params) for r in rec.requests]
    assert all(q["member"] == "me" and q["size"] == "100" for q in queries)
    assert [(q.get("type"), q.get("scope"), q["page"]) for q in queries] == [
        (None, None, "0"),
        (None, None, "1"),
        ("private", None, "0"),
        ("private", "public", "0"),
    ]


def test_project_list_slices_merged_list_when_page_or_size_given(tmp_path):
    rows_a = [_project(100 + i, f"p{i}") for i in range(5)]
    rec = Recorder({"GET /project/v1/projects": _combo_handler({(None, None): [rows_a]})})
    result = call_tool(make_ctx(rec, tmp_path), "project_list", {"page": 1, "size": 2})
    assert [r["code"] for r in body_of(result)] == ["p2", "p3"]


def test_project_list_single_filter_is_one_call_without_empty_keys(tmp_path):
    rec = Recorder({"GET /project/v1/projects": api_ok([_project(100, "@me")], total_count=7)})
    result = call_tool(make_ctx(rec, tmp_path), "project_list", {"type": "private", "page": 2})
    assert rec.calls() == ["GET /project/v1/projects"]
    params = dict(rec.requests[0].url.params)
    assert params == {"member": "me", "page": "2", "size": "100", "type": "private"}
    assert body_of(result)["totalCount"] == 7
    assert body_of(result)["items"][0]["wiki"] is None


def test_project_list_rejects_unknown_type_without_http(tmp_path):
    rec, result = run(tmp_path, {}, "project_list", {"type": "team"})
    assert result.is_error and rec.requests == []


def test_project_find_prefers_exact_code_and_stops_early(tmp_path):
    rows = [_project(100, "my-team-docs"), _project(101, "Team"), _project(102, "team"), _project(103, "never-read")]
    rec = Recorder(
        {
            "GET /project/v1/projects": _combo_handler({(None, None): [rows], ("private", None): [rows]}),
            "GET /project/v1/projects/9000000000000000101/tags": api_ok([]),
        }
    )
    # exact (case-insensitive) match is rank 0 at "Team"; the walk stops there
    rec.routes["GET /project/v1/projects/9000000000000000101/tags"] = api_ok(
        [{"id": TAG1, "name": "Kind: bug", "tagGroup": {"id": "1", "name": "Kind", "mandatory": True}}]
    )
    result = call_tool(make_ctx(rec, tmp_path), "project_find", {"code": "team"})
    found = body_of(result)
    assert found["code"] == "Team"
    assert found["mandatoryTagGroups"] == [{"group": "Kind", "tags": [{"id": TAG1, "name": "Kind: bug"}]}]
    assert sum(1 for c in rec.calls() if c == "GET /project/v1/projects") == 1


def test_project_find_ranks_normalized_then_contained(tmp_path):
    rows = [_project(100, "xx-my_proj-yy"), _project(101, "MY PROJ"), _project(102, "other")]
    rec = Recorder(
        {
            "GET /project/v1/projects": _combo_handler({(None, None): [rows]}),
            "GET /project/v1/projects/9000000000000000101/tags": api_ok([]),
        }
    )
    result = call_tool(make_ctx(rec, tmp_path), "project_find", {"code": "my-proj"})
    assert body_of(result)["code"] == "MY PROJ"  # norm-equal (rank 1) beats contained (rank 2)
    assert "mandatoryTagGroups" not in body_of(result)


def test_project_find_miss_is_a_message_not_an_error(tmp_path):
    rec = Recorder({"GET /project/v1/projects": _combo_handler({(None, None): [[_project(100, "alpha")]]})})
    result = call_tool(make_ctx(rec, tmp_path), "project_find", {"code": "zzz"})
    assert not result.is_error
    assert texts(result)[0].startswith("No active project matches code 'zzz'.")


# -- project_get / project_category_list ----------------------------------------------


def test_project_get_adds_mandatory_groups_in_first_seen_order(tmp_path):
    tags = [
        {"id": "1", "name": "B: x", "tagGroup": {"id": "g2", "name": "B", "mandatory": True}},
        {"id": "2", "name": "free", "tagGroup": None},
        {"id": "3", "name": "A: y", "tagGroup": {"id": "g1", "name": "A", "mandatory": True}},
        {"id": "4", "name": "B: z", "tagGroup": {"id": "g2", "name": "B", "mandatory": True}},
        {"id": "5", "name": "C: w", "tagGroup": {"id": "g3", "name": "C", "mandatory": False}},
    ]
    rec = Recorder(
        {f"GET {BASE}": api_ok({"id": PID, "code": "p", "wiki": {"id": None}}), f"GET {BASE}/tags": api_ok(tags)}
    )
    result = call_tool(make_ctx(rec, tmp_path), "project_get", {"project_id": PID})
    data = body_of(result)
    assert data["wiki"] is None
    assert [g["group"] for g in data["mandatoryTagGroups"]] == ["B", "A"]
    assert [t["id"] for t in data["mandatoryTagGroups"][0]["tags"]] == ["1", "4"]
    assert dict(rec.requests[1].url.params) == {"page": "0", "size": "100"}


def test_project_get_survives_a_failing_tag_read(tmp_path):
    rec = Recorder({f"GET {BASE}": api_ok({"id": PID, "code": "p"}), f"GET {BASE}/tags": api_fail(403)})
    result = call_tool(make_ctx(rec, tmp_path), "project_get", {"project_id": PID})
    assert not result.is_error
    assert body_of(result) == {"id": PID, "code": "p"}


def test_project_category_list(tmp_path):
    cats = [{"id": "1", "name": "Dev", "order": 1, "parentProjectCategoryId": None}]
    rec, result = run(tmp_path, {"GET /project/v1/project-categories": api_ok(cats)}, "project_category_list", {})
    assert body_of(result) == cats
    assert rec.requests[0].url.query == b""


# -- workflows ---------------------------------------------------------------------------


def test_workflow_list(tmp_path):
    rows = [{"id": WF, "name": "To do", "order": 1, "names": [], "class": "registered"}]
    rec, result = run(
        tmp_path, {f"GET {BASE}/workflows": api_ok(rows, total_count=1)}, "workflow_list", {"project_id": PID}
    )
    assert body_of(result) == {"totalCount": 1, "items": rows}


def test_workflow_create_sends_class_and_default_names(tmp_path):
    rec, result = run(
        tmp_path,
        {f"POST {BASE}/workflows": api_ok({"id": WF})},
        "workflow_create",
        {"project_id": PID, "workflow": {"name": "Review", "order": 150, "class": "working"}},
    )
    assert not result.is_error
    assert sent(rec) == {"name": "Review", "order": 150, "names": [], "class": "working"}
    assert body_of(result) == {"id": WF}


def test_workflow_create_accepts_workflow_class_spelling_and_rejects_bad_class(tmp_path):
    rec, ok = run(
        tmp_path,
        {f"POST {BASE}/workflows": api_ok({"id": WF})},
        "workflow_create",
        {"project_id": PID, "workflow": {"name": "R", "order": 1, "workflow_class": "closed"}},
    )
    assert sent(rec)["class"] == "closed"
    rec2, bad = run(
        tmp_path,
        {},
        "workflow_create",
        {"project_id": PID, "workflow": {"name": "R", "order": 1, "class": "done"}},
    )
    assert bad.is_error and rec2.requests == []
    assert "class" in texts(bad)[0]


def test_workflow_update_puts_full_body_and_reports_ok_for_null_result(tmp_path):
    names = [{"locale": "en_US", "name": "Review"}]
    rec, result = run(
        tmp_path,
        {f"PUT {BASE}/workflows/{WF}": api_ok(None)},
        "workflow_update",
        {
            "project_id": PID,
            "workflow_id": WF,
            "workflow": {"name": "Review", "order": 150, "class": "working", "names": names},
        },
    )
    assert sent(rec) == {"name": "Review", "order": 150, "names": names, "class": "working"}
    assert body_of(result) == {"ok": True}


def test_workflow_delete_posts_target_status(tmp_path):
    rec, result = run(
        tmp_path,
        {f"POST {BASE}/workflows/{WF}/delete": api_ok(None)},
        "workflow_delete",
        {"project_id": PID, "workflow_id": WF, "move_tasks_to": WF2},
    )
    assert sent(rec) == {"toBeWorkflowId": WF2}
    assert not result.is_error


def test_workflow_delete_requires_target_and_checks_its_characters(tmp_path):
    rec, missing = run(tmp_path, {}, "workflow_delete", {"project_id": PID, "workflow_id": WF})
    assert missing.is_error and rec.requests == []
    rec, bad = run(tmp_path, {}, "workflow_delete", {"project_id": PID, "workflow_id": WF, "move_tasks_to": "../x"})
    assert bad.is_error and rec.requests == []


def test_workflow_delete_soft_failure_is_an_error(tmp_path):
    rec, result = run(
        tmp_path,
        {f"POST {BASE}/workflows/{WF}/delete": api_fail(200, code=-100201, message="SERVICE_RESOURCE_NOT_FOUND")},
        "workflow_delete",
        {"project_id": PID, "workflow_id": WF, "move_tasks_to": WF2},
    )
    assert result.is_error and "-100201" in texts(result)[0]


# -- members ------------------------------------------------------------------------------


def test_project_member_list_adds_names_with_one_lookup_per_id(tmp_path):
    members = [
        {"organizationMemberId": M1, "role": "admin"},
        {"organizationMemberId": M2, "role": "member"},
        {"organizationMemberId": M1, "role": "member"},
    ]

    def lookup(request):
        return api_ok({"id": M1, "name": "Kim Example"})

    rec = Recorder(
        {
            f"GET {BASE}/members": api_ok(members),
            f"GET /common/v1/members/{M1}": lookup,
            f"GET /common/v1/members/{M2}": api_fail(404),
        }
    )
    result = call_tool(make_ctx(rec, tmp_path), "project_member_list", {"project_id": PID, "roles": "admin,member"})
    data = body_of(result)
    assert [m["name"] for m in data] == ["Kim Example", None, "Kim Example"]
    assert dict(rec.requests[0].url.params) == {"page": "0", "size": "20", "roles": "admin,member"}
    assert rec.calls().count(f"GET /common/v1/members/{M1}") == 1


def test_project_member_list_omits_empty_roles(tmp_path):
    rec = Recorder({f"GET {BASE}/members": api_ok([])})
    call_tool(make_ctx(rec, tmp_path), "project_member_list", {"project_id": PID, "roles": ""})
    assert "roles" not in rec.requests[0].url.params


def test_project_member_get_adds_name(tmp_path):
    rec, result = run(
        tmp_path,
        {
            f"GET {BASE}/members/{M1}": api_ok({"organizationMemberId": M1, "role": "member"}),
            f"GET /common/v1/members/{M1}": api_ok({"id": M1, "name": "Lee Example"}),
        },
        "project_member_get",
        {"project_id": PID, "member_id": M1},
    )
    assert body_of(result) == {"organizationMemberId": M1, "role": "member", "name": "Lee Example"}


def test_project_member_add_uses_wire_key_and_default_role(tmp_path):
    rec, result = run(
        tmp_path, {f"POST {BASE}/members": api_ok(None)}, "project_member_add", {"project_id": PID, "member_id": M1}
    )
    assert sent(rec) == {"organizationMemberId": M1, "role": "member"}
    rec, bad = run(tmp_path, {}, "project_member_add", {"project_id": PID, "member_id": M1, "role": "owner"})
    assert bad.is_error and rec.requests == []


def test_member_group_list_unwraps_nested_result(tmp_path):
    group = {"id": "9000000000000000700", "code": "devs", "project": {"id": PID, "code": "p"}}
    for raw, expected in (([[group]], [group]), ([group], [group]), ([], [])):
        rec, result = run(
            tmp_path, {f"GET {BASE}/member-groups": api_ok(raw)}, "member_group_list", {"project_id": PID}
        )
        assert body_of(result) == expected
    assert dict(rec.requests[0].url.params) == {"page": "0", "size": "20"}


def test_member_group_get_returns_members(tmp_path):
    group = {"id": "9000000000000000700", "code": "devs", "members": [{"id": M1, "name": "Kim Example"}]}
    rec, result = run(
        tmp_path,
        {f"GET {BASE}/member-groups/9000000000000000700": api_ok(group)},
        "member_group_get",
        {"project_id": PID, "member_group_id": "9000000000000000700"},
    )
    assert body_of(result) == group


# -- templates ------------------------------------------------------------------------------


def test_template_get_restores_tildes_and_sends_interpolation_only_when_true(tmp_path):
    tpl = {
        "id": TPL,
        "body": {"mimeType": None, "content": "range 1\\~10"},
        "guide": {"mimeType": "text/html", "content": "<p>a\\~b</p>"},
    }
    rec = Recorder({f"GET {BASE}/templates/{TPL}": api_ok(tpl)})
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "template_get", {"project_id": PID, "template_id": TPL})
    assert body_of(result)["body"]["content"] == "range 1~10"
    assert body_of(result)["guide"]["content"] == "<p>a\\~b</p>"
    assert "interpolation" not in rec.requests[0].url.params
    call_tool(ctx, "template_get", {"project_id": PID, "template_id": TPL, "interpolation": True})
    assert rec.requests[1].url.params["interpolation"] == "true"


def test_template_list_paginates_and_defensively_restores_tildes(tmp_path):
    rows = [{"id": TPL, "templateName": "T", "body": {"content": "a\\~b"}}]
    rec, result = run(
        tmp_path, {f"GET {BASE}/templates": api_ok(rows, total_count=1)}, "template_list", {"project_id": PID}
    )
    assert dict(rec.requests[0].url.params) == {"page": "0", "size": "20"}
    assert body_of(result)["items"][0]["body"]["content"] == "a~b"


def test_template_create_builds_wire_body(tmp_path):
    template = {
        "templateName": "Bug",
        "subject": "[Bug] ",
        "body": {"content": "path ~/x and ~~old~~"},
        "guide": {"mimeType": "text/html", "content": "<p>~</p>"},
        "users": {"to": [{"type": "member", "member": {"organizationMemberId": M1}}]},
        "tag_ids": [TAG1],
        "due_date_flag": False,
        "priority": "high",
    }
    rec, result = run(
        tmp_path,
        {f"POST {BASE}/templates": api_ok({"id": TPL})},
        "template_create",
        {"project_id": PID, "template": template},
    )
    assert not result.is_error
    assert sent(rec) == {
        "templateName": "Bug",
        "subject": "[Bug] ",
        "body": {"mimeType": "text/x-markdown", "content": "path \\~/x and ~~old~~"},
        "guide": {"mimeType": "text/html", "content": "<p>~</p>"},
        "users": {"to": [{"type": "member", "member": {"organizationMemberId": M1}}], "cc": []},
        "tagIds": [TAG1],
        "dueDateFlag": False,
        "priority": "high",
        "isDefault": False,
    }


def test_template_create_requires_name_and_body_content(tmp_path):
    rec, no_name = run(tmp_path, {}, "template_create", {"project_id": PID, "template": {"subject": "x"}})
    assert no_name.is_error and "templateName is required" in texts(no_name)[0]
    rec, no_content = run(
        tmp_path,
        {},
        "template_create",
        {"project_id": PID, "template": {"templateName": "T", "body": {"mimeType": "text/html"}}},
    )
    assert no_content.is_error and "template.body must carry a 'content' string" in texts(no_content)[0]
    assert rec.requests == []


def test_template_create_rejects_unknown_keys_and_user_without_object(tmp_path):
    rec, unknown = run(
        tmp_path, {}, "template_create", {"project_id": PID, "template": {"templateName": "T", "colour": "x"}}
    )
    assert unknown.is_error
    rec, bad_user = run(
        tmp_path,
        {},
        "template_create",
        {"project_id": PID, "template": {"templateName": "T", "users": {"to": [{"type": "group"}]}}},
    )
    assert bad_user.is_error and rec.requests == []


def test_template_create_accepts_template_as_json_text(tmp_path):
    rec, result = run(
        tmp_path,
        {f"POST {BASE}/templates": api_ok({"id": TPL})},
        "template_create",
        {"project_id": PID, "template": json.dumps({"template_name": "T", "is_default": True})},
    )
    assert not result.is_error
    assert sent(rec) == {"templateName": "T", "isDefault": True}


def test_template_create_refuses_secret_in_body_before_sending(tmp_path):
    rec, result = run(
        tmp_path,
        {f"POST {BASE}/templates": api_ok({"id": TPL})},
        "template_create",
        {"project_id": PID, "template": {"templateName": "T", "body": {"content": pem_block()}}},
    )
    assert result.is_error and rec.requests == []


CURRENT = {
    "id": TPL,
    "templateName": "Old",
    "tags": [{"id": TAG1}],
    "milestone": {"id": MS, "name": "m"},
    "dueDate": "2026-01-01T00:00:00+09:00",
    "isDefault": True,
    "users": {
        "to": [{"type": "member", "member": {"organizationMemberId": M1, "name": "Kim Example"}}],
        "cc": [
            {"type": "emailUser", "emailUser": {"emailAddress": "a@example.com", "name": "A"}},
            {"type": "group", "group": {"projectMemberGroupId": "9000000000000000700", "members": [{"name": "x"}]}},
        ],
    },
    "body": {"mimeType": "text/x-markdown", "content": "keep"},
}


def _update_routes(current=None, **extra):
    routes = {f"GET {BASE}/templates/{TPL}": api_ok(current or CURRENT), f"PUT {BASE}/templates/{TPL}": api_ok(None)}
    routes.update(extra)
    return routes


def test_template_update_fills_omitted_fields_from_current(tmp_path):
    rec, result = run(
        tmp_path,
        _update_routes(),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"templateName": "Renamed"}},
    )
    assert not result.is_error
    assert rec.calls() == [f"GET {BASE}/templates/{TPL}", f"PUT {BASE}/templates/{TPL}"]
    assert sent(rec) == {
        "templateName": "Renamed",
        "tagIds": [TAG1],
        "milestoneId": MS,
        "dueDate": "2026-01-01T00:00:00+09:00",
        "isDefault": True,
    }
    assert texts(result) == ['{"ok": true}']


def test_template_update_merges_users_per_side_and_announces_replacement(tmp_path):
    new_to = [{"type": "member", "member": {"organizationMemberId": M2}}]
    rec, result = run(
        tmp_path,
        _update_routes(),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"users": {"to": new_to}}},
    )
    users = sent(rec)["users"]
    assert users["to"] == new_to
    assert users["cc"] == [
        {"type": "emailUser", "emailUser": {"emailAddress": "a@example.com", "name": "A"}},
        {"type": "group", "group": {"projectMemberGroupId": "9000000000000000700"}},
    ]
    assert sent(rec)["templateName"] == "Old"
    notices = texts(result)[1:]
    assert notices == [f"[dooray-mcp] template_update replaced users.to: removed [member:{M1}], added [member:{M2}]."]


def test_template_update_empty_side_clears_it_and_announces(tmp_path):
    rec, result = run(
        tmp_path,
        _update_routes(),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"users": {"cc": []}}},
    )
    assert sent(rec)["users"]["cc"] == []
    assert sent(rec)["users"]["to"] == [{"type": "member", "member": {"organizationMemberId": M1}}]
    assert texts(result)[1] == (
        "[dooray-mcp] template_update replaced users.cc: removed [emailUser:a@example.com, group:9000000000000000700]."
    )


def test_template_update_null_is_ignored_and_announced_with_callers_spelling(tmp_path):
    rec, result = run(
        tmp_path,
        _update_routes(),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"templateName": "R", "tag_ids": None, "isDefault": None}},
    )
    assert sent(rec)["tagIds"] == [TAG1] and sent(rec)["isDefault"] is True
    assert texts(result)[1] == (
        "[dooray-mcp] template_update left these at their current value (a null is ignored, it does not clear): "
        "tag_ids, isDefault."
    )


def test_template_update_null_users_forms(tmp_path):
    rec, result = run(
        tmp_path,
        _update_routes(),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"users": {"to": None, "cc": None}}},
    )
    assert "users" in sent(rec)
    assert "users.to, users.cc" in texts(result)[1]
    rec, result = run(
        tmp_path,
        _update_routes(),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"users": None}},
    )
    assert "users" not in sent(rec)
    assert "users (no 'to'/'cc' key)" in texts(result)[1]


def test_template_update_tag_change_names_tags_from_the_project(tmp_path):
    tags = [
        {"id": TAG1, "name": "Area: old\nname"},
        {"id": TAG2, "name": "Area: new", "tagGroup": {"id": "g", "name": "Area", "mandatory": False}},
    ]
    rec, result = run(
        tmp_path,
        _update_routes(**{f"GET {BASE}/tags": api_ok(tags)}),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"tagIds": [TAG2]}},
    )
    assert sent(rec)["tagIds"] == [TAG2]
    assert texts(result)[1] == (
        f"[dooray-mcp] template_update replaced tags: removed [{TAG1} (Area: old name)], "
        f"added [{TAG2} (Area: new)], now [{TAG2} (Area: new)]."
    )


def test_template_update_tag_notice_falls_back_to_ids_when_tag_read_fails(tmp_path):
    rec, result = run(
        tmp_path,
        _update_routes(**{f"GET {BASE}/tags": api_fail(403)}),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"tagIds": []}},
    )
    assert not result.is_error
    assert sent(rec)["tagIds"] == []
    assert texts(result)[1] == f"[dooray-mcp] template_update replaced tags: removed [{TAG1}], now []."


def test_template_update_sends_body_unmerged_and_escaped(tmp_path):
    rec, result = run(
        tmp_path,
        _update_routes(),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"body": {"content": "a ~ b"}, "priority": "low"}},
    )
    payload = sent(rec)
    assert payload["body"] == {"mimeType": "text/x-markdown", "content": "a \\~ b"}
    assert payload["priority"] == "low"
    assert "guide" not in payload and "subject" not in payload and "users" not in payload


def test_template_update_without_current_milestone_or_default_omits_them(tmp_path):
    current = {"id": TPL, "templateName": "Old", "isDefault": None, "tags": []}
    rec, result = run(
        tmp_path,
        _update_routes(current),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"subject": "s"}},
    )
    assert sent(rec) == {"templateName": "Old", "subject": "s", "tagIds": []}


def test_template_update_never_puts_when_the_read_fails(tmp_path):
    rec, result = run(
        tmp_path,
        {f"GET {BASE}/templates/{TPL}": api_fail(500), f"PUT {BASE}/templates/{TPL}": api_ok(None)},
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"templateName": "x"}},
    )
    assert result.is_error
    assert rec.calls() == [f"GET {BASE}/templates/{TPL}"]


def test_template_update_refuses_bad_body_before_any_request(tmp_path):
    rec, result = run(
        tmp_path,
        _update_routes(),
        "template_update",
        {"project_id": PID, "template_id": TPL, "template": {"guide": {"mimeType": "text/html"}}},
    )
    assert result.is_error and "template.guide must carry a 'content' string" in texts(result)[0]
    assert rec.requests == []


def test_template_delete(tmp_path):
    rec, result = run(
        tmp_path,
        {f"DELETE {BASE}/templates/{TPL}": api_ok(None)},
        "template_delete",
        {"project_id": PID, "template_id": TPL},
    )
    assert rec.calls() == [f"DELETE {BASE}/templates/{TPL}"]
    assert body_of(result) == {"ok": True}


# -- tags -----------------------------------------------------------------------------------


def test_tag_list_and_get(tmp_path):
    tag = {"id": TAG1, "name": "Kind: bug", "color": "ff0000", "tagGroup": None}
    rec, result = run(
        tmp_path,
        {f"GET {BASE}/tags": api_ok([tag], total_count=1)},
        "tag_list",
        {"project_id": PID, "page": 1, "size": 50},
    )
    assert dict(rec.requests[0].url.params) == {"page": "1", "size": "50"}
    assert body_of(result) == {"totalCount": 1, "items": [tag]}
    rec, result = run(
        tmp_path, {f"GET {BASE}/tags/{TAG1}": api_ok(tag)}, "tag_get", {"project_id": PID, "tag_id": TAG1}
    )
    assert body_of(result) == tag


def test_tag_create_defaults_color_and_checks_it(tmp_path):
    rec, result = run(
        tmp_path, {f"POST {BASE}/tags": api_ok({"id": TAG1})}, "tag_create", {"project_id": PID, "name": "Kind:bug"}
    )
    assert sent(rec) == {"name": "Kind:bug", "color": "ffffff"}
    rec, result = run(
        tmp_path,
        {f"POST {BASE}/tags": api_ok({"id": TAG1})},
        "tag_create",
        {"project_id": PID, "name": "t", "color": "ff8800"},
    )
    assert sent(rec)["color"] == "ff8800"
    rec, bad = run(tmp_path, {}, "tag_create", {"project_id": PID, "name": "t", "color": "#ff8800"})
    assert bad.is_error and rec.requests == []


# -- milestones ------------------------------------------------------------------------------


def test_milestone_list_defaults_to_open(tmp_path):
    rec, result = run(
        tmp_path,
        {f"GET {BASE}/milestones": api_ok([{"id": MS, "status": "open"}])},
        "milestone_list",
        {"project_id": PID},
    )
    assert dict(rec.requests[0].url.params) == {"page": "0", "size": "100", "status": "open"}
    rec, _ = run(
        tmp_path, {f"GET {BASE}/milestones": api_ok([])}, "milestone_list", {"project_id": PID, "status": "closed"}
    )
    assert rec.requests[0].url.params["status"] == "closed"


def test_milestone_get(tmp_path):
    ms = {"id": MS, "name": "M", "status": "open", "startedAt": "2026-01-01+09:00", "closedAt": None}
    rec, result = run(
        tmp_path, {f"GET {BASE}/milestones/{MS}": api_ok(ms)}, "milestone_get", {"project_id": PID, "milestone_id": MS}
    )
    assert body_of(result) == ms


def test_milestone_create_uses_wire_keys(tmp_path):
    rec, result = run(
        tmp_path,
        {f"POST {BASE}/milestones": api_ok({"id": MS})},
        "milestone_create",
        {"project_id": PID, "name": "R1", "started_at": "2026-01-01+09:00", "ended_at": "2026-12-31+09:00"},
    )
    assert sent(rec) == {"name": "R1", "startedAt": "2026-01-01+09:00", "endedAt": "2026-12-31+09:00"}
    assert body_of(result) == {"id": MS}


def test_milestone_update_merges_current_fields_and_refuses_empty(tmp_path):
    # The PUT is refused (HTTP 400) without status, so omitted fields are filled from the current milestone.
    current = {"id": MS, "name": "Sprint 1", "status": "open", "startedAt": "2026-06-01+09:00",
               "endedAt": "2026-06-15+09:00", "closedAt": None}
    rec, result = run(
        tmp_path,
        {f"GET {BASE}/milestones/{MS}": api_ok(current), f"PUT {BASE}/milestones/{MS}": api_ok(None)},
        "milestone_update",
        {"project_id": PID, "milestone_id": MS, "name": "Sprint 1b", "ended_at": "2026-06-30+09:00"},
    )
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"GET {BASE}/milestones/{MS}", f"PUT {BASE}/milestones/{MS}"]
    assert sent(rec) == {"name": "Sprint 1b", "status": "open", "startedAt": "2026-06-01+09:00",
                         "endedAt": "2026-06-30+09:00"}
    rec, empty = run(
        tmp_path,
        {f"PUT {BASE}/milestones/{MS}": api_ok(None)},
        "milestone_update",
        {"project_id": PID, "milestone_id": MS},
    )
    assert empty.is_error and rec.requests == []
    assert "needs at least one of name, status, started_at or ended_at" in texts(empty)[0]


def test_milestone_delete(tmp_path):
    rec, result = run(
        tmp_path,
        {f"DELETE {BASE}/milestones/{MS}": api_ok(None)},
        "milestone_delete",
        {"project_id": PID, "milestone_id": MS},
    )
    assert rec.calls() == [f"DELETE {BASE}/milestones/{MS}"]
    assert not result.is_error


# -- cross-cutting (B19, B21) -----------------------------------------------------------------


@pytest.mark.parametrize(
    "name, args",
    [
        ("project_get", {"project_id": "../x"}),
        ("workflow_list", {"project_id": "a/b"}),
        ("tag_get", {"project_id": PID, "tag_id": "1?x"}),
        ("milestone_delete", {"project_id": PID, "milestone_id": "%2e"}),
        ("template_delete", {"project_id": PID, "template_id": ".."}),
        ("member_group_get", {"project_id": PID, "member_group_id": "a b"}),
    ],
)
def test_id_arguments_with_path_characters_are_refused_without_http(tmp_path, name, args):
    rec, result = run(tmp_path, {}, name, args)
    assert result.is_error and rec.requests == []


def test_api_failure_envelope_becomes_an_error_result(tmp_path):
    rec, result = run(
        tmp_path, {f"GET {BASE}": api_fail(404, code=-1, message="not found")}, "project_get", {"project_id": PID}
    )
    assert result.is_error and "404" in texts(result)[0]


def test_transport_failure_in_member_name_lookup_gives_null_name(tmp_path):
    def broken(request):
        raise httpx.ConnectError("boom")

    rec, result = run(
        tmp_path,
        {
            f"GET {BASE}/members/{M1}": api_ok({"organizationMemberId": M1, "role": "member"}),
            f"GET /common/v1/members/{M1}": broken,
        },
        "project_member_get",
        {"project_id": PID, "member_id": M1},
    )
    assert not result.is_error
    assert body_of(result)["name"] is None


# -- tag_group_update ---------------------------------------------------------------------

GROUP = "9000000000000000040"


def _group_tags(mandatory=True, select_one=False):
    group = {"id": GROUP, "name": "kind", "mandatory": mandatory, "selectOne": select_one}
    return api_ok([
        {"id": TAG1, "name": "kind:bug", "tagGroup": group},
        {"id": TAG2, "name": "plain", "tagGroup": None},
    ])


def test_tag_group_update_sends_only_the_given_flag_and_reports_the_previous_values(tmp_path):
    routes = {f"GET {BASE}/tags": _group_tags(), f"PUT {BASE}/tag-groups/{GROUP}": api_ok(None)}
    rec, result = run(tmp_path, routes, "tag_group_update",
                      {"project_id": PID, "tag_group_id": GROUP, "select_one": True})
    data = body_of(result)
    assert sent(rec) == {"selectOne": True}
    assert data == {"tagGroupId": GROUP, "name": "kind", "before": {"mandatory": True, "selectOne": False},
                    "after": {"mandatory": True, "selectOne": True}}


def test_tag_group_update_refreshes_the_cached_tags_used_by_task_create(tmp_path):
    from dooray_mcp.tools._tags import project_tags

    routes = {f"GET {BASE}/tags": _group_tags(), f"PUT {BASE}/tag-groups/{GROUP}": api_ok(None)}
    rec = Recorder(routes)
    ctx = make_ctx(rec, tmp_path)
    import asyncio

    asyncio.run(project_tags(ctx, PID))
    call_tool(ctx, "tag_group_update", {"project_id": PID, "tag_group_id": GROUP, "mandatory": False})
    before = len(rec.requests)
    asyncio.run(project_tags(ctx, PID))
    assert len(rec.requests) == before + 1


def test_tag_group_update_refuses_no_flags_and_an_unknown_group(tmp_path):
    routes = {f"GET {BASE}/tags": _group_tags()}
    rec, result = run(tmp_path, routes, "tag_group_update", {"project_id": PID, "tag_group_id": GROUP})
    assert result.is_error and "mandatory or select_one" in texts(result)[0] and rec.requests == []
    rec, result = run(tmp_path, routes, "tag_group_update",
                      {"project_id": PID, "tag_group_id": "9000000000000000049", "mandatory": True})
    assert result.is_error and "tag_list" in texts(result)[0]
    assert not any(r.method == "PUT" for r in rec.requests)
