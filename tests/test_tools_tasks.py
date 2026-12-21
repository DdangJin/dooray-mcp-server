"""Task tools: task_list, task_list_by_member, task_get, task_create, task_update and the state actions."""

import json
import stat

import httpx
import pytest
from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, texts

from dooray_mcp.tools import tasks as task_tools

TID = "9000000000000000001"
TID2 = "9000000000000000002"
PID = "9000000000000000100"
OTHER_PID = "9000000000000000101"
TARGET_PID = "9000000000000000102"
MEMBER_A = "9000000000000000201"
MEMBER_B = "9000000000000000202"
MEMBER_C = "9000000000000000203"
TAG_BUG = "9000000000000000011"
TAG_IMPROVE = "9000000000000000012"
TAG_OTHER = "9000000000000000013"
MILESTONE = "9000000000000000020"
GROUP = "9000000000000000050"
SCOPED = f"/project/v1/projects/{PID}/posts/{TID}"
OVERVIEW = f"/project/v1/posts/{TID}"
TAGS_PATH = f"/project/v1/projects/{PID}/tags"


def ok(result=None, **kw):
    return lambda request: api_ok(result, **kw)


def member(mid, name="Member"):
    return {"type": "member", "member": {"organizationMemberId": mid, "name": name}, "workflow": {"id": "1"}}


def detail(**over):
    task = {
        "id": TID,
        "subject": "Original",
        "number": 7,
        "taskNumber": "PRJ-7",
        "priority": "normal",
        "project": {"id": PID, "code": "PRJ"},
        "body": {"mimeType": "text/x-markdown", "content": "Body text"},
        "tags": [{"id": TAG_BUG}],
        "users": {
            "from": {"type": "member", "member": {"organizationMemberId": MEMBER_C}},
            "to": [member(MEMBER_A)],
            "cc": [{"type": "emailUser", "emailUser": {"emailAddress": "guest@example.com", "name": "Guest"}}],
        },
        "milestone": {"id": MILESTONE, "name": "M1"},
        "dueDate": "2026-12-31T18:00:00+09:00",
        "dueDateFlag": True,
    }
    task.update(over)
    return task


TAG_LIST = [
    {"id": TAG_BUG, "name": "Type: Bug", "tagGroup": {"id": "g1", "name": "Type", "mandatory": True}},
    {"id": TAG_IMPROVE, "name": "Type: Improve", "tagGroup": {"id": "g1", "name": "Type", "mandatory": True}},
    {"id": TAG_OTHER, "name": "urgent", "tagGroup": None},
]


def sequence(*responses):
    """A route answering the given results in order (the last one repeats)."""
    state = {"n": 0}

    def answer(request):
        item = responses[min(state["n"], len(responses) - 1)]
        state["n"] += 1
        return item(request) if callable(item) else api_ok(item)

    return answer


def puts(rec):
    return [r for r in rec.requests if r.method == "PUT"]


def body_of(request):
    return json.loads(request.content)


def read_then(rec, tmp_path, **settings):
    ctx = make_ctx(rec, tmp_path, **settings)
    result = call_tool(ctx, "task_get", {"task_id": TID, "project_id": PID})
    assert not result.is_error, texts(result)
    return ctx


# -- task_list -------------------------------------------------------------------


def test_task_list_sends_filters_and_enriches_tags(tmp_path):
    rec = Recorder({
        f"GET /project/v1/projects/{PID}/posts": ok(
            [{"id": TID, "project": {"id": PID}, "tags": [{"id": TAG_BUG}]}], total_count=1
        ),
        f"GET {TAGS_PATH}": ok(TAG_LIST),
    })
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "task_list", {
        "project_id": PID, "order": "-createdAt", "tag_ids": f"{TAG_BUG},{TAG_IMPROVE}", "task_number": 7,
        "parent_task_id": f"https://example.dooray.com/project/tasks/{TID2}", "workflow_classes": "working,closed",
        "created_at": "2026-01-01~2026-01-31T10:00:00", "due_at": "next-7d", "to_member_size": 1,
    })
    assert not result.is_error, texts(result)
    req = rec.requests[0]
    assert req.method == "GET" and req.url.path == f"/project/v1/projects/{PID}/posts"
    q = req.url.params
    assert q["page"] == "0" and q["size"] == "100" and q["order"] == "-createdAt"
    assert q["tagIds"] == f"{TAG_BUG},{TAG_IMPROVE}" and q["postNumber"] == "7" and q["parentPostId"] == TID2
    assert q["postWorkflowClasses"] == "working,closed" and q["toMemberSize"] == "1"
    assert q["createdAt"] == "2026-01-01T00:00:00+09:00~2026-01-31T10:00:00+09:00"
    assert q["dueAt"] == "next-7d"
    assert "fromEmailAddress" not in q and "subjects" not in q
    data = json.loads(texts(result)[0])
    assert data["totalCount"] == 1
    assert data["items"][0]["tags"] == [{"id": TAG_BUG, "name": "Type: Bug"}]


