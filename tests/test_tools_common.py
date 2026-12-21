"""Tests for the common and address-book tools (time, members, incoming hooks, contacts)."""

from __future__ import annotations

import json
import re
from datetime import datetime

from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, texts

import dooray_mcp.tools  # noqa: F401  (registers every tool)

MEMBER = "9000000000000000001"
HOOK = "9000000000000000002"
CONTACT = "9000000000000000003"
PROJECT = "9000000000000000004"


def _run(tmp_path, routes, name, args):
    rec = Recorder(routes)
    result = call_tool(make_ctx(rec, tmp_path), name, args)
    return rec, result


def test_time_now_is_offset_iso_text_without_http(tmp_path):
    rec, result = _run(tmp_path, {}, "time_now", {})
    assert not result.is_error
    assert rec.requests == []
    (body,) = texts(result)
    assert re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2}", body)
    assert datetime.fromisoformat(body).utcoffset() is not None


def test_time_now_rejects_unknown_key(tmp_path):
    rec, result = _run(tmp_path, {}, "time_now", {"zone": "UTC"})
    assert result.is_error
    assert rec.requests == []


def test_member_get_without_id_reads_me(tmp_path):
    member = {"id": MEMBER, "name": "Test User"}
    rec, result = _run(tmp_path, {"GET /common/v1/members/me": api_ok(member)}, "member_get", {})
    assert not result.is_error
    assert rec.calls() == ["GET /common/v1/members/me"]
    assert rec.requests[0].url.query == b""
    assert json.loads(texts(result)[0]) == member


def test_member_get_by_id(tmp_path):
    member = {"id": MEMBER, "name": "Test User", "userCode": "tester"}
    routes = {f"GET /common/v1/members/{MEMBER}": api_ok(member)}
    rec, result = _run(tmp_path, routes, "member_get", {"member_id": MEMBER})
    assert not result.is_error
    assert rec.calls() == [f"GET /common/v1/members/{MEMBER}"]
    assert json.loads(texts(result)[0]) == member


def test_member_get_integer_id_becomes_decimal_path(tmp_path):
    rec, result = _run(tmp_path, {"GET /common/v1/members/42": api_ok({"id": "42"})}, "member_get", {"member_id": 42})
    assert not result.is_error
    assert rec.calls() == ["GET /common/v1/members/42"]


def test_member_get_me_empty_result_is_error(tmp_path):
    rec, result = _run(tmp_path, {"GET /common/v1/members/me": api_ok({})}, "member_get", {})
    assert result.is_error
    assert "no member record for the current token" in texts(result)[0]


def test_member_get_refuses_non_digit_id_without_http(tmp_path):
    rec, result = _run(tmp_path, {}, "member_get", {"member_id": "abc"})
    assert result.is_error
    assert rec.requests == []
    assert "ASCII digits only" in texts(result)[0]
    assert "member_search" in texts(result)[0]


def test_member_get_refuses_unicode_digits(tmp_path):
    rec, result = _run(tmp_path, {}, "member_get", {"member_id": "\u0663\u0664"})
    assert result.is_error
    assert rec.requests == []


def test_member_get_refuses_id_above_int64(tmp_path):
    for value in (str(2**63), "9" * 20):
        rec, result = _run(tmp_path, {}, "member_get", {"member_id": value})
        assert result.is_error
        assert rec.requests == []
        assert "2^63-1" in texts(result)[0]


def test_member_get_accepts_int64_max_and_leading_zeros(tmp_path):
    for value in (str(2**63 - 1), "000" + str(2**63 - 1)):
        rec, result = _run(tmp_path, {f"GET /common/v1/members/{value}": api_ok({"id": value})}, "member_get",
                           {"member_id": value})
        assert not result.is_error
        assert rec.calls() == [f"GET /common/v1/members/{value}"]


def test_member_get_refuses_path_escape_without_http(tmp_path):
    rec, result = _run(tmp_path, {}, "member_get", {"member_id": "../x"})
    assert result.is_error
    assert rec.requests == []


