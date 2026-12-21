"""Task comment tools: list, read, create, update, delete (B1, B2, B6, B7, B9, B14-B16, B18)."""

from __future__ import annotations

import json
import re
from typing import Any, Literal

from pydantic import Field

from ..context import Context
from ..errors import DoorayApiError, GuardRefusal, InputError, OwnershipMismatch
from ..files import snapshot_stem, source_notice
from ..ledger import READ_MARK_TTL, sha256_hex
from ..registry import Args, tool
from ..reply import Reply, list_reply
from ..text import (
    MARKDOWN,
    MERMAID_FIELD_HINT,
    body_in_file_marker,
    invisible_chars_notice,
    is_body_marker,
    read_view,
    same_body,
    write_form,
)
from ._task_ref import resolve_task
from .tasks import ok_or, task_path

COMMENT_KIND = "comment_read"
_SCAN_SIZE = 100
_SCAN_PAGES = 10
Mime = Literal["text/x-markdown", "text/html"]
_MIMES = ("text/x-markdown", "text/html")

_TASK_ID_DESC = "Task id, or a Dooray task URL (the id is read from it)."
_PROJECT_ID_DESC = "Project of the task. Optional: resolved from task_id when omitted."
_CONTENT_DESC = (
    "Comment text (markdown unless mime_type says html). Mention a member with "
    "[@name](dooray://0/members/<organizationMemberId>). " + MERMAID_FIELD_HINT
)
_CONTENT_FILE_DESC = "Absolute path of a UTF-8 file holding the comment text. Exactly one of content or content_file."

_HTML_TAG = re.compile(r"<[^>]*>")
_FILE_IMAGE = re.compile(r"!\[[^\]\n]*\]\(/files/\d+\)")
_MANY_NEWLINES = re.compile(r"\n{3,}")


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _mark_key(task_id: str, comment_id: str) -> str:
    return f"{task_id}:{comment_id}"


def _strip_html(text: str) -> str:
    text = _HTML_TAG.sub("", text)
    text = _FILE_IMAGE.sub("", text)
    return _MANY_NEWLINES.sub("\n\n", text).strip()


def _raw_body(log: dict[str, Any]) -> tuple[str, str | None]:
    body = _dict(log.get("body"))
    content = body.get("content")
    return (content if isinstance(content, str) else ""), body.get("mimeType")


def _with_content(log: dict[str, Any], content: str) -> dict[str, Any]:
    if not isinstance(log.get("body"), dict):
        return log
    return {**log, "body": {**log["body"], "content": content}}


def _display(log: dict[str, Any], *, inline: bool, strip_html: bool) -> dict[str, Any]:
    raw, mime = _raw_body(log)
    text = read_view(raw, mime, inline=inline)
    if strip_html:
        text = _strip_html(text)
    return _with_content(log, text)


def _creator_id(log: dict[str, Any]) -> str | None:
    member = _dict(_dict(log.get("creator")).get("member")).get("organizationMemberId")
    return str(member) if member is not None else None


def _owner_check(tool_name: str, log: dict[str, Any], task_id: str, comment_id: str) -> None:
    owner = _dict(log.get("post")).get("id")
    if owner is not None and str(owner) != task_id:
        raise OwnershipMismatch(
            f"{tool_name}: comment {comment_id} belongs to task {owner}, not {task_id}; nothing was read. Check "
            "task_id and comment_id (task_comment_list lists a task's comments)."
        )


def _one_content(ctx: Context, tool_name: str, content: str | None, content_file: str | None):
    if (content is None) == (content_file is None):
        raise InputError(f"{tool_name} takes exactly one of content or content_file.")
    if content_file is not None:
        return ctx.files.read_source_text(content_file, "content_file")
    return content, None


# ---------------------------------------------------------------------------
# task_comment_list


class CommentListArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    project_id: str | None = Field(None, description=_PROJECT_ID_DESC)
    page: int = Field(0, description="Page number from 0 (with member_ids: a page of the creator-filtered list).")
    size: int = Field(20, description="Page size, 1-100 (values outside are clamped).")
    order: Literal["createdAt", "-createdAt"] | None = Field(
        None, description="createdAt (oldest first, also the default) or -createdAt (newest first)."
    )
    member_ids: list[str] | None = Field(
        None, description="Only comments written by these member ids (filtered by this server, scans up to 1000)."
    )
    strip_html: bool = Field(False, description="Remove HTML tags and inline /files/ images from the shown text.")
    output_file: str | None = Field(
        None, description="Absolute path of a new file to receive the comment list as JSON; the reply gives the path."
    )


