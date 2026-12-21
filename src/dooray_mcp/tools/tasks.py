"""Task tools: listing, reading, creating, updating and the state/parent/move actions (B1-B9, B31)."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import httpx
from pydantic import Field, model_validator

from ..context import Context
from ..errors import DoorayApiError, GuardRefusal, InputError, OwnershipMismatch, ToolError
from ..files import snapshot_stem, source_notice
from ..ledger import READ_MARK_TTL, collection_digest, sha256_hex
from ..registry import Args, tool
from ..reply import Reply, list_reply
from ..text import (
    MARKDOWN,
    MERMAID_FIELD_HINT,
    body_in_file_marker,
    body_omitted_marker,
    entity_preservation_notice,
    has_risky_task_link_label,
    invisible_chars_notice,
    is_body_marker,
    is_markdown,
    noop_body_notice,
    normalize_task_link_labels,
    post_write_label_drift_notice,
    read_view,
    same_body,
    write_form,
)
from ._tags import check_mandatory_tags, enrich_task_tags, project_tags, resolve_tag_tokens, sanitize_prose
from ._task_ref import resolve_task, task_id_of

log = logging.getLogger(__name__)

# Ledger kinds owned by the task tools.
READ_KIND = "task_read"
HIDDEN_KIND = "task_hidden"
_MAYBE_KIND = "task_create_maybe"
_OWNED_KIND = "task_create_owned"
_IN_FLIGHT_KIND = "task_create_in_flight"
_OWNER_KIND = "token_owner"
CREATE_RECORD_TTL = 600.0

_PROJECTS = "/project/v1/projects"
_POSTS = "/project/v1/posts"

_PRIORITIES = ("none", "highest", "high", "normal", "low", "lowest")
Priority = Literal["none", "highest", "high", "normal", "low", "lowest"]
Mime = Literal["text/x-markdown", "text/html"]

_TASK_ID_DESC = "Task id, or a Dooray task URL (the id is read from it)."
_PROJECT_ID_DESC = (
    "Project the task belongs to. Optional: omitted, it is resolved from task_id; given, it must be the task's "
    "real project or the call is refused."
)


# ---------------------------------------------------------------------------
# small shared helpers (also used by task_comments.py and task_files.py)


def task_path(project_id: str, task_id: str) -> str:
    return f"{_PROJECTS}/{project_id}/posts/{task_id}"


def ok_or(result: Any) -> Any:
    """D1: a write whose API result is empty answers ``{"ok": true}``."""
    return {"ok": True} if result is None or result == {} or result == [] else result


def forget_task_marks(ctx: Context, task_id: str) -> None:
    ctx.ledger.forget(READ_KIND, task_id)
    ctx.ledger.forget(HIDDEN_KIND, task_id)


def _given(value: str | None) -> str | None:
    if value is None:
        return None
    value = str(value).strip()
    return value or None


def _dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def _body_of(task: dict[str, Any]) -> tuple[str, str | None]:
    body = _dict(task.get("body"))
    content = body.get("content")
    return (content if isinstance(content, str) else ""), body.get("mimeType")


def _different_task_error(tool_name: str, project_id: str, task_id: str, got: Any, tail: str) -> OwnershipMismatch:
    return OwnershipMismatch(
        f"{tool_name}: project_id={project_id} does not own task {task_id}; Dooray answered with a different task "
        f"({sanitize_prose(got)}) that has the same number there. {tail}"
    )


# ---------------------------------------------------------------------------
# argument models shared by task_create and task_update


class MemberRef(Args):
    organizationMemberId: str = Field(description="organizationMemberId of the member.")  # noqa: N815


class EmailUserRef(Args):
    emailAddress: str = Field(description="Mail address of a person outside the organization.")  # noqa: N815
    name: str | None = Field(None, description="Display name.")


class GroupRef(Args):
    projectMemberGroupId: str = Field(description="Project member group id (member_group_list).")  # noqa: N815


class TaskUser(Args):
    """An assignee or CC entry: set `type` and fill only the matching sub-object."""

    type: Literal["member", "emailUser", "group"] = Field(description="Kind of entry.")
    member: MemberRef | None = Field(None, description="For type 'member'.")
    emailUser: EmailUserRef | None = Field(None, description="For type 'emailUser'.")  # noqa: N815
    group: GroupRef | None = Field(None, description="For type 'group' (allowed in 'to' only on task_update).")

    @model_validator(mode="after")
    def _one_matching_object(self) -> TaskUser:
        filled = [k for k in ("member", "emailUser", "group") if getattr(self, k) is not None]
        if filled != [self.type]:
            raise ValueError(f"a '{self.type}' entry needs exactly the '{self.type}' object and no other")
        return self


class UserSides(Args):
    to: list[TaskUser] | None = Field(None, description="Assignees.")
    cc: list[TaskUser] | None = Field(None, description="CC (referenced) users.")


class TaskBody(Args):
    mimeType: Mime | None = Field(  # noqa: N815
        None, description="text/x-markdown (default for a new task) or text/html."
    )
    content: str | None = Field(
        None,
        description=(
            "Body text (the key must be present; an empty string is allowed on create). Mention a member with "
            "[@name](dooray://0/members/<organizationMemberId>). " + MERMAID_FIELD_HINT
        ),
    )


def user_identity(user: Any) -> str:
    u = _dict(user)
    kind = u.get("type")
    if kind == "member":
        return f"member:{_dict(u.get('member')).get('organizationMemberId')}"
    if kind == "emailUser":
        return f"emailUser:{sanitize_prose(_dict(u.get('emailUser')).get('emailAddress', ''))}"
    if kind == "group":
        return f"group:{_dict(u.get('group')).get('projectMemberGroupId')}"
    return f"{sanitize_prose(kind)}:?"


def _put_user(user: Any) -> dict[str, Any] | None:
    """A stored assignee reduced to the shape the task PUT expects (names, workflow and group members dropped)."""
    u = _dict(user)
    kind = u.get("type")
    if kind == "member":
        member_id = _dict(u.get("member")).get("organizationMemberId")
        return {"type": "member", "member": {"organizationMemberId": member_id}}
    if kind == "emailUser":
        mail = _dict(u.get("emailUser"))
        out = {"emailAddress": mail.get("emailAddress")}
        if mail.get("name"):
            out["name"] = mail["name"]
        return {"type": "emailUser", "emailUser": out}
    if kind == "group":
        group_id = _dict(u.get("group")).get("projectMemberGroupId")
        return {"type": "group", "group": {"projectMemberGroupId": group_id}}
    return None


def _user_wire(user: TaskUser) -> dict[str, Any]:
    return user.model_dump(exclude_none=True)


# ---------------------------------------------------------------------------
# task_list


_REL_DATE = re.compile(r"^(?:today|thisweek|prev-\d+d|next-\d+d)$")
_BARE_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_LOCAL_DT = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}$")
_ID_LIST = r"^\d+(,\d+)*$"
_CLASSES = r"^(backlog|registered|working|closed)(,(backlog|registered|working|closed))*$"
_DATE_DESC = (
    "today, thisweek, prev-<N>d, next-<N>d, or an ISO range 'from~to' (or 'from/to'). A bare date YYYY-MM-DD means "
    "00:00 +09:00 of that day, so a range ending in a bare date stops at the start of that day: use the next day to "
    "include it."
)


def normalize_date_filter(value: str) -> str:
    text = value.strip()
    if _REL_DATE.match(text):
        return text
    if "~" in text:
        pieces = text.split("~", 1)
    elif "/" in text:
        pieces = text.split("/", 1)
    else:
        pieces = [text]
    out = []
    for piece in pieces:
        piece = piece.strip()
        if _BARE_DATE.match(piece):
            piece += "T00:00:00+09:00"
        elif _LOCAL_DT.match(piece):
            piece += "+09:00"
        out.append(piece)
    return "~".join(out)


class TaskListArgs(Args):
    url_params = frozenset({"parent_task_id"})

    project_id: str = Field(description="Project whose tasks are listed.")
    page: int = Field(0, ge=0, description="Page number, starting at 0.")
    size: int = Field(100, ge=1, le=100, description="Page size (1-100).")
    order: Literal["postDueAt", "-postDueAt", "postUpdatedAt", "-postUpdatedAt", "createdAt", "-createdAt"] | None = (
        Field(
            None,
            description=(
                "Sort order; '-' means descending. Without it large projects can repeat a task across page "
                "boundaries, so set it (e.g. -createdAt) when paging."
            ),
        )
    )
    from_email_address: str | None = Field(None, description="Only tasks sent from this mail address.")
    from_member_ids: str | None = Field(None, description="Only tasks written by these member ids (comma-separated).")
    to_member_ids: str | None = Field(None, description="Only tasks assigned to these member ids (comma-separated).")
    cc_member_ids: str | None = Field(None, description="Only tasks with these member ids in CC (comma-separated).")
    tag_ids: str | None = Field(
        None,
        pattern=_ID_LIST,
        description="Numeric tag ids, comma-separated; a task must carry all of them. No names (see tag_list).",
    )
    parent_task_id: str | None = Field(None, description="Only subtasks of this task (id or task URL).")
    task_number: str | None = Field(
        None, pattern=r"^\d+$", description="The task number shown in the web UI (not the task id)."
    )
    workflow_classes: str | None = Field(
        None, pattern=_CLASSES, description="Comma-separated: backlog, registered, working, closed (any of them)."
    )
    workflow_ids: str | None = Field(None, pattern=_ID_LIST, description="Workflow ids, comma-separated (any).")
    milestone_ids: str | None = Field(None, pattern=_ID_LIST, description="Milestone ids, comma-separated.")
    subjects: str | None = Field(None, description="Text to search in task subjects.")
    to_member_size: int | None = Field(None, ge=0, le=1, description="0: tasks without assignee, 1: with assignee.")
    created_at: str | None = Field(None, description="Creation time filter: " + _DATE_DESC)
    updated_at: str | None = Field(None, description="Update time filter: " + _DATE_DESC)
    due_at: str | None = Field(None, description="Due date filter: " + _DATE_DESC)


@tool(
    "task_list",
    kind="read",
    description=(
        "List one page of a project's tasks, filtered by author, assignee, CC, tags, parent task, number, workflow, "
        "milestone, subject or dates. Use it to find tasks in a known project; use task_list_by_member to collect a "
        "person's tasks across projects. Rows carry metadata and tag names but normally no body: call task_get for "
        "the body."
    ),
)
async def task_list(ctx: Context, args: TaskListArgs) -> Reply:
    parent = task_id_of(args.parent_task_id, tool="task_list", param="parent_task_id") if args.parent_task_id else None
    params: dict[str, Any] = {
        "page": args.page,
        "size": args.size,
        "order": args.order,
        "fromEmailAddress": args.from_email_address,
        "fromMemberIds": args.from_member_ids,
        "toMemberIds": args.to_member_ids,
        "ccMemberIds": args.cc_member_ids,
        "tagIds": args.tag_ids,
        "parentPostId": parent,
        "postNumber": args.task_number,
        "postWorkflowClasses": args.workflow_classes,
        "postWorkflowIds": args.workflow_ids,
        "milestoneIds": args.milestone_ids,
        "subjects": args.subjects,
        "toMemberSize": args.to_member_size,
        "createdAt": normalize_date_filter(args.created_at) if args.created_at else None,
        "updatedAt": normalize_date_filter(args.updated_at) if args.updated_at else None,
        "dueAt": normalize_date_filter(args.due_at) if args.due_at else None,
    }
    rows, total = await ctx.http.get_page(f"{_PROJECTS}/{args.project_id}/posts", params=params)
    if not isinstance(rows, list):
        raise ToolError(f"task_list expected a list result from Dooray but got {type(rows).__name__}.")
    rows = await _enrich_rows(ctx, rows, args.project_id)
    return list_reply(rows, total)


async def _enrich_rows(ctx: Context, rows: list[Any], default_project: str | None = None) -> list[Any]:
    out = []
    for row in rows:
        if isinstance(row, dict) and _list(row.get("tags")):
            pid = str(_dict(row.get("project")).get("id") or default_project or "")
            if pid:
                row = {**row, "tags": await enrich_task_tags(ctx, pid, row["tags"])}
        out.append(row)
    return out


# ---------------------------------------------------------------------------
# task_list_by_member

_SCAN_PAGES = 5
_SCAN_SIZE = 100
_CONCURRENCY = 4
RETRY_DELAY = 1.0


class TaskListByMemberArgs(Args):
    assignee_id: str | None = Field(None, description="Member id of the assignee (member_get gives your own id).")
    cc_id: str | None = Field(None, description="Member id of a CC'd user.")
    project_id: list[str] | None = Field(
        None, description="Projects to scan. Omit to scan every active project you can access, personal ones included."
    )


async def _all_project_ids(ctx: Context) -> list[str]:
    seen: dict[str, None] = {}
    for extra in ({}, {"type": "private"}, {"scope": "public", "type": "private"}):
        page = 0
        while True:
            rows = await ctx.http.get(_PROJECTS, params={"member": "me", "page": page, "size": 100, **extra})
            rows = _list(rows)
            for row in rows:
                pid = _dict(row).get("id")
                if pid is not None:
                    seen.setdefault(str(pid), None)
            if len(rows) < 100:
                break
            page += 1
    return list(seen)


async def _get_page_with_retry(ctx: Context, path: str, params: dict[str, Any]) -> tuple[Any, int | None]:
    try:
        return await ctx.http.get_page(path, params=params)
    except DoorayApiError as exc:
        if exc.status != 429:
            raise
    await asyncio.sleep(RETRY_DELAY)
    return await ctx.http.get_page(path, params=params)


@tool(
    "task_list_by_member",
    kind="read",
    description=(
        "Collect the tasks a member is assigned to and/or CC'd on, across the given projects or across every project "
        "you can access, newest first, closed tasks included. Needs assignee_id and/or cc_id; for an unfiltered "
        "project listing use task_list. Returns at most 500 tasks per project and says which projects were cut off or "
        "failed; rows carry no body."
    ),
)
async def task_list_by_member(ctx: Context, args: TaskListByMemberArgs) -> Reply:
    assignee, cc = _given(args.assignee_id), _given(args.cc_id)
    if assignee is None and cc is None:
        raise InputError(
            "task_list_by_member needs assignee_id and/or cc_id. Get your own member id from member_get; to list a "
            "project without a member filter use task_list."
        )
    projects = [p.strip() for p in (args.project_id or []) if p and p.strip()]
    if not projects:
        projects = await _all_project_ids(ctx)
    semaphore = asyncio.Semaphore(_CONCURRENCY)

    async def scan(pid: str) -> tuple[list[Any], bool]:
        rows: list[Any] = []
        async with semaphore:
            for page in range(_SCAN_PAGES):
                params = {"toMemberIds": assignee, "ccMemberIds": cc, "order": "-createdAt", "size": _SCAN_SIZE,
                          "page": page}
                result, total = await _get_page_with_retry(ctx, f"{_PROJECTS}/{pid}/posts", params)
                batch = _list(result)
                rows.extend(batch)
                if len(batch) < _SCAN_SIZE:
                    return rows, False
            truncated = total is None or len(rows) < total
            return rows, truncated

    outcomes = await asyncio.gather(*(scan(p) for p in projects), return_exceptions=True)
    rows: list[Any] = []
    failed: list[str] = []
    cut: list[str] = []
    first_error: BaseException | None = None
    for pid, outcome in zip(projects, outcomes, strict=True):
        if isinstance(outcome, BaseException):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            failed.append(pid)
            first_error = first_error or outcome
            continue
        part, truncated = outcome
        rows.extend(part)
        if truncated:
            cut.append(pid)
    if projects and len(failed) == len(projects) and first_error is not None:
        raise first_error
    rows = await _enrich_rows(ctx, rows)
    notices = []
    if failed:
        notices.append(
            f"Skipped {len(failed)} project(s) because of errors: {', '.join(failed)}. The result is incomplete; "
            "query them one by one with task_list."
        )
    if cut:
        notices.append(
            f"Cut off {len(cut)} project(s) at the 500-task cap: {', '.join(cut)} hold more matching tasks than "
            "returned (newest created first). Narrow those with task_list (workflow_classes, dates, tags)."
        )
    return Reply(data=rows, notices=notices)


# ---------------------------------------------------------------------------
# task_get


class TaskGetArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str | None = Field(None, description=_TASK_ID_DESC + " Give this, or project_id with task_number.")
    project_id: str | None = Field(
        None, description="Project of the task. Required with task_number; with task_id it must be the real owner."
    )
    task_number: int | None = Field(None, ge=0, description="Task number shown in the web UI (needs project_id).")
    include_body: bool = Field(
        True,
        description=(
            "false replaces the body with a 'BODY OMITTED' placeholder (distinct from an empty body); a later "
            "task_update then refuses to replace the body until it is read."
        ),
    )
    output_file: str | None = Field(
        None,
        description=(
            "Absolute path of a new file (under the scratch directory or an operator-allowed root) to receive the "
            "body; the response then carries a placeholder and the path. Edit the file and send it back with body_file."
        ),
    )


@tool(
    "task_get",
    kind="read",
    description=(
        "Read one task in full (subject, body, assignees, tags with names, milestone, workflow, dates, attachments) by "
        "task id, task URL, or project_id plus task number. Call it before task_update: the update requires this read "
        "and is checked against it. Long bodies are written to a scratch file and the response gives the path. Does "
        "not return comments (task_comment_list)."
    ),
)
async def task_get(ctx: Context, args: TaskGetArgs) -> Reply:
    has_id = args.task_id is not None and str(args.task_id).strip() != ""
    if has_id == (args.task_number is not None):
        raise InputError("task_get takes either task_id, or project_id together with task_number.")
    given_project = _given(args.project_id)
    if args.task_number is not None:
        if given_project is None:
            raise InputError("task_get needs project_id when looking up by task_number.")
        rows = await ctx.http.get(
            f"{_PROJECTS}/{given_project}/posts", params={"page": 0, "size": 100, "postNumber": str(args.task_number)}
        )
        rows = _list(rows)
        if not rows or not _dict(rows[0]).get("id"):
            raise InputError(f"No task numbered {args.task_number} exists in project {given_project}.")
        tid, pid = str(rows[0]["id"]), given_project
    else:
        ref = await resolve_task(ctx, str(args.task_id), given_project, verify=False, tool="task_get")
        tid, pid = ref.task_id, ref.project_id
    result = await ctx.http.get(task_path(pid, tid))
    task = _dict(result)
    if str(task.get("id")) != tid:
        raise _different_task_error("task_get", pid, tid, task.get("id"), "Nothing was cached.")

    raw, mime = _body_of(task)
    notices: list[str] = []
    shown_content: str | None = None
    exported_path = None
    if args.include_body or args.output_file:
        exported = read_view(raw, mime, inline=False)
        if args.output_file or ctx.files.should_offload(len(exported)):
            exported_path = ctx.files.export(
                exported, stem=f"task-{tid}-body", suffix=".md", output_file=args.output_file
            )
            size = exported_path.stat().st_size
            shown_content = body_in_file_marker(size, exported_path)
            notices.append(
                f"Body written to {exported_path} ({size} bytes, mimeType {mime or MARKDOWN}; task {tid}). The file is "
                "newline-terminated and never rewritten by this server; edit it and send it back with body_file."
            )
            if is_markdown(mime) and (entities := entity_preservation_notice(exported)):
                notices.append(entities)
            if invisible := invisible_chars_notice(exported):
                notices.append(invisible)
    hidden = False
    if exported_path is None:
        display = read_view(raw, mime, inline=True)
        if args.include_body:
            shown_content = display
            if invisible := invisible_chars_notice(display):
                notices.append(invisible)
        else:
            shown_content = body_omitted_marker(len(display))
            hidden = display != ""

    # Marks only after the body reached the caller (B16-7): the export above has already succeeded.
    ctx.ledger.remember(READ_KIND, tid, task, ttl=READ_MARK_TTL)
    if hidden:
        ctx.ledger.remember(HIDDEN_KIND, tid, True, ttl=READ_MARK_TTL)
    else:
        ctx.ledger.forget(HIDDEN_KIND, tid)

    shown = dict(task)
    if isinstance(task.get("body"), dict):
        shown["body"] = {**task["body"], "content": shown_content}
    if _list(task.get("tags")):
        shown["tags"] = await enrich_task_tags(ctx, pid, task["tags"])
    return Reply(data=shown, notices=notices)


# ---------------------------------------------------------------------------
# task_create (B4, B8, B9, B14)


class NewTask(Args):
    subject: str = Field(description="Task subject.")
    body: TaskBody | None = Field(None, description="Body; required unless body_file is given.")
    parentPostId: str | None = Field(None, description="Parent task id (makes the new task a subtask).")  # noqa: N815
    users: UserSides | None = Field(None, description="Assignees ('to') and CC ('cc'); an omitted side is empty.")
    dueDate: str | None = Field(None, description="Due date, ISO 8601 such as 2026-12-31T18:00:00+09:00.")  # noqa: N815
    dueDateFlag: bool = Field(True, description="Whether the due date is used.")  # noqa: N815
    milestoneId: str | None = Field(None, description="Milestone id (milestone_list).")  # noqa: N815
    tagIds: list[str] = Field(  # noqa: N815
        default_factory=list,
        description=(
            'Tag ids or tag names such as "Type: Bug". Every mandatory tag group of the project needs one of its tags.'
        ),
    )
    priority: Priority = Field("none", description="Priority.")


class TaskCreateArgs(Args):
    project_id: str = Field(description="Project to create the task in.")
    task: NewTask = Field(description="The task to create (Dooray field names).")
    body_file: str | None = Field(
        None,
        description=(
            "Absolute path of a UTF-8 markdown file used as the body (prefer it for long text). Excludes "
            "task.body.content. " + MERMAID_FIELD_HINT
        ),
    )


def _label(task_id: str, overview: Any) -> str:
    o = _dict(overview)
    number = o.get("taskNumber") or (f"#{o['number']}" if o.get("number") is not None else None)
    return f"{number} (task_id {task_id})" if number else f"task_id {task_id}"


def _retry_refusal_hint() -> str:
    return (
        "A same-subject retry in this project is refused for 10 minutes while it exists; change the subject to create "
        "a separate task."
    )


async def _refuse_retry(ctx: Context, key: str, project_id: str) -> None:
    entry = ctx.ledger.recall(_MAYBE_KIND, key)
    if entry is None:
        return
    ids: list[str] = entry["ids"]
    ids[:] = [i for i in ids if ctx.ledger.recall(_OWNED_KIND, f"{project_id}\n{i}") != "returned"]
    while ids:
        candidate = ids[0]
        try:
            overview = await ctx.http.get(f"{_POSTS}/{candidate}")
        except (DoorayApiError, httpx.HTTPError) as exc:
            if isinstance(exc, DoorayApiError) and exc.status == 404:
                ids.pop(0)
                continue
            raise GuardRefusal(
                f"task_create refused: an earlier task_create with this subject returned an error although task_id "
                f"{candidate} was created around it, and checking whether it still exists failed ({exc}). Check it "
                f"with task_get(task_id='{candidate}'); to create a second task on purpose, change the subject."
            ) from None
        raise GuardRefusal(
            f"task_create refused: an earlier task_create with this subject in this project returned an error, yet "
            f"task {_label(candidate, overview)} was created around it, most likely by that call. Calling again would "
            "make a duplicate, and tasks cannot be deleted through the API. Use that task (task_get, then "
            "task_update). To create a second one on purpose, change the subject; this refusal lasts at most 10 "
            "minutes in this server process."
        )
    ctx.ledger.forget(_MAYBE_KIND, key)


def _add_candidates(ctx: Context, key: str, ids: list[str]) -> None:
    entry = ctx.ledger.recall(_MAYBE_KIND, key)
    if entry is None:
        ctx.ledger.remember(_MAYBE_KIND, key, {"ids": list(dict.fromkeys(ids))}, ttl=CREATE_RECORD_TTL)
        return
    for i in ids:
        if i not in entry["ids"]:
            entry["ids"].append(i)  # in place: the 10-minute window is not restarted


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


async def _token_owner(ctx: Context) -> str:
    cached = ctx.ledger.recall(_OWNER_KIND, "me")
    if cached is not None:
        return cached
    me = await ctx.http.get("/common/v1/members/me")
    owner = _dict(me).get("id")
    if not owner:
        raise ToolError("the token owner's member id is unavailable")
    ctx.ledger.remember(_OWNER_KIND, "me", str(owner))
    return str(owner)


async def _recover_after_failure(
    ctx: Context, key: str, project_id: str, subject: str, started: datetime, error: BaseException
) -> str:
    """B8: what to tell the caller after the create POST failed (and the retry records it leaves)."""
    known = _dict(error.result).get("id") if isinstance(error, DoorayApiError) else None
    if known:
        known = str(known)
        _add_candidates(ctx, key, [known])
        ctx.ledger.remember(_OWNED_KIND, f"{project_id}\n{known}", "own", ttl=CREATE_RECORD_TTL)
        try:
            overview = await ctx.http.get(f"{_POSTS}/{known}")
        except (DoorayApiError, httpx.HTTPError) as exc:
            return (
                f"The error response carried task_id {known}, so this call probably created that task, but reading "
                f"it back failed ({exc}). Check it with task_get(task_id='{known}') before calling task_create again. "
                + _retry_refusal_hint()
            )
        return (
            f"This call created a task despite the error: {_label(known, overview)}. Do not call task_create again for "
            "it: check it with task_get and use it (task_update). " + _retry_refusal_hint()
        )

    since = started - timedelta(seconds=60)

    def unattributed(task_id: str) -> bool:
        return ctx.ledger.recall(_OWNED_KIND, f"{project_id}\n{task_id}") not in ("returned", "own")

    try:
        rows = await ctx.http.get(
            f"{_PROJECTS}/{project_id}/posts", params={"order": "-createdAt", "size": 20, "page": 0}
        )
        matches = []
        for row in _list(rows):
            row = _dict(row)
            created = _parse_time(row.get("createdAt"))
            if row.get("subject") != subject or not row.get("id"):
                continue
            if created is not None and created < since:
                continue
            if unattributed(str(row["id"])):
                matches.append(row)
        if matches:
            owner = await _token_owner(ctx)
            matches = [
                r
                for r in matches
                if str(_dict(_dict(_dict(r.get("users")).get("from")).get("member")).get("organizationMemberId"))
                == owner
                and unattributed(str(r["id"]))
            ]
    except (DoorayApiError, httpx.HTTPError, ToolError) as exc:
        return (
            f"The task may have been created anyway and this server could not check ({exc}). Before calling "
            f"task_create again, list the newest tasks with task_list(project_id='{project_id}', order='-createdAt') "
            "and look for this subject."
        )
    if not matches:
        return (
            "Checked the 20 newest tasks of the project: none with this subject was created by you since "
            f"{since.strftime('%Y-%m-%dT%H:%M:%SZ')} (this server's clock), so the call most likely created nothing. "
            "If unsure, list them with task_list(order='-createdAt') before calling again."
        )
    ids = [str(r["id"]) for r in matches]
    all_named = all(ctx.ledger.recall(_OWNED_KIND, f"{project_id}\n{i}") == "named" for i in ids)
    concurrent = (ctx.ledger.recall(_IN_FLIGHT_KIND, key) or 0) > 1
    for i in ids:
        ctx.ledger.remember(_OWNED_KIND, f"{project_id}\n{i}", "named", ttl=CREATE_RECORD_TTL)
    _add_candidates(ctx, key, ids)
    labels = ", ".join(_label(str(r["id"]), r) for r in matches)
    if all_named or concurrent:
        return (
            "A task you created with this exact subject appeared around this call, but another task_create with this "
            f"subject is running or failed here too, so it may belong to that call: {labels}. Check with task_get or "
            "task_list before calling again. " + _retry_refusal_hint()
        )
    return (
        "A task you created with this exact subject appeared around this call, most likely created by it despite the "
        f"error: {labels}. Do not call task_create again for it: check it with task_get and use it (task_update). "
        + _retry_refusal_hint()
    )


@tool(
    "task_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a task in a project with subject, body (inline or body_file), assignees, CC, due date, milestone, tags "
        "(names or ids; mandatory tag groups are checked) and priority. If it returns an error the task may still have "
        "been created: the error says what was found, and a same-subject retry in that project is refused for 10 "
        "minutes. Returns the new task id only; read it with task_get."
    ),
)
async def task_create(ctx: Context, args: TaskCreateArgs) -> Reply:
    task = args.task
    project_id = args.project_id
    notices: list[str] = []
    source = None
    body = task.body
    has_content = body is not None and body.content is not None
    if args.body_file:
        if has_content and body.content != "":
            raise InputError("task_create got both task.body.content and body_file; give the content one way only.")
        content, source = ctx.files.read_source_text(args.body_file, "body_file")
        mime: str = MARKDOWN
    else:
        if not has_content:
            raise InputError(
                "task_create needs a body: give task.body with a 'content' key, or body_file (an absolute path to a "
                "UTF-8 markdown file). Prefer body_file for long text."
            )
        content, mime = body.content, body.mimeType or MARKDOWN
    if is_body_marker(content):
        raise InputError(
            "task_create received the read-time BODY OMITTED/BODY IN FILE placeholder as the body. That text is a "
            "marker, not content; supply the real body."
        )
    if is_markdown(mime):
        content, label_notices = normalize_task_link_labels(content)
        notices.extend(label_notices)

    key = f"{project_id}\n{task.subject}"
    ctx.ledger.remember(_IN_FLIGHT_KIND, key, (ctx.ledger.recall(_IN_FLIGHT_KIND, key) or 0) + 1)
    try:
        await _refuse_retry(ctx, key, project_id)
        tag_ids = list(task.tagIds)
        if tag_ids:
            tag_ids = await resolve_tag_tokens(ctx, project_id, tag_ids, tool="task_create", param="task.tagIds")
        await check_mandatory_tags(ctx, project_id, tag_ids, tool="task_create")
        payload: dict[str, Any] = {
            "subject": task.subject,
            "body": {"mimeType": mime, "content": write_form(content, mime)},
            "tagIds": tag_ids,
            "priority": task.priority,
            "dueDateFlag": task.dueDateFlag,
        }
        if task.parentPostId:
            payload["parentPostId"] = task.parentPostId
        if task.users is not None:
            payload["users"] = {
                "to": [_user_wire(u) for u in task.users.to or []],
                "cc": [_user_wire(u) for u in task.users.cc or []],
            }
        if task.dueDate:
            payload["dueDate"] = task.dueDate
        if task.milestoneId:
            payload["milestoneId"] = task.milestoneId
        started = datetime.now(UTC)
        try:
            result = await ctx.http.post(f"{_PROJECTS}/{project_id}/posts", json=payload)
        except (DoorayApiError, httpx.HTTPError) as exc:
            notice = await _recover_after_failure(ctx, key, project_id, task.subject, started, exc)
            raise ToolError(f"task_create failed: {exc}\n{notice}") from None
        new_id = _dict(result).get("id")
        if new_id:
            ctx.ledger.remember(_OWNED_KIND, f"{project_id}\n{new_id}", "returned", ttl=CREATE_RECORD_TTL)
    finally:
        left = (ctx.ledger.recall(_IN_FLIGHT_KIND, key) or 1) - 1
        if left > 0:
            ctx.ledger.remember(_IN_FLIGHT_KIND, key, left)
        else:
            ctx.ledger.forget(_IN_FLIGHT_KIND, key)
    if source is not None:
        notices.insert(0, source_notice(source))
    return Reply(data=ok_or(result), notices=notices)


# ---------------------------------------------------------------------------
# task_update (B1-B7, B9, B14, B15, B18)


class TaskChanges(Args):
    """Fields to change, with Dooray field names. A null value never clears anything; omit keys you keep."""

    subject: str | None = Field(None, description="New subject.")
    users: UserSides | None = Field(
        None,
        description=(
            "Replaces the given side(s) entirely: 'to' (assignees) and/or 'cc'. A side left out keeps its current "
            "list; [] empties it. To add or remove single users use add_users/remove_users instead."
        ),
    )
    body: TaskBody | None = Field(
        None,
        description=(
            "New body {mimeType?, content}; replaces the whole body. mimeType defaults to the task's current one. "
            "Omit body to keep it."
        ),
    )
    dueDate: str | None = Field(None, description="Due date, ISO 8601.")  # noqa: N815
    dueDateFlag: bool | None = Field(  # noqa: N815
        None, description="false drops the due date (the only way to clear it); send true with dueDate to set one."
    )
    milestoneId: str | None = Field(None, description="Milestone id.")  # noqa: N815
    tagIds: list[str] | None = Field(  # noqa: N815
        None,
        description="Replaces the whole tag list (ids or names); [] removes all tags. Prefer add/remove_tag_ids.",
    )
    priority: Priority | None = Field(None, description="Priority.")
    parentPostId: str | None = Field(  # noqa: N815
        None, description="Not supported here (always refused): use task_set_parent or task_clear_parent."
    )


class TaskUpdateArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    project_id: str | None = Field(
        None, description="Optional; when given it must match the project task_get found for the task."
    )
    changes: TaskChanges | None = Field(None, description="Field changes (Dooray field names).")
    body_file: str | None = Field(
        None,
        description=(
            "Absolute path of a UTF-8 markdown file holding the new body (e.g. the task_get output_file after "
            "editing). Excludes changes.body. " + MERMAID_FIELD_HINT
        ),
    )
    add_tag_ids: list[str] | None = Field(None, description="Tags (ids or names) to add to the current tags.")
    remove_tag_ids: list[str] | None = Field(None, description="Tags (ids or names) to remove from the current tags.")
    add_users: UserSides | None = Field(None, description="Users to add to the current 'to' and/or 'cc' lists.")
    remove_users: UserSides | None = Field(None, description="Users to remove from the current 'to'/'cc' lists.")
    force: bool = Field(
        False,
        description=(
            "Skip the concurrent-edit and resend checks. Only when the user explicitly asked to overwrite another "
            "person's change; the overwritten body is saved to a scratch file."
        ),
    )


@dataclass
class _Check:
    label: str
    keys: list[tuple[str, str]]
    drift: str | None = None
    replay: bool = field(default=False)


def _drift_text(label: str, before: set[str], after: set[str]) -> str | None:
    if before == after:
        return None
    added = sorted(after - before)
    removed = sorted(before - after)
    return f"{label}: someone else added {added} and removed {removed}"


def _tag_ids_of(task: dict[str, Any]) -> list[str]:
    return [str(_dict(t).get("id")) for t in _list(task.get("tags")) if _dict(t).get("id") is not None]


def _side_of(task: dict[str, Any], side: str) -> list[Any]:
    return _list(_dict(task.get("users")).get(side))


def _users_nonempty(sides: UserSides | None) -> bool:
    return sides is not None and bool((sides.to or []) or (sides.cc or []))


async def _resolve_closed(ctx: Context, project_id: str, tokens: list[str], param: str) -> list[str]:
    """Tag names to ids for task_update; an unavailable tag list refuses the call (fail closed)."""
    try:
        return await resolve_tag_tokens(ctx, project_id, tokens, tool="task_update", param=param)
    except (DoorayApiError, httpx.HTTPError) as exc:
        raise GuardRefusal(
            f"task_update cannot resolve the tag names in {param} because the project's tag list is unavailable "
            f"({exc}). Retry with numeric tag ids, or try again when the project is reachable; sending a name where "
            "an id belongs would put the name itself into the task's tags."
        ) from None


async def _tag_names(ctx: Context, project_id: str) -> dict[str, str]:
    try:
        return {str(t.get("id")): str(t.get("name") or "") for t in await project_tags(ctx, project_id)}
    except Exception:  # noqa: BLE001 - names in a notice are best effort
        return {}


def _tag_list_text(ids: list[str], names: dict[str, str]) -> str:
    return "[" + ", ".join(f"{i} ({sanitize_prose(names[i])})" if names.get(i) else i for i in ids) + "]"


@tool(
    "task_update",
    kind="write",
    idempotent=True,
    description=(
        "Change a task's subject, body, assignees, CC, tags, milestone, due date or priority. Requires a task_get of "
        "the same task first; the write is refused if someone else changed the body or the lists you replace since "
        "that read. Omitted fields keep their values and a null never clears anything; add_tag_ids/remove_tag_ids and "
        "add_users/remove_users edit the current lists. Cannot change the parent (task_set_parent, task_clear_parent) "
        "or the workflow (task_set_workflow). Does not return the updated task."
    ),
)
async def task_update(ctx: Context, args: TaskUpdateArgs) -> Reply:  # noqa: C901 - the spec's ordered guard chain
    name = "task_update"
    tid = task_id_of(args.task_id, tool=name)
    changes = args.changes or TaskChanges()
    sent = changes.model_fields_set
    add_tags = [str(t).strip() for t in args.add_tag_ids or []]
    remove_tags = [str(t).strip() for t in args.remove_tag_ids or []]
    editing_users = _users_nonempty(args.add_users) or _users_nonempty(args.remove_users)

    # 3. nothing to change
    if not sent and not args.body_file and not add_tags and not remove_tags and not editing_users:
        raise InputError(
            f"task_update was called with nothing to change on task {tid}: pass changes, body_file, add_tag_ids, "
            "remove_tag_ids, add_users or remove_users."
        )
    # 4. what the caller replaces wholesale
    caller_tag_ids = changes.tagIds
    caller_sides = [s for s in ("to", "cc") if changes.users is not None and getattr(changes.users, s) is not None]
    # 5. tag argument combinations
    both = sorted(set(add_tags) & set(remove_tags))
    if both:
        raise InputError(
            f"task_update: both add_tag_ids and remove_tag_ids name {both}; adding and removing one tag in a single "
            "call has no meaning, drop it from the list that is wrong."
        )
    if (add_tags or remove_tags) and caller_tag_ids is not None:
        raise InputError(
            "task_update got both changes.tagIds and add_tag_ids/remove_tag_ids; changes.tagIds replaces the whole "
            "list, the others edit the current list. Pick one."
        )
    # 6. parent
    if changes.parentPostId is not None:
        raise InputError(
            f"task_update cannot change the parent of task {tid}: the task PUT ignores parentPostId and still answers "
            f"success, so it is refused rather than sent. Use task_set_parent(task_id='{tid}', parent_task_id=<id>) to "
            f"set it or task_clear_parent(task_id='{tid}') to remove it, and send the rest of the change here."
        )
    # 7. groups in cc
    for where, sides in (("add_users.cc", args.add_users), ("changes.users.cc", changes.users)):
        if sides is not None and any(u.type == "group" for u in sides.cc or []):
            raise InputError(
                f"task_update refuses a 'group' user in {where}: Dooray answers 200 and then silently drops it from "
                "CC. Put the group in to (which keeps it) or list its members individually in cc."
            )
    # 8. user argument combinations
    if editing_users and caller_sides:
        raise InputError(
            "task_update got both changes.users and add_users/remove_users; changes.users replaces whole sides, the "
            "others edit the current lists. Pick one."
        )
    for side in ("to", "cc"):
        adds = {user_identity(_user_wire(u)) for u in getattr(args.add_users, side, None) or []}
        removes = {user_identity(_user_wire(u)) for u in getattr(args.remove_users, side, None) or []}
        if adds & removes:
            raise InputError(
                f"task_update got the same user(s) in add_users.{side} and remove_users.{side}: "
                f"{sorted(adds & removes)}"
            )
    # 9. read first (B1)
    snapshot = ctx.ledger.recall(READ_KIND, tid)
    if snapshot is None:
        raise GuardRefusal(
            f"task_update requires reading the task first: call task_get(task_id='{tid}') and review the current state "
            "before editing, so changes are not made blind."
        )
    # 10. project from the read mark (B7)
    read_project = str(_dict(snapshot.get("project")).get("id") or "")
    given = _given(args.project_id)
    if given is not None and given != read_project:
        ctx.ledger.forget(READ_KIND, tid)
        raise OwnershipMismatch(
            f"task_update: project_id={given} does not own task {tid}; your task_get found it in project "
            f"{read_project}. Written to the wrong project, the change would have hit whichever task has the same "
            "number there, so nothing was written and the read mark was dropped. Omit project_id or re-read with "
            "task_get."
        )
    pid = given or read_project
    # 11. body shape
    if changes.body is not None and changes.body.content is None:
        raise InputError(
            "changes.body must be an object with a 'content' key; to keep the current body omit body entirely."
        )
    new_body_given = changes.body is not None or bool(args.body_file)
    # 12. hidden body (B3)
    if new_body_given and ctx.ledger.recall(HIDDEN_KIND, tid):
        raise GuardRefusal(
            f"task_update would REPLACE the body of task {tid} but your last task_get used include_body=false, so you "
            f"have not seen the current (non-empty) body. Re-read it with task_get(task_id='{tid}', include_body=true) "
            "(or output_file to edit locally), then send your change. To append, include the existing body in your new "
            "content."
        )
    # 13. body_file
    source = None
    new_content: str | None = None
    new_mime: str | None = None
    if args.body_file:
        if changes.body is not None:
            raise InputError("task_update got both changes.body and body_file; give the new body one way only.")
        new_content, source = ctx.files.read_source_text(args.body_file, "body_file")
        new_mime = MARKDOWN
    elif changes.body is not None:
        new_content, new_mime = changes.body.content, changes.body.mimeType
    # 14. placeholder sent back
    if new_content is not None and is_body_marker(new_content):
        raise InputError(
            "task_update received the BODY OMITTED/BODY IN FILE placeholder as the new body; that is a read-time "
            "marker. Re-read with include_body=true or output_file and send your real edit."
        )
    # 15. fresh read
    try:
        current = _dict(await ctx.http.get(task_path(pid, tid)))
    except DoorayApiError as exc:
        if exc.status not in (403, 404):
            raise
        ctx.ledger.forget(READ_KIND, tid)
        raise GuardRefusal(
            f"task_update could not read task {tid} under project {pid} right before writing, so nothing was written "
            "and your read mark was dropped. Re-read with task_get (omit project_id so the owner is resolved), then "
            f"send the change with that project_id. Server said: {exc}"
        ) from None
    if str(current.get("id")) != tid:
        ctx.ledger.forget(READ_KIND, tid)
        raise _different_task_error(
            name, pid, tid, current.get("id"), "Nothing was written and the read mark was dropped."
        )
    # 16. tag names in changes.tagIds
    resolved_tags = caller_tag_ids
    if caller_tag_ids:
        resolved_tags = await _resolve_closed(ctx, pid, caller_tag_ids, "changes.tagIds")
    # 17. collection checks
    checks: list[_Check] = []
    snap_tags, cur_tags = set(_tag_ids_of(snapshot)), set(_tag_ids_of(current))
    if caller_tag_ids is not None:
        checks.append(
            _Check(
                "changes.tagIds",
                [(f"{tid}:tagIds", collection_digest(caller_tag_ids)),
                 (f"{tid}:tagIds:resolved", collection_digest(resolved_tags))],
                _drift_text("tags", snap_tags, cur_tags),
            )
        )
    for side in caller_sides:
        wire = [_user_wire(u) for u in getattr(changes.users, side)]
        before = {user_identity(u) for u in _side_of(snapshot, side)}
        after = {user_identity(u) for u in _side_of(current, side)}
        checks.append(
            _Check(f"changes.users.{side}", [(f"{tid}:users:{side}", collection_digest(wire))],
                   _drift_text(f"users.{side}", before, after))
        )
    for check in checks:
        check.replay = any(ctx.ledger.is_replay(k, d) for k, d in check.keys)

    def note(selected: list[_Check]) -> None:
        for check in selected:
            for k, d in check.keys:
                ctx.ledger.note_rejection(k, d)

    notices: list[str] = []
    force_notices: list[str] = []
    cur_content, cur_mime = _body_of(current)
    snap_content, _ = _body_of(snapshot)
    drifted = [c for c in checks if c.drift]
    # 18. force with a new body: keep what is overwritten (B18)
    if args.force and new_content is not None:
        path = ctx.files.snapshot_or_none(cur_content, snapshot_stem("task-body", tid), ".md")
        if path is not None:
            force_notices.append(
                f"force=true: skipped the concurrent-edit check for task {tid}. The body being overwritten "
                f"({len(cur_content.encode('utf-8'))} bytes) was saved to {path}."
            )
        else:
            force_notices.append(f"force=true: skipped the concurrent-edit check for task {tid}.")
    # 19. body guard (B2)
    if not args.force and new_content is not None:
        digest = sha256_hex(new_content)
        if cur_content != snap_content:
            ctx.ledger.note_rejection(tid, digest)
            note(drifted)
            ctx.ledger.forget(READ_KIND, tid)
            extra = (
                f" This call also carries stale field(s): {', '.join(c.label for c in drifted)}; fold those into the "
                "re-read too."
                if drifted
                else ""
            )
            raise GuardRefusal(
                f"task_update refuses to overwrite the body of task {tid}: someone else changed it after your read, so "
                f"your new body is built on a stale copy and would discard their edit. Re-read with "
                f"task_get(task_id='{tid}', output_file=...), merge your change into the current body and send the "
                "merged body; re-sending this content unmerged is rejected again. Use force=true only if the user "
                "explicitly asked to overwrite the concurrent edit. The read mark was cleared, so a re-read is "
                "required even with force." + extra
            )
        if ctx.ledger.is_replay(tid, digest):
            note(drifted)
            raise GuardRefusal(
                f"task_update received the exact body just rejected as stale for task {tid}; it was re-sent without "
                "merging the concurrent edit. Read the current body again and merge; only a body containing both "
                "edits is accepted. Use force=true only if the user explicitly asked to overwrite the other edit."
            )
    # 20. collection guard (B2/B4)
    if not args.force and checks:
        if drifted:
            note(drifted)
            ctx.ledger.forget(READ_KIND, tid)
            replays = [c.label for c in checks if c.replay and not c.drift]
            tail = (
                f" Also re-sent unchanged from an earlier refusal: {', '.join(replays)}; that list still needs merging."
                if replays
                else ""
            )
            raise GuardRefusal(
                f"task_update refuses to write {', '.join(c.label for c in drifted)} on task {tid}: "
                f"{'; '.join(c.drift for c in drifted if c.drift)} since your read. These fields are whole-list "
                "replacements, not deltas, so the list you sent would discard that change. Re-read with task_get, fold "
                "the current entries into EVERY list named above and resend; an unchanged resend is rejected again. "
                "Use force=true only if the user explicitly asked to discard the other change; the read mark was "
                "cleared so a re-read comes first either way." + tail
            )
        replays = [c.label for c in checks if c.replay]
        if replays:
            raise GuardRefusal(
                f"task_update received the exact {', '.join(replays)} list just rejected as stale for task {tid}; it "
                "was re-sent without merging the concurrent change. Read the task again and build a list that keeps "
                "entries added since your first read."
            )
    # 21. force over collections
    if args.force:
        skipped = [c.label for c in checks if c.drift or c.replay]
        if skipped:
            force_notices.append(
                f"force=true: skipped the concurrent-edit check for {', '.join(skipped)} on task {tid}. The "
                "replacement notice below names every entry this write removed; there is no version history to "
                "recover them."
            )
    # 22. additive tag edit on the fresh list
    cur_tag_list = _tag_ids_of(current)
    tag_result: list[str] | None = resolved_tags
    tag_not_present: list[str] = []
    if add_tags or remove_tags:
        add_ids = await _resolve_closed(ctx, pid, add_tags, "add_tag_ids") if add_tags else []
        remove_ids = await _resolve_closed(ctx, pid, remove_tags, "remove_tag_ids") if remove_tags else []
        overlap = sorted(set(add_ids) & set(remove_ids))
        if overlap:
            raise InputError(
                f"task_update: add_tag_ids and remove_tag_ids resolve to the same tag(s) {overlap}; adding and "
                "removing one tag in a single call has no meaning, drop it from the list that is wrong."
            )
        tag_result = [t for t in cur_tag_list if t not in remove_ids]
        tag_result += [t for t in dict.fromkeys(add_ids) if t not in tag_result]
        tag_not_present = [t for t in dict.fromkeys(remove_ids) if t not in cur_tag_list]
    # 23. additive user edit on the fresh lists
    side_override: dict[str, list[dict[str, Any]]] = {}
    user_not_present: list[str] = []
    if editing_users:
        for side in ("to", "cc"):
            entries = [u for u in (_put_user(x) for x in _side_of(current, side)) if u is not None]
            present = {user_identity(u) for u in entries}
            removes = [_user_wire(u) for u in getattr(args.remove_users, side, None) or []]
            remove_keys = {user_identity(u) for u in removes}
            missing = [user_identity(u) for u in removes if user_identity(u) not in present]
            if missing:
                user_not_present.append(f"users.{side}: not present, so nothing was removed for {missing}")
            entries = [u for u in entries if user_identity(u) not in remove_keys]
            keys = {user_identity(u) for u in entries}
            for user in getattr(args.add_users, side, None) or []:
                wire = _user_wire(user)
                if user_identity(wire) not in keys:
                    entries.append(wire)
                    keys.add(user_identity(wire))
            side_override[side] = entries
    elif caller_sides:
        for side in caller_sides:
            side_override[side] = [_user_wire(u) for u in getattr(changes.users, side)]
    # 24. mandatory tag groups (fail open on lookup errors)
    tags_touched = caller_tag_ids is not None or bool(add_tags or remove_tags)
    if tags_touched:
        try:
            await check_mandatory_tags(ctx, pid, tag_result or [], tool=name)
        except GuardRefusal:
            raise
        except Exception:  # noqa: BLE001 - B4-6: a failed tag lookup must not block the edit
            log.warning("mandatory tag check skipped for task %s", tid, exc_info=True)
    # 25. body transform
    noop = False
    sent_body: str | None = None
    label_notices: list[str] = []
    if new_content is not None:
        new_mime = new_mime or cur_mime or MARKDOWN
        text = new_content
        if is_markdown(new_mime):
            text, label_notices = normalize_task_link_labels(text)
        sent_body = write_form(text, new_mime)
        noop = new_mime == (cur_mime or MARKDOWN) and same_body(sent_body, cur_content)
    # 26. merged payload (B5)
    ignored: list[str] = []
    hints: list[str] = []
    payload: dict[str, Any] = {
        "subject": changes.subject if changes.subject is not None else current.get("subject"),
        "priority": changes.priority if changes.priority is not None else current.get("priority"),
        "users": {
            side: side_override.get(side, [u for u in (_put_user(x) for x in _side_of(current, side)) if u])
            for side in ("to", "cc")
        },
    }
    if "users" in sent:
        if changes.users is None:
            ignored.append("users")
            hints.append("to clear assignees send users={'to': [], 'cc': []}")
        else:
            user_keys = changes.users.model_fields_set
            if not user_keys:
                ignored.append("users (no 'to'/'cc' key)")
                hints.append("to clear assignees send users={'to': [], 'cc': []}")
            for side in ("to", "cc"):
                if side in user_keys and getattr(changes.users, side) is None:
                    ignored.append(f"users.{side}")
                    if "to clear assignees send users={'to': [], 'cc': []}" not in hints:
                        hints.append("to clear assignees send users={'to': [], 'cc': []}")
    if tag_result is not None:
        payload["tagIds"] = tag_result
    elif cur_tag_list:
        payload["tagIds"] = cur_tag_list
    if "tagIds" in sent and changes.tagIds is None:
        ignored.append("tagIds")
        hints.append("to clear tags send tagIds=[]")
    current_values = {
        "milestoneId": _dict(current.get("milestone")).get("id"),
        "dueDate": current.get("dueDate"),
    }
    for key in ("milestoneId", "dueDate"):
        value = getattr(changes, key)
        if value is not None:
            payload[key] = value
        elif key in sent:
            if current_values[key]:
                raise InputError(
                    f"changes.{key}=null is refused while the task has a value there: a null reads the same whether "
                    "the caller meant to clear it or the client filled an untouched field. Omit the key to keep the "
                    "current value."
                )
            ignored.append(key)
            hints.append(f"{key} was already empty, so there was nothing to clear")
        elif current_values[key]:
            payload[key] = current_values[key]
    if changes.dueDateFlag is not None:
        payload["dueDateFlag"] = changes.dueDateFlag
    elif current.get("dueDateFlag") is not None:
        payload["dueDateFlag"] = current.get("dueDateFlag")
    if "parentPostId" in sent:
        ignored.append("parentPostId")
        hints.append("the parent task is unchanged; detach it with task_clear_parent")
    if sent_body is not None:
        payload["body"] = {"mimeType": new_mime, "content": sent_body}
    payload = {k: v for k, v in payload.items() if v is not None}

    result = await ctx.http.put(task_path(pid, tid), json=payload)

    # 27. after success
    ctx.ledger.forget(READ_KIND, tid)
    if new_content is not None:
        ctx.ledger.forget(HIDDEN_KIND, tid)
        ctx.ledger.clear_rejections(tid)
    if tags_touched:
        ctx.ledger.clear_rejections(f"{tid}:tagIds")
        ctx.ledger.clear_rejections(f"{tid}:tagIds:resolved")
    touched_sides = set(caller_sides)
    for sides in (args.add_users, args.remove_users):
        for side in ("to", "cc"):
            if sides is not None and getattr(sides, side):
                touched_sides.add(side)
    for side in touched_sides:
        ctx.ledger.clear_rejections(f"{tid}:users:{side}")

    # 28. notices
    if source is not None:
        notices.append(source_notice(source))
    notices.extend(force_notices)
    if noop:
        notices.append(noop_body_notice("the task's current body"))
    if payload.get("dueDateFlag") is False and payload.get("dueDate"):
        notices.append(
            f"task_update dropped the due date ({payload['dueDate']}): the task PUT clears it whenever dueDateFlag is "
            "false and the payload carries a dueDate, which this merge always sends while the task has one. To set a "
            "due date send dueDate together with dueDateFlag=true; dueDate alone stays dropped while the flag is false."
        )
    if tags_touched:
        now = payload.get("tagIds", [])
        removed = [t for t in cur_tag_list if t not in now]
        added = [t for t in now if t not in cur_tag_list]
        if removed or added or tag_not_present:
            names = await _tag_names(ctx, pid)
            text = (
                f"task_update replaced tags: removed {_tag_list_text(removed, names)}, added "
                f"{_tag_list_text(added, names)}, now {_tag_list_text(now, names)}"
            )
            if tag_not_present:
                text += f"; not present, so nothing was removed for {_tag_list_text(tag_not_present, names)}"
            notices.append(text)
    for side in ("to", "cc"):
        if side not in side_override:
            continue
        before = [user_identity(u) for u in _side_of(current, side)]
        after = [user_identity(u) for u in payload["users"][side]]
        removed = [u for u in before if u not in after]
        added = [u for u in after if u not in before]
        if removed or added:
            notices.append(f"task_update replaced users.{side}: removed {removed}, added {added}")
    notices.extend(user_not_present)
    if ignored:
        notices.append(f"task_update left these at their current value: {', '.join(ignored)}; " + "; ".join(hints))
    notices.extend(label_notices)
    if sent_body is not None and is_markdown(new_mime) and has_risky_task_link_label(sent_body):
        try:
            stored, _ = _body_of(_dict(await ctx.http.get(task_path(pid, tid))))
            drift = post_write_label_drift_notice(sent_body, stored)
            if drift:
                notices.append(drift)
        except Exception:  # noqa: BLE001 - the write already succeeded
            log.warning("post-write label check failed for task %s", tid, exc_info=True)
    return Reply(data=ok_or(result), notices=notices)


# ---------------------------------------------------------------------------
# state, parent and move actions (B7: ownership always verified)


class TaskRefArgs(Args):
    url_params = frozenset({"task_id"})

    task_id: str = Field(description=_TASK_ID_DESC)
    project_id: str | None = Field(None, description=_PROJECT_ID_DESC)


class TaskSetWorkflowArgs(TaskRefArgs):
    workflow_id: str = Field(min_length=1, description="Target workflow id (workflow_list).")
    member_id: str | None = Field(
        None, description="organizationMemberId of one assignee: only that assignee's workflow changes."
    )


@tool(
    "task_set_workflow",
    kind="write",
    idempotent=False,
    description=(
        "Change a task's workflow (status), or with member_id the workflow of one assignee only. Workflow ids come "
        "from workflow_list. Use task_complete to simply mark the task done. Returns no task data."
    ),
)
async def task_set_workflow(ctx: Context, args: TaskSetWorkflowArgs) -> Reply:
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=True, tool="task_set_workflow")
    base = task_path(ref.project_id, ref.task_id)
    body = {"workflowId": args.workflow_id}
    member = _given(args.member_id)
    if member is None:
        result = await ctx.http.post(f"{base}/set-workflow", json=body)
    else:
        result = await ctx.http.put(f"{base}/to/{member}", json=body)
    forget_task_marks(ctx, ref.task_id)
    return Reply(data=ok_or(result))


@tool(
    "task_complete",
    kind="write",
    idempotent=False,
    description=(
        "Mark a task as done (its project's completed workflow). Use task_set_workflow for any other status. Returns "
        "no task data."
    ),
)
async def task_complete(ctx: Context, args: TaskRefArgs) -> Reply:
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=True, tool="task_complete")
    result = await ctx.http.post(f"{task_path(ref.project_id, ref.task_id)}/set-done")
    forget_task_marks(ctx, ref.task_id)
    return Reply(data=ok_or(result))


class TaskSetParentArgs(TaskRefArgs):
    url_params = frozenset({"task_id", "parent_task_id"})

    parent_task_id: str = Field(description="The parent task: id or Dooray task URL.")


@tool(
    "task_set_parent",
    kind="write",
    idempotent=False,
    description=(
        "Make a task a subtask of another task. This is the only way to change the parent (task_update cannot); use "
        "task_clear_parent to detach it. Returns no task data."
    ),
)
async def task_set_parent(ctx: Context, args: TaskSetParentArgs) -> Reply:
    parent = task_id_of(args.parent_task_id, tool="task_set_parent", param="parent_task_id")
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=True, tool="task_set_parent")
    result = await ctx.http.post(
        f"{task_path(ref.project_id, ref.task_id)}/set-parent-post", json={"parentPostId": parent}
    )
    forget_task_marks(ctx, ref.task_id)
    return Reply(data=ok_or(result))


@tool(
    "task_clear_parent",
    kind="write",
    idempotent=False,
    description=(
        "Detach a task from its parent so it becomes a top-level task. Calling it on a task without a parent fails "
        "with HTTP 400. Returns no task data."
    ),
)
async def task_clear_parent(ctx: Context, args: TaskRefArgs) -> Reply:
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=True, tool="task_clear_parent")
    try:
        result = await ctx.http.post(f"{task_path(ref.project_id, ref.task_id)}/set-parent-post", json={})
    except DoorayApiError as exc:
        if exc.status != 400:
            raise
        raise ToolError(
            "task_clear_parent failed with HTTP 400. The usual cause is that the task already has no parent; then "
            f"nothing changed and retrying fails the same way. Server said: {exc.api_message or exc}"
        ) from None
    forget_task_marks(ctx, ref.task_id)
    return Reply(data=ok_or(result))


class TaskMoveArgs(TaskRefArgs):
    target_project_id: str = Field(description="Id of the project to move the task to.")
    project_id: str | None = Field(None, description="The task's current project. " + _PROJECT_ID_DESC)


@tool(
    "task_move",
    kind="write",
    idempotent=False,
    description=(
        "Move a task to another project. The task keeps its task_id but gets a new task number there, and its old "
        "project path stops answering. Does not set a parent (task_set_parent afterwards). Returns no task data."
    ),
)
async def task_move(ctx: Context, args: TaskMoveArgs) -> Reply:
    target = args.target_project_id.strip()
    ref = await resolve_task(ctx, args.task_id, args.project_id, verify=True, tool="task_move")
    result = await ctx.http.post(f"{task_path(ref.project_id, ref.task_id)}/move", json={"targetProjectId": target})
    forget_task_marks(ctx, ref.task_id)
    return Reply(
        data=ok_or(result),
        notices=[
            "The task now has a NEW task number in the destination project (its task_id is unchanged), and the old "
            "project path answers 404 SERVICE_RESOURCE_POST_MOVED. Re-read with task_get before reusing a stored task "
            "number."
        ],
    )