def test_task_list_rejects_tag_names_before_any_request(tmp_path):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_list", {"project_id": PID, "tag_ids": "Type: Bug"})
    assert result.is_error and rec.requests == []


def test_date_filter_normalization():
    assert task_tools.normalize_date_filter(" today ") == "today"
    assert task_tools.normalize_date_filter("2026-01-01/2026-01-02") == (
        "2026-01-01T00:00:00+09:00~2026-01-02T00:00:00+09:00"
    )
    assert task_tools.normalize_date_filter("2026-01-01T00:00:00Z~") == "2026-01-01T00:00:00Z~"


# -- task_list_by_member ---------------------------------------------------------------


def test_task_list_by_member_needs_a_filter(tmp_path):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_list_by_member", {"project_id": [PID]})
    assert result.is_error and "member_get" in texts(result)[0] and rec.requests == []


def test_task_list_by_member_scans_projects_and_reports_failures(tmp_path, monkeypatch):
    monkeypatch.setattr(task_tools, "RETRY_DELAY", 0)
    rows = [{"id": TID, "project": {"id": PID}}]
    rec = Recorder({
        f"GET /project/v1/projects/{PID}/posts": sequence(lambda r: api_fail(429, -1, "slow down"), rows),
        f"GET /project/v1/projects/{OTHER_PID}/posts": lambda r: api_fail(500, -1, "boom"),
    })
    result = call_tool(make_ctx(rec, tmp_path), "task_list_by_member",
                       {"assignee_id": MEMBER_A, "project_id": [PID, OTHER_PID]})
    assert not result.is_error, texts(result)
    assert json.loads(texts(result)[0]) == rows
    q = rec.requests[0].url.params
    assert q["toMemberIds"] == MEMBER_A and q["order"] == "-createdAt" and q["size"] == "100" and "ccMemberIds" not in q
    assert rec.calls().count(f"GET /project/v1/projects/{PID}/posts") == 2  # one retry after 429
    assert any(f"Skipped 1 project(s) because of errors: {OTHER_PID}" in t for t in texts(result))


def test_task_list_by_member_all_failed_raises(tmp_path):
    rec = Recorder({f"GET /project/v1/projects/{PID}/posts": lambda r: api_fail(500, -1, "boom")})
    result = call_tool(make_ctx(rec, tmp_path), "task_list_by_member", {"cc_id": MEMBER_A, "project_id": [PID]})
    assert result.is_error and "HTTP 500" in texts(result)[0]


def test_task_list_by_member_discovers_projects_and_flags_cap(tmp_path):
    full_page = [{"id": str(9000000000000000600 + i), "project": {"id": PID}} for i in range(100)]
    rec = Recorder({
        "GET /project/v1/projects": lambda r: api_ok([{"id": PID}] if r.url.params.get("type") != "private"
                                                     else [{"id": PID}, {"id": OTHER_PID}]),
        f"GET /project/v1/projects/{PID}/posts": lambda r: api_ok(full_page, total_count=900),
        f"GET /project/v1/projects/{OTHER_PID}/posts": ok([]),
    })
    ctx = make_ctx(rec, tmp_path, inline_max_chars=0)
    result = call_tool(ctx, "task_list_by_member", {"assignee_id": MEMBER_A, "cc_id": MEMBER_B})
    assert not result.is_error, texts(result)
    project_calls = [r.url.params for r in rec.requests if r.url.path == "/project/v1/projects"]
    assert [dict(p) for p in project_calls] == [
        {"member": "me", "page": "0", "size": "100"},
        {"member": "me", "page": "0", "size": "100", "type": "private"},
        {"member": "me", "page": "0", "size": "100", "scope": "public", "type": "private"},
    ]
    assert rec.calls().count(f"GET /project/v1/projects/{PID}/posts") == 5
    assert len(json.loads(texts(result)[0])) == 500
    assert any("Cut off 1 project(s) at the 500-task cap" in t for t in texts(result))


# -- task_get ----------------------------------------------------------------------


def test_task_get_with_url_resolves_project_then_reads_scoped(tmp_path):
    rec = Recorder({f"GET {OVERVIEW}": ok(detail()), f"GET {SCOPED}": ok(detail()), f"GET {TAGS_PATH}": ok(TAG_LIST)})
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "task_get", {"task_id": f"https://example.dooray.com/project/tasks/{TID}"})
    assert result.is_error is False, texts(result)
    assert rec.calls()[:2] == [f"GET {OVERVIEW}", f"GET {SCOPED}"]
    data = json.loads(texts(result)[0])
    assert data["body"]["content"] == "Body text"
    assert data["tags"] == [{"id": TAG_BUG, "name": "Type: Bug"}]
    assert ctx.ledger.recall(task_tools.READ_KIND, TID)["tags"] == [{"id": TAG_BUG}]  # raw response kept


