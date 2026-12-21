"""Task attachment tools: list, get (meta/raw), upload, delete with the reference check."""

import json
import stat

import httpx
import pytest
from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, texts

import dooray_mcp.tools.task_files  # noqa: F401 - registers the tools

TID = "9000000000000000001"
TID2 = "9000000000000000002"
PID = "9000000000000000100"
OTHER_PID = "9000000000000000101"
FID = "9000000000000000901"
SCOPED = f"/project/v1/projects/{PID}/posts/{TID}"
OVERVIEW = f"/project/v1/posts/{TID}"
FILES = f"{SCOPED}/files"
FILE = f"{FILES}/{FID}"
LOGS = f"{SCOPED}/logs"


def ok(result=None, **kw):
    return lambda request: api_ok(result, **kw)


def task(body="no refs", tid=TID):
    return {"id": tid, "project": {"id": PID}, "body": {"mimeType": "text/x-markdown", "content": body}}


def comment(cid, content):
    return {"id": cid, "type": "comment", "body": {"mimeType": "text/x-markdown", "content": content}}


def methods(rec, method):
    return [r for r in rec.requests if r.method == method]


# -- task_file_list ------------------------------------------------------------------------


def test_task_file_list_verifies_ownership_then_lists(tmp_path):
    files = [{"id": FID, "name": "a.png", "size": 10}]
    rec = Recorder({f"GET {OVERVIEW}": ok(task()), f"GET {FILES}": ok(files)})
    result = call_tool(make_ctx(rec, tmp_path), "task_file_list", {"task_id": TID, "project_id": PID})
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"GET {OVERVIEW}", f"GET {FILES}"]
    assert json.loads(texts(result)[0]) == files


def test_task_file_list_wrong_project_is_refused(tmp_path):
    rec = Recorder({f"GET {OVERVIEW}": ok(task())})
    result = call_tool(make_ctx(rec, tmp_path), "task_file_list", {"task_id": TID, "project_id": OTHER_PID})
    assert result.is_error and "does not own task" in texts(result)[0]
    assert rec.calls() == [f"GET {OVERVIEW}"]


# -- task_file_get ---------------------------------------------------------------------------


def test_task_file_get_meta(tmp_path):
    rec = Recorder({f"GET {FILE}": ok({"id": FID, "name": "a.txt", "mimeType": "text/plain"})})
    result = call_tool(make_ctx(rec, tmp_path), "task_file_get", {"task_id": TID, "file_id": FID, "project_id": PID})
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"GET {FILE}"] and rec.requests[0].url.params["media"] == "meta"
    assert json.loads(texts(result)[0])["name"] == "a.txt"


@pytest.mark.parametrize("args, needle", [
    ({"file_id": FID, "media": "RAW"}, "media must be 'meta'"),
    ({"file_id": "12a", "media": "RAW"}, "media must be 'meta'"),
    ({"file_id": "12a"}, "not a valid file_id"),
    ({"file_id": "²"}, "not a valid file_id"),
    ({"file_id": str(2**63)}, "not a valid file_id"),
    ({"file_id": FID, "output_file": "/tmp/x"}, "only works with media='raw'"),
])
def test_task_file_get_argument_checks_come_first(tmp_path, args, needle):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_file_get", {"task_id": TID, **args})
    assert result.is_error and needle in texts(result)[0], texts(result)
    assert rec.requests == []


def _download_routes(content: bytes, filename: str | None):
    headers = {"content-type": "application/octet-stream"}
    if filename:
        headers["content-disposition"] = f'attachment; filename="{filename}"'
    location = f"https://file-api.dooray.com/download/{FID}"
    return Recorder({
        f"GET {FILE}": lambda r: httpx.Response(307, headers={"location": location}),
        f"GET /download/{FID}": lambda r: httpx.Response(200, content=content, headers=headers),
    })


def test_task_file_get_raw_binary_is_saved_with_the_name_extension(tmp_path):
    payload = b"\x89PNG\r\n\x1a\n\xff\x00"
    rec = _download_routes(payload, "shot.png")
    result = call_tool(make_ctx(rec, tmp_path, inline_max_chars=0), "task_file_get",
                       {"task_id": TID, "file_id": FID, "project_id": PID, "media": "raw"})
    assert not result.is_error, texts(result)
    second = rec.requests[1]
    assert second.url.host == "file-api.dooray.com" and second.headers["authorization"].startswith("dooray-api ")
    saved = list((tmp_path / "scratch").glob(f"taskfile-{FID}.*.png"))
    assert len(saved) == 1 and saved[0].read_bytes() == payload
    assert stat.S_IMODE(saved[0].stat().st_mode) == 0o600
    assert str(saved[0]) in texts(result)[0]


def test_task_file_get_raw_text_is_inline(tmp_path):
    rec = _download_routes("héllo\n".encode(), "notes.txt")
    result = call_tool(make_ctx(rec, tmp_path), "task_file_get",
                       {"task_id": TID, "file_id": FID, "project_id": PID, "media": "raw"})
    assert texts(result)[0] == "héllo\n"


