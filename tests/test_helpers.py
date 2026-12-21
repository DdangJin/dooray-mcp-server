"""Shared domain helpers: task refs (B7/B31), tags (B4), wiki refs (B13/B32), drive refs (B29/D4)."""

import asyncio

import pytest
from conftest import Recorder, api_fail, api_ok, make_ctx

from dooray_mcp.errors import DoorayApiError, GuardRefusal, InputError, OwnershipMismatch
from dooray_mcp.tools._drive_ref import resolve_drive
from dooray_mcp.tools._tags import check_mandatory_tags, enrich_task_tags, project_tags, resolve_tag_tokens
from dooray_mcp.tools._task_ref import parse_task_ref, resolve_task
from dooray_mcp.tools._wiki_ref import (
    WikiRef,
    normalize_page_id,
    raise_for_wiki_404,
    remember_owner,
    resolve_wiki,
)

TID = "9000000000000000001"
PID = "9000000000000000100"
OTHER_PID = "9000000000000000101"


def run(coro):
    return asyncio.run(coro)


# -- task refs -------------------------------------------------------------------


@pytest.mark.parametrize(
    "value, expected",
    [
        (f" {TID} ", (None, TID)),
        ("abc_DEF-1", (None, "abc_DEF-1")),
        (f"https://example.dooray.com/project/tasks/{TID}", (None, TID)),
        (f"https://example.dooray.com/project/posts/{TID}/", (None, TID)),
        (f"https://example.dooray.com/task/to/{TID}?x=1#y", (None, TID)),
        (f"https://example.dooray.com/task/cc/{TID}", (None, TID)),
        (f"https://example.dooray.com/task/{PID}/{TID}", (PID, TID)),
        (f"http://example.dooray.com/project/{PID}/{TID}", (PID, TID)),
        (f"dooray://0/tasks/{TID}", (None, TID)),
        (f"dooray://9000000000000000005/posts/{TID}", (None, TID)),
    ],
)
def test_parse_task_ref_accepts(value, expected):
    assert parse_task_ref(value) == expected


@pytest.mark.parametrize(
    "value, match",
    [
        (f"{TID}/logs", "not a valid task id"),
        ("abc.def", "not a valid task id"),
        ("1.2", "not a valid task id"),
        ("한글", "not a valid task id"),
        ("example.dooray.com/project/tasks/1", "not a valid task id"),
        (f"https://0/tasks/{TID}", "not a Dooray task URL"),
        (f"https://example.dooray.com/project/tasks/{TID}\t1", "not a Dooray task URL"),
        (f"ftp://example.dooray.com/project/tasks/{TID}", "not a Dooray task URL"),
        (f"https://example.dooray.com/project/{PID}/{TID}/logs/9", "not a Dooray task URL"),
        ("https://example.dooray.com/project/tasks/١٢٣", "not a Dooray task URL"),
        (f"https://example.dooray.com/task/{PID}", "is a project id, not a task id"),
        (f"https://example.dooray.com/project/{PID}", "is a project id, not a task id"),
    ],
)
def test_parse_task_ref_refuses(value, match):
    with pytest.raises(InputError, match=match):
        parse_task_ref(value, tool="task_get")


def test_resolve_task_trusts_given_project_without_verify(tmp_path):
    rec = Recorder()
    ref = run(resolve_task(make_ctx(rec, tmp_path), TID, PID, verify=False))
    assert (ref.project_id, ref.task_id) == (PID, TID) and rec.requests == []


def test_resolve_task_derives_project_from_url(tmp_path):
    overview = {"id": TID, "project": {"id": PID}, "subject": "s"}
    rec = Recorder({f"GET /project/v1/posts/{TID}": api_ok(overview)})
    ref = run(resolve_task(make_ctx(rec, tmp_path), f"https://example.dooray.com/task/{OTHER_PID}/{TID}", None,
                           verify=True))
    assert (ref.project_id, ref.task_id) == (PID, TID) and ref.overview == overview


