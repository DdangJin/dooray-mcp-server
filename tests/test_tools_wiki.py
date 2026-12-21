"""Wiki tools: wire calls and the domain guards (B1, B2, B6, B9, B12, B13, B14, B16, B18, B32, B33, D11)."""

from __future__ import annotations

import json
import os
import stat
from urllib.parse import quote_plus

import httpx
from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, pem_block, texts

import dooray_mcp.tools  # noqa: F401 - registers the tools
from dooray_mcp.registry import REGISTRY, input_schema
from dooray_mcp.text import MERMAID_FIELD_HINT

WIKI = "9000000000000000101"
WIKI2 = "9000000000000000102"
PAGE = "9000000000000000001"
PARENT = "9000000000000000002"
COMMENT = "9000000000000000301"
FILE = "9000000000000000401"
LINK = "9000000000000000501"
MEMBER = "9000000000000000601"

PAGE_URL = f"https://example.dooray.com/wiki/9000000000000000700/{PAGE}"
P_SCOPED = f"/wiki/v1/wikis/{WIKI}/pages/{PAGE}"
P_LOOKUP = f"/wiki/v1/pages/{PAGE}"
C_PATH = f"{P_SCOPED}/comments/{COMMENT}"
CONFLICT = quote_plus("최신 버전이 아니기 때문에 저장할 수 없습니다.")


def page_result(content="hello", version=3, wiki=WIKI, files=None, mime="text/x-markdown"):
    return {
        "id": PAGE,
        "wikiId": wiki,
        "subject": "Title",
        "version": version,
        "parentPageId": PARENT,
        "body": {"mimeType": mime, "content": content},
        "files": files if files is not None else [],
    }


def comment_result(content="hi", mime="text/x-markdown", cid=COMMENT):
    return {"id": cid, "page": {"id": PAGE}, "body": {"mimeType": mime, "content": content}}


def seq(*responses):
    """A route answering the given responses in order (the last one repeats)."""
    queue = list(responses)

    def answer(_request):
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return answer


def body_of(request: httpx.Request):
    return json.loads(request.content)


def error_text(result) -> str:
    assert result.is_error
    return texts(result)[0]


def data_of(result):
    assert not result.is_error, texts(result)
    return json.loads(texts(result)[0])


def notices_of(result) -> list[str]:
    return texts(result)[1:]


# ---------------------------------------------------------------------------
# schema


def test_registers_sixteen_wiki_tools_with_catalogue_kinds():
    kinds = {
        "wiki_list": "read", "wiki_personal_get": "read", "wiki_page_list": "read", "wiki_page_get": "read",
        "wiki_page_create": "write", "wiki_page_update": "write", "wiki_file_upload": "write",
        "wiki_file_delete": "destructive", "wiki_comment_list": "read", "wiki_comment_get": "read",
        "wiki_comment_create": "write", "wiki_comment_update": "write", "wiki_comment_delete": "destructive",
        "wiki_link_list": "read", "wiki_page_delete": "destructive", "wiki_page_move": "write",
    }
    assert {n: d.kind for n, d in REGISTRY.items() if n.startswith("wiki_")} == kinds


def test_mermaid_hint_on_exactly_the_content_arguments():
    def desc(tool, *path):
        node = input_schema(REGISTRY[tool])
        for key in path:
            if "properties" not in node:
                node = next(n for n in node["anyOf"] if "properties" in n)
            node = node["properties"][key]
        return node.get("description", "")

    assert MERMAID_FIELD_HINT in desc("wiki_page_create", "page", "body", "content")
    assert MERMAID_FIELD_HINT in desc("wiki_page_update", "content")
    assert MERMAID_FIELD_HINT in desc("wiki_comment_create", "content")
    assert MERMAID_FIELD_HINT in desc("wiki_comment_update", "content")
    assert "mermaid" not in desc("wiki_page_get", "page_id")


# ---------------------------------------------------------------------------
# wikis


def test_wiki_list_passes_paging(tmp_path):
    rec = Recorder({"GET /wiki/v1/wikis": api_ok([{"id": WIKI, "type": "project"}])})
    result = call_tool(make_ctx(rec, tmp_path), "wiki_list", {"page": 2, "size": 5})
    assert data_of(result) == [{"id": WIKI, "type": "project"}]
    (req,) = rec.requests
    assert req.method == "GET" and req.url.path == "/wiki/v1/wikis"
    assert dict(req.url.params) == {"page": "2", "size": "5"}


def test_wiki_list_refuses_non_array(tmp_path):
    rec = Recorder({"GET /wiki/v1/wikis": api_ok({"id": WIKI})})
    assert "not an array" in error_text(call_tool(make_ctx(rec, tmp_path), "wiki_list", {}))


def test_wiki_personal_get_walks_pages_until_private(tmp_path):
    first = [{"id": str(9000000000000000800 + i), "type": "project"} for i in range(50)]
    private = {"id": WIKI, "type": "private", "name": "me"}
    rec = Recorder({"GET /wiki/v1/wikis": seq(api_ok(first), api_ok([private]))})
    assert data_of(call_tool(make_ctx(rec, tmp_path), "wiki_personal_get", {})) == private
    assert [dict(r.url.params) for r in rec.requests] == [{"page": "0", "size": "50"}, {"page": "1", "size": "50"}]


