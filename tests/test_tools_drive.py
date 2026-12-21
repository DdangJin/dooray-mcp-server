"""Drive tools: wire shapes, drive id resolution (B29/D4), uploads (B20), downloads (B16/D5), replace (B30)."""

import json
import os
import re
import stat

import httpx
from conftest import Recorder, api_fail, api_ok, call_tool, make_ctx, pem_block, texts

import dooray_mcp.tools.drive  # noqa: F401 - registers the drive tools

D = "9000000000000000601"
OTHER_D = "9000000000000000699"
F = "9000000000000000902"
NEW_F = "9000000000000000960"
PARENT = "9000000000000000701"
TRASH = "9000000000000000799"
L = "9000000000000000950"
FILE_API = "https://file-api.dooray.com/dl/abc"
BIN = bytes([0xFF, 0xFE, 0x00, 0x80, 0x81])


def body(request: httpx.Request):
    return json.loads(request.content)


def meta_route(drive_id: str = D, file_id: str = F) -> dict:
    return {"GET /drive/v1/files/" + file_id: api_ok({"id": file_id, "driveId": drive_id})}


def fmeta(parent_path: str = "root", name: str = "report.txt", parent_id: str = PARENT, file_id: str = F) -> dict:
    return {
        "id": file_id,
        "name": name,
        "type": "file",
        "driveId": D,
        "parentFile": {"id": parent_id, "path": parent_path},
    }


def run(tmp_path, routes: dict, name: str, args: dict, **settings):
    rec = Recorder(routes)
    ctx = make_ctx(rec, tmp_path, **settings)
    return rec, ctx, call_tool(ctx, name, args)


def ok_text(result) -> str:
    assert not result.is_error, texts(result)
    return texts(result)[0]


def data_of(result):
    return json.loads(ok_text(result))


def err(result) -> str:
    assert result.is_error, texts(result)
    return texts(result)[0]


# -- drive_list / drive_get -------------------------------------------------------------


def test_drive_list_merges_three_reads_dedupes_and_sends_no_project_or_paging(tmp_path):
    personal = {"id": "9000000000000000501", "name": None, "type": "private"}
    priv = {"id": "9000000000000000502", "type": "project", "project": {"id": "9000000000000000100"}}
    pub = {"id": "9000000000000000503", "type": "project", "project": {"id": "9000000000000000101"}}

    def answer(request):
        q = dict(request.url.params)
        if q.get("scope") == "public":
            return api_ok([pub, priv])
        if q.get("type") == "project":
            return api_ok([priv])
        return api_ok([personal])

    rec, _, result = run(tmp_path, {"GET /drive/v1/drives": answer}, "drive_list", {"state": "active"})
    assert data_of(result) == [personal, priv, pub]
    queries = [dict(r.url.params) for r in rec.requests]
    assert queries == [
        {"state": "active"},
        {"type": "project", "state": "active"},
        {"type": "project", "scope": "public", "state": "active"},
    ]
    assert all("projectId" not in q and "page" not in q and "size" not in q for q in queries)


def test_drive_list_with_type_is_a_single_call_and_project_filter_notice(tmp_path):
    rec, _, result = run(
        tmp_path,
        {"GET /drive/v1/drives": api_ok([{"id": "9000000000000000502", "project": {"id": "9000000000000000100"}}])},
        "drive_list",
        {"type": "project", "scope": "private", "project_id": "9000000000000000999"},
    )
    assert data_of(result) == []
    assert len(rec.requests) == 1 and dict(rec.requests[0].url.params) == {"type": "project", "scope": "private"}
    notice = texts(result)[1]
    assert "type=project, scope=private" in notice and "9000000000000000999" in notice


def test_drive_list_project_filter_without_type_keeps_only_that_project(tmp_path):
    keep = {"id": "9000000000000000502", "project": {"id": "9000000000000000100"}}
    rec, _, result = run(
        tmp_path,
        {"GET /drive/v1/drives": api_ok([{"id": "9000000000000000501", "name": None}, keep])},
        "drive_list",
        {"project_id": "9000000000000000100"},
    )
    assert data_of(result) == [keep]
    assert len(rec.requests) == 3
    nothing = make_ctx(Recorder({"GET /drive/v1/drives": api_ok([])}), tmp_path)
    empty = call_tool(nothing, "drive_list", {"project_id": "1"})
    assert "among the drives you can access" in texts(empty)[1]