def test_resolve_task_ownership_mismatch(tmp_path):
    rec = Recorder({f"GET /project/v1/posts/{TID}": api_ok({"id": TID, "project": {"id": PID}})})
    with pytest.raises(OwnershipMismatch) as info:
        run(resolve_task(make_ctx(rec, tmp_path), TID, OTHER_PID, verify=True, tool="task_file_list"))
    text = str(info.value)
    assert text.startswith("task_file_list: ") and PID in text and OTHER_PID in text and "omit" in text
    assert rec.calls() == [f"GET /project/v1/posts/{TID}"]


def test_resolve_task_404_on_a_project_id(tmp_path):
    rec = Recorder({
        f"GET /project/v1/posts/{PID}": api_fail(404, -1, "not found"),
        f"GET /project/v1/projects/{PID}": api_ok({"id": PID, "code": "ops"}),
    })
    with pytest.raises(InputError, match="is a project id") as info:
        run(resolve_task(make_ctx(rec, tmp_path), PID, None, verify=True, tool="task_get"))
    assert "ops" in str(info.value)


def test_resolve_task_plain_404_propagates(tmp_path):
    rec = Recorder({
        f"GET /project/v1/posts/{TID}": api_fail(404, -1, "not found"),
        f"GET /project/v1/projects/{TID}": api_fail(404, -1, "no project"),
    })
    with pytest.raises(DoorayApiError) as info:
        run(resolve_task(make_ctx(rec, tmp_path), TID, None, verify=True))
    assert info.value.path == f"/project/v1/posts/{TID}"


# -- tags --------------------------------------------------------------------------

TAGS = [
    {"id": "9000000000000000011", "name": "Type: Bug", "tagGroup": {"id": "g1", "name": "Type", "mandatory": True}},
    {"id": "9000000000000000012", "name": "Type: Improve", "tagGroup": {"id": "g1", "name": "Type",
                                                                         "mandatory": True}},
    {"id": "9000000000000000013", "name": "urgent", "tagGroup": None},
    {"id": "9000000000000000014", "name": "Area : Urgent", "tagGroup": {"id": "g2", "name": "Area",
                                                                         "mandatory": False}},
    {"id": "9000000000000000016", "name": "Team: Bug", "tagGroup": {"id": "g4", "name": "Team", "mandatory": False}},
]


def tag_ctx(tmp_path, tags=TAGS, fail=False):
    rec = Recorder({f"GET /project/v1/projects/{PID}/tags": api_fail(500) if fail else api_ok(tags)})
    return make_ctx(rec, tmp_path), rec


def test_numeric_tokens_need_no_http(tmp_path):
    ctx, rec = tag_ctx(tmp_path)
    assert run(resolve_tag_tokens(ctx, PID, ["1", 2], tool="task_update", param="add_tag_ids")) == ["1", "2"]
    assert rec.requests == []


def test_names_resolve_in_three_stages(tmp_path):
    ctx, rec = tag_ctx(tmp_path)
    got = run(resolve_tag_tokens(ctx, PID, ["Type: Bug", " type:improve ", "9000000000000000013", "Improve"],
                                 tool="task_create", param="tagIds"))
    assert got == ["9000000000000000011", "9000000000000000012", "9000000000000000013", "9000000000000000012"]
    assert rec.requests[0].url.params["size"] == "100"


def test_ambiguous_and_unknown_names(tmp_path):
    ctx, rec = tag_ctx(tmp_path)
    with pytest.raises(InputError, match="ambiguous"):
        run(resolve_tag_tokens(ctx, PID, ["bug"], tool="task_create", param="tagIds"))
    with pytest.raises(InputError, match="could not resolve these tagIds entries") as info:
        run(resolve_tag_tokens(ctx, PID, ["nope\nInjected line"], tool="task_create", param="tagIds"))
    assert "Injected line" in str(info.value) and "'nope Injected line'" in str(info.value)
    assert len(rec.requests) == 2  # the first read was cached; the miss refreshed once


def test_tag_list_failure_propagates(tmp_path):
    ctx, _ = tag_ctx(tmp_path, fail=True)
    with pytest.raises(DoorayApiError):
        run(resolve_tag_tokens(ctx, PID, ["Type: Bug"], tool="task_update", param="changes.tagIds"))