def test_task_get_by_number(tmp_path):
    rec = Recorder({f"GET /project/v1/projects/{PID}/posts": ok([{"id": TID}]), f"GET {SCOPED}": ok(detail(tags=[]))})
    result = call_tool(make_ctx(rec, tmp_path), "task_get", {"project_id": PID, "task_number": 7})
    assert not result.is_error, texts(result)
    assert rec.requests[0].url.params["postNumber"] == "7"
    assert rec.calls()[1] == f"GET {SCOPED}"


@pytest.mark.parametrize("args, needle", [
    ({}, "either task_id"),
    ({"task_id": TID, "project_id": PID, "task_number": 7}, "either task_id"),
    ({"task_number": 7}, "needs project_id"),
])
def test_task_get_argument_combinations(tmp_path, args, needle):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_get", args)
    assert result.is_error and needle in texts(result)[0] and rec.requests == []


def test_task_get_refuses_a_different_task_and_keeps_no_mark(tmp_path):
    rec = Recorder({f"GET /project/v1/projects/{OTHER_PID}/posts/{TID}": ok(detail(id=TID2))})
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "task_get", {"task_id": TID, "project_id": OTHER_PID})
    assert result.is_error and "does not own task" in texts(result)[0]
    assert ctx.ledger.recall(task_tools.READ_KIND, TID) is None


def test_task_get_inline_restores_tildes_and_decodes_entities(tmp_path):
    body = {"mimeType": "text/x-markdown", "content": "range 1\\~10 &#91;x&#93;\nA\u00a0B"}
    rec = Recorder({f"GET {SCOPED}": ok(detail(body=body, tags=[]))})
    result = call_tool(make_ctx(rec, tmp_path), "task_get", {"task_id": TID, "project_id": PID})
    data = json.loads(texts(result)[0])
    assert data["body"]["content"] == "range 1~10 [x]\nA\u00a0B"
    assert any("U+00A0" in t and "line 2" in t for t in texts(result)[1:])


def test_task_get_output_file_exports_then_marks(tmp_path):
    out = tmp_path / "scratch"
    out.mkdir()
    target = out / "body.md"
    body = {"mimeType": "text/x-markdown", "content": "a\\~b &#91;"}
    rec = Recorder({f"GET {SCOPED}": ok(detail(body=body, tags=[]))})
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "task_get", {"task_id": TID, "project_id": PID, "output_file": str(target)})
    assert not result.is_error, texts(result)
    assert target.read_text() == "a~b &#91;\n"
    assert stat.S_IMODE(target.stat().st_mode) == 0o600
    data = json.loads(texts(result)[0])
    assert data["body"]["content"].startswith("[dooray-mcp] BODY IN FILE")
    assert any(f"Body written to {target}" in t for t in texts(result))
    assert ctx.ledger.recall(task_tools.READ_KIND, TID) is not None
    # an existing file is refused and leaves no read mark
    ctx2 = make_ctx(rec, tmp_path)
    again = call_tool(ctx2, "task_get", {"task_id": TID, "project_id": PID, "output_file": str(target)})
    assert again.is_error and "existing file" in texts(again)[0]
    assert ctx2.ledger.recall(task_tools.READ_KIND, TID) is None


def test_task_get_auto_offloads_long_bodies(tmp_path):
    body = {"mimeType": "text/x-markdown", "content": "x" * 150}
    rec = Recorder({f"GET {SCOPED}": ok(detail(body=body, tags=[]))})
    small = make_ctx(rec, tmp_path, inline_max_chars=100)
    result = call_tool(small, "task_get", {"task_id": TID, "project_id": PID})
    assert not result.is_error
    files = list((tmp_path / "scratch").glob(f"task-{TID}-body.*.md"))
    assert len(files) == 1 and files[0].read_text() == "x" * 150 + "\n"


def test_task_get_without_body_hides_it_and_blocks_body_replacement(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail(tags=[])), f"PUT {SCOPED}": ok(None)})
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "task_get", {"task_id": TID, "project_id": PID, "include_body": False})
    shown = json.loads(texts(result)[0])["body"]["content"]
    assert shown.startswith("[dooray-mcp] BODY OMITTED (9 chars, NOT empty)")
    refused = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"body": {"content": "x"}}})
    assert refused.is_error and "include_body=false" in texts(refused)[0] and puts(rec) == []
    allowed = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"subject": "New"}})
    assert not allowed.is_error, texts(allowed)
    assert "body" not in body_of(puts(rec)[0])
    assert ctx.ledger.recall(task_tools.HIDDEN_KIND, TID)  # metadata-only success keeps the flag


# -- task_update: read-first, ownership, argument guards ------------------------------------


def test_task_update_without_task_get_is_refused_with_no_put(tmp_path):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_update", {"task_id": TID, "changes": {"subject": "x"}})
    assert result.is_error is True
    assert "task_get" in texts(result)[0]
    assert puts(rec) == [] and rec.requests == []


