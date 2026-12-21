"""B21 response gateway, B20 manual redirects and two-step uploads, B19-2 path checks, B15 at the HTTP layer."""

import asyncio

import httpx
import pytest
from conftest import Recorder, api_fail, api_ok, make_ctx

from dooray_mcp.errors import DoorayApiError, GuardRefusal, ToolError
from dooray_mcp.http import filename_from_disposition

FILE_API = "https://file-api.dooray.com/download/9000000000000000002"


def run(coro):
    return asyncio.run(coro)


def test_get_returns_result_with_auth_header_and_drops_none_params(tmp_path):
    rec = Recorder({"GET /project/v1/projects": api_ok([{"id": "9000000000000000100"}])})
    ctx = make_ctx(rec, tmp_path)
    result = run(ctx.http.get("/project/v1/projects", params={"page": 0, "size": 1, "type": None}))
    assert result == [{"id": "9000000000000000100"}]
    req = rec.requests[0]
    assert req.headers["authorization"] == "dooray-api test-token"
    assert dict(req.url.params) == {"page": "0", "size": "1"}


def test_non_2xx_becomes_api_error(tmp_path):
    rec = Recorder({"GET /project/v1/posts/9000000000000000001": api_fail(404, -100003, "Not found")})
    ctx = make_ctx(rec, tmp_path)
    with pytest.raises(DoorayApiError) as info:
        run(ctx.http.get("/project/v1/posts/9000000000000000001", params={"x": "1"}))
    err = info.value
    assert (err.status, err.code, err.api_message, err.method) == (404, -100003, "Not found", "GET")
    assert err.path == "/project/v1/posts/9000000000000000001"
    assert str(err).startswith("Dooray API returned HTTP 404 for GET /project/v1/posts/9000000000000000001: Not found")
    assert "(resultCode -100003)" in str(err)
    assert err.body_text and "Not found" in err.body_text


def test_soft_failure_becomes_api_error_with_result(tmp_path):
    path = "/project/v1/projects/9000000000000000100/posts/9000000000000000001/logs/9000000000000000901"
    rec = Recorder({f"DELETE {path}": api_fail(200, -100204, "comment not found", result={"id": "9"})})
    ctx = make_ctx(rec, tmp_path)
    with pytest.raises(DoorayApiError) as info:
        run(ctx.http.delete(path))
    err = info.value
    assert err.status == 200 and err.code == -100204 and err.soft
    assert "reported failure" in str(err) and not str(err).startswith("Dooray API returned HTTP")
    assert err.result == {"id": "9"}


@pytest.mark.parametrize("value", [None, 0, False])
def test_falsy_is_successful_counts_as_failure(tmp_path, value):
    body = {"header": {"isSuccessful": value, "resultCode": 1, "resultMessage": "m"}, "result": None}
    ctx = make_ctx(lambda r: httpx.Response(200, json=body), tmp_path)
    with pytest.raises(DoorayApiError):
        run(ctx.http.get("/common/v1/members/me"))


def test_fail_open_without_header_key_or_json(tmp_path):
    ctx = make_ctx(lambda r: httpx.Response(200, json={"header": {}, "result": 5}), tmp_path)
    assert run(ctx.http.get("/x")) == 5
    ctx = make_ctx(lambda r: httpx.Response(200, content=b"\x89PNG\x00"), tmp_path)
    assert run(ctx.http.get("/x")) is None


def test_wiki_non_2xx_message_is_form_decoded_only_on_wiki_paths(tmp_path):
    ctx = make_ctx(lambda r: api_fail(404, -1, "Non-existent+Wiki."), tmp_path)
    with pytest.raises(DoorayApiError) as wiki:
        run(ctx.http.get("/wiki/v1/pages/9000000000000000411"))
    assert wiki.value.api_message == "Non-existent Wiki."
    with pytest.raises(DoorayApiError) as project:
        run(ctx.http.get("/project/v1/posts/9000000000000000001"))
    assert project.value.api_message == "Non-existent+Wiki."


def test_wiki_soft_failure_message_is_not_decoded(tmp_path):
    ctx = make_ctx(lambda r: api_fail(200, -1, "a+b"), tmp_path)
    with pytest.raises(DoorayApiError) as info:
        run(ctx.http.get("/wiki/v1/pages/9000000000000000411"))
    assert info.value.api_message == "a+b"


def test_non_json_form_encoded_error_body(tmp_path):
    def handler(request):
        headers = {"content-type": "application/x-www-form-urlencoded"}
        return httpx.Response(500, content=b"bad+thing%21", headers=headers)

    ctx = make_ctx(handler, tmp_path)
    with pytest.raises(DoorayApiError) as info:
        run(ctx.http.get("/calendar/v1/calendars"))
    assert info.value.api_message == "bad thing!"


