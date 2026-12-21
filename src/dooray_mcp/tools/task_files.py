"""Task attachment tools: list, read/download, upload, delete (B7, B12, B14, B16, B20)."""

from __future__ import annotations

import logging
import re
from typing import Any

import httpx
from pydantic import Field

from ..context import Context
from ..errors import DoorayApiError, GuardRefusal, InputError
from ..files import extension_of, source_notice
from ..registry import Args, tool
from ..reply import Reply, list_reply
from ._task_ref import resolve_task, task_id_of
from .tasks import _different_task_error, ok_or, task_path

log = logging.getLogger(__name__)

_INT64_MAX = 2**63 - 1
_COMMENT_PAGES = 5
_COMMENT_SIZE = 100
_TASK_ID_DESC = "Task id, or a Dooray task URL (the id is read from it)."
_FILE_ID_DESC = "Attachment id: a decimal number (task_file_list)."


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _check_file_id(tool_name: str, file_id: str) -> str:
    value = str(file_id).strip()
    if not value.isdecimal() or not value.isascii() or int(value) > _INT64_MAX:
        raise InputError(
            f"{tool_name}: '{value}' is not a valid file_id; it must be a decimal number no larger than 2^63-1 "
            "(9.22e18). Get ids from task_file_list."
        )
    return value


# ---------------------------------------------------------------------------
# task_file_list


class FileListArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    project_id: str | None = Field(
        None, description="Project of the task. Optional: resolved from task_id; given, it must be the real owner."
    )


@tool(
    "task_file_list",
    kind="read",
    description=(
        "List the files attached to a task (id, name, size, mime type, creator, creation time). Does not download "
        "anything; use task_file_get for metadata of one file or its content."
    ),
)
async def task_file_list(ctx: Context, args: FileListArgs) -> Reply:
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=True, tool="task_file_list")
    result, total = await ctx.http.get_page(f"{task_path(ref.project_id, ref.task_id)}/files")
    return list_reply(result if result is not None else [], total)


# ---------------------------------------------------------------------------
# task_file_get


class FileGetArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    file_id: str = Field(description=_FILE_ID_DESC)
    media: str = Field(
        "meta",
        json_schema_extra={"enum": ["meta", "raw"]},
        description="meta (default): metadata only. raw: download the content.",
    )
    output_file: str | None = Field(
        None,
        description=(
            "media='raw' only: absolute path of a new file (scratch directory or operator-allowed root) to save the "
            "bytes to, unchanged."
        ),
    )
    project_id: str | None = Field(None, description="Project of the task. Optional: resolved from task_id.")


def _saved_notice(path: Any, size: int, content_type: str | None) -> str:
    return (
        f"Task attachment saved to {path} ({size} bytes, Content-Type {content_type or 'unknown'}); byte-identical to "
        "the server's, nothing was decoded."
    )


@tool(
    "task_file_get",
    kind="read",
    description=(
        "Read a task attachment's metadata (media='meta') or download it (media='raw'). UTF-8 text is returned inline "
        "(very long text goes to a scratch file); binary content is always saved to a file and the response gives "
        "the path. Use task_file_list to find file ids."
    ),
)
async def task_file_get(ctx: Context, args: FileGetArgs) -> Reply:
    name = "task_file_get"
    if args.media not in ("meta", "raw"):
        raise InputError(
            f"media must be 'meta' (metadata, default) or 'raw' (download the bytes); got '{args.media}'. No request "
            "was made."
        )
    file_id = _check_file_id(name, args.file_id)
    if args.media != "raw" and args.output_file:
        raise InputError("output_file only works with media='raw'. Drop it to get the metadata inline.")
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=False, tool=name)
    path = f"{task_path(ref.project_id, ref.task_id)}/files/{file_id}"
    if args.media == "meta":
        return Reply(data=await ctx.http.get(path, params={"media": "meta"}))
    download = await ctx.http.download(path, params={"media": "raw"})
    if args.output_file:
        saved = ctx.files.export(download.content, stem=f"taskfile-{file_id}", output_file=args.output_file)
        return Reply(text=_saved_notice(saved, len(download.content), download.content_type))
    try:
        text = download.content.decode("utf-8")
    except UnicodeDecodeError:
        saved = ctx.files.export(
            download.content, stem=f"taskfile-{file_id}", suffix=extension_of(download.filename)
        )
        return Reply(text=_saved_notice(saved, len(download.content), download.content_type))
    return Reply(text=text)


# ---------------------------------------------------------------------------
# task_file_upload


class FileUploadArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    file_path: str = Field(description="Absolute path of the local file to attach.")
    project_id: str | None = Field(
        None, description="Project of the task. Optional: resolved from task_id; given, it must be the real owner."
    )


@tool(
    "task_file_upload",
    kind="write",
    idempotent=False,
    description=(
        "Attach a local file to a task. To show an image in the body or a comment, upload it first and reference it "
        "as ![](/files/<id>) or <img src=\"/files/<id>\" />. Every upload gets a new file id; nothing is replaced. "
        "Returns the upload result (the new file id)."
    ),
)
async def task_file_upload(ctx: Context, args: FileUploadArgs) -> Reply:
    source = ctx.files.upload_source(args.file_path, "file_path")
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=True, tool="task_file_upload")
    result = await ctx.http.upload(f"{task_path(ref.project_id, ref.task_id)}/files", source)
    return Reply(
        data=ok_or(result),
        notices=[
            source_notice(source),
            "The file got a NEW id; to replace an attachment, upload the new one first, update body/comments to the "
            "new id, then delete the old file.",
        ],
    )


# ---------------------------------------------------------------------------
# task_file_delete (B12)


class FileDeleteArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    file_id: str = Field(description=_FILE_ID_DESC)
    force: bool = Field(
        False, description="Delete even though the task body or comments still reference the file."
    )
    project_id: str | None = Field(
        None, description="Project of the task. Optional: resolved from task_id; given, it must be the real owner."
    )


def _count_refs(text: Any, file_id: str) -> int:
    if not isinstance(text, str):
        return 0
    return len(re.findall(rf"(?<!\d){re.escape(file_id)}(?!\d)", text))


@tool(
    "task_file_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Delete a task attachment permanently. Refuses while the task body or its comments still reference the file "
        "(Dooray never cleans such references up) unless force=true. Only this task's body and comments are checked. "
        "Returns no data."
    ),
)
async def task_file_delete(ctx: Context, args: FileDeleteArgs) -> Reply:
    name = "task_file_delete"
    file_id = _check_file_id(name, args.file_id)
    tid = task_id_of(args.task_id, tool=name)
    given = str(args.project_id).strip() if args.project_id is not None and str(args.project_id).strip() else None
    if given is None:
        ref = await resolve_task(ctx, tid, None, verify=True, tool=name)
        pid, task = ref.project_id, _dict(ref.overview)
    else:
        pid = given
        task = _dict(await ctx.http.get(task_path(pid, tid)))
        if str(task.get("id")) != tid:
            raise _different_task_error(name, pid, tid, task.get("id"), "Nothing was deleted.")

    locations: list[str] = []
    check_failed = False
    body_hits = _count_refs(_dict(task.get("body")).get("content"), file_id)
    if body_hits:
        locations.append(f"body ({body_hits})")
    try:
        for page in range(_COMMENT_PAGES):
            rows = await ctx.http.get(
                f"{task_path(pid, tid)}/logs", params={"size": _COMMENT_SIZE, "page": page}
            )
            rows = rows if isinstance(rows, list) else []
            for row in rows:
                row = _dict(row)
                hits = _count_refs(_dict(row.get("body")).get("content"), file_id)
                if hits:
                    locations.append(f"comment {row.get('id')} ({hits})")
            if len(rows) < _COMMENT_SIZE:
                break
        else:
            log.info("task_file_delete: comment scan of task %s stopped at the 500-comment cap", tid)
    except (DoorayApiError, httpx.HTTPError):
        log.warning("task_file_delete: comment reference scan failed for task %s", tid, exc_info=True)
        check_failed = True

    where = ", ".join(locations)
    if locations and not args.force:
        raise GuardRefusal(
            f"task_file_delete: file {file_id} is still referenced in this task: {where}. Deleting does not remove the "
            "reference (a dooray:// link keeps rendering with a \"deleted\" label; an /files/ embed silently breaks). "
            "Safe order: upload the replacement first, update the body/comments to the NEW file id, then delete this "
            "one. To delete anyway, retry with force=true."
        )
    result = await ctx.http.delete(f"{task_path(pid, tid)}/files/{file_id}")
    notices: list[str] = []
    if args.force:
        notices.append("force=true: skipped the reference check for task_file_delete.")
    if check_failed:
        notices.append("The reference check itself failed (see server logs): references were NOT verified.")
    if args.force:
        if locations:
            notices.append(f"Dangling references remain at: {where}.")
        elif not check_failed:
            notices.append("No references were found in this task's body or comments.")
    return Reply(data=ok_or(result), notices=notices)
