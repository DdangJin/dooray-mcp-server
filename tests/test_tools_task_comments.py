"""Task comment tools: list, get, create, update, delete."""

import json

import pytest
from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, texts

from dooray_mcp.tools import task_comments

TID = "9000000000000000001"
TID2 = "9000000000000000002"
PID = "9000000000000000100"
OTHER_PID = "9000000000000000101"
CID = "9000000000000000901"
CID2 = "9000000000000000902"
MEMBER_A = "9000000000000000201"
MEMBER_B = "9000000000000000202"
SCOPED = f"/project/v1/projects/{PID}/posts/{TID}"
OVERVIEW = f"/project/v1/posts/{TID}"
LOGS = f"{SCOPED}/logs"
LOG = f"{LOGS}/{CID}"


def ok(result=None, **kw):
    return lambda request: api_ok(result, **kw)


def sequence(*responses):
    state = {"n": 0}

    def answer(request):
        item = responses[min(state["n"], len(responses) - 1)]
        state["n"] += 1
        return item(request) if callable(item) else api_ok(item)

    return answer


def comment(cid=CID, content="Hello", *, creator=MEMBER_A, kind="comment", task=TID, mime="text/x-markdown"):
    return {
        "id": cid,
        "type": kind,
        "post": {"id": task},
        "body": {"mimeType": mime, "content": content},
        "creator": {"type": "member", "member": {"organizationMemberId": creator, "name": "N"}},
        "createdAt": "2026-12-01T10:00:00+09:00",
    }


def overview():
    return {"id": TID, "project": {"id": PID}}


def body_of(request):
    return json.loads(request.content)


def writes(rec, method):
    return [r for r in rec.requests if r.method == method]


# -- task_comment_list ----------------------------------------------------------------


def test_task_comment_list_pages_and_marks_comments(tmp_path):
    rec = Recorder({f"GET {LOGS}": ok([comment(content="1\\~2 &amp; <b>x</b>")], total_count=41)})
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "task_comment_list", {"task_id": TID, "project_id": PID, "page": -3, "size": 500,
                                                  "order": "-createdAt", "strip_html": True})
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"GET {LOGS}"]  # project given: no ownership lookup for an id-addressed read
    assert dict(rec.requests[0].url.params) == {"size": "100", "page": "0", "order": "-createdAt"}
    data = json.loads(texts(result)[0])
    assert data["totalCount"] == 41
    assert data["items"][0]["body"]["content"] == "1~2 & x"
    assert ctx.ledger.recall(task_comments.COMMENT_KIND, f"{TID}:{CID}") is not None


def test_task_comment_list_filters_by_creator(tmp_path):
    page0 = [comment(str(9000000000000000400 + i), creator=MEMBER_A if i % 2 else MEMBER_B) for i in range(100)]
    page1 = [comment(str(9000000000000000600 + i), creator=MEMBER_A) for i in range(11)]
    rec = Recorder({f"GET {LOGS}": lambda r: api_ok(page0 if r.url.params["page"] == "0" else page1)})
    ctx = make_ctx(rec, tmp_path, inline_max_chars=0)
    result = call_tool(ctx, "task_comment_list", {"task_id": TID, "project_id": PID, "member_ids": [MEMBER_A],
                                                  "page": 1, "size": 30})
    assert not result.is_error, texts(result)
    rows = json.loads(texts(result)[0])
    assert len(rows) == 30 and all(r["creator"]["member"]["organizationMemberId"] == MEMBER_A for r in rows)
    assert rows[0]["id"] == "9000000000000000461"  # 30 matches skipped (odd ids 1..59), then the next one
    assert any("has_more=true; page=2" in t for t in texts(result))
    assert rec.requests[0].url.params["size"] == "100"


def test_task_comment_list_creator_scan_without_more(tmp_path):
    rec = Recorder({f"GET {LOGS}": ok([comment(creator=MEMBER_B)])})
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_list",
                       {"task_id": TID, "project_id": PID, "member_ids": [MEMBER_A]})
    assert json.loads(texts(result)[0]) == []
    assert any("has_more=false" in t for t in texts(result))


def test_task_comment_list_output_file(tmp_path):
    rec = Recorder({f"GET {LOGS}": ok([comment(content="a\\~b &#91;")])})
    ctx = make_ctx(rec, tmp_path)
    target = tmp_path / "scratch"
    target.mkdir()
    out = target / "comments.json"
    result = call_tool(ctx, "task_comment_list", {"task_id": TID, "project_id": PID, "output_file": str(out)})
    assert not result.is_error, texts(result)
    assert str(out) in texts(result)[0]
    saved = json.loads(out.read_text())
    assert saved[0]["body"]["content"] == "a~b &#91;"  # tildes restored, entities kept
    assert ctx.ledger.recall(task_comments.COMMENT_KIND, f"{TID}:{CID}") is not None