def test_project_tags_pages_until_short_page(tmp_path):
    pages = {0: [{"id": str(i)} for i in range(100)], 1: [{"id": "x"}]}
    rec = Recorder({f"GET /project/v1/projects/{PID}/tags": lambda r: api_ok(pages[int(r.url.params["page"])])})
    ctx = make_ctx(rec, tmp_path)
    assert len(run(project_tags(ctx, PID))) == 101
    assert len(run(project_tags(ctx, PID))) == 101
    assert len(rec.requests) == 2


def test_mandatory_groups(tmp_path):
    ctx, _ = tag_ctx(tmp_path)
    run(check_mandatory_tags(ctx, PID, ["9000000000000000012"], tool="task_create"))
    with pytest.raises(GuardRefusal, match="task_create requires") as info:
        run(check_mandatory_tags(ctx, PID, [], tool="task_create"))
    assert "Type" in str(info.value) and "9000000000000000011" in str(info.value)
    with pytest.raises(GuardRefusal, match="add_tag_ids"):
        run(check_mandatory_tags(ctx, PID, ["9000000000000000013"], tool="task_update"))


def test_mandatory_unknown_id_refreshes_once(tmp_path):
    fresh = [*TAGS, {"id": "9000000000000000015", "name": "Type: New", "tagGroup": TAGS[0]["tagGroup"]}]
    answers = iter([api_ok(TAGS), api_ok(fresh)])
    rec = Recorder({f"GET /project/v1/projects/{PID}/tags": lambda r: next(answers)})
    run(check_mandatory_tags(make_ctx(rec, tmp_path), PID, ["9000000000000000015"], tool="task_create"))
    assert len(rec.requests) == 2


def test_enrich_task_tags(tmp_path):
    ctx, _ = tag_ctx(tmp_path)
    tags = [{"id": "9000000000000000011"}, {"id": "404"}]
    assert run(enrich_task_tags(ctx, PID, tags)) == [{"id": "9000000000000000011", "name": "Type: Bug"}, {"id": "404"}]
    assert tags == [{"id": "9000000000000000011"}, {"id": "404"}]
    failing, _ = tag_ctx(tmp_path, fail=True)
    assert run(enrich_task_tags(failing, PID, tags)) == tags


# -- wiki refs -------------------------------------------------------------------

PAGE = "9000000000000000411"
WIKI = "9000000000000000001"
WIKI2 = "9000000000000000002"


@pytest.mark.parametrize(
    "value",
    [PAGE, f"https://example.dooray.com/wiki/9000000000000000100/{PAGE}", f"https://example.dooray.com/project/pages/"
     f"{PAGE}//", f"dooray://9000000000000000005/pages/{PAGE}", f"http://example.dooray.com/wiki/1/{PAGE}?x#y"],
)
def test_normalize_page_id_accepts(value):
    assert normalize_page_id(value) == PAGE


@pytest.mark.parametrize(
    "value",
    ["not-a-number", f"dooray://abc/pages/{PAGE}", f"https://example.dooray.com/share/pages/{PAGE}",
     f"https://example.dooray.com/wiki/1/{PAGE}/comments/9", f"https://example.dooray.com/wiki/1/{PAGE}\n2",
     f"https://0/pages/{PAGE}", "١٢٣"],
)
def test_normalize_page_id_refuses(value):
    with pytest.raises(InputError, match="is not a wiki page id"):
        normalize_page_id(value, tool="wiki_page_get")


def test_resolve_wiki_derives_once_and_remembers(tmp_path):
    rec = Recorder({f"GET /wiki/v1/pages/{PAGE}": api_ok({"id": PAGE, "wikiId": WIKI})})
    ctx = make_ctx(rec, tmp_path)
    assert run(resolve_wiki(ctx, PAGE, None)) == WikiRef(PAGE, WIKI, True)
    assert run(resolve_wiki(ctx, PAGE, "")) == WikiRef(PAGE, WIKI, True)
    assert len(rec.requests) == 1


def test_resolve_wiki_lookup_errors(tmp_path):
    rec = Recorder({f"GET /wiki/v1/pages/{PAGE}": api_fail(404, -1, "Non-existent+Wiki.")})
    with pytest.raises(InputError, match="not found when looking up its wiki"):
        run(resolve_wiki(make_ctx(rec, tmp_path), PAGE, None))
    rec = Recorder({f"GET /wiki/v1/pages/{PAGE}": api_ok({"id": PAGE})})
    with pytest.raises(InputError, match="carried no wikiId"):
        run(resolve_wiki(make_ctx(rec, tmp_path), PAGE, None))