def test_get_page_reports_total_count(tmp_path):
    answers = iter([api_ok([1, 2], total_count=7), httpx.Response(200, json={"header": {"isSuccessful": True},
                    "result": [], "totalCount": "3"}), api_ok([1]),
                    httpx.Response(200, json={"header": {"isSuccessful": True}, "result": [], "totalCount": "x"})])
    ctx = make_ctx(lambda r: next(answers), tmp_path)
    assert run(ctx.http.get_page("/a")) == ([1, 2], 7)
    assert run(ctx.http.get_page("/a")) == ([], 3)
    assert run(ctx.http.get_page("/a")) == ([1], None)
    assert run(ctx.http.get_page("/a")) == ([], None)


def test_secret_in_json_body_is_never_sent(tmp_path):
    rec = Recorder()
    token = "0123456789" + "abcdef" + "0123"
    ctx = make_ctx(rec, tmp_path, token=token)
    with pytest.raises(GuardRefusal, match="own Dooray API token"):
        run(ctx.http.post("/wiki/v1/wikis/1/pages/2/comments", json={"body": {"content": f"leak {token}"}}))
    assert rec.requests == []


@pytest.mark.parametrize("path", ["/project/v1/posts/1/../2", "/project/v1/posts/1%2f2", "relative/path",
                                  "/project/v1/posts/1?x=1"])
def test_bad_request_paths_are_never_sent(tmp_path, path):
    rec = Recorder()
    ctx = make_ctx(rec, tmp_path)
    with pytest.raises(ToolError):
        run(ctx.http.get(path))
    assert rec.requests == []


# -- downloads -----------------------------------------------------------------


def _download_routes(location: str, final: httpx.Response):
    def handler(request):
        if request.url.host == "api.dooray.com":
            return httpx.Response(307, headers={"location": location})
        return final

    return handler


def test_download_follows_redirect_keeping_authorization(tmp_path):
    seen = []
    final = httpx.Response(
        200,
        content=b"\x00\x01binary",
        headers={"content-disposition": "attachment; filename*=UTF-8''%EB%B3%B4%EA%B3%A0.pdf",
                 "content-type": "application/pdf"},
    )

    def handler(request):
        seen.append(request)
        return _download_routes(FILE_API, final)(request)

    ctx = make_ctx(handler, tmp_path)
    dl = run(ctx.http.download("/drive/v1/drives/9000000000000000601/files/9000000000000000902",
                               params={"media": "raw"}))
    assert dl.content == b"\x00\x01binary" and dl.filename == "보고.pdf" and dl.content_type == "application/pdf"
    assert [str(r.url) for r in seen] == [
        "https://api.dooray.com/drive/v1/drives/9000000000000000601/files/9000000000000000902?media=raw",
        FILE_API,
    ]
    assert seen[1].headers["authorization"] == "dooray-api test-token"


@pytest.mark.parametrize(
    "location, match",
    [("http://file-api.dooray.com/x", "not https"), ("https://file-api.dooray.com.attacker.example/x", "host"),
     ("https://file-api.dooray.com/%2e%2e%2fadmin", "suspicious")],
)
def test_download_refuses_bad_redirects(tmp_path, location, match):
    rec = Recorder()
    ctx = make_ctx(lambda r: (rec(r), _download_routes(location, httpx.Response(200))(r))[1], tmp_path)
    with pytest.raises(GuardRefusal, match=match):
        run(ctx.http.download("/drive/v1/drives/1/files/2", params={"media": "raw"}))
    assert len(rec.requests) == 1


def test_another_cloud_sends_to_its_api_host_and_follows_its_own_file_server(tmp_path):
    seen = []
    gov_file = "https://file-api.gov-dooray.com/download/9000000000000000002"

    def handler(request):
        seen.append(str(request.url))
        if request.url.host == "api.gov-dooray.com":
            return httpx.Response(307, headers={"location": gov_file})
        return httpx.Response(200, content=b"x", headers={"content-disposition": "attachment; filename=a.txt"})

    ctx = make_ctx(handler, tmp_path, api_base="https://api.gov-dooray.com")
    assert run(ctx.http.download("/drive/v1/drives/1/files/2", params={"media": "raw"})).content == b"x"
    assert seen == ["https://api.gov-dooray.com/drive/v1/drives/1/files/2?media=raw", gov_file]
    seen.clear()
    ctx = make_ctx(lambda r: (seen.append(str(r.url)), httpx.Response(307, headers={"location": FILE_API}))[1],
                   tmp_path, api_base="https://api.gov-dooray.com")
    with pytest.raises(GuardRefusal, match="file-api.dooray.com"):
        run(ctx.http.download("/drive/v1/drives/1/files/2", params={"media": "raw"}))
    assert len(seen) == 1


def test_download_redirect_without_location(tmp_path):
    ctx = make_ctx(lambda r: httpx.Response(302), tmp_path)
    with pytest.raises(ToolError, match="no Location"):
        run(ctx.http.download("/drive/v1/drives/1/files/2", params={"media": "raw"}))