@pytest.mark.parametrize("args, needle", [
    ({}, "nothing to change"),
    ({"changes": {}}, "nothing to change"),
    ({"add_users": {"to": []}}, "nothing to change"),
    ({"changes": {"parentPostId": TID2}}, "task_set_parent"),
    ({"changes": {"users": {"cc": [{"type": "group", "group": {"projectMemberGroupId": GROUP}}]}}}, "'group'"),
    ({"add_users": {"cc": [{"type": "group", "group": {"projectMemberGroupId": GROUP}}]}}, "add_users.cc"),
    ({"add_tag_ids": [TAG_BUG], "remove_tag_ids": [TAG_BUG]}, "both add_tag_ids and remove_tag_ids"),
    ({"changes": {"tagIds": [TAG_BUG]}, "add_tag_ids": [TAG_IMPROVE]}, "Pick one"),
    ({"changes": {"users": {"to": []}}, "add_users": {"to": [{"type": "member", "member": {
        "organizationMemberId": MEMBER_B}}]}}, "Pick one"),
    ({"add_users": {"to": [{"type": "member", "member": {"organizationMemberId": MEMBER_B}}]},
      "remove_users": {"to": [{"type": "member", "member": {"organizationMemberId": MEMBER_B}}]}}, "same user"),
])
def test_task_update_argument_guards_send_nothing(tmp_path, args, needle):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_update", {"task_id": TID, **args})
    assert result.is_error and needle in texts(result)[0], texts(result)
    assert rec.requests == []


def test_task_update_rejects_snake_case_keys_in_changes(tmp_path):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_update", {"task_id": TID, "changes": {"due_date": "x"}})
    assert result.is_error and rec.requests == []


def test_task_update_project_mismatch_drops_the_read_mark(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail())})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "project_id": OTHER_PID, "changes": {"subject": "x"}})
    assert result.is_error and "does not own task" in texts(result)[0]
    assert ctx.ledger.recall(task_tools.READ_KIND, TID) is None and puts(rec) == []


def test_task_update_fresh_read_404_refuses_and_drops_mark(tmp_path):
    rec = Recorder({f"GET {SCOPED}": sequence(detail(), lambda r: api_fail(404, -1, "SERVICE_RESOURCE_POST_MOVED"))})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"subject": "x"}})
    assert result.is_error and "could not read task" in texts(result)[0]
    assert ctx.ledger.recall(task_tools.READ_KIND, TID) is None and puts(rec) == []


def test_task_update_body_requires_content_key_and_refuses_markers(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail())})
    ctx = read_then(rec, tmp_path)
    missing = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"body": {"mimeType": "text/html"}}})
    assert missing.is_error and "'content' key" in texts(missing)[0]
    marker = call_tool(ctx, "task_update", {"task_id": TID, "changes": {
        "body": {"content": "[dooray-mcp] BODY OMITTED (12 chars, NOT empty)"}}})
    assert marker.is_error and "placeholder" in texts(marker)[0]
    assert puts(rec) == []


# -- task_update: merge (B5) ----------------------------------------------------------------


def test_task_update_merges_onto_the_fresh_task(tmp_path):
    fresh = detail(users={"to": [member(MEMBER_A), member(MEMBER_B)], "cc": [], "from": member(MEMBER_C)})
    rec = Recorder({f"GET {SCOPED}": sequence(detail(), fresh), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": f"https://example.dooray.com/task/{PID}/{TID}",
                                            "changes": {"subject": "New", "priority": None}})
    assert not result.is_error, texts(result)
    assert json.loads(texts(result)[0]) == {"ok": True}
    assert body_of(puts(rec)[0]) == {
        "subject": "New",
        "priority": "normal",
        "users": {"to": [{"type": "member", "member": {"organizationMemberId": MEMBER_A}},
                         {"type": "member", "member": {"organizationMemberId": MEMBER_B}}], "cc": []},
        "tagIds": [TAG_BUG],
        "milestoneId": MILESTONE,
        "dueDate": "2026-12-31T18:00:00+09:00",
        "dueDateFlag": True,
    }
    again = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"subject": "Again"}})
    assert again.is_error and "task_get" in texts(again)[0]  # one read allows one write


def test_task_update_null_milestone_with_value_is_refused_and_empty_null_is_reported(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail(dueDate=None, tags=[])), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    refused = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"subject": "N", "milestoneId": None}})
    assert refused.is_error and "changes.milestoneId=null" in texts(refused)[0] and puts(rec) == []
    done = call_tool(ctx, "task_update", {"task_id": TID, "changes": {
        "subject": "N", "dueDate": None, "tagIds": None, "users": {"to": None}}})
    assert not done.is_error, texts(done)
    sent = body_of(puts(rec)[0])
    assert "dueDate" not in sent and "tagIds" not in sent and sent["users"]["to"][0]["member"]["organizationMemberId"]
    notice = [t for t in texts(done) if "left these at their current value" in t][0]
    assert "dueDate" in notice and "tagIds" in notice and "users.to" in notice