def test_wiki_personal_get_reports_absence(tmp_path):
    rec = Recorder({"GET /wiki/v1/wikis": api_ok([{"id": WIKI, "type": "project"}])})
    assert "No personal wiki" in error_text(call_tool(make_ctx(rec, tmp_path), "wiki_personal_get", {}))
    assert len(rec.requests) == 1


# ---------------------------------------------------------------------------
# pages


def test_wiki_page_list_queries_parent_and_remembers_owner(tmp_path):
    items = [{"id": PAGE, "wikiId": WIKI, "subject": "A", "parentPageId": PARENT}]
    rec = Recorder({
        f"GET /wiki/v1/wikis/{WIKI}/pages": api_ok(items),
        f"POST {P_SCOPED}/comments": api_ok({"id": COMMENT}),
    })
    ctx = make_ctx(rec, tmp_path)
    assert data_of(call_tool(ctx, "wiki_page_list", {"wiki_id": WIKI, "parent_page_id": PARENT})) == items
    assert dict(rec.requests[0].url.params) == {"parentPageId": PARENT}
    # the remembered owner serves a later call that omits wiki_id: no lookup GET
    data_of(call_tool(ctx, "wiki_comment_create", {"page_id": PAGE, "content": "x"}))
    assert rec.calls() == [f"GET /wiki/v1/wikis/{WIKI}/pages", f"POST {P_SCOPED}/comments"]


def test_wiki_page_list_without_parent_sends_no_query_and_checks_digits(tmp_path):
    rec = Recorder({f"GET /wiki/v1/wikis/{WIKI}/pages": api_ok([])})
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_list", {"wiki_id": WIKI}))
    assert dict(rec.requests[0].url.params) == {}
    assert "numeric id" in error_text(call_tool(ctx, "wiki_page_list", {"wiki_id": WIKI, "parent_page_id": "abc"}))
    assert len(rec.requests) == 1


def test_wiki_page_get_by_url_restores_tildes_and_decodes_entities(tmp_path):
    rec = Recorder({f"GET {P_LOOKUP}": api_ok(page_result(content="range 1\\~10 &#91;x&#93;"))})
    result = call_tool(make_ctx(rec, tmp_path), "wiki_page_get", {"page_id": PAGE_URL})
    data = data_of(result)
    assert data["body"]["content"] == "range 1~10 [x]"
    assert data["wikiId"] == WIKI
    assert rec.calls() == [f"GET {P_LOOKUP}"]


def test_wiki_page_get_with_wiki_id_reads_scoped_path(tmp_path):
    rec = Recorder({f"GET {P_SCOPED}": api_ok(page_result())})
    data_of(call_tool(make_ctx(rec, tmp_path), "wiki_page_get", {"page_id": PAGE, "wiki_id": WIKI}))
    assert rec.calls() == [f"GET {P_SCOPED}"]


def test_wiki_page_get_refuses_bad_page_ids_without_http(tmp_path):
    rec = Recorder({})
    ctx = make_ctx(rec, tmp_path)
    assert "is not a wiki page id" in error_text(call_tool(ctx, "wiki_page_get", {"page_id": "not-a-number"}))
    share = "https://example.dooray.com/share/pages/abcdef"
    assert "is not a wiki page id" in error_text(call_tool(ctx, "wiki_page_get", {"page_id": share}))
    assert rec.requests == []


def test_wiki_page_get_output_file_exports_and_marks_after_success(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    target = out / "page.md"
    rec = Recorder({f"GET {P_LOOKUP}": api_ok(page_result(content="a\\~b &#91;k&#93;"))})
    ctx = make_ctx(rec, tmp_path, output_roots=(out.resolve(),))
    result = call_tool(ctx, "wiki_page_get", {"page_id": PAGE, "output_file": str(target)})
    data = data_of(result)
    assert target.read_text(encoding="utf-8") == "a~b &#91;k&#93;\n"
    assert stat.S_IMODE(os.stat(target).st_mode) == 0o600
    assert data["body"]["content"].startswith("[dooray-mcp] BODY ")
    joined = "\n".join(notices_of(result))
    assert str(target.resolve()) in joined and "&#91;" in joined


def test_wiki_page_get_refused_export_leaves_no_read_mark(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    target = out / "page.md"
    target.write_text("already here\n")
    rec = Recorder({f"GET {P_SCOPED}": api_ok(page_result())})
    ctx = make_ctx(rec, tmp_path, output_roots=(out.resolve(),))
    args = {"page_id": PAGE, "wiki_id": WIKI}
    assert "Refusing to overwrite" in error_text(call_tool(ctx, "wiki_page_get", {**args, "output_file": str(target)}))
    refusal = error_text(call_tool(ctx, "wiki_page_update", {**args, "content": "x"}))
    assert "wiki_page_get" in refusal
    assert not any(r.method == "PUT" for r in rec.requests)


def test_wiki_page_get_auto_offloads_long_body(tmp_path):
    rec = Recorder({f"GET {P_LOOKUP}": api_ok(page_result(content="x" * 120))})
    ctx = make_ctx(rec, tmp_path, inline_max_chars=100)
    result = call_tool(ctx, "wiki_page_get", {"page_id": PAGE})
    assert not result.is_error
    files = sorted((tmp_path / "scratch").glob(f"wiki-{PAGE}-body.*.md"))
    assert len(files) == 1 and files[0].read_text() == "x" * 120 + "\n"


# ---------------------------------------------------------------------------
# wiki_page_update (B1, B2, B6, B18, B33)


def test_page_update_requires_a_read_first(tmp_path):
    rec = Recorder({})
    result = call_tool(make_ctx(rec, tmp_path), "wiki_page_update", {"page_id": PAGE, "wiki_id": WIKI, "content": "x"})
    text = error_text(result)
    assert "wiki_page_get" in text and PAGE in text
    assert rec.requests == []


def test_page_update_body_then_title_with_version(tmp_path):
    rec = Recorder({
        f"GET {P_LOOKUP}": api_ok(page_result(content="old", version=7)),
        f"PUT {P_SCOPED}/content": api_ok(None),
        f"PUT {P_SCOPED}/title": api_ok(None),
    })
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE}))
    result = call_tool(ctx, "wiki_page_update", {"page_id": PAGE_URL, "content": "new 1~10", "subject": "New"})
    assert data_of(result) == {"pageId": PAGE, "wikiId": WIKI, "bodyUpdated": True, "subjectUpdated": True}
    puts = [r for r in rec.requests if r.method == "PUT"]
    assert [r.url.path for r in puts] == [f"{P_SCOPED}/content", f"{P_SCOPED}/title"]
    assert body_of(puts[0]) == {"body": {"mimeType": "text/x-markdown", "content": "new 1\\~10"}, "version": 7}
    assert body_of(puts[1]) == {"subject": "New"}
    # the read mark is consumed
    assert "wiki_page_get" in error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "again"}))