def test_download_failure_envelope_without_disposition(tmp_path):
    ctx = make_ctx(_download_routes(FILE_API, api_fail(200, -15700100, "no access")), tmp_path)
    with pytest.raises(DoorayApiError) as info:
        run(ctx.http.download("/drive/v1/drives/1/files/2", params={"media": "raw"}))
    assert info.value.code == -15700100


def test_download_file_that_looks_like_failure_json_is_kept(tmp_path):
    body = b'{"header":{"isSuccessful":false}}'
    final = httpx.Response(200, content=body, headers={"content-disposition": 'attachment; filename="f.json"'})
    ctx = make_ctx(_download_routes(FILE_API, final), tmp_path)
    dl = run(ctx.http.download("/drive/v1/drives/1/files/2", params={"media": "raw"}))
    assert dl.content == body and dl.filename == "f.json"


def test_download_non_2xx(tmp_path):
    ctx = make_ctx(_download_routes(FILE_API, httpx.Response(500, text="storage")), tmp_path)
    with pytest.raises(DoorayApiError, match="HTTP 500"):
        run(ctx.http.download("/drive/v1/drives/1/files/2", params={"media": "raw"}))


@pytest.mark.parametrize(
    "header, name",
    [
        ('attachment; filename="plain.txt"', "plain.txt"),
        ("attachment; filename==?UTF-8?B?7ZWc6riA?=.txt", None),
        ('attachment; filename="=?UTF-8?B?7ZWc6riALnR4dA==?="', "한글.txt"),
        ('attachment; filename="../../etc/passwd"', "passwd"),
        (None, None),
    ],
)
def test_filename_from_disposition(header, name):
    got = filename_from_disposition(header)
    if name is None and header is not None:
        assert got is None or "/" not in got
    else:
        assert got == name


# -- uploads -------------------------------------------------------------------


def _upload_handler(seen, second: httpx.Response, first_status: int = 307):
    def handler(request):
        seen.append(request)
        if request.url.host == "api.dooray.com":
            if first_status in (301, 302, 303, 307, 308):
                return httpx.Response(first_status, headers={"location": "https://file-api.dooray.com/up/1"})
            return api_ok({"id": "x"}) if first_status == 200 else httpx.Response(first_status)
        return second

    return handler


def test_upload_two_steps_with_multipart_and_form_fields(tmp_path):
    src = tmp_path / "a.png"
    src.write_bytes(b"PNGDATA")
    seen = []
    ctx = make_ctx(_upload_handler(seen, api_ok({"id": "9000000000000000911"})), tmp_path)
    result = run(ctx.http.upload("/wiki/v1/wikis/1/pages/2/files", src, data={"type": "general"}))
    assert result == {"id": "9000000000000000911"}
    first, second = seen
    assert first.method == "POST" and first.content == b""
    assert str(second.url) == "https://file-api.dooray.com/up/1"
    assert second.headers["authorization"] == "dooray-api test-token"
    body = second.read()
    assert b'name="file"; filename="a.png"' in body and b"PNGDATA" in body
    assert b'name="type"' in body and b"general" in body


def test_upload_in_memory_bytes_with_query(tmp_path):
    seen = []
    ctx = make_ctx(_upload_handler(seen, api_ok({"id": "9"})), tmp_path)
    run(ctx.http.upload("/drive/v1/drives/1/files", b"hello", filename="n.txt", params={"parentId": "5"}))
    assert dict(seen[0].url.params) == {"parentId": "5"}
    assert b'filename="n.txt"' in seen[1].read()


def test_upload_second_step_soft_failure(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("x")
    ctx = make_ctx(_upload_handler([], api_fail(200, 404, "no such post")), tmp_path)
    with pytest.raises(DoorayApiError, match="reported failure"):
        run(ctx.http.upload("/project/v1/projects/1/posts/2/files", src))


def test_upload_second_step_non_2xx_keeps_body(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("x")
    ctx = make_ctx(_upload_handler([], httpx.Response(500, text="storage error")), tmp_path)
    with pytest.raises(DoorayApiError, match="storage error"):
        run(ctx.http.upload("/project/v1/projects/1/posts/2/files", src))


def test_upload_without_redirect_sends_no_file(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("x")
    seen = []
    ctx = make_ctx(_upload_handler(seen, api_ok(), first_status=200), tmp_path)
    with pytest.raises(DoorayApiError, match="did not redirect"):
        run(ctx.http.upload("/drive/v1/drives/1/files", src, params={"parentId": "5"}))
    assert len(seen) == 1


def test_upload_redirect_to_untrusted_host(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("x")
    seen = []

    def handler(request):
        seen.append(request)
        return httpx.Response(307, headers={"location": "https://evil.example/up"})

    ctx = make_ctx(handler, tmp_path)
    with pytest.raises(GuardRefusal, match="host"):
        run(ctx.http.upload("/drive/v1/drives/1/files", src))
    assert len(seen) == 1