def test_task_update_due_date_flag_false_is_reported(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail()), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"dueDateFlag": False}})
    assert body_of(puts(rec)[0])["dueDateFlag"] is False
    assert any("dropped the due date" in t for t in texts(result))


def test_task_update_body_keeps_html_mime_and_escapes_markdown(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail()), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    call_tool(ctx, "task_update", {"task_id": TID, "changes": {"body": {"content": "1~10 ~~gone~~"}}})
    assert body_of(puts(rec)[0])["body"] == {"mimeType": "text/x-markdown", "content": "1\\~10 ~~gone~~"}
    rec2 = Recorder({f"GET {SCOPED}": ok(detail(body={"mimeType": "text/html", "content": "<p>a</p>"})),
                     f"PUT {SCOPED}": ok(None)})
    ctx2 = read_then(rec2, tmp_path)
    call_tool(ctx2, "task_update", {"task_id": TID, "changes": {"body": {"content": "<p>1~2</p>"}}})
    assert body_of(puts(rec2)[0])["body"] == {"mimeType": "text/html", "content": "<p>1~2</p>"}


def test_task_update_unchanged_body_gets_a_noop_notice(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail()), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"body": {"content": "Body text\n"}}})
    assert not result.is_error
    assert any("identical to the task's current body" in t for t in texts(result))


def test_task_update_body_file_reads_the_file_and_names_it(tmp_path):
    src = tmp_path / "new.md"
    src.write_text("From file\n")
    rec = Recorder({f"GET {SCOPED}": ok(detail()), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "body_file": str(src)})
    assert not result.is_error, texts(result)
    assert body_of(puts(rec)[0])["body"] == {"mimeType": "text/x-markdown", "content": "From file\n"}
    assert any(str(src.resolve()) in t for t in texts(result)[1:])


def test_task_update_rewrites_bracket_entities_in_deleted_task_links(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail()), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    link = f'[[rel&#91;1&#93;]](dooray://0/tasks/{TID2} "deleted")'
    result = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"body": {"content": link}}})
    assert body_of(puts(rec)[0])["body"]["content"] == f'[[rel[1]]](dooray://0/tasks/{TID2} "deleted")'
    assert any("Rewrote 1 dooray:// task link label" in t for t in texts(result))


# -- task_update: staleness and replay (B2) ----------------------------------------------------


def test_task_update_stale_body_then_replay_then_merged(tmp_path):
    changed = detail(body={"mimeType": "text/x-markdown", "content": "Body text, edited by someone"})
    rec = Recorder({f"GET {SCOPED}": sequence(detail(), changed), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    stale = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"body": {"content": "Mine"}}})
    assert stale.is_error and "someone else changed it" in texts(stale)[0] and puts(rec) == []
    assert ctx.ledger.recall(task_tools.READ_KIND, TID) is None
    blind = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"body": {"content": "Mine"}}})
    assert blind.is_error and "task_get" in texts(blind)[0]
    call_tool(ctx, "task_get", {"task_id": TID, "project_id": PID})
    replay = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"body": {"content": "Mine"}}})
    assert replay.is_error and "exact body just rejected" in texts(replay)[0] and puts(rec) == []
    merged = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"body": {"content": "Mine + theirs"}}})
    assert not merged.is_error, texts(merged)
    assert len(puts(rec)) == 1


def test_task_update_force_saves_the_overwritten_body(tmp_path):
    changed = detail(body={"mimeType": "text/x-markdown", "content": "Their edit"})
    rec = Recorder({f"GET {SCOPED}": sequence(detail(), changed), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "force": True, "changes": {"body": {"content": "Mine"}}})
    assert not result.is_error, texts(result)
    notice = [t for t in texts(result) if "force=true" in t][0]
    saved = list((tmp_path / "scratch").glob("force-snapshot-task-body-*.md"))
    assert len(saved) == 1 and str(saved[0]) in notice and saved[0].read_text() == "Their edit\n"


