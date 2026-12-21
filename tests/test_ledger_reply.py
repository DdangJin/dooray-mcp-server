"""Ledger expiry and replay records; list_reply (D1); raw requests judged with check_response."""

import asyncio

import pytest
from conftest import api_fail, make_ctx

from dooray_mcp.errors import DoorayApiError
from dooray_mcp.ledger import Ledger, collection_digest, sha256_hex
from dooray_mcp.reply import Reply, list_reply


def test_remember_recall_forget_and_ttl():
    now = [0.0]
    ledger = Ledger(clock=lambda: now[0])
    ledger.remember("task", "1", {"a": 1}, ttl=1800)
    ledger.remember("wiki_owner", "2", "9")
    assert ledger.recall("task", "1") == {"a": 1} and ledger.recall("task", "x") is None
    now[0] = 1799.9
    assert ledger.recall("task", "1") == {"a": 1}
    now[0] = 1800.0
    assert ledger.recall("task", "1") is None
    now[0] = 10**9
    assert ledger.recall("wiki_owner", "2") == "9"
    ledger.forget("wiki_owner", "2")
    assert ledger.recall("wiki_owner", "2") is None


def test_rejections_keep_last_digest_and_expire():
    now = [0.0]
    ledger = Ledger(clock=lambda: now[0])
    ledger.note_rejection("9000000000000000001", "aaa")
    ledger.note_rejection("9000000000000000001", "bbb")
    assert ledger.is_replay("9000000000000000001", "bbb") and not ledger.is_replay("9000000000000000001", "aaa")
    ledger.clear_rejections("9000000000000000001")
    assert not ledger.is_replay("9000000000000000001", "bbb")
    ledger.note_rejection("k", "d")
    now[0] = 1801
    assert not ledger.is_replay("k", "d")


def test_digests():
    assert sha256_hex(None) == sha256_hex("")
    assert sha256_hex("a") == "ca978112ca1bbdcafac231b39a23dc4da786eff8147c4e72b9807785afee48bb"
    assert collection_digest(["2", "1"]) == collection_digest(["1", "2"])
    assert collection_digest([{"b": 1, "a": [2, 1]}]) == collection_digest([{"a": [1, 2], "b": 1}])
    assert collection_digest(["1"]) != collection_digest(["1", "1"])


def test_list_reply_shapes():
    assert list_reply([1], 5) == Reply(data={"totalCount": 5, "items": [1]})
    assert list_reply([1], None, ["n"]) == Reply(data=[1], notices=["n"])
    assert list_reply(None, 0).data == {"totalCount": 0, "items": []}


def test_raw_request_and_check_response(tmp_path):
    ctx = make_ctx(lambda r: api_fail(500, -1, "conflict"), tmp_path)
    response = asyncio.run(ctx.http.request("PUT", "/wiki/v1/wikis/1/pages/2/content", json={"a": 1}, raw=True))
    assert response.status_code == 500
    with pytest.raises(DoorayApiError) as info:
        ctx.http.check_response(response, "PUT", "/wiki/v1/wikis/1/pages/2/content")
    assert info.value.api_message == "conflict" and info.value.status == 500