def test_page_update_conflict_refuses_then_blocks_replay(tmp_path):
    rec = Recorder({
        f"GET {P_LOOKUP}": api_ok(page_result(version=4)),
        f"PUT {P_SCOPED}/content": seq(api_fail(500, -1, CONFLICT), api_ok(None)),
        f"PUT {P_SCOPED}/title": api_ok(None),
    })
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE}))
    text = error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "mine", "subject": "S"}))
    assert "changed by someone else" in text and "version 4" in text
    assert not any(r.url.path.endswith("/title") for r in rec.requests)
    # the mark is gone
    assert "read it first" in error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "mine"}))
    # after a re-read the same content is a replay; a merged one passes
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE}))
    puts_before = sum(r.method == "PUT" for r in rec.requests)
    assert "just rejected" in error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "mine"}))
    assert sum(r.method == "PUT" for r in rec.requests) == puts_before
    data_of(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "mine + theirs"}))


def test_page_update_force_omits_version_and_snapshots(tmp_path):
    rec = Recorder({
        f"GET {P_LOOKUP}": api_ok(page_result(content="theirs", version=9)),
        f"GET {P_SCOPED}": api_ok(page_result(content="theirs \\~ now", version=10)),
        f"PUT {P_SCOPED}/content": api_ok(None),
    })
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE}))
    result = call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "mine", "force": True})
    data_of(result)
    put = next(r for r in rec.requests if r.method == "PUT")
    assert "version" not in body_of(put)
    (snap,) = (tmp_path / "scratch").glob("force-snapshot-wiki-page-*.md")
    assert snap.read_text() == "theirs ~ now\n"
    assert any(str(snap) in n and "force=true" in n for n in notices_of(result))


def test_page_update_force_still_needs_a_read(tmp_path):
    rec = Recorder({})
    args = {"page_id": PAGE, "wiki_id": WIKI, "content": "x", "force": True}
    assert "wiki_page_get" in error_text(call_tool(make_ctx(rec, tmp_path), "wiki_page_update", args))
    assert rec.requests == []


def test_page_update_subject_only_needs_no_read_and_clears_mark(tmp_path):
    rec = Recorder({
        f"GET {P_SCOPED}": api_ok(page_result()),
        f"PUT {P_SCOPED}/title": api_ok(None),
    })
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE, "wiki_id": WIKI}))
    data = data_of(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "wiki_id": WIKI, "subject": "Renamed"}))
    assert data["subjectUpdated"] is True and data["bodyUpdated"] is False
    assert [c for c in rec.calls() if c.startswith("PUT")] == [f"PUT {P_SCOPED}/title"]
    assert "wiki_page_get" in error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "x"}))


def test_page_update_reports_half_update_when_rename_fails(tmp_path):
    rec = Recorder({
        f"GET {P_LOOKUP}": api_ok(page_result()),
        f"PUT {P_SCOPED}/content": api_ok(None),
        f"PUT {P_SCOPED}/title": api_fail(500, -1, "boom"),
    })
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE}))
    text = error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "x", "subject": "S"}))
    assert "half updated" in text and "Do not resend the body" in text


def test_page_update_derived_wiki_404_refuses_without_retry(tmp_path):
    rec = Recorder({
        f"GET {P_LOOKUP}": api_ok(page_result()),
        f"PUT {P_SCOPED}/content": api_fail(404, -1, "gone"),
    })
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE}))
    text = error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "x"}))
    assert "derived from page" in text and "wiki_page_get" in text
    assert sum(r.method == "PUT" for r in rec.requests) == 1


def test_page_update_noop_notice_and_content_file_round_trip(tmp_path):
    rec = Recorder({
        f"GET {P_LOOKUP}": api_ok(page_result(content="same text")),
        f"PUT {P_SCOPED}/content": api_ok(None),
    })
    ctx = make_ctx(rec, tmp_path)
    exported = tmp_path / "scratch" / "edit.md"
    (tmp_path / "scratch").mkdir()
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE, "output_file": str(exported)}))
    result = call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content_file": str(exported)})
    data_of(result)
    joined = "\n".join(notices_of(result))
    assert f"read local file for this write: {exported.resolve()}" in joined
    assert "identical to the page body you last read" in joined
    put = next(r for r in rec.requests if r.method == "PUT")
    assert body_of(put)["body"]["content"] == "same text\n"