# -- task_comment_get ---------------------------------------------------------------------


def test_task_comment_get_reads_and_marks(tmp_path):
    rec = Recorder({f"GET {OVERVIEW}": ok(overview()), f"GET {LOG}": ok({**comment(), "files": []})})
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "task_comment_get", {"task_id": f"https://example.dooray.com/task/to/{TID}",
                                                 "comment_id": CID})
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"GET {OVERVIEW}", f"GET {LOG}"]
    assert json.loads(texts(result)[0])["files"] == []
    assert ctx.ledger.recall(task_comments.COMMENT_KIND, f"{TID}:{CID}") is not None


def test_task_comment_get_404_and_deleted_are_text_results_without_marks(tmp_path):
    rec = Recorder({f"GET {LOG}": sequence(lambda r: api_fail(404, -1, "SERVICE_RESOURCE_COMMENT_NOT_FOUND"),
                                           comment(kind="event", content='{"deleted": true}'))})
    ctx = make_ctx(rec, tmp_path)
    missing = call_tool(ctx, "task_comment_get", {"task_id": TID, "comment_id": CID, "project_id": PID})
    assert not missing.is_error and "was not found" in texts(missing)[0]
    deleted = call_tool(ctx, "task_comment_get", {"task_id": TID, "comment_id": CID, "project_id": PID})
    assert not deleted.is_error and "was deleted (type=event)" in texts(deleted)[0]
    assert ctx.ledger.recall(task_comments.COMMENT_KIND, f"{TID}:{CID}") is None


def test_task_comment_get_refuses_a_comment_of_another_task(tmp_path):
    rec = Recorder({f"GET {LOG}": ok(comment(task=TID2))})
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_get",
                       {"task_id": TID, "comment_id": CID, "project_id": PID})
    assert result.is_error and f"belongs to task {TID2}" in texts(result)[0]


def test_task_comment_get_output_file_keeps_strip_html_off_the_file(tmp_path):
    rec = Recorder({f"GET {LOG}": ok(comment(content="<b>x</b>"))})
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out = out_dir / "c.md"
    ctx = make_ctx(rec, tmp_path, output_roots=(out_dir.resolve(),))
    result = call_tool(ctx, "task_comment_get", {"task_id": TID, "comment_id": CID, "project_id": PID,
                                                 "strip_html": True, "output_file": str(out)})
    assert not result.is_error, texts(result)
    assert out.read_text() == "<b>x</b>\n"
    assert json.loads(texts(result)[0])["body"]["content"].startswith("[dooray-mcp] BODY IN FILE")


# -- task_comment_create -------------------------------------------------------------------


def test_task_comment_create_posts_escaped_markdown(tmp_path):
    rec = Recorder({f"POST {LOGS}": ok({"id": CID})})
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_create", {
        "task_id": TID, "project_id": PID, "content": "path ~/x", "attach_file_ids": ["9000000000000000777"]})
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"POST {LOGS}"]
    assert body_of(rec.requests[0]) == {"body": {"mimeType": "text/x-markdown", "content": "path \\~/x"},
                                        "attachFileIds": ["9000000000000000777"]}


def test_task_comment_create_html_and_file_source(tmp_path):
    src = tmp_path / "c.html"
    src.write_text("<p>1~2</p>")
    rec = Recorder({f"GET {OVERVIEW}": ok(overview()), f"POST {LOGS}": ok({"id": CID})})
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_create",
                       {"task_id": TID, "content_file": str(src), "mime_type": "text/html"})
    assert not result.is_error, texts(result)
    assert body_of(rec.requests[-1]) == {"body": {"mimeType": "text/html", "content": "<p>1~2</p>"}}
    assert any(str(src.resolve()) in t for t in texts(result)[1:])


@pytest.mark.parametrize("args", [{}, {"content": "a", "content_file": "/tmp/x"}])
def test_task_comment_create_needs_exactly_one_content(tmp_path, args):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_create", {"task_id": TID, **args})
    assert result.is_error and "exactly one of content or content_file" in texts(result)[0]
    assert rec.requests == []


# -- task_comment_update --------------------------------------------------------------------


def _update_routes(*logs):
    return Recorder({f"GET {OVERVIEW}": ok(overview()), f"GET {LOG}": sequence(*logs), f"PUT {LOG}": ok(None)})


def _read(ctx):
    result = call_tool(ctx, "task_comment_get", {"task_id": TID, "comment_id": CID, "project_id": PID})
    assert not result.is_error, texts(result)


def test_task_comment_update_requires_a_read(tmp_path):
    rec = _update_routes(comment())
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_update",
                       {"task_id": TID, "comment_id": CID, "content": "x"})
    assert result.is_error and "task_comment_get" in texts(result)[0]
    assert writes(rec, "PUT") == []