def test_drive_list_rejects_public_type(tmp_path):
    rec, _, result = run(tmp_path, {}, "drive_list", {"type": "public"})
    assert result.is_error and rec.requests == []


def test_drive_get(tmp_path):
    members = {"id": D, "members": [{"organizationMemberId": "9000000000000000301", "role": "owner"}]}
    rec, _, result = run(tmp_path, {f"GET /drive/v1/drives/{D}": api_ok(members)}, "drive_get", {"drive_id": D})
    assert data_of(result) == members
    assert rec.calls() == [f"GET /drive/v1/drives/{D}"] and not rec.requests[0].url.params


# -- drive_file_list --------------------------------------------------------------------


def test_drive_file_list_wire_keys_and_defaults(tmp_path):
    rec, _, result = run(
        tmp_path,
        {f"GET /drive/v1/drives/{D}/files": api_ok([{"id": F}], total_count=1)},
        "drive_file_list",
        {"drive_id": D, "parent_id": PARENT, "type": "folder", "sub_types": "trash"},
    )
    assert data_of(result) == {"totalCount": 1, "items": [{"id": F}]}
    assert dict(rec.requests[0].url.params) == {
        "page": "0",
        "size": "20",
        "type": "folder",
        "subTypes": "trash",
        "parentId": PARENT,
    }


def test_drive_file_list_minimal_query(tmp_path):
    rec, _, result = run(tmp_path, {f"GET /drive/v1/drives/{D}/files": api_ok([])}, "drive_file_list", {"drive_id": D})
    assert data_of(result) == []
    assert dict(rec.requests[0].url.params) == {"page": "0", "size": "20"}


# -- drive_file_get ---------------------------------------------------------------------


def test_file_get_meta_derives_drive_and_reads_scoped_meta(tmp_path):
    routes = {**meta_route(), f"GET /drive/v1/drives/{D}/files/{F}": api_ok(fmeta())}
    rec, _, result = run(tmp_path, routes, "drive_file_get", {"file_id": F})
    assert data_of(result)["parentFile"]["id"] == PARENT
    assert rec.calls() == [f"GET /drive/v1/files/{F}", f"GET /drive/v1/drives/{D}/files/{F}"]
    assert [dict(r.url.params) for r in rec.requests] == [{"media": "meta"}, {"media": "meta"}]


def test_file_get_bad_media_and_meta_with_output_file_make_no_request(tmp_path):
    rec, _, result = run(tmp_path, {}, "drive_file_get", {"file_id": F, "media": "RAW"})
    assert "media must be 'meta'" in err(result) and "No request was made" in err(result) and rec.requests == []
    out = str(tmp_path / "scratch" / "x.bin")
    rec, _, result = run(tmp_path, {}, "drive_file_get", {"file_id": F, "output_file": out})
    assert "output_file applies only to media='raw'" in err(result) and rec.requests == []


def raw_routes(content: bytes, *, disposition: str | None = 'attachment; filename="photo.png"', file_id: str = F):
    headers = {"content-disposition": disposition} if disposition else {}
    return {
        **meta_route(file_id=file_id),
        f"GET /drive/v1/drives/{D}/files/{file_id}": httpx.Response(307, headers={"Location": FILE_API}),
        "GET /dl/abc": httpx.Response(200, content=content, headers={"content-type": "image/png", **headers}),
    }


def test_raw_download_follows_307_to_file_api_keeps_authorization_and_saves_0600(tmp_path):
    file_id = "9000000000000000002"
    rec = Recorder(raw_routes(BIN, file_id=file_id))
    ctx = make_ctx(rec, tmp_path)
    result = call_tool(ctx, "drive_file_get", {"file_id": file_id, "media": "raw"})
    text = ok_text(result)
    assert rec.calls() == [
        f"GET /drive/v1/files/{file_id}",
        f"GET /drive/v1/drives/{D}/files/{file_id}",
        "GET /dl/abc",
    ]
    assert rec.requests[1].url.params["media"] == "raw"
    followed = rec.requests[2]
    assert followed.url.host == "file-api.dooray.com"
    assert followed.headers["authorization"] == "dooray-api " + ctx.settings.token
    path = text.splitlines()[0].removeprefix("Drive file saved to: ")
    assert os.path.dirname(os.path.realpath(path)) == os.path.realpath(ctx.settings.scratch_dir)
    assert os.path.basename(path).startswith(f"drivefile-{file_id}.") and path.endswith(".png")
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
    with open(path, "rb") as fh:
        assert fh.read() == BIN
    assert f"Bytes: {len(BIN)} | Content-Type: image/png" in text
    assert "byte-identical" in text