def test_resolve_wiki_explicit_uses_given_and_checks_against_memory(tmp_path):
    rec = Recorder({f"GET /wiki/v1/pages/{PAGE}": api_ok({"id": PAGE, "wikiId": WIKI})})
    ctx = make_ctx(rec, tmp_path)
    assert run(resolve_wiki(ctx, PAGE, WIKI2)) == WikiRef(PAGE, WIKI2, False)
    assert rec.requests == []
    remember_owner(ctx, PAGE, WIKI)
    with pytest.raises(OwnershipMismatch, match=f"belongs to wiki '{WIKI}', not '{WIKI2}'"):
        run(resolve_wiki(ctx, PAGE, WIKI2, tool="wiki_page_update"))
    assert len(rec.requests) == 1


def test_wiki_404_derived_refuses_and_forgets(tmp_path):
    rec = Recorder({f"GET /wiki/v1/pages/{PAGE}": api_ok({"id": PAGE, "wikiId": WIKI})})
    ctx = make_ctx(rec, tmp_path)
    ref = run(resolve_wiki(ctx, PAGE, None))
    err = DoorayApiError(404, -1, "gone", "GET", f"/wiki/v1/wikis/{WIKI}/pages/{PAGE}")
    with pytest.raises(GuardRefusal, match="may have moved"):
        run(raise_for_wiki_404(ctx, ref, err, tool="wiki_comment_create"))
    run(resolve_wiki(ctx, PAGE, None))
    assert len(rec.requests) == 2  # the forgotten owner was looked up again


def test_wiki_404_explicit_reports_real_owner_or_reraises(tmp_path):
    err = DoorayApiError(404, -1, "gone", "GET", "/x")
    rec = Recorder({f"GET /wiki/v1/pages/{PAGE}": api_ok({"id": PAGE, "wikiId": WIKI})})
    with pytest.raises(OwnershipMismatch, match=WIKI):
        run(raise_for_wiki_404(make_ctx(rec, tmp_path), WikiRef(PAGE, WIKI2, False), err))
    rec = Recorder({f"GET /wiki/v1/pages/{PAGE}": api_fail(404)})
    with pytest.raises(DoorayApiError) as info:
        run(raise_for_wiki_404(make_ctx(rec, tmp_path), WikiRef(PAGE, WIKI2, False), err))
    assert info.value is err


# -- drive refs ------------------------------------------------------------------

FILE = "9000000000000000902"
DRIVE = "9000000000000000601"


def test_resolve_drive_from_metadata(tmp_path):
    rec = Recorder({f"GET /drive/v1/files/{FILE}": api_ok({"id": FILE, "driveId": DRIVE})})
    assert run(resolve_drive(make_ctx(rec, tmp_path), FILE, None)) == DRIVE
    assert rec.requests[0].url.params["media"] == "meta"


def test_resolve_drive_mismatch(tmp_path):
    rec = Recorder({f"GET /drive/v1/files/{FILE}": api_ok({"id": FILE, "driveId": DRIVE})})
    with pytest.raises(OwnershipMismatch, match=f"lives in drive '{DRIVE}'"):
        run(resolve_drive(make_ctx(rec, tmp_path), FILE, "9000000000000000699", tool="drive_link_get"))


def test_resolve_drive_unverifiable_explicit_proceeds_with_notice(tmp_path):
    rec = Recorder({f"GET /drive/v1/files/{FILE}": api_fail(500, -1, "server")})
    notices: list[str] = []
    assert run(resolve_drive(make_ctx(rec, tmp_path), FILE, DRIVE, notices=notices)) == DRIVE
    assert notices and "HTTP 500" in notices[0]
    with pytest.raises(DoorayApiError):
        run(resolve_drive(make_ctx(rec, tmp_path), FILE, None))


def test_resolve_drive_soft_failure_always_raises(tmp_path):
    rec = Recorder({f"GET /drive/v1/files/{FILE}": api_fail(200, -15700100, "no access")})
    with pytest.raises(DoorayApiError):
        run(resolve_drive(make_ctx(rec, tmp_path), FILE, DRIVE))