def test_page_update_points_at_moved_page(tmp_path):
    rec = Recorder({
        f"GET {P_LOOKUP}": api_ok(page_result(wiki=WIKI)),
        f"GET /wiki/v1/wikis/{WIKI2}/pages": api_ok([{"id": PAGE, "wikiId": WIKI2}]),
    })
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE}))
    data_of(call_tool(ctx, "wiki_page_list", {"wiki_id": WIKI2}))
    text = error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "content": "x"}))
    assert f"last read under wiki '{WIKI}'" in text


def test_page_update_explicit_wiki_mismatch_with_memory(tmp_path):
    rec = Recorder({f"GET {P_LOOKUP}": api_ok(page_result(wiki=WIKI))})
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE}))
    text = error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE, "wiki_id": WIKI2, "content": "x"}))
    assert f"belongs to wiki '{WIKI}'" in text
    assert not any(r.method == "PUT" for r in rec.requests)


def test_page_update_argument_combinations(tmp_path):
    rec = Recorder({})
    ctx = make_ctx(rec, tmp_path)
    src = tmp_path / "b.md"
    src.write_text("x")
    both = {"page_id": PAGE, "content": "a", "content_file": str(src)}
    assert "mutually exclusive" in error_text(call_tool(ctx, "wiki_page_update", both))
    assert "at least one" in error_text(call_tool(ctx, "wiki_page_update", {"page_id": PAGE}))
    placeholder = {"page_id": PAGE, "wiki_id": WIKI, "content": "[dooray-mcp] BODY IN FILE (3 bytes): /x"}
    assert "placeholder" in error_text(call_tool(ctx, "wiki_page_update", placeholder))
    assert rec.requests == []


# ---------------------------------------------------------------------------
# wiki_page_create


def test_page_create_posts_escaped_body(tmp_path):
    rec = Recorder({f"POST /wiki/v1/wikis/{WIKI}/pages": api_ok({"id": PAGE})})
    page = {
        "parent_page_id": PARENT,
        "subject": "Hello",
        "body": {"content": "~/.config and ~~gone~~"},
        "referrers": [{"type": "member", "member": {"organizationMemberId": MEMBER}}],
    }
    result = call_tool(make_ctx(rec, tmp_path), "wiki_page_create", {"wiki_id": WIKI, "page": page})
    assert data_of(result) == {"id": PAGE}
    assert notices_of(result) == []
    assert body_of(rec.requests[0]) == {
        "parentPageId": PARENT,
        "subject": "Hello",
        "body": {"mimeType": "text/x-markdown", "content": "\\~/.config and ~~gone~~"},
        "attachFileIds": [],
        "referrers": [{"type": "member", "member": {"organizationMemberId": MEMBER}}],
    }


def test_page_create_from_content_file_with_attach_notice(tmp_path):
    src = tmp_path / "page.md"
    src.write_text("# Doc\n", encoding="utf-8")
    rec = Recorder({f"POST /wiki/v1/wikis/{WIKI}/pages": api_ok({"id": PAGE})})
    page = {"parentPageId": PARENT, "subject": "Doc", "attachFileIds": [FILE]}
    result = call_tool(make_ctx(rec, tmp_path), "wiki_page_create", {"wiki_id": WIKI, "page": page,
                                                                       "content_file": str(src)})
    data_of(result)
    assert body_of(rec.requests[0])["body"] == {"mimeType": "text/x-markdown", "content": "# Doc\n"}
    joined = "\n".join(notices_of(result))
    assert f"read local file for this write: {src.resolve()}" in joined and "wiki_file_upload" in joined


def test_page_create_refuses_missing_or_conflicting_body(tmp_path):
    rec = Recorder({})
    ctx = make_ctx(rec, tmp_path)
    no_content = {"parentPageId": PARENT, "subject": "S", "body": {"mimeType": "text/x-markdown"}}
    assert "'content' key is required" in error_text(
        call_tool(ctx, "wiki_page_create", {"wiki_id": WIKI, "page": no_content}))
    src = tmp_path / "p.md"
    src.write_text("x")
    both = {"parentPageId": PARENT, "subject": "S", "body": {"content": "y"}}
    assert "mutually exclusive" in error_text(
        call_tool(ctx, "wiki_page_create", {"wiki_id": WIKI, "page": both, "content_file": str(src)}))
    marker = {"parentPageId": PARENT, "subject": "S", "body": {"content": "  [dooray-mcp] BODY OMITTED (5 chars)"}}
    assert "placeholder" in error_text(call_tool(ctx, "wiki_page_create", {"wiki_id": WIKI, "page": marker}))
    secret = tmp_path / ".ssh"
    secret.mkdir()
    (secret / "notes.md").write_text("x")
    page = {"parentPageId": PARENT, "subject": "S"}
    refusal = error_text(call_tool(ctx, "wiki_page_create", {"wiki_id": WIKI, "page": page,
                                                              "content_file": str(secret / "notes.md")}))
    assert "content_file" in refusal and ".ssh" in refusal
    assert rec.requests == []


# ---------------------------------------------------------------------------
# page files


def _upload_routes(second):
    return {
        f"POST {P_SCOPED}/files": httpx.Response(307, headers={"location": "https://file-api.dooray.com/up/1"}),
        "POST /up/1": second,
    }