async def _scan_by_creator(
    ctx: Context, path: str, args: CommentListArgs, page: int, size: int
) -> tuple[list[dict[str, Any]], str]:
    wanted = {m.strip() for m in args.member_ids or [] if m and m.strip()}
    skip = page * size
    seen = 0
    found: list[dict[str, Any]] = []
    for api_page in range(_SCAN_PAGES):
        rows = await ctx.http.get(path, params={"size": _SCAN_SIZE, "page": api_page, "order": args.order})
        rows = rows if isinstance(rows, list) else []
        for row in rows:
            row = _dict(row)
            if _creator_id(row) not in wanted:
                continue
            if seen < skip:
                seen += 1
                continue
            if len(found) < size:
                found.append(row)
            else:
                return found, "true"
        if len(rows) < _SCAN_SIZE:
            return found, "false"
    return found, "unknown"


@tool(
    "task_comment_list",
    kind="read",
    description=(
        "List a task's comments page by page (oldest first unless order=-createdAt), optionally only those written by "
        "given members. Reading a comment here allows task_comment_update on it. Lists carry no attachment list; use "
        "task_comment_get for one comment with its files. Event logs are not included."
    ),
)
async def task_comment_list(ctx: Context, args: CommentListArgs) -> Reply:
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=False, tool="task_comment_list")
    page = max(args.page, 0)
    size = min(max(args.size, 1), 100)
    path = f"{task_path(ref.project_id, ref.task_id)}/logs"
    notices: list[str] = []
    total: int | None = None
    if args.member_ids:
        rows, has_more = await _scan_by_creator(ctx, path, args, page, size)
        if has_more == "true":
            tail = f"has_more=true; page={page + 1} continues it."
        elif has_more == "false":
            tail = "has_more=false."
        else:
            opposite, end = ("createdAt", "oldest") if args.order == "-createdAt" else ("-createdAt", "newest")
            tail = (
                "has_more=unknown: only the first 1000 comments (10 API pages of 100) were scanned, so a later match "
                f"was not looked at. Repeat with order='{opposite}' (scans from the {end}) or without member_ids and "
                "page through the thread."
            )
        notices.append(
            f"task_comment_list(member_ids): returned {len(rows)} comment(s), page={page} size={size} of the "
            f"creator-filtered list; {tail}"
        )
    else:
        result, total = await ctx.http.get_page(path, params={"size": size, "page": page, "order": args.order})
        rows = [_dict(r) for r in result] if isinstance(result, list) else []

    def remember() -> None:
        for row in rows:
            if row.get("id") is not None:
                raw, _ = _raw_body(row)
                ctx.ledger.remember(
                    COMMENT_KIND, _mark_key(ref.task_id, str(row["id"])), sha256_hex(raw), ttl=READ_MARK_TTL
                )

    if args.output_file:
        exported = [_display(r, inline=False, strip_html=False) for r in rows]
        text = json.dumps(exported, ensure_ascii=False, indent=2)
        path_out = ctx.files.export(
            text, stem=f"task-{ref.task_id}-comments", suffix=".json", output_file=args.output_file
        )
        remember()
        return Reply(text=f"Comment list ({len(rows)} items) written to {path_out}.", notices=notices)
    remember()
    shown = [_display(r, inline=True, strip_html=args.strip_html) for r in rows]
    return list_reply(shown, total, notices)


# ---------------------------------------------------------------------------
# task_comment_get


class CommentGetArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    comment_id: str = Field(description="Comment id (task_comment_list).")
    project_id: str | None = Field(None, description=_PROJECT_ID_DESC)
    strip_html: bool = Field(
        False, description="Remove HTML tags and inline /files/ images from the shown text (never from a file)."
    )
    output_file: str | None = Field(
        None,
        description=(
            "Absolute path of a new file to receive the comment body; edit it and send it back with "
            "task_comment_update content_file."
        ),
    )