def test_task_update_stale_tag_list_is_refused_and_force_reports_it(tmp_path):
    changed = detail(tags=[{"id": TAG_BUG}, {"id": TAG_OTHER}])
    rec = Recorder({f"GET {SCOPED}": sequence(detail(), changed), f"PUT {SCOPED}": ok(None),
                    f"GET {TAGS_PATH}": ok(TAG_LIST)})
    ctx = read_then(rec, tmp_path)
    stale = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"tagIds": [TAG_IMPROVE]}})
    assert stale.is_error and "changes.tagIds" in texts(stale)[0] and TAG_OTHER in texts(stale)[0]
    assert puts(rec) == []
    call_tool(ctx, "task_get", {"task_id": TID, "project_id": PID})
    replay = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"tagIds": [TAG_IMPROVE]}})
    assert replay.is_error and "exact changes.tagIds list" in texts(replay)[0]
    call_tool(ctx, "task_get", {"task_id": TID, "project_id": PID})
    forced = call_tool(ctx, "task_update", {"task_id": TID, "force": True, "changes": {"tagIds": [TAG_IMPROVE]}})
    assert not forced.is_error, texts(forced)
    assert body_of(puts(rec)[0])["tagIds"] == [TAG_IMPROVE]
    assert any("force=true: skipped the concurrent-edit check for changes.tagIds" in t for t in texts(forced))
    replaced = [t for t in texts(forced) if "replaced tags" in t][0]
    assert f"removed [{TAG_BUG} (Type: Bug), {TAG_OTHER} (urgent)]" in replaced


def test_task_update_stale_assignees_are_refused(tmp_path):
    changed = detail(users={"to": [member(MEMBER_A), member(MEMBER_B)], "cc": []})
    rec = Recorder({f"GET {SCOPED}": sequence(detail(), changed), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"users": {
        "to": [{"type": "member", "member": {"organizationMemberId": MEMBER_C}}]}}})
    assert result.is_error and "changes.users.to" in texts(result)[0] and puts(rec) == []


# -- task_update: additive edits and tags (B4) ----------------------------------------------------


def test_task_update_additive_tags_resolve_names_on_the_fresh_list(tmp_path):
    changed = detail(tags=[{"id": TAG_BUG}, {"id": TAG_OTHER}])  # someone added a tag after the read
    rec = Recorder({f"GET {SCOPED}": sequence(detail(), changed), f"PUT {SCOPED}": ok(None),
                    f"GET {TAGS_PATH}": ok(TAG_LIST)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "add_tag_ids": ["type:improve"],
                                            "remove_tag_ids": ["urgent", "9000000000000000099"]})
    assert not result.is_error, texts(result)
    assert body_of(puts(rec)[0])["tagIds"] == [TAG_BUG, TAG_IMPROVE]
    notice = [t for t in texts(result) if "replaced tags" in t][0]
    assert f"added [{TAG_IMPROVE} (Type: Improve)]" in notice and "not present" in notice


def test_task_update_additive_users_apply_to_the_fresh_lists(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail()), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {
        "task_id": TID,
        "add_users": {"to": [{"type": "group", "group": {"projectMemberGroupId": GROUP}}]},
        "remove_users": {"cc": [{"type": "emailUser", "emailUser": {"emailAddress": "guest@example.com"}}],
                         "to": [{"type": "member", "member": {"organizationMemberId": MEMBER_B}}]},
    })
    assert not result.is_error, texts(result)
    assert body_of(puts(rec)[0])["users"] == {
        "to": [{"type": "member", "member": {"organizationMemberId": MEMBER_A}},
               {"type": "group", "group": {"projectMemberGroupId": GROUP}}],
        "cc": [],
    }
    assert any("users.to: not present" in t for t in texts(result))
    assert any("replaced users.cc" in t for t in texts(result))


def test_task_update_mandatory_group_cannot_be_emptied(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail()), f"GET {TAGS_PATH}": ok(TAG_LIST), f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "changes": {"tagIds": []}})
    assert result.is_error and "mandatory tag groups" in texts(result)[0] and puts(rec) == []