def test_task_comment_update_replaces_the_body(tmp_path):
    rec = _update_routes(comment(mime="text/html", content="<p>a</p>"))
    ctx = make_ctx(rec, tmp_path)
    _read(ctx)
    result = call_tool(ctx, "task_comment_update", {"task_id": TID, "comment_id": CID, "content": "<p>1~2</p>"})
    assert not result.is_error, texts(result)
    assert body_of(writes(rec, "PUT")[0]) == {"body": {"mimeType": "text/html", "content": "<p>1~2</p>"}}
    assert f"GET {OVERVIEW}" in rec.calls()  # the PUT path resolves by number, so ownership is proven
    assert ctx.ledger.recall(task_comments.COMMENT_KIND, f"{TID}:{CID}") is None


def test_task_comment_update_stale_then_replay(tmp_path):
    rec = _update_routes(comment(), comment(content="Hello, edited"))
    ctx = make_ctx(rec, tmp_path)
    _read(ctx)
    stale = call_tool(ctx, "task_comment_update", {"task_id": TID, "comment_id": CID, "content": "Mine"})
    assert stale.is_error and "someone else changed it" in texts(stale)[0]
    _read(ctx)
    replay = call_tool(ctx, "task_comment_update", {"task_id": TID, "comment_id": CID, "content": "Mine"})
    assert replay.is_error and "exact content just rejected" in texts(replay)[0]
    merged = call_tool(ctx, "task_comment_update", {"task_id": TID, "comment_id": CID, "content": "Mine + edit"})
    assert not merged.is_error and len(writes(rec, "PUT")) == 1


def test_task_comment_update_deleted_comment_refused_even_with_force(tmp_path):
    rec = _update_routes(comment(kind="event"))
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_update",
                       {"task_id": TID, "comment_id": CID, "content": "x", "force": True})
    assert result.is_error and "force=true cannot override" in texts(result)[0] and "task_comment_create" in texts(
        result)[0]
    assert writes(rec, "PUT") == []


def test_task_comment_update_force_snapshots_the_overwritten_body(tmp_path):
    rec = _update_routes(comment(), comment(content="Their text"))
    ctx = make_ctx(rec, tmp_path)
    _read(ctx)
    result = call_tool(ctx, "task_comment_update",
                       {"task_id": TID, "comment_id": CID, "content": "Mine", "force": True})
    assert not result.is_error, texts(result)
    saved = list((tmp_path / "scratch").glob("force-snapshot-task-comment-*.md"))
    assert len(saved) == 1 and saved[0].read_text() == "Their text\n"
    assert any(str(saved[0]) in t for t in texts(result))


def test_task_comment_update_noop_notice(tmp_path):
    rec = _update_routes(comment(content="Hello"))
    ctx = make_ctx(rec, tmp_path)
    _read(ctx)
    result = call_tool(ctx, "task_comment_update", {"task_id": TID, "comment_id": CID, "content": "Hello\n"})
    assert not result.is_error
    assert any("identical to the comment's current body" in t for t in texts(result))


def test_task_comment_update_refuses_a_marker(tmp_path):
    rec = _update_routes(comment())
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_update",
                       {"task_id": TID, "comment_id": CID, "content": "  [dooray-mcp] BODY IN FILE (3 bytes)"})
    assert result.is_error and "marker" in texts(result)[0] and rec.requests == []


# -- task_comment_delete ---------------------------------------------------------------------


def test_task_comment_delete(tmp_path):
    rec = Recorder({f"GET {OVERVIEW}": ok(overview()), f"DELETE {LOG}": ok(None)})
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_delete", {"task_id": TID, "comment_id": CID})
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"GET {OVERVIEW}", f"DELETE {LOG}"]


def test_task_comment_delete_with_project_checks_the_comment_owner(tmp_path):
    rec = Recorder({f"GET {OVERVIEW}": ok(overview()), f"GET {LOG}": ok(comment(task=TID2)),
                    f"DELETE {LOG}": ok(None)})
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_delete",
                       {"task_id": TID, "comment_id": CID, "project_id": PID})
    assert result.is_error and "belongs to task" in texts(result)[0]
    assert writes(rec, "DELETE") == []


def test_task_comment_delete_wrong_project_sends_nothing(tmp_path):
    rec = Recorder({f"GET {OVERVIEW}": ok(overview())})
    result = call_tool(make_ctx(rec, tmp_path), "task_comment_delete",
                       {"task_id": TID, "comment_id": CID, "project_id": OTHER_PID})
    assert result.is_error and "does not own task" in texts(result)[0]
    assert rec.calls() == [f"GET {OVERVIEW}"]