def test_file_upload_two_step_with_type_general(tmp_path):
    src = tmp_path / "diagram.png"
    src.write_bytes(b"PNGDATA")
    result_body = {"id": FILE, "pageFileId": FILE, "attachFileId": "9000000000000000402"}
    rec = Recorder({f"GET {P_LOOKUP}": api_ok(page_result()), **_upload_routes(api_ok(result_body))})
    result = call_tool(make_ctx(rec, tmp_path), "wiki_file_upload", {"page_id": PAGE, "file_path": str(src)})
    assert data_of(result) == result_body
    assert rec.calls() == [f"GET {P_LOOKUP}", f"POST {P_SCOPED}/files", "POST /up/1"]
    multipart = rec.requests[2].read()
    assert b'filename="diagram.png"' in multipart and b'name="type"' in multipart and b"general" in multipart
    joined = "\n".join(notices_of(result))
    assert f"read local file for this write: {src.resolve()}" in joined and "/page-files/" in joined


def test_file_upload_soft_404_on_derived_wiki_refuses(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("x")
    rec = Recorder({f"GET {P_LOOKUP}": api_ok(page_result()), **_upload_routes(api_fail(200, 404, "no page"))})
    text = error_text(call_tool(make_ctx(rec, tmp_path), "wiki_file_upload", {"page_id": PAGE, "file_path": str(src)}))
    assert "derived from page" in text


def _delete_routes(page, delete=None):
    return {
        f"GET {P_SCOPED}": page,
        f"GET {P_LOOKUP}": page,
        f"DELETE {P_SCOPED}/files/{FILE}": delete or api_ok(None),
    }


def test_file_delete_checks_and_deletes(tmp_path):
    page = api_ok(page_result(content=f"see /page-files/{FILE}1 only", files=[{"id": FILE}]))
    rec = Recorder(_delete_routes(page))
    result = call_tool(make_ctx(rec, tmp_path), "wiki_file_delete", {"page_id": PAGE, "file_id": FILE})
    assert data_of(result) == {"ok": True}
    assert notices_of(result) == []
    assert rec.calls() == [f"GET {P_LOOKUP}", f"DELETE {P_SCOPED}/files/{FILE}"]


def test_file_delete_refuses_referenced_file_unless_forced(tmp_path):
    page = api_ok(page_result(content=f"![](/page-files/{FILE})", files=[{"id": FILE}]))
    rec = Recorder(_delete_routes(page))
    ctx = make_ctx(rec, tmp_path)
    args = {"page_id": PAGE, "wiki_id": WIKI, "file_id": FILE}
    text = error_text(call_tool(ctx, "wiki_file_delete", args))
    assert "referenced 1 time(s)" in text and "force=true" in text
    assert not any(r.method == "DELETE" for r in rec.requests)
    result = call_tool(ctx, "wiki_file_delete", {**args, "force": True})
    data_of(result)
    assert any("skipped the reference-check" in n and "still referenced 1" in n for n in notices_of(result))
    assert sum(r.method == "DELETE" for r in rec.requests) == 1


def test_file_delete_ownership_is_not_skipped_by_force(tmp_path):
    other = api_ok(page_result(files=[{"id": "9000000000000000499"}]))
    rec = Recorder(_delete_routes(other))
    ctx = make_ctx(rec, tmp_path)
    args = {"page_id": PAGE, "wiki_id": WIKI, "file_id": FILE, "force": True}
    assert "is not among the files" in error_text(call_tool(ctx, "wiki_file_delete", args))
    rec404 = Recorder(_delete_routes(api_fail(404, -1, "none")))
    text = error_text(call_tool(make_ctx(rec404, tmp_path), "wiki_file_delete", args))
    assert "was NOT deleted" in text and "force=true does not skip" in text
    assert not any(r.method == "DELETE" for r in rec.requests + rec404.requests)


def test_file_delete_fails_open_when_the_check_read_fails(tmp_path):
    rec = Recorder(_delete_routes(api_fail(500, -1, "busy")))
    result = call_tool(make_ctx(rec, tmp_path), "wiki_file_delete",
                       {"page_id": PAGE, "wiki_id": WIKI, "file_id": FILE})
    data_of(result)
    assert any("NOT verified" in n for n in notices_of(result))
    assert rec.calls()[-1] == f"DELETE {P_SCOPED}/files/{FILE}"


# ---------------------------------------------------------------------------
# comments


def test_comment_list_marks_read_and_shows_display_form(tmp_path):
    comments = [comment_result(content="1\\~2 &amp; 3")]
    rec = Recorder({
        f"GET {P_SCOPED}/comments": api_ok(comments),
        f"GET {C_PATH}": api_ok(comments[0]),
        f"PUT {C_PATH}": api_ok(None),
    })
    ctx = make_ctx(rec, tmp_path)
    data = data_of(call_tool(ctx, "wiki_comment_list", {"page_id": PAGE, "wiki_id": WIKI, "page": 1, "size": 5}))
    assert data[0]["body"]["content"] == "1~2 & 3"
    assert dict(rec.requests[0].url.params) == {"page": "1", "size": "5"}
    data_of(call_tool(ctx, "wiki_comment_update", {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT,
                                                   "content": "edited"}))


def test_comment_list_output_file_and_non_array(tmp_path):
    target = tmp_path / "scratch" / "c.json"
    (tmp_path / "scratch").mkdir()
    rec = Recorder({f"GET {P_SCOPED}/comments": api_ok([comment_result(content="a &amp; b")])})
    ctx = make_ctx(rec, tmp_path)
    data = data_of(call_tool(ctx, "wiki_comment_list", {"page_id": PAGE, "wiki_id": WIKI,
                                                        "output_file": str(target)}))
    assert data == {"count": 1, "file": str(target.resolve())}
    assert json.loads(target.read_text())[0]["body"]["content"] == "a &amp; b"
    bad = Recorder({f"GET {P_SCOPED}/comments": api_ok({"x": 1})})
    assert "not an array" in error_text(call_tool(make_ctx(bad, tmp_path), "wiki_comment_list",
                                                  {"page_id": PAGE, "wiki_id": WIKI}))


def test_comment_get_reads_one_and_reports_deleted(tmp_path):
    rec = Recorder({f"GET {C_PATH}": api_ok(comment_result(content="x\\~y"))})
    data = data_of(call_tool(make_ctx(rec, tmp_path), "wiki_comment_get",
                             {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT}))
    assert data["body"]["content"] == "x~y"
    gone = Recorder({f"GET {C_PATH}": api_fail(404, -1, "none"), f"GET {P_LOOKUP}": api_ok(page_result())})
    text = error_text(call_tool(make_ctx(gone, tmp_path), "wiki_comment_get",
                                {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT}))
    assert "was not found" in text and "permanent" in text


def test_comment_get_404_under_wrong_explicit_wiki(tmp_path):
    rec = Recorder({
        f"GET /wiki/v1/wikis/{WIKI2}/pages/{PAGE}/comments/{COMMENT}": api_fail(404, -1, "none"),
        f"GET {P_LOOKUP}": api_ok(page_result(wiki=WIKI)),
    })
    text = error_text(call_tool(make_ctx(rec, tmp_path), "wiki_comment_get",
                                {"page_id": PAGE, "wiki_id": WIKI2, "comment_id": COMMENT}))
    assert f"wiki_id '{WIKI2}' does not own page '{PAGE}'" in text and f"wiki_id='{WIKI}'" in text


def test_comment_create_derives_wiki_and_escapes(tmp_path):
    rec = Recorder({f"GET {P_LOOKUP}": api_ok(page_result()), f"POST {P_SCOPED}/comments": api_ok({"id": COMMENT})})
    ctx = make_ctx(rec, tmp_path)
    assert data_of(call_tool(ctx, "wiki_comment_create", {"page_id": PAGE, "content": "range 1~10"})) == {
        "id": COMMENT}
    assert body_of(rec.requests[1]) == {"body": {"mimeType": "text/x-markdown", "content": "range 1\\~10"}}
    data_of(call_tool(ctx, "wiki_comment_create", {"page_id": PAGE, "content": "a~b", "mime_type": "text/html"}))
    assert body_of(rec.requests[-1]) == {"body": {"mimeType": "text/html", "content": "a~b"}}


def test_comment_create_refuses_secret_and_placeholder_before_any_request(tmp_path):
    rec = Recorder({})
    ctx = make_ctx(rec, tmp_path)
    text = error_text(call_tool(ctx, "wiki_comment_create", {"page_id": PAGE, "content": pem_block()}))
    assert "PEM private-key block" in text
    assert "placeholder" in error_text(call_tool(ctx, "wiki_comment_create",
                                                 {"page_id": PAGE, "content": "[dooray-mcp] BODY IN FILE x"}))
    assert rec.requests == []


def test_comment_update_requires_read_and_keeps_current_mime(tmp_path):
    rec = Recorder({f"GET {C_PATH}": api_ok(comment_result(content="<b>x</b>", mime="text/html")),
                    f"PUT {C_PATH}": api_ok(None)})
    ctx = make_ctx(rec, tmp_path)
    args = {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT, "content": "a~b"}
    assert "wiki_comment_get" in error_text(call_tool(ctx, "wiki_comment_update", args))
    assert not any(r.method == "PUT" for r in rec.requests)
    data_of(call_tool(ctx, "wiki_comment_get", {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT}))
    assert data_of(call_tool(ctx, "wiki_comment_update", args)) == {"pageId": PAGE, "commentId": COMMENT,
                                                                   "updated": True}
    put = next(r for r in rec.requests if r.method == "PUT")
    assert body_of(put) == {"body": {"mimeType": "text/html", "content": "a~b"}}
    assert "wiki_comment_get" in error_text(call_tool(ctx, "wiki_comment_update", args))


def test_comment_update_stale_then_replay(tmp_path):
    rec = Recorder({
        f"GET {C_PATH}": seq(api_ok(comment_result("v1")), api_ok(comment_result("v2"))),
        f"PUT {C_PATH}": api_ok(None),
    })
    ctx = make_ctx(rec, tmp_path)
    ref = {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT}
    data_of(call_tool(ctx, "wiki_comment_get", ref))
    text = error_text(call_tool(ctx, "wiki_comment_update", {**ref, "content": "v1 edited"}))
    assert "modified by someone else" in text
    data_of(call_tool(ctx, "wiki_comment_get", ref))
    assert "just rejected" in error_text(call_tool(ctx, "wiki_comment_update", {**ref, "content": "v1 edited"}))
    assert not any(r.method == "PUT" for r in rec.requests)
    data_of(call_tool(ctx, "wiki_comment_update", {**ref, "content": "v2 edited"}))


def test_comment_update_deleted_comment_refused_even_with_force(tmp_path):
    rec = Recorder({f"GET {C_PATH}": api_fail(404, -1, "none"), f"GET {P_LOOKUP}": api_ok(page_result())})
    args = {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT, "content": "x", "force": True}
    text = error_text(call_tool(make_ctx(rec, tmp_path), "wiki_comment_update", args))
    assert "no longer exists" in text and "wiki_comment_create" in text
    assert not any(r.method == "PUT" for r in rec.requests)


def test_comment_update_force_snapshots_and_noop_notice(tmp_path):
    rec = Recorder({
        f"GET {C_PATH}": seq(api_ok(comment_result("old")), api_ok(comment_result("theirs"))),
        f"PUT {C_PATH}": api_ok(None),
    })
    ctx = make_ctx(rec, tmp_path)
    ref = {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT}
    data_of(call_tool(ctx, "wiki_comment_get", ref))
    result = call_tool(ctx, "wiki_comment_update", {**ref, "content": "theirs\n", "force": True})
    data_of(result)
    (snap,) = (tmp_path / "scratch").glob("force-snapshot-wiki-comment-*.md")
    assert snap.read_text() == "theirs\n"
    joined = "\n".join(notices_of(result))
    assert str(snap) in joined and "identical to the comment's current body" in joined


def test_comment_update_needs_exactly_one_content(tmp_path):
    rec = Recorder({})
    args = {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT}
    assert "neither" in error_text(call_tool(make_ctx(rec, tmp_path), "wiki_comment_update", args))
    assert rec.requests == []


def test_comment_delete_requires_read_unless_forced(tmp_path):
    rec = Recorder({f"GET {C_PATH}": api_ok(comment_result()), f"DELETE {C_PATH}": api_ok(None)})
    ctx = make_ctx(rec, tmp_path)
    ref = {"page_id": PAGE, "wiki_id": WIKI, "comment_id": COMMENT}
    text = error_text(call_tool(ctx, "wiki_comment_delete", ref))
    assert f"Refusing to delete wiki comment {COMMENT}" in text and "force=true" in text
    assert rec.requests == []
    assert data_of(call_tool(ctx, "wiki_comment_delete", {**ref, "force": True})) == {"ok": True}
    data_of(call_tool(ctx, "wiki_comment_get", ref))
    data_of(call_tool(ctx, "wiki_comment_delete", ref))
    assert [c for c in rec.calls() if c.startswith("DELETE")] == [f"DELETE {C_PATH}"] * 2
    # the read was consumed by the delete
    assert "Refusing to delete" in error_text(call_tool(ctx, "wiki_comment_delete", ref))


# ---------------------------------------------------------------------------
# shared links


def test_link_list_verifies_explicit_wiki(tmp_path):
    links = [{"id": LINK, "scope": "member", "includeDescendants": False, "sharedLink": "https://example.dooray.com/s"}]
    rec = Recorder({f"GET {P_LOOKUP}": api_ok(page_result(wiki=WIKI)), f"GET {P_SCOPED}/shared-links": api_ok(links)})
    ctx = make_ctx(rec, tmp_path)
    assert data_of(call_tool(ctx, "wiki_link_list", {"page_id": PAGE, "wiki_id": WIKI})) == links
    assert rec.calls() == [f"GET {P_LOOKUP}", f"GET {P_SCOPED}/shared-links"]
    text = error_text(call_tool(ctx, "wiki_link_list", {"page_id": PAGE, "wiki_id": WIKI2}))
    assert f"belongs to wiki '{WIKI}'" in text
    assert rec.calls().count(f"GET {P_SCOPED}/shared-links") == 1
    assert not any(WIKI2 in r.url.path for r in rec.requests)


def test_link_list_derives_wiki(tmp_path):
    rec = Recorder({f"GET {P_LOOKUP}": api_ok(page_result()), f"GET {P_SCOPED}/shared-links": api_ok([])})
    assert data_of(call_tool(make_ctx(rec, tmp_path), "wiki_link_list", {"page_id": PAGE})) == []


# ---------------------------------------------------------------------------
# page delete and move

CHILD = "9000000000000000003"
TARGET = "9000000000000000004"
GRAND = "9000000000000000005"
P_LIST = f"/wiki/v1/wikis/{WIKI}/pages"


def _page_delete_routes(page, children=(), delete=None):
    return {
        f"GET {P_SCOPED}": page,
        f"GET {P_LOOKUP}": page,
        f"GET {P_LIST}": api_ok([{"id": c, "wikiId": WIKI, "parentPageId": PAGE} for c in children]),
        f"DELETE {P_SCOPED}": delete or api_ok(None),
    }


def test_page_delete_requires_a_prior_read(tmp_path):
    rec = Recorder(_page_delete_routes(api_ok(page_result())))
    text = error_text(call_tool(make_ctx(rec, tmp_path), "wiki_page_delete", {"page_id": PAGE, "wiki_id": WIKI}))
    assert "wiki_page_get" in text and "force=true" in text
    assert not any(r.method == "DELETE" for r in rec.requests)


def test_page_delete_after_read_snapshots_body_and_reports_reattached_children(tmp_path):
    rec = Recorder(_page_delete_routes(api_ok(page_result(content="keep me")), children=(CHILD, TARGET)))
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE, "wiki_id": WIKI}))
    result = call_tool(ctx, "wiki_page_delete", {"page_id": PAGE})
    data = data_of(result)
    assert data["deleted"] is True and data["pageId"] == PAGE and data["wikiId"] == WIKI
    assert data["childrenMovedTo"] == PARENT and data["childCount"] == 2
    assert rec.calls()[-1] == f"DELETE {P_SCOPED}"
    listing = next(r for r in rec.requests if r.url.path == P_LIST)
    assert dict(listing.url.params) == {"parentPageId": PAGE}
    snap = data["snapshot"]
    assert snap and open(snap, encoding="utf-8").read().startswith("keep me")
    assert any("2 child page(s)" in n and PARENT in n for n in notices_of(result))