def test_task_update_tag_names_fail_closed_when_the_tag_list_is_unavailable(tmp_path):
    rec = Recorder({f"GET {SCOPED}": ok(detail()), f"GET {TAGS_PATH}": lambda r: api_fail(500, -1, "down"),
                    f"PUT {SCOPED}": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_update", {"task_id": TID, "add_tag_ids": ["urgent"]})
    assert result.is_error and "tag list is unavailable" in texts(result)[0] and puts(rec) == []
    numeric = call_tool(ctx, "task_update", {"task_id": TID, "add_tag_ids": [TAG_OTHER]})
    assert not numeric.is_error, texts(numeric)  # mandatory check fails open on the same outage


# -- task_create (B4, B8, B9) --------------------------------------------------------------


POSTS = f"/project/v1/projects/{PID}/posts"


def test_task_create_posts_the_task(tmp_path):
    rec = Recorder({f"GET {TAGS_PATH}": ok(TAG_LIST), f"POST {POSTS}": ok({"id": TID})})
    result = call_tool(make_ctx(rec, tmp_path), "task_create", {"project_id": PID, "task": {
        "subject": "Weekly report",
        "body": {"content": "a~b"},
        "tagIds": ["Type: Bug"],
        "users": {"to": [{"type": "member", "member": {"organizationMemberId": MEMBER_A}}]},
        "dueDate": "2026-12-31T18:00:00+09:00",
        "priority": "high",
    }})
    assert not result.is_error, texts(result)
    assert json.loads(texts(result)[0]) == {"id": TID}
    post = [r for r in rec.requests if r.method == "POST"][0]
    assert body_of(post) == {
        "subject": "Weekly report",
        "body": {"mimeType": "text/x-markdown", "content": "a\\~b"},
        "tagIds": [TAG_BUG],
        "priority": "high",
        "dueDateFlag": True,
        "users": {"to": [{"type": "member", "member": {"organizationMemberId": MEMBER_A}}], "cc": []},
        "dueDate": "2026-12-31T18:00:00+09:00",
    }


@pytest.mark.parametrize("task, needle", [
    ({"subject": "S"}, "needs a body"),
    ({"subject": "S", "body": {"mimeType": "text/x-markdown"}}, "needs a body"),
    ({"subject": "S", "body": {"content": "[body omitted] 12 chars"}}, "placeholder"),
    ({"subject": "S", "body": {"content": "x"}, "priority": "urgent"}, "priority"),
    ({"subject": "S", "body": {"content": "x"}, "extra": 1}, "extra"),
])
def test_task_create_input_errors_send_nothing(tmp_path, task, needle):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_create", {"project_id": PID, "task": task})
    assert result.is_error and needle in texts(result)[0], texts(result)
    assert rec.requests == []


def test_task_create_requires_mandatory_tags(tmp_path):
    rec = Recorder({f"GET {TAGS_PATH}": ok(TAG_LIST)})
    result = call_tool(make_ctx(rec, tmp_path), "task_create",
                       {"project_id": PID, "task": {"subject": "S", "body": {"content": "c"}}})
    assert result.is_error and "mandatory tag group" in texts(result)[0]
    assert [r for r in rec.requests if r.method == "POST"] == []


def _owner_rows(subject, created_by=MEMBER_C, created_at=None):
    return [{"id": TID2, "subject": subject, "number": 8, "taskNumber": "PRJ-8",
             "createdAt": created_at or "2099-01-01T00:00:00+09:00",
             "users": {"from": {"type": "member", "member": {"organizationMemberId": created_by}}}}]


def test_task_create_error_reports_the_created_task_and_refuses_a_retry(tmp_path):
    rec = Recorder({
        f"GET {TAGS_PATH}": ok([]),
        f"POST {POSTS}": lambda r: api_fail(404, -1, "SERVICE_RESOURCE_POST_NOT_FOUND"),
        f"GET {POSTS}": ok(_owner_rows("Weekly report")),
        "GET /common/v1/members/me": ok({"id": MEMBER_C}),
        f"GET /project/v1/posts/{TID2}": ok({"id": TID2, "taskNumber": "PRJ-8"}),
    })
    ctx = make_ctx(rec, tmp_path)
    args = {"project_id": PID, "task": {"subject": "Weekly report", "body": {"content": "c"}}}
    first = call_tool(ctx, "task_create", args)
    assert first.is_error
    message = texts(first)[0]
    assert "task_create failed" in message and "HTTP 404" in message and TID2 in message
    scan = [r for r in rec.requests if r.method == "GET" and r.url.path == POSTS][0]
    assert dict(scan.url.params) == {"order": "-createdAt", "size": "20", "page": "0"}
    posts_before = sum(1 for r in rec.requests if r.method == "POST")
    retry = call_tool(ctx, "task_create", args)
    assert retry.is_error and "task_create refused" in texts(retry)[0] and "PRJ-8" in texts(retry)[0]
    assert sum(1 for r in rec.requests if r.method == "POST") == posts_before
    other = call_tool(ctx, "task_create", {"project_id": PID, "task": {"subject": "Other", "body": {"content": "c"}}})
    assert other.is_error and "task_create failed" in texts(other)[0]  # a different subject is not blocked


def test_task_create_error_without_candidates_allows_a_retry(tmp_path):
    rec = Recorder({
        f"GET {TAGS_PATH}": ok([]),
        f"POST {POSTS}": sequence(lambda r: api_fail(500, -1, "boom"), {"id": TID}),
        f"GET {POSTS}": ok(_owner_rows("Weekly report", created_by=MEMBER_A)),
        "GET /common/v1/members/me": ok({"id": MEMBER_C}),
    })
    ctx = make_ctx(rec, tmp_path)
    args = {"project_id": PID, "task": {"subject": "Weekly report", "body": {"content": "c"}}}
    first = call_tool(ctx, "task_create", args)
    assert first.is_error and "most likely created nothing" in texts(first)[0]
    second = call_tool(ctx, "task_create", args)
    assert not second.is_error, texts(second)


def test_task_create_error_with_result_id_names_it(tmp_path):
    rec = Recorder({
        f"GET {TAGS_PATH}": ok([]),
        f"POST {POSTS}": lambda r: api_fail(200, -1, "odd", result={"id": TID2}),
        f"GET /project/v1/posts/{TID2}": ok({"id": TID2, "number": 8}),
    })
    result = call_tool(make_ctx(rec, tmp_path), "task_create",
                       {"project_id": PID, "task": {"subject": "S", "body": {"content": "c"}}})
    assert result.is_error and f"#8 (task_id {TID2})" in texts(result)[0]


def test_task_create_transport_error_runs_the_scan(tmp_path):
    def boom(request):
        raise httpx.ConnectError("connection reset")

    rec = Recorder({f"GET {TAGS_PATH}": ok([]), f"POST {POSTS}": boom, f"GET {POSTS}": ok([])})
    result = call_tool(make_ctx(rec, tmp_path), "task_create",
                       {"project_id": PID, "task": {"subject": "S", "body": {"content": "c"}}})
    assert result.is_error and "connection reset" in texts(result)[0]
    assert "most likely created nothing" in texts(result)[0]


# -- state, parent and move -----------------------------------------------------------------


def _owned_routes(**extra):
    return Recorder({f"GET {OVERVIEW}": ok(detail()), **extra})


def test_task_set_workflow_whole_task_and_one_assignee(tmp_path):
    rec = _owned_routes(**{f"POST {SCOPED}/set-workflow": ok(None), f"PUT {SCOPED}/to/{MEMBER_A}": ok(None)})
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "task_set_workflow", {"task_id": TID, "workflow_id": "9000000000000000301"})
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"GET {OVERVIEW}", f"POST {SCOPED}/set-workflow"]
    assert body_of(rec.requests[1]) == {"workflowId": "9000000000000000301"}
    call_tool(ctx, "task_set_workflow", {"task_id": TID, "workflow_id": "9000000000000000302", "member_id": MEMBER_A,
                                         "project_id": PID})
    assert rec.calls()[-1] == f"PUT {SCOPED}/to/{MEMBER_A}"
    assert body_of(rec.requests[-1]) == {"workflowId": "9000000000000000302"}