def test_task_file_get_raw_to_output_file(tmp_path):
    rec = _download_routes(b"abc", None)
    out_dir = tmp_path / "out"
    out_dir.mkdir()
    out = out_dir / "copy.bin"
    ctx = make_ctx(rec, tmp_path, output_roots=(out_dir.resolve(),))
    result = call_tool(ctx, "task_file_get", {"task_id": TID, "file_id": FID, "project_id": PID, "media": "raw",
                                              "output_file": str(out)})
    assert not result.is_error, texts(result)
    assert out.read_bytes() == b"abc" and "3 bytes" in texts(result)[0]


def test_task_file_get_raw_failure_envelope_is_an_error(tmp_path):
    rec = Recorder({f"GET {FILE}": lambda r: api_fail(200, -1, "SERVER_FILE_NOT_FOUND")})
    result = call_tool(make_ctx(rec, tmp_path), "task_file_get",
                       {"task_id": TID, "file_id": FID, "project_id": PID, "media": "raw"})
    assert result.is_error and "SERVER_FILE_NOT_FOUND" in texts(result)[0]


# -- task_file_upload -------------------------------------------------------------------------


def test_task_file_upload_two_steps(tmp_path):
    src = tmp_path / "report.txt"
    src.write_text("data")
    rec = Recorder({
        f"GET {OVERVIEW}": ok(task()),
        f"POST {FILES}": lambda r: httpx.Response(307, headers={"location": "https://file-api.dooray.com/up/1"}),
        "POST /up/1": ok({"id": "9000000000000000902"}),
    })
    result = call_tool(make_ctx(rec, tmp_path), "task_file_upload", {"task_id": TID, "file_path": str(src)})
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"GET {OVERVIEW}", f"POST {FILES}", "POST /up/1"]
    assert b'filename="report.txt"' in rec.requests[2].content
    assert json.loads(texts(result)[0]) == {"id": "9000000000000000902"}
    assert any(str(src.resolve()) in t for t in texts(result)[1:])
    assert any("NEW id" in t for t in texts(result))


def test_task_file_upload_checks_the_path_before_any_request(tmp_path):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_file_upload", {"task_id": TID, "file_path": "relative.txt"})
    assert result.is_error and "absolute" in texts(result)[0] and rec.requests == []


# -- task_file_delete (B12) ------------------------------------------------------------------------


def test_task_file_delete_refuses_while_referenced(tmp_path):
    rec = Recorder({
        f"GET {OVERVIEW}": ok(task(body=f"![](/files/{FID}) and /files/{FID}1")),
        f"GET {LOGS}": ok([comment("9000000000000000951", f"dooray://0/files/{FID}")]),
        f"DELETE {FILE}": ok(None),
    })
    ctx = make_ctx(rec, tmp_path)
    refused = call_tool(ctx, "task_file_delete", {"task_id": TID, "file_id": FID})
    message = texts(refused)[0]
    assert refused.is_error and "body (1)" in message and "comment 9000000000000000951 (1)" in message
    assert methods(rec, "DELETE") == []
    assert dict(methods(rec, "GET")[1].url.params) == {"size": "100", "page": "0"}
    forced = call_tool(ctx, "task_file_delete", {"task_id": TID, "file_id": FID, "force": True})
    assert not forced.is_error, texts(forced)
    assert len(methods(rec, "DELETE")) == 1
    assert any("skipped the reference check" in t for t in texts(forced))
    assert any("Dangling references remain at: body (1)" in t for t in texts(forced))


def test_task_file_delete_digit_boundary_is_not_a_reference(tmp_path):
    rec = Recorder({
        f"GET {SCOPED}": ok(task(body=f"/files/{FID}9")),
        f"GET {LOGS}": ok([]),
        f"DELETE {FILE}": ok(None),
    })
    result = call_tool(make_ctx(rec, tmp_path), "task_file_delete", {"task_id": TID, "file_id": FID,
                                                                    "project_id": PID})
    assert not result.is_error, texts(result)
    assert rec.calls() == [f"GET {SCOPED}", f"GET {LOGS}", f"DELETE {FILE}"]
    assert texts(result)[1:] == []


def test_task_file_delete_comment_scan_failure_fails_open_with_a_notice(tmp_path):
    rec = Recorder({
        f"GET {OVERVIEW}": ok(task()),
        f"GET {LOGS}": lambda r: api_fail(500, -1, "down"),
        f"DELETE {FILE}": ok(None),
    })
    result = call_tool(make_ctx(rec, tmp_path), "task_file_delete", {"task_id": TID, "file_id": FID})
    assert not result.is_error, texts(result)
    assert any("references were NOT verified" in t for t in texts(result))


def test_task_file_delete_wrong_project_is_refused_even_with_force(tmp_path):
    rec = Recorder({f"GET /project/v1/projects/{OTHER_PID}/posts/{TID}": ok(task(tid=TID2))})
    result = call_tool(make_ctx(rec, tmp_path), "task_file_delete",
                       {"task_id": TID, "file_id": FID, "project_id": OTHER_PID, "force": True})
    assert result.is_error and "does not own task" in texts(result)[0]
    assert methods(rec, "DELETE") == []


def test_task_file_delete_bad_file_id(tmp_path):
    rec = Recorder()
    result = call_tool(make_ctx(rec, tmp_path), "task_file_delete", {"task_id": TID, "file_id": "abc"})
    assert result.is_error and "task_file_delete: 'abc' is not a valid file_id" in texts(result)[0]
    assert rec.requests == []