def test_member_get_404_becomes_didactic_error(tmp_path):
    rec, result = _run(tmp_path, {f"GET /common/v1/members/{MEMBER}": api_fail(404)}, "member_get",
                       {"member_id": MEMBER})
    assert result.is_error
    message = texts(result)[0]
    assert message.startswith("member_get: no member exists for this member_id")
    assert "member_search" in message


def test_member_get_other_status_propagates(tmp_path):
    rec, result = _run(tmp_path, {f"GET /common/v1/members/{MEMBER}": api_fail(500)}, "member_get",
                       {"member_id": MEMBER})
    assert result.is_error
    assert "HTTP 500" in texts(result)[0]


def test_member_search_sends_name_page_size(tmp_path):
    members = [{"id": MEMBER, "name": "Test User"}]
    rec, result = _run(tmp_path, {"GET /common/v1/members": api_ok(members)}, "member_search", {"name": "Test"})
    assert not result.is_error
    params = rec.requests[0].url.params
    assert dict(params) == {"name": "Test", "page": "0", "size": "20"}
    assert json.loads(texts(result)[0]) == members


def test_member_search_wraps_total_count(tmp_path):
    members = [{"id": MEMBER, "name": "Test User"}]
    rec, result = _run(tmp_path, {"GET /common/v1/members": api_ok(members, total_count=7)}, "member_search",
                       {"name": "Test", "page": 1, "size": 5})
    assert dict(rec.requests[0].url.params) == {"name": "Test", "page": "1", "size": "5"}
    assert json.loads(texts(result)[0]) == {"totalCount": 7, "items": members}


def test_member_search_blank_name_refused_without_http(tmp_path):
    for name in ("", "   "):
        rec, result = _run(tmp_path, {}, "member_search", {"name": name})
        assert result.is_error
        assert rec.requests == []
        assert texts(result)[0].startswith("member_search: name is empty.")


def test_hook_create_posts_camel_case_body(tmp_path):
    created = {"id": HOOK, "url": "https://hook.example.com/services/x"}
    rec, result = _run(tmp_path, {"POST /common/v1/incoming-hooks": api_ok(created)}, "hook_create",
                       {"name": "Build Bot", "service_type": "jenkins", "project_ids": [PROJECT]})
    assert not result.is_error
    assert rec.calls() == ["POST /common/v1/incoming-hooks"]
    assert json.loads(rec.requests[0].content) == {
        "name": "Build Bot", "serviceType": "jenkins", "projectIds": [PROJECT]}
    assert rec.requests[0].url.query == b""
    assert json.loads(texts(result)[0]) == created


def test_hook_create_rejects_unknown_service_type(tmp_path):
    rec, result = _run(tmp_path, {}, "hook_create",
                       {"name": "Bot", "service_type": "slack", "project_ids": [PROJECT]})
    assert result.is_error
    assert rec.requests == []


def test_hook_create_refuses_unsafe_project_id(tmp_path):
    rec, result = _run(tmp_path, {}, "hook_create",
                       {"name": "Bot", "service_type": "incoming", "project_ids": [PROJECT, "../x"]})
    assert result.is_error
    assert rec.requests == []
    assert "project_ids[1]" in texts(result)[0]


def test_hook_create_server_500_is_reported(tmp_path):
    rec, result = _run(tmp_path, {"POST /common/v1/incoming-hooks": api_fail(500)}, "hook_create",
                       {"name": "Bot", "service_type": "github", "project_ids": [PROJECT]})
    assert result.is_error
    assert "HTTP 500" in texts(result)[0]


def test_hook_get_reads_hook(tmp_path):
    hook = {"id": HOOK, "name": "Bot", "serviceType": "jira", "projects": [{"id": PROJECT}], "url": "https://x"}
    rec, result = _run(tmp_path, {f"GET /common/v1/incoming-hooks/{HOOK}": api_ok(hook)}, "hook_get",
                       {"hook_id": HOOK})
    assert not result.is_error
    assert rec.calls() == [f"GET /common/v1/incoming-hooks/{HOOK}"]
    assert json.loads(texts(result)[0]) == hook