def test_raw_download_of_the_same_file_twice_uses_new_paths(tmp_path):
    rec = Recorder(raw_routes(BIN))
    ctx = make_ctx(rec, tmp_path)
    first = texts(call_tool(ctx, "drive_file_get", {"file_id": F, "media": "raw"}))[0].splitlines()[0]
    second = texts(call_tool(ctx, "drive_file_get", {"file_id": F, "media": "raw"}))[0].splitlines()[0]
    assert first != second


def test_raw_utf8_content_comes_back_inline(tmp_path):
    _, _, result = run(
        tmp_path, raw_routes("héllo\n".encode(), disposition='attachment; filename="a.txt"'), "drive_file_get",
        {"file_id": F, "drive_id": D, "media": "raw"},
    )
    assert ok_text(result) == "héllo\n"


def test_raw_failure_envelope_without_content_disposition_is_an_error_but_with_it_a_file(tmp_path):
    envelope = json.dumps({"header": {"isSuccessful": False, "resultCode": -15100201, "resultMessage": "none"}})
    rec, _, result = run(
        tmp_path, raw_routes(envelope.encode(), disposition=None), "drive_file_get",
        {"file_id": F, "drive_id": D, "media": "raw"},
    )
    assert "reported failure" in err(result) and "-15100201" in err(result)
    assert not os.path.exists(tmp_path / "scratch") or not list((tmp_path / "scratch").iterdir())
    _, _, result = run(
        tmp_path, raw_routes(envelope.encode()), "drive_file_get", {"file_id": F, "drive_id": D, "media": "raw"}
    )
    assert ok_text(result) == envelope