def test_page_delete_refuses_a_page_changed_since_the_read_unless_forced(tmp_path):
    pages = seq(api_ok(page_result(content="old")), api_ok(page_result(content="new", version=4)))
    rec = Recorder({**_page_delete_routes(None), f"GET {P_SCOPED}": pages})
    ctx = make_ctx(rec, tmp_path)
    data_of(call_tool(ctx, "wiki_page_get", {"page_id": PAGE, "wiki_id": WIKI}))
    text = error_text(call_tool(ctx, "wiki_page_delete", {"page_id": PAGE, "wiki_id": WIKI}))
    assert "changed since" in text
    assert not any(r.method == "DELETE" for r in rec.requests)
    data_of(call_tool(ctx, "wiki_page_delete", {"page_id": PAGE, "wiki_id": WIKI, "force": True}))
    assert rec.calls()[-1] == f"DELETE {P_SCOPED}"


def test_page_delete_refuses_the_root_page_even_with_force(tmp_path):
    root = api_ok({**page_result(), "root": True, "parentPageId": None})
    rec = Recorder(_page_delete_routes(root))
    text = error_text(call_tool(make_ctx(rec, tmp_path), "wiki_page_delete",
                                {"page_id": PAGE, "wiki_id": WIKI, "force": True}))
    assert "root page" in text
    assert not any(r.method == "DELETE" for r in rec.requests)