@tool(
    "task_comment_get",
    kind="read",
    description=(
        "Read one task comment with its attached files. Reading it allows task_comment_update on it. A deleted "
        "comment or an unknown id is reported as text, not as an error. Long bodies go to a scratch file."
    ),
)
async def task_comment_get(ctx: Context, args: CommentGetArgs) -> Reply:
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=False, tool="task_comment_get")
    tid, cid = ref.task_id, args.comment_id
    try:
        log = _dict(await ctx.http.get(f"{task_path(ref.project_id, tid)}/logs/{cid}"))
    except DoorayApiError as exc:
        if exc.status != 404:
            raise
        return Reply(
            text=(
                f"Comment {cid} was not found on task {tid} (HTTP 404). The id does not exist on this task. Server "
                f"said: {exc.api_message or '(no message)'}"
            )
        )
    _owner_check("task_comment_get", log, tid, cid)
    if log.get("type") != "comment":
        return Reply(
            text=(
                f"Comment {cid} was deleted (type={log.get('type')}); its body is Dooray's deletion audit record, not "
                "a comment. Nothing to read or update."
            )
        )
    raw, mime = _raw_body(log)
    exported = read_view(raw, mime, inline=False)
    notices: list[str] = []
    path = None
    if args.output_file or ctx.files.should_offload(len(exported)):
        path = ctx.files.export(exported, stem=f"task-{tid}-comment-{cid}", suffix=".md", output_file=args.output_file)
    ctx.ledger.remember(COMMENT_KIND, _mark_key(tid, cid), sha256_hex(raw), ttl=READ_MARK_TTL)
    if path is not None:
        size = path.stat().st_size
        shown = _with_content(log, body_in_file_marker(size, path))
        notices.append(
            f"Body written to {path} ({size} bytes, mimeType {mime or MARKDOWN}; comment {cid} of task {tid}). The "
            "file is newline-terminated and never rewritten by this server; edit it and send it back with "
            "content_file."
        )
    else:
        shown = _display(log, inline=True, strip_html=args.strip_html)
        if invisible := invisible_chars_notice(_raw_body(shown)[0]):
            notices.append(invisible)
    return Reply(data=shown, notices=notices)


# ---------------------------------------------------------------------------
# task_comment_create


class CommentCreateArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    content: str | None = Field(None, description=_CONTENT_DESC)
    content_file: str | None = Field(None, description=_CONTENT_FILE_DESC)
    mime_type: Mime = Field(MARKDOWN, description="text/x-markdown (default) or text/html.")
    attach_file_ids: list[str] | None = Field(
        None, description="Ids of files already uploaded to this task (task_file_upload) to attach to the comment."
    )
    project_id: str | None = Field(None, description=_PROJECT_ID_DESC)


@tool(
    "task_comment_create",
    kind="write",
    idempotent=False,
    description=(
        "Add a comment to a task, from inline content or a local file, optionally attaching files already uploaded "
        "with task_file_upload. Returns only the new comment id."
    ),
)
async def task_comment_create(ctx: Context, args: CommentCreateArgs) -> Reply:
    content, source = _one_content(ctx, "task_comment_create", args.content, args.content_file)
    if is_body_marker(content):
        raise InputError(
            "task_comment_create received a read-time BODY OMITTED/BODY IN FILE placeholder as the content; send the "
            "real text."
        )
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=False, tool="task_comment_create")
    payload: dict[str, Any] = {"body": {"mimeType": args.mime_type, "content": write_form(content, args.mime_type)}}
    if args.attach_file_ids:
        payload["attachFileIds"] = [str(f).strip() for f in args.attach_file_ids]
    result = await ctx.http.post(f"{task_path(ref.project_id, ref.task_id)}/logs", json=payload)
    return Reply(data=ok_or(result), notices=[source_notice(source)] if source is not None else [])


# ---------------------------------------------------------------------------
# task_comment_update


class CommentUpdateArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    comment_id: str = Field(description="Comment id to replace.")
    content: str | None = Field(None, description="The complete new comment text. " + _CONTENT_DESC)
    content_file: str | None = Field(None, description=_CONTENT_FILE_DESC)
    mime_type: Mime | None = Field(None, description="Omit to keep the comment's current type.")
    force: bool = Field(
        False,
        description=(
            "Skip the concurrent-edit and resend checks, only when the user explicitly asked to overwrite another "
            "edit; the overwritten text is saved to a scratch file first."
        ),
    )
    project_id: str | None = Field(None, description=_PROJECT_ID_DESC)