def test_hook_get_refuses_path_escape_without_http(tmp_path):
    rec, result = _run(tmp_path, {}, "hook_get", {"hook_id": "../x"})
    assert result.is_error
    assert rec.requests == []
    assert "hook_id" in texts(result)[0]


def test_hook_delete_returns_marker_and_notice(tmp_path):
    rec, result = _run(tmp_path, {f"DELETE /common/v1/incoming-hooks/{HOOK}": api_ok(None)}, "hook_delete",
                       {"hook_id": HOOK})
    assert not result.is_error
    assert rec.calls() == [f"DELETE /common/v1/incoming-hooks/{HOOK}"]
    body, notice = texts(result)
    assert json.loads(body) == {"deleted": True, "hook_id": HOOK}
    assert notice.startswith("[dooray-mcp] hook_delete: the API reports success even for an id that never existed")


def test_hook_descriptions_carry_known_limit():
    from dooray_mcp.registry import REGISTRY

    for name in ("hook_create", "hook_get", "hook_delete"):
        assert "HTTP 500" in REGISTRY[name].description


def test_contact_list_sends_page_and_size(tmp_path):
    contacts = [{"id": CONTACT, "name": "Test Contact", "emails": []}]
    rec, result = _run(tmp_path, {"GET /contacts/v1/contacts": api_ok(contacts)}, "contact_list", {"size": 5})
    assert not result.is_error
    assert dict(rec.requests[0].url.params) == {"page": "0", "size": "5"}
    assert json.loads(texts(result)[0]) == contacts


def test_contact_list_wraps_total_count(tmp_path):
    contacts = [{"id": CONTACT, "name": "Test Contact"}]
    rec, result = _run(tmp_path, {"GET /contacts/v1/contacts": api_ok(contacts, total_count=1)}, "contact_list", {})
    assert json.loads(texts(result)[0]) == {"totalCount": 1, "items": contacts}


def test_contact_list_non_list_result_is_error(tmp_path):
    rec, result = _run(tmp_path, {"GET /contacts/v1/contacts": api_ok({"id": CONTACT})}, "contact_list", {})
    assert result.is_error
    assert "expected a list" in texts(result)[0]


def test_contact_get_reads_contact(tmp_path):
    contact = {"id": CONTACT, "name": "Test Contact", "phones": []}
    rec, result = _run(tmp_path, {f"GET /contacts/v1/contacts/{CONTACT}": api_ok(contact)}, "contact_get",
                       {"contact_id": CONTACT})
    assert not result.is_error
    assert rec.calls() == [f"GET /contacts/v1/contacts/{CONTACT}"]
    assert json.loads(texts(result)[0]) == contact


def test_contact_get_non_object_result_is_error(tmp_path):
    rec, result = _run(tmp_path, {f"GET /contacts/v1/contacts/{CONTACT}": api_ok([])}, "contact_get",
                       {"contact_id": CONTACT})
    assert result.is_error
    assert "expected an object" in texts(result)[0]


def test_contact_search_posts_all_keyword(tmp_path):
    found = [{"id": CONTACT, "name": "Test Contact", "emailAddress": "test@example.com"}]
    rec, result = _run(tmp_path, {"POST /contacts/v1/contacts/search": api_ok(found)}, "contact_search",
                       {"query": "Test"})
    assert not result.is_error
    assert rec.calls() == ["POST /contacts/v1/contacts/search"]
    assert json.loads(rec.requests[0].content) == {"all": ["Test"]}
    assert rec.requests[0].url.query == b""
    assert json.loads(texts(result)[0]) == found


def test_contact_search_forwards_page_and_size_only_when_given(tmp_path):
    rec, result = _run(tmp_path, {"POST /contacts/v1/contacts/search": api_ok(None)}, "contact_search",
                       {"query": "Test", "page": 2, "size": 10})
    assert not result.is_error
    assert dict(rec.requests[0].url.params) == {"page": "2", "size": "10"}
    assert json.loads(texts(result)[0]) == []


def test_contact_search_blank_query_refused_without_http(tmp_path):
    rec, result = _run(tmp_path, {}, "contact_search", {"query": "  "})
    assert result.is_error
    assert rec.requests == []
    assert texts(result)[0].startswith("contact_search: query is empty.")