def test_page_delete_under_the_wrong_wiki_names_the_real_one(tmp_path):
    rec = Recorder({
        f"GET /wiki/v1/wikis/{WIKI2}/pages/{PAGE}": api_fail(404, -1, "none"),
        f"GET {P_LOOKUP}": api_ok(page_result()),
    })
    text = error_text(call_tool(make_ctx(rec, tmp_path), "wiki_page_delete",
                                {"page_id": PAGE, "wiki_id": WIKI2, "force": True}))
    assert f"belongs to wiki '{WIKI}'" in text
    assert not any(r.method == "DELETE" for r in rec.requests)


def _move_routes(after_parent, ancestors=None):
    routes = {
        f"POST {P_SCOPED}/move": api_ok({"id": PAGE}),
        f"GET {P_LOOKUP}": api_ok(page_result()),
        f"GET {P_SCOPED}": api_ok({**page_result(), "parentPageId": after_parent}),
    }
    for page_id, parent in (ancestors or {}).items():
        routes[f"GET /wiki/v1/wikis/{WIKI}/pages/{page_id}"] = api_ok(
            {"id": page_id, "wikiId": WIKI, "parentPageId": parent, "root": parent is None})
    return routes


def test_page_move_sends_the_target_and_confirms_the_new_parent(tmp_path):
    rec = Recorder(_move_routes(TARGET, {TARGET: GRAND, GRAND: None}))
    result = call_tool(make_ctx(rec, tmp_path), "wiki_page_move",
                       {"page_id": PAGE, "wiki_id": WIKI, "target_parent_page_id": TARGET})
    data = data_of(result)
    assert data["moved"] is True and data["parentPageId"] == TARGET
    move = next(r for r in rec.requests if r.method == "POST")
    assert body_of(move) == {"targetParentPageId": TARGET}