@tool(
    "task_comment_update",
    kind="write",
    idempotent=True,
    description=(
        "Replace the entire body of an existing task comment. Requires reading the comment first (task_comment_get or "
        "task_comment_list) and refuses if it changed since that read or was deleted. Does not return the comment."
    ),
)
async def task_comment_update(ctx: Context, args: CommentUpdateArgs) -> Reply:
    name = "task_comment_update"
    content, source = _one_content(ctx, name, args.content, args.content_file)
    if is_body_marker(content):
        raise InputError(
            "task_comment_update received a read-time BODY OMITTED/BODY IN FILE marker as the new content. Re-read the "
            "comment with task_comment_get (output_file to edit locally) and send your real edit."
        )
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=True, tool=name)
    tid, cid = ref.task_id, args.comment_id
    key = _mark_key(tid, cid)
    log_path = f"{task_path(ref.project_id, tid)}/logs/{cid}"
    fresh = _dict(await ctx.http.get(log_path))
    _owner_check(name, fresh, tid, cid)
    if fresh.get("type") != "comment":
        raise GuardRefusal(
            f"comment {cid} on task {tid} no longer exists: it was deleted (the API still answers 200, with "
            f"type='{fresh.get('type')}'). force=true cannot override this: the PUT would answer success while "
            "silently overwriting Dooray's internal deletion record, and nothing is restored. Post your text as a NEW "
            "comment with task_comment_create instead."
        )
    fresh_content, fresh_mime = _raw_body(fresh)
    mime = args.mime_type or fresh_mime
    if mime not in _MIMES:
        raise InputError(
            f"comment {cid} has mime type '{mime}', which this tool cannot keep. Pass mime_type='text/x-markdown' or "
            "'text/html' explicitly."
        )
    read_digest = ctx.ledger.recall(COMMENT_KIND, key)
    if read_digest is None:
        raise GuardRefusal(
            f"task_comment_update replaces the ENTIRE comment body, so you must read it first: call "
            f"task_comment_get(task_id='{tid}', comment_id='{cid}') (or task_comment_list) before updating so you "
            "overwrite deliberately and keep existing content."
        )
    notices: list[str] = []
    if source is not None:
        notices.append(source_notice(source))
    rejection_key = f"comment:{tid}:{cid}"
    if args.force:
        snap = ctx.files.snapshot_or_none(fresh_content, snapshot_stem("task-comment", cid), ".md")
        if snap is not None:
            notices.append(
                f"force=true: skipped the concurrent-edit check for comment {cid} on task {tid}. The overwritten body "
                f"({len(fresh_content.encode('utf-8'))} bytes) was saved to {snap}."
            )
        else:
            notices.append(
                f"force=true: skipped the concurrent-edit check for comment {cid} on task {tid}, but the current "
                "content could not be saved first (see server logs)."
            )
    else:
        digest = sha256_hex(content)
        if sha256_hex(fresh_content) != read_digest:
            ctx.ledger.note_rejection(rejection_key, digest)
            ctx.ledger.forget(COMMENT_KIND, key)
            raise GuardRefusal(
                f"task_comment_update refuses to overwrite comment {cid} on task {tid}: someone else changed it after "
                "your read, so your content is built on a stale copy. Re-read it (task_comment_get with output_file), "
                "merge your change into the current body and send the merged content; resending this content unmerged "
                "is rejected again. Use force=true only if the user explicitly asked to overwrite; the read mark was "
                "cleared so a re-read is required even then."
            )
        if ctx.ledger.is_replay(rejection_key, digest):
            raise GuardRefusal(
                f"task_comment_update received the exact content just rejected as stale for comment {cid}; it was "
                "resent without merging the concurrent edit. Read the comment again and merge; only content that holds "
                "both edits is accepted."
            )
    sent = write_form(content, mime)
    noop = fresh_mime == mime and same_body(sent, fresh_content)
    result = await ctx.http.put(log_path, json={"body": {"mimeType": mime, "content": sent}})
    ctx.ledger.forget(COMMENT_KIND, key)
    ctx.ledger.clear_rejections(rejection_key)
    if noop:
        notices.append(
            "The comment body you sent is identical to the comment's current body (after this server's tilde escape, "
            "ignoring trailing newlines), so this write changed nothing. If you meant to edit it, your edit may have "
            "matched nothing; re-read with output_file and check for look-alike characters such as U+00A0 or HTML "
            "entities."
        )
    return Reply(data=ok_or(result), notices=notices)


# ---------------------------------------------------------------------------
# task_comment_delete


class CommentDeleteArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    comment_id: str = Field(description="Comment id to delete.")
    project_id: str | None = Field(None, description=_PROJECT_ID_DESC)


@tool(
    "task_comment_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Delete one task comment permanently (cannot be undone). The task's ownership is verified first so a wrong "
        "project_id cannot delete a comment elsewhere. Returns no data."
    ),
)
async def task_comment_delete(ctx: Context, args: CommentDeleteArgs) -> Reply:
    name = "task_comment_delete"
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=True, tool=name)
    log_path = f"{task_path(ref.project_id, ref.task_id)}/logs/{args.comment_id}"
    if args.project_id is not None and str(args.project_id).strip():
        _owner_check(name, _dict(await ctx.http.get(log_path)), ref.task_id, args.comment_id)
    result = await ctx.http.delete(log_path)
    ctx.ledger.forget(COMMENT_KIND, _mark_key(ref.task_id, args.comment_id))
    return Reply(data=ok_or(result))