def test_task_actions_verify_ownership_before_writing(tmp_path):
    rec = _owned_routes()
    result = call_tool(make_ctx(rec, tmp_path), "task_complete", {"task_id": TID, "project_id": OTHER_PID})
    assert result.is_error and "does not own task" in texts(result)[0]
    assert rec.calls() == [f"GET {OVERVIEW}"]


def test_task_complete_clears_the_read_mark(tmp_path):
    rec = _owned_routes(**{f"GET {SCOPED}": ok(detail()), f"POST {SCOPED}/set-done": ok(None)})
    ctx = read_then(rec, tmp_path)
    result = call_tool(ctx, "task_complete", {"task_id": TID})
    assert not result.is_error and rec.requests[-1].content == b""
    assert ctx.ledger.recall(task_tools.READ_KIND, TID) is None


def test_task_set_parent_accepts_a_parent_url(tmp_path):
    rec = _owned_routes(**{f"POST {SCOPED}/set-parent-post": ok(None)})
    result = call_tool(make_ctx(rec, tmp_path), "task_set_parent", {
        "task_id": TID, "parent_task_id": f"dooray://0/tasks/{TID2}"})
    assert not result.is_error, texts(result)
    assert body_of(rec.requests[-1]) == {"parentPostId": TID2}


def test_task_set_parent_rejects_a_project_link(tmp_path):
    rec = _owned_routes()
    result = call_tool(make_ctx(rec, tmp_path), "task_set_parent", {
        "task_id": TID, "parent_task_id": f"https://example.dooray.com/task/{PID}"})
    assert result.is_error and "is a project id" in texts(result)[0] and rec.requests == []


def test_task_clear_parent_sends_an_empty_object_and_explains_400(tmp_path):
    rec = _owned_routes(**{f"POST {SCOPED}/set-parent-post": sequence(
        None, lambda r: api_fail(400, -1, "USER_INVALID_TASK_MOVE_POSITION"))})
    ctx = make_ctx(rec, tmp_path)
    assert not call_tool(ctx, "task_clear_parent", {"task_id": TID}).is_error
    assert body_of(rec.requests[-1]) == {}
    again = call_tool(ctx, "task_clear_parent", {"task_id": TID})
    assert again.is_error and "already has no parent" in texts(again)[0]
    assert "USER_INVALID_TASK_MOVE_POSITION" in texts(again)[0]


def test_task_move_posts_target_and_warns_about_the_number(tmp_path):
    rec = _owned_routes(**{f"POST {SCOPED}/move": ok(None)})
    result = call_tool(make_ctx(rec, tmp_path), "task_move", {"task_id": TID, "target_project_id": TARGET_PID})
    assert not result.is_error, texts(result)
    assert body_of(rec.requests[-1]) == {"targetProjectId": TARGET_PID}
    assert any("NEW task number" in t for t in texts(result))


def test_task_move_rejects_a_url_target(tmp_path):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_move", {
        "task_id": TID, "target_project_id": f"https://example.dooray.com/task/{TARGET_PID}"})
    assert result.is_error and rec.requests == []