def test_page_move_passes_the_optional_fields(tmp_path):
    rec = Recorder(_move_routes(TARGET, {TARGET: None}))
    data_of(call_tool(make_ctx(rec, tmp_path), "wiki_page_move", {
        "page_id": PAGE, "wiki_id": WIKI, "target_parent_page_id": TARGET, "with_children": False,
        "before_page_id": "0"}))
    move = next(r for r in rec.requests if r.method == "POST")
    assert body_of(move) == {"targetParentPageId": TARGET, "withChildren": False, "beforePageId": "0"}


def test_page_move_refuses_a_target_inside_the_page_itself(tmp_path):
    rec = Recorder(_move_routes(TARGET, {TARGET: CHILD, CHILD: PAGE, PAGE: GRAND, GRAND: None}))
    ctx = make_ctx(rec, tmp_path)
    for target in (PAGE, TARGET):
        text = error_text(call_tool(ctx, "wiki_page_move",
                                    {"page_id": PAGE, "wiki_id": WIKI, "target_parent_page_id": target}))
        assert "under itself" in text
    assert not any(r.method == "POST" for r in rec.requests)


def test_page_move_reports_a_move_the_server_did_not_apply(tmp_path):
    rec = Recorder(_move_routes(PARENT, {TARGET: None}))
    result = call_tool(make_ctx(rec, tmp_path), "wiki_page_move",
                       {"page_id": PAGE, "wiki_id": WIKI, "target_parent_page_id": TARGET})
    data = data_of(result)
    assert data["moved"] is False and data["parentPageId"] == PARENT
    assert any("NOT under" in n for n in notices_of(result))