def test_raw_download_with_output_file_writes_exact_bytes_and_refuses_existing_before_download(tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    target = scratch / "out.bin"
    rec, _, result = run(
        tmp_path, raw_routes(BIN), "drive_file_get",
        {"file_id": F, "drive_id": D, "media": "raw", "output_file": str(target)},
    )
    assert f"Drive file saved to: {target}" in ok_text(result)
    assert target.read_bytes() == BIN and stat.S_IMODE(os.stat(target).st_mode) == 0o600
    rec, _, result = run(
        tmp_path, raw_routes(BIN), "drive_file_get",
        {"file_id": F, "drive_id": D, "media": "raw", "output_file": str(target)},
    )
    assert "Refusing to overwrite" in err(result) and rec.requests == []
    rec, _, result = run(
        tmp_path, raw_routes(BIN), "drive_file_get",
        {"file_id": F, "drive_id": D, "media": "raw", "output_file": "/etc/dooray-out.bin"},
    )
    assert "outside the allowed roots" in err(result) and rec.requests == []


# -- B29 / D4 drive id resolution -------------------------------------------------------


def test_given_drive_id_is_compared_with_file_metadata_and_a_mismatch_stops_the_write(tmp_path):
    rec, _, result = run(
        tmp_path, meta_route(), "drive_file_rename", {"file_id": F, "name": "b.txt", "drive_id": OTHER_D}
    )
    assert f"drive '{D}'" in err(result) and "does not hold file" in err(result)
    assert rec.calls() == [f"GET /drive/v1/files/{F}"]


def test_failed_meta_lookup_with_given_drive_id_proceeds_with_a_notice(tmp_path):
    routes = {
        f"GET /drive/v1/files/{F}": api_fail(500, message="root folder"),
        f"PUT /drive/v1/drives/{D}/files/{F}": api_ok(None),
    }
    rec, _, result = run(tmp_path, routes, "drive_file_rename", {"file_id": F, "name": "b", "drive_id": D})
    assert data_of(result) == {"done": True}
    assert "could not be verified against the file metadata (HTTP 500); proceeding with the given drive_id." in texts(
        result
    )[1]


def test_failed_meta_lookup_without_drive_id_propagates_and_missing_driveid_is_refused(tmp_path):
    rec, _, result = run(
        tmp_path, {f"GET /drive/v1/files/{F}": api_fail(500, message="boom")}, "drive_file_move",
        {"file_id": F, "destination_folder_id": PARENT},
    )
    assert "HTTP 500" in err(result) and len(rec.requests) == 1
    _, _, result = run(
        tmp_path, {f"GET /drive/v1/files/{F}": api_ok({"id": F})}, "drive_file_move",
        {"file_id": F, "destination_folder_id": PARENT},
    )
    assert "no driveId" in err(result)


# -- upload -----------------------------------------------------------------------------


def upload_routes(result=None, second=None):
    return {
        f"POST /drive/v1/drives/{D}/files": httpx.Response(307, headers={"Location": FILE_API + "/up"}),
        "POST /dl/abc/up": second or api_ok(result if result is not None else {"id": NEW_F, "name": "a.txt"}),
    }


def test_upload_local_file_two_steps_multipart_and_source_notice(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("file body")
    rec, _, result = run(
        tmp_path, upload_routes(), "drive_file_upload", {"drive_id": D, "parent_id": PARENT, "file_path": str(src)}
    )
    assert data_of(result)["id"] == NEW_F
    first, second = rec.requests
    assert first.method == "POST" and dict(first.url.params) == {"parentId": PARENT} and first.content == b""
    assert second.url.host == "file-api.dooray.com"
    assert b'name="file"; filename="a.txt"' in second.content and b"file body" in second.content
    assert texts(result)[1] == f"[dooray-mcp] read local file for this write: {src.resolve()}"


def test_upload_inline_content_uses_file_name(tmp_path):
    rec, _, result = run(
        tmp_path, upload_routes(), "drive_file_upload",
        {"drive_id": D, "parent_id": PARENT, "content": "hello", "file_name": "n.md"},
    )
    assert data_of(result)["id"] == NEW_F and len(texts(result)) == 1
    assert b'filename="n.md"' in rec.requests[1].content and b"hello" in rec.requests[1].content
    _, _, empty = run(
        tmp_path, upload_routes(), "drive_file_upload",
        {"drive_id": D, "parent_id": PARENT, "content": "", "file_name": "empty.txt"},
    )
    assert not empty.is_error


def test_upload_argument_combinations_are_refused_without_requests(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("x")
    base = {"drive_id": D, "parent_id": PARENT}
    cases = {
        "exactly one": [
            {"file_path": str(src), "content": "x", "file_name": "n"},
            {},
            {"file_path": str(src), "file_name": "n"},
        ],
        "file_name is required when uploading content": [{"content": "x"}],
        "content is required when file_name is given": [{"file_name": "n"}],
    }
    for needle, variants in cases.items():
        for extra in variants:
            rec, _, result = run(tmp_path, {}, "drive_file_upload", {**base, **extra})
            assert needle in err(result) and rec.requests == []


def test_upload_second_step_failure_names_the_local_file(tmp_path):
    src = tmp_path / "a.txt"
    src.write_text("x")
    second = api_fail(200, code=-1, message="bad folder")
    _, _, result = run(
        tmp_path, upload_routes(second=second), "drive_file_upload",
        {"drive_id": D, "parent_id": PARENT, "file_path": str(src)},
    )
    assert f"The local file {src.resolve()} had already been read and sent" in err(result)


def test_upload_first_step_without_redirect_is_an_error_and_duplicate_is_409(tmp_path):
    routes = {f"POST /drive/v1/drives/{D}/files": api_ok({"id": NEW_F})}
    rec, _, result = run(
        tmp_path, routes, "drive_file_upload", {"drive_id": D, "parent_id": PARENT, "content": "x", "file_name": "n"}
    )
    assert "did not redirect" in err(result) and len(rec.requests) == 1
    duplicate = httpx.Response(409, json={"header": {"resultMessage": "Duplicate request."}})
    routes = {f"POST /drive/v1/drives/{D}/files": duplicate}
    _, _, result = run(
        tmp_path, routes, "drive_file_upload", {"drive_id": D, "parent_id": PARENT, "content": "x", "file_name": "n"}
    )
    assert "409" in err(result) and "Duplicate request." in err(result)


def test_upload_refuses_credentials_before_any_request(tmp_path):
    rec, _, result = run(
        tmp_path, upload_routes(), "drive_file_upload",
        {"drive_id": D, "parent_id": PARENT, "content": pem_block(), "file_name": "k.txt"},
    )
    assert "PEM private-key block" in err(result) and rec.requests == []
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "id_rsa").write_text("x")
    rec, _, result = run(
        tmp_path, upload_routes(), "drive_file_upload",
        {"drive_id": D, "parent_id": PARENT, "file_path": str(ssh / "id_rsa")},
    )
    assert "credential" in err(result) and rec.requests == []


# -- rename / move / folder -------------------------------------------------------------


def test_rename_move_and_folder_create_wire(tmp_path):
    routes = {
        **meta_route(),
        f"PUT /drive/v1/drives/{D}/files/{F}": api_ok(None),
        f"POST /drive/v1/drives/{D}/files/{F}/move": api_ok(None),
        f"POST /drive/v1/drives/{D}/files/{PARENT}/create-folder": api_ok({"id": "9000000000000000710"}),
    }
    rec, _, result = run(tmp_path, routes, "drive_file_rename", {"file_id": F, "name": "b.txt"})
    assert data_of(result) == {"done": True}
    assert rec.calls() == [f"GET /drive/v1/files/{F}", f"PUT /drive/v1/drives/{D}/files/{F}"]
    assert dict(rec.requests[1].url.params) == {"media": "meta"} and body(rec.requests[1]) == {"name": "b.txt"}

    rec, _, result = run(tmp_path, routes, "drive_file_move", {"file_id": F, "destination_folder_id": PARENT})
    assert data_of(result) == {"done": True}
    assert rec.calls()[-1] == f"POST /drive/v1/drives/{D}/files/{F}/move"
    assert body(rec.requests[-1]) == {"destinationFileId": PARENT}

    rec, _, result = run(tmp_path, routes, "drive_folder_create", {"drive_id": D, "parent_id": PARENT, "name": "docs"})
    assert data_of(result) == {"id": "9000000000000000710"}
    assert rec.calls() == [f"POST /drive/v1/drives/{D}/files/{PARENT}/create-folder"]
    assert body(rec.requests[0]) == {"name": "docs"}


# -- delete -----------------------------------------------------------------------------


def delete_routes(parent_path: str, trash_items=None):
    items = [{"id": TRASH, "type": "folder", "subType": "trash"}] if trash_items is None else trash_items
    return {
        **meta_route(),
        f"GET /drive/v1/drives/{D}/files/{F}": api_ok(fmeta(parent_path)),
        f"GET /drive/v1/drives/{D}/files": api_ok(items),
        f"POST /drive/v1/drives/{D}/files/{F}/move": api_ok(None),
        f"DELETE /drive/v1/drives/{D}/files/{F}": api_ok(None),
    }


def test_delete_active_file_defaults_to_trash_without_delete_call(tmp_path):
    rec, _, result = run(tmp_path, delete_routes("root"), "drive_file_delete", {"file_id": F, "drive_id": D})
    assert data_of(result) == {"file_id": F, "result": "moved_to_trash"}
    assert "still recoverable" in texts(result)[1]
    assert not any(c.startswith("DELETE") for c in rec.calls())
    trash_query = next(r for r in rec.requests if r.url.path.endswith("/files") and r.method == "GET")
    assert dict(trash_query.url.params) == {"type": "folder", "subTypes": "trash", "page": "0", "size": "100"}
    move = next(r for r in rec.requests if r.method == "POST")
    assert body(move) == {"destinationFileId": TRASH}


def test_delete_active_file_permanently_moves_then_deletes(tmp_path):
    rec, _, result = run(
        tmp_path, delete_routes("root"), "drive_file_delete", {"file_id": F, "drive_id": D, "permanent": True}
    )
    assert data_of(result) == {"file_id": F, "result": "permanently_deleted"} and len(texts(result)) == 1
    assert rec.calls()[-2:] == [f"POST /drive/v1/drives/{D}/files/{F}/move", f"DELETE /drive/v1/drives/{D}/files/{F}"]


def test_delete_file_already_in_trash(tmp_path):
    rec, _, result = run(tmp_path, delete_routes("trash"), "drive_file_delete", {"file_id": F, "drive_id": D})
    assert data_of(result)["result"] == "already_in_trash" and "already in the trash" in texts(result)[1]
    assert rec.calls()[-1] == f"GET /drive/v1/drives/{D}/files/{F}"
    rec, _, result = run(
        tmp_path, delete_routes("trash"), "drive_file_delete", {"file_id": F, "drive_id": D, "permanent": True}
    )
    assert data_of(result)["result"] == "permanently_deleted"
    assert not any(c.startswith("POST") for c in rec.calls()) and rec.calls()[-1].startswith("DELETE")


def test_delete_without_trash_folder_is_refused_before_any_move(tmp_path):
    rec, _, result = run(
        tmp_path, delete_routes("root", trash_items=[]), "drive_file_delete", {"file_id": F, "drive_id": D}
    )
    assert "exposes no trash folder" in err(result)
    assert not any(r.method in ("POST", "DELETE") for r in rec.requests)


# -- replace ----------------------------------------------------------------------------


def replace_routes(**over):
    routes = {
        **meta_route(),
        f"GET /drive/v1/drives/{D}/files/{F}": api_ok(fmeta()),
        f"POST /drive/v1/drives/{D}/files": httpx.Response(307, headers={"Location": FILE_API + "/up"}),
        "POST /dl/abc/up": api_ok({"id": NEW_F, "name": "report.txt.replacing-000902"}),
        f"GET /drive/v1/drives/{D}/files": api_ok([{"id": TRASH, "subType": "trash"}]),
        f"POST /drive/v1/drives/{D}/files/{F}/move": api_ok(None),
        f"PUT /drive/v1/drives/{D}/files/{NEW_F}": api_ok(None),
    }
    routes.update(over)
    return routes


def src_file(tmp_path):
    src = tmp_path / "new.txt"
    src.write_text("new content")
    return src


def test_replace_by_file_id_runs_upload_trash_rename_in_order(tmp_path):
    src = src_file(tmp_path)
    rec, _, result = run(tmp_path, replace_routes(), "drive_file_replace", {"file_id": F, "file_path": str(src)})
    assert data_of(result) == {"file_id": NEW_F, "previous_file_id": F, "name": "report.txt", "parent_id": PARENT}
    assert rec.calls() == [
        f"GET /drive/v1/files/{F}",
        f"GET /drive/v1/drives/{D}/files/{F}",
        f"POST /drive/v1/drives/{D}/files",
        "POST /dl/abc/up",
        f"GET /drive/v1/drives/{D}/files",
        f"POST /drive/v1/drives/{D}/files/{F}/move",
        f"PUT /drive/v1/drives/{D}/files/{NEW_F}",
    ]
    assert dict(rec.requests[2].url.params) == {"parentId": PARENT}
    assert b'filename="report.txt.replacing-000902"' in rec.requests[3].content
    assert body(rec.requests[5]) == {"destinationFileId": TRASH}
    assert body(rec.requests[6]) == {"name": "report.txt"}
    notes = texts(result)[1:]
    assert any(f"({F} -> {NEW_F})" in n and "CHANGED" in n for n in notes)
    assert any("previous file" in n and "trash" in n for n in notes)
    assert f"[dooray-mcp] read local file for this write: {src.resolve()}" in notes


def test_replace_by_name_walks_pages_until_an_empty_page(tmp_path):
    src = src_file(tmp_path)
    pages = {
        "0": [{"id": "9000000000000000801", "type": "file", "name": "other.txt"}],
        "1": [
            {"id": F, "type": "file", "name": "report.txt"},
            {"id": "9000000000000000802", "type": "folder", "name": "report.txt"},
        ],
        "2": [],
    }

    def listing(request):
        if request.url.params.get("parentId") == PARENT:
            return api_ok(pages[request.url.params["page"]])
        return api_ok([{"id": TRASH, "subType": "trash"}])

    rec, _, result = run(
        tmp_path, replace_routes(**{f"GET /drive/v1/drives/{D}/files": listing}), "drive_file_replace",
        {"file_path": str(src), "drive_id": D, "parent_id": PARENT, "name": "report.txt"},
    )
    assert data_of(result)["previous_file_id"] == F
    lookups = [r for r in rec.requests if r.url.params.get("parentId") == PARENT and r.method == "GET"]
    assert [dict(r.url.params)["page"] for r in lookups] == ["0", "1", "2"]
    assert all(dict(r.url.params)["size"] == "100" for r in lookups)
    assert not any(c == f"GET /drive/v1/files/{F}" for c in rec.calls())


def test_replace_by_name_refuses_zero_duplicates_and_endless_folders(tmp_path):
    src = src_file(tmp_path)
    args = {"file_path": str(src), "drive_id": D, "parent_id": PARENT, "name": "report.txt"}
    listing = f"GET /drive/v1/drives/{D}/files"
    rec, _, result = run(tmp_path, replace_routes(**{listing: api_ok([])}), "drive_file_replace", args)
    assert "No file named 'report.txt'" in err(result) and ".replacing-" in err(result)
    assert not any(r.method == "POST" for r in rec.requests)
    dup = [{"id": F, "type": "file", "name": "report.txt"}, {"id": NEW_F, "type": "file", "name": "report.txt"}]
    first_page_only = lambda request: api_ok(dup if request.url.params["page"] == "0" else [])  # noqa: E731
    _, _, result = run(tmp_path, replace_routes(**{listing: first_page_only}), "drive_file_replace", args)
    assert "more than one file named 'report.txt'" in err(result) and F in err(result) and NEW_F in err(result)
    endless = [{"id": F, "type": "file", "name": "x"}]
    rec, _, result = run(tmp_path, replace_routes(**{listing: api_ok(endless)}), "drive_file_replace", args)
    assert "at most 20 pages" in err(result)
    assert len(rec.requests) == 21 and not any(r.method == "POST" for r in rec.requests)


def test_replace_argument_errors_make_no_request(tmp_path):
    src = src_file(tmp_path)
    cases = [
        ({"file_id": F, "parent_id": PARENT}, "file_id OR with parent_id and name"),
        ({"parent_id": PARENT}, "Provide file_id, or both parent_id and name"),
        ({"parent_id": PARENT, "name": "n"}, "drive_id is required"),
        ({}, "Provide file_id, or both parent_id and name"),
    ]
    for extra, needle in cases:
        rec, _, result = run(tmp_path, {}, "drive_file_replace", {"file_path": str(src), **extra})
        assert needle in err(result) and rec.requests == []
    rec, _, result = run(tmp_path, {}, "drive_file_replace", {"file_path": "relative.txt", "file_id": F})
    assert "absolute" in err(result) and rec.requests == []


def test_replace_refuses_a_file_in_the_trash_and_incomplete_metadata(tmp_path):
    src = src_file(tmp_path)
    routes = replace_routes(**{f"GET /drive/v1/drives/{D}/files/{F}": api_ok(fmeta("trash"))})
    rec, _, result = run(tmp_path, routes, "drive_file_replace", {"file_id": F, "file_path": str(src)})
    assert "already in the trash" in err(result) and not any(r.method == "POST" for r in rec.requests)
    routes = replace_routes(**{f"GET /drive/v1/drives/{D}/files/{F}": api_ok({"id": F})})
    _, _, result = run(tmp_path, routes, "drive_file_replace", {"file_id": F, "file_path": str(src)})
    assert "has no name or parent folder" in err(result)


def test_replace_trash_move_failure_reports_nothing_replaced_and_skips_rename(tmp_path):
    src = src_file(tmp_path)
    denied = api_fail(200, code=-15700100, message="No access")
    routes = replace_routes(**{f"POST /drive/v1/drives/{D}/files/{F}/move": denied})
    rec, _, result = run(tmp_path, routes, "drive_file_replace", {"file_id": F, "file_path": str(src)})
    text = err(result)
    assert "Nothing was replaced" in text and NEW_F in text and "report.txt.replacing-000902" in text
    assert f"drive_file_delete(drive_id='{D}', file_id='{NEW_F}', permanent=true)" in text
    assert not any(r.method == "PUT" for r in rec.requests)


def test_replace_rename_failure_reports_half_done_state(tmp_path):
    src = src_file(tmp_path)
    routes = replace_routes(**{f"PUT /drive/v1/drives/{D}/files/{NEW_F}": api_fail(500, message="boom")})
    _, _, result = run(tmp_path, routes, "drive_file_replace", {"file_id": F, "file_path": str(src)})
    text = err(result)
    assert "Half done" in text and f"drive_file_rename(drive_id='{D}', file_id='{NEW_F}', name='report.txt')" in text


def test_replace_upload_without_id_reports_the_leftover_temp_file(tmp_path):
    src = src_file(tmp_path)
    routes = replace_routes(**{"POST /dl/abc/up": api_ok({})})
    rec, _, result = run(tmp_path, routes, "drive_file_replace", {"file_id": F, "file_path": str(src)})
    assert "returned no file id" in err(result) and "original " + F in err(result)
    assert not any(r.method == "PUT" for r in rec.requests)


# -- links ------------------------------------------------------------------------------


def link_routes(**over):
    base = f"/drive/v1/drives/{D}/files/{F}/shared-links"
    routes = {
        **meta_route(),
        f"GET {base}": api_ok([{"id": L, "scope": "member"}]),
        f"GET {base}/{L}": api_ok({"id": L, "sharedLink": "https://example.dooray.com/s/x"}),
        f"POST {base}": api_ok({"id": L}),
        f"PUT {base}/{L}": api_ok(None),
        f"DELETE {base}/{L}": api_ok(None),
    }
    routes.update(over)
    return routes


def test_link_tools_wire_shapes(tmp_path):
    base = f"/drive/v1/drives/{D}/files/{F}/shared-links"
    rec, _, result = run(tmp_path, link_routes(), "drive_link_list", {"file_id": F})
    assert data_of(result) == [{"id": L, "scope": "member"}]
    assert rec.calls() == [f"GET /drive/v1/files/{F}", f"GET {base}"]

    rec, _, result = run(tmp_path, link_routes(), "drive_link_get", {"file_id": F, "link_id": L, "drive_id": D})
    assert data_of(result)["id"] == L and rec.calls()[-1] == f"GET {base}/{L}"

    link = {"expiredAt": "2026-11-09T23:59:59Z", "scope": "member", "extra": 1}
    rec, _, result = run(tmp_path, link_routes(), "drive_link_create", {"file_id": F, "link": link})
    assert data_of(result) == {"id": L} and rec.calls()[-1] == f"POST {base}" and body(rec.requests[-1]) == link

    new_link = {"scope": "memberAndGuest", "expiredAt": "2026-12-01T00:00:00Z"}
    rec, _, result = run(tmp_path, link_routes(), "drive_link_update", {"file_id": F, "link_id": L, "link": new_link})
    assert data_of(result) == {"done": True} and rec.calls()[-1] == f"PUT {base}/{L}"
    assert body(rec.requests[-1]) == new_link

    rec, _, result = run(tmp_path, link_routes(), "drive_link_delete", {"file_id": F, "link_id": L})
    assert data_of(result) == {"done": True} and rec.calls()[-1] == f"DELETE {base}/{L}"


def test_link_tools_refuse_a_wrong_drive_id_before_touching_the_link_endpoint(tmp_path):
    base = f"/drive/v1/drives/{OTHER_D}/files/{F}/shared-links"
    calls = {
        "drive_link_list": {},
        "drive_link_get": {"link_id": L},
        "drive_link_create": {"link": {"expiredAt": "2026-11-09T23:59:59Z"}},
        "drive_link_update": {"link_id": L, "link": {"scope": "member"}},
        "drive_link_delete": {"link_id": L},
    }
    for name, extra in calls.items():
        rec, _, result = run(tmp_path, link_routes(), name, {"file_id": F, "drive_id": OTHER_D, **extra})
        assert f"the file lives in drive '{D}'" in err(result), name
        assert rec.calls() == [f"GET /drive/v1/files/{F}"], (name, base)


def test_link_create_server_refusal_surfaces_as_an_error(tmp_path):
    base = f"/drive/v1/drives/{D}/files/{F}/shared-links"
    refusal = api_fail(500, message="Organization administrators have not allowed link sharing.")
    routes = link_routes(**{f"POST {base}": refusal})
    link = {"expiredAt": "2026-11-09T23:59:59Z"}
    _, _, result = run(tmp_path, routes, "drive_link_create", {"file_id": F, "link": link})
    assert "HTTP 500" in err(result) and "not allowed link sharing" in err(result)


def test_ids_with_path_characters_are_rejected_at_dispatch(tmp_path):
    rec, _, result = run(tmp_path, {}, "drive_file_get", {"file_id": "../x"})
    assert result.is_error and rec.requests == []
    assert re.search(r"file_id", texts(result)[0])


# -- copy -------------------------------------------------------------------------------


def test_file_copy_names_the_destination_drive(tmp_path):
    routes = {f"POST /drive/v1/drives/{D}/files/{F}/copy": api_ok(None)}
    rec, _, result = run(tmp_path, routes, "drive_file_copy",
                         {"drive_id": D, "file_id": F, "destination_folder_id": PARENT})
    assert data_of(result) == {"done": True}
    assert body(rec.requests[-1]) == {"destinationDriveId": D, "destinationFileId": PARENT}
    assert any("drive_file_list" in t for t in texts(result)[1:])


def test_file_copy_into_another_drive_and_with_a_derived_source_drive(tmp_path):
    routes = {**meta_route(), f"POST /drive/v1/drives/{D}/files/{F}/copy": api_ok(None)}
    rec, _, result = run(tmp_path, routes, "drive_file_copy",
                         {"file_id": F, "destination_folder_id": PARENT, "destination_drive_id": OTHER_D})
    data_of(result)
    assert rec.calls() == [f"GET /drive/v1/files/{F}", f"POST /drive/v1/drives/{D}/files/{F}/copy"]
    assert body(rec.requests[-1]) == {"destinationDriveId": OTHER_D, "destinationFileId": PARENT}
