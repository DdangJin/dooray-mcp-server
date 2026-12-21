"""Project tools: projects, categories, workflows, members, member groups, templates, tags, milestones."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
from typing import Any, Literal

import httpx
from pydantic import AliasChoices, Field, PrivateAttr, model_validator

from ..context import Context
from ..errors import InputError, ResponseShapeError, ToolError
from ..registry import Args, NoArgs, tool
from ..reply import Reply, list_reply
from ..safety import check_id
from ..text import MARKDOWN, read_view, sanitize_for_prose, write_form
from ._tags import forget_project_tags, project_tags

log = logging.getLogger(__name__)

PROJECTS = "/project/v1/projects"
_PAGE_SIZE = 100
_MAX_PAGES = 1000
_MEMBER_NAME_KIND = "member_name"
_MEMBER_NAME_TTL = 3600.0
_NAME_LOOKUP_LIMIT = 10


def _base(project_id: str) -> str:
    return f"{PROJECTS}/{project_id}"


def _page_field(default: int = 0) -> Any:
    return Field(default, ge=0, description="Page number, counted from 0.")


def _size_field(default: int) -> Any:
    return Field(default, ge=1, le=100, description=f"Page size, 1 to 100 (default {default}).")


_PROJECT_ID = "Target project id."


def _written(result: Any, notices: list[str] | None = None) -> Reply:
    """D1: a write whose API result is empty answers with a small object."""
    return Reply(data=result if result is not None else {"ok": True}, notices=list(notices or []))


# ---------------------------------------------------------------------------
# projects


def _normalize_project(project: Any) -> Any:
    """A project whose wiki/drive feature is off carries {"id": null}; show it as null."""
    if not isinstance(project, dict):
        return project
    out = dict(project)
    for key in ("wiki", "drive"):
        part = out.get(key)
        if isinstance(part, dict) and "id" in part and part["id"] is None:
            out[key] = None
    return out


async def _mandatory_tag_groups(ctx: Context, project_id: str) -> list[dict[str, Any]]:
    """Mandatory tag groups of a project as [{group, tags: [{id, name}]}]; [] when none or when the read fails."""
    try:
        tags = await project_tags(ctx, project_id, refresh=True)
    except (ToolError, httpx.HTTPError) as exc:
        log.warning("mandatory tag group summary skipped: %s", type(exc).__name__)
        return []
    groups: dict[str, list[dict[str, Any]]] = {}
    for tag in tags:
        group = tag.get("tagGroup")
        if isinstance(group, dict) and group.get("mandatory") is True:
            groups.setdefault(str(group.get("name")), []).append({"id": tag.get("id"), "name": tag.get("name")})
    return [{"group": name, "tags": members} for name, members in groups.items()]


async def _with_tag_groups(ctx: Context, project: Any, project_id: str) -> Any:
    project = _normalize_project(project)
    if not isinstance(project, dict):
        return project
    groups = await _mandatory_tag_groups(ctx, project_id)
    return {**project, "mandatoryTagGroups": groups} if groups else project


# Each combination is read to its end: without `type` Dooray omits the personal workspaces, and with `type`
# alone the scope narrows to private, so the union of these three is what the caller can actually see.
_PROJECT_COMBOS: tuple[dict[str, str], ...] = (
    {},
    {"type": "private"},
    {"scope": "public", "type": "private"},
)


async def _iter_my_projects(ctx: Context):
    seen: set[Any] = set()
    for extra in _PROJECT_COMBOS:
        for page in range(_MAX_PAGES):
            rows = await ctx.http.get(PROJECTS, params={"member": "me", "page": page, "size": _PAGE_SIZE, **extra})
            if not isinstance(rows, list) or not rows:
                break
            for row in rows:
                if not isinstance(row, dict):
                    continue
                pid = row.get("id")
                if pid is not None:
                    if pid in seen:
                        continue
                    seen.add(pid)
                yield row
            if len(rows) < _PAGE_SIZE:
                break


class ProjectListArgs(Args):
    page: int | None = Field(
        None, ge=0, description="Page number, counted from 0. Slices the merged result when type and scope are omitted."
    )
    size: int | None = Field(None, ge=1, le=100, description="Page size, 1 to 100.")
    type: Literal["public", "private"] | None = Field(
        None, description="Project type filter. 'private' is the personal workspace (code like @usercode)."
    )
    scope: Literal["private", "public"] | None = Field(
        None, description="Visibility filter. 'private': members only; 'public': has at least one public permission."
    )


@tool(
    "project_list",
    kind="read",
    description=(
        "List the active projects you belong to, personal workspaces included. Omit both type and scope to get the "
        "complete list (personal and organization projects) in one call; page and size then only slice that merged "
        "list. With type or scope set, one filtered page is returned and you advance page yourself. Archived "
        "projects are not included. Returns project summaries, not tags, members or tasks."
    ),
)
async def project_list(ctx: Context, args: ProjectListArgs) -> Reply:
    if args.type is None and args.scope is None:
        rows = [_normalize_project(r) async for r in _iter_my_projects(ctx)]
        if args.page is not None or args.size is not None:
            window = args.size if args.size is not None else _PAGE_SIZE
            start = (args.page or 0) * window
            rows = rows[start : start + window]
        return Reply(data=rows)
    params: dict[str, Any] = {
        "member": "me",
        "page": args.page if args.page is not None else 0,
        "size": args.size if args.size is not None else _PAGE_SIZE,
        "type": args.type,
        "scope": args.scope,
    }
    rows, total = await ctx.http.get_page(PROJECTS, params=params)
    if isinstance(rows, list):
        rows = [_normalize_project(r) for r in rows]
    return list_reply(rows, total)


class ProjectGetArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)


@tool(
    "project_get",
    kind="read",
    description=(
        "Get one project's details by id, including its wiki and drive ids. When the project has mandatory tag "
        "groups the result carries mandatoryTagGroups: task_create needs at least one tag from every such group in "
        "tagIds. Does not list members, tags or tasks."
    ),
)
async def project_get(ctx: Context, args: ProjectGetArgs) -> Reply:
    result = await ctx.http.get(_base(args.project_id))
    if not isinstance(result, dict):
        raise ResponseShapeError("project_get: Unexpected response shape from the project detail endpoint.")
    return Reply(data=await _with_tag_groups(ctx, result, args.project_id))


class ProjectFindArgs(Args):
    code: str = Field(min_length=1, description="Project code to look for; a part of it is enough.")


def _norm(s: str) -> str:
    return re.sub(r"[-_\s]+", "", s.lower())


def _match_rank(wanted: str, code: str) -> int | None:
    """0 exact (case-insensitive), 1 equal ignoring - _ and spaces, 2 and 3 contained; None no match."""
    lw, lc = wanted.lower(), code.lower()
    if lw == lc:
        return 0
    nw, nc = _norm(wanted), _norm(code)
    if nw and nw == nc:
        return 1
    if nw and nw in nc:
        return 2
    if lw in lc:
        return 3
    return None


@tool(
    "project_find",
    kind="read",
    description=(
        "Find one of your active projects by its code and return its summary with the project id. Only one project "
        "is returned, so when you passed a partial code check the code in the result. Searches only projects you "
        "are an active member of (personal workspaces included); archived and non-member projects are not found. "
        "Carries mandatoryTagGroups like project_get. A miss is a plain message, not an error."
    ),
)
async def project_find(ctx: Context, args: ProjectFindArgs) -> Reply:
    best: dict[str, Any] | None = None
    best_rank = 99
    async with contextlib.aclosing(_iter_my_projects(ctx)) as projects:
        async for project in projects:
            rank = _match_rank(args.code, str(project.get("code") or ""))
            if rank is None or rank >= best_rank:
                continue
            best, best_rank = project, rank
            if rank == 0:
                break
    if best is None:
        return Reply(
            text=(
                f"No active project matches code '{sanitize_for_prose(args.code)}'. Only projects you are an active "
                "member of are searched; archived and non-member projects are not found."
            )
        )
    return Reply(data=await _with_tag_groups(ctx, best, str(best.get("id"))))


@tool(
    "project_category_list",
    kind="read",
    description=(
        "List the project categories defined on the Dooray admin page (id, name, order, parent category id). "
        "Does not list the projects inside a category."
    ),
)
async def project_category_list(ctx: Context, args: NoArgs) -> Reply:
    rows, total = await ctx.http.get_page("/project/v1/project-categories")
    if not isinstance(rows, list):
        raise ResponseShapeError("project_category_list: Unexpected response shape from the project category endpoint.")
    return list_reply(rows, total)


# ---------------------------------------------------------------------------
# workflows


class WorkflowName(Args):
    """A name in one locale."""

    locale: str = Field(description="Locale such as ko_KR, en_US, ja_JP or zh_CN.")
    name: str = Field(description="The status name in that locale.")


class WorkflowObj(Args):
    """A workflow (task status) definition."""

    name: str = Field(description="Status name.")
    order: int = Field(
        description="Position within the same class; look at the neighbouring values from workflow_list and "
        "choose a number between them."
    )
    workflow_class: Literal["backlog", "registered", "working", "closed"] = Field(
        validation_alias=AliasChoices("class", "workflow_class"),
        description="backlog, registered (to do), working (in progress) or closed (done). Sent as 'class'.",
    )
    names: list[WorkflowName] = Field(
        default_factory=list,
        description="Per-locale names. Merged per locale by the server, so omitting or emptying it never removes "
        "an existing locale name.",
    )


def _workflow_wire(w: WorkflowObj) -> dict[str, Any]:
    return {
        "name": w.name,
        "order": w.order,
        "names": [{"locale": n.locale, "name": n.name} for n in w.names],
        "class": w.workflow_class,
    }


class WorkflowListArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)


@tool(
    "workflow_list",
    kind="read",
    description=(
        "List a project's workflows (task statuses) with id, name, order, per-locale names and class: backlog "
        "(waiting), registered (to do), working (in progress) or closed (done). The ids are what task_set_workflow "
        "and task_list (workflow_ids) take. Does not list tasks."
    ),
)
async def workflow_list(ctx: Context, args: WorkflowListArgs) -> Reply:
    rows, total = await ctx.http.get_page(f"{_base(args.project_id)}/workflows")
    return list_reply(rows, total)


class WorkflowCreateArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    workflow: WorkflowObj = Field(description="The status to create: name, order and class are required.")


@tool(
    "workflow_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a workflow (task status) in a project. name, order and class are required; pick order from the "
        "neighbouring values of workflow_list. Creating a backlog status is not confirmed to work. Returns the API "
        "result, normally the new workflow's id."
    ),
)
async def workflow_create(ctx: Context, args: WorkflowCreateArgs) -> Reply:
    result = await ctx.http.post(f"{_base(args.project_id)}/workflows", json=_workflow_wire(args.workflow))
    return _written(result)


class WorkflowUpdateArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    workflow_id: str = Field(description="Workflow id to change (from workflow_list).")
    workflow: WorkflowObj = Field(description="The values after the change; name, order and class are all required.")


@tool(
    "workflow_update",
    kind="write",
    idempotent=True,
    description=(
        "Change a workflow's name, order, class or locale names. The current values are not re-read, so send name, "
        "order and class every time, repeating the ones you keep. names cannot delete a locale name: it is merged "
        "per locale. Returns the API result."
    ),
)
async def workflow_update(ctx: Context, args: WorkflowUpdateArgs) -> Reply:
    result = await ctx.http.put(
        f"{_base(args.project_id)}/workflows/{args.workflow_id}", json=_workflow_wire(args.workflow)
    )
    return _written(result)


class WorkflowDeleteArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    workflow_id: str = Field(description="Workflow id to delete.")
    move_tasks_to: str = Field(
        description="Workflow id that receives the tasks now in the deleted status (from workflow_list)."
    )


@tool(
    "workflow_delete",
    kind="destructive",
    idempotent=False,
    description=(
        "Delete a workflow (task status) and move the tasks in it to the status given by move_tasks_to. The "
        "deletion cannot be undone. Returns the API result."
    ),
)
async def workflow_delete(ctx: Context, args: WorkflowDeleteArgs) -> Reply:
    check_id("move_tasks_to", args.move_tasks_to, tool="workflow_delete")
    result = await ctx.http.post(
        f"{_base(args.project_id)}/workflows/{args.workflow_id}/delete",
        json={"toBeWorkflowId": args.move_tasks_to},
    )
    return _written(result)


# ---------------------------------------------------------------------------
# members


async def _member_names(ctx: Context, member_ids: list[Any]) -> dict[str, str | None]:
    """Display names for organization member ids (the project member API gives none): one lookup per distinct id,
    at most ten at a time; a failed lookup gives None and is not cached."""
    unique = list(dict.fromkeys(i for i in member_ids if isinstance(i, str) and i))
    names: dict[str, str | None] = {}
    todo: list[str] = []
    for member_id in unique:
        cached = ctx.ledger.recall(_MEMBER_NAME_KIND, member_id)
        if cached is not None:
            names[member_id] = cached
        else:
            todo.append(member_id)
    gate = asyncio.Semaphore(_NAME_LOOKUP_LIMIT)

    async def lookup(member_id: str) -> tuple[str, str | None]:
        async with gate:
            try:
                result = await ctx.http.get(f"/common/v1/members/{member_id}")
            except (ToolError, httpx.HTTPError) as exc:
                log.warning("member name lookup failed: %s", type(exc).__name__)
                return member_id, None
        name = result.get("name") if isinstance(result, dict) else None
        if isinstance(name, str) and name:
            ctx.ledger.remember(_MEMBER_NAME_KIND, member_id, name, ttl=_MEMBER_NAME_TTL)
            return member_id, name
        return member_id, None

    for member_id, name in await asyncio.gather(*(lookup(m) for m in todo)):
        names[member_id] = name
    return names


async def _named_members(ctx: Context, rows: list[Any]) -> list[Any]:
    names = await _member_names(ctx, [r.get("organizationMemberId") for r in rows if isinstance(r, dict)])
    return [{**r, "name": names.get(r.get("organizationMemberId"))} if isinstance(r, dict) else r for r in rows]


class ProjectMemberListArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    page: int = _page_field()
    size: int = _size_field(20)
    roles: str | None = Field(
        None, description="Role filter: 'admin', 'member' or 'admin,member'. Omit for every role."
    )


@tool(
    "project_member_list",
    kind="read",
    description=(
        "List a project's members with their role (admin, member, postuser or leaver), optionally filtered by "
        "roles. The Dooray API gives no names, so each member's name is looked up separately and is null when "
        "that lookup failed. Does not list member groups."
    ),
)
async def project_member_list(ctx: Context, args: ProjectMemberListArgs) -> Reply:
    rows, total = await ctx.http.get_page(
        f"{_base(args.project_id)}/members",
        params={"page": args.page, "size": args.size, "roles": args.roles or None},
    )
    if isinstance(rows, list):
        rows = await _named_members(ctx, rows)
    return list_reply(rows, total)


class ProjectMemberGetArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    member_id: str = Field(description="Organization member id (find it by name with member_search).")


@tool(
    "project_member_get",
    kind="read",
    description=(
        "Get one project member's role by organization member id; the name is looked up separately and is null "
        "when that lookup failed. Fails when the person is not a member of the project."
    ),
)
async def project_member_get(ctx: Context, args: ProjectMemberGetArgs) -> Reply:
    result = await ctx.http.get(f"{_base(args.project_id)}/members/{args.member_id}")
    if isinstance(result, dict):
        result = (await _named_members(ctx, [result]))[0]
    return Reply(data=result)


class ProjectMemberAddArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    member_id: str = Field(description="Organization member id to add (find it with member_search).")
    role: Literal["admin", "member"] = Field("member", description="Role to grant.")


@tool(
    "project_member_add",
    kind="write",
    idempotent=True,
    description=(
        "Add an organization member to a project as a member or an admin. What happens when the person is already "
        "a member is not confirmed. Returns the API result."
    ),
)
async def project_member_add(ctx: Context, args: ProjectMemberAddArgs) -> Reply:
    result = await ctx.http.post(
        f"{_base(args.project_id)}/members",
        json={"organizationMemberId": args.member_id, "role": args.role},
    )
    return _written(result)


class MemberGroupListArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    page: int = _page_field()
    size: int = _size_field(20)


@tool(
    "member_group_list",
    kind="read",
    description=(
        "List a project's member groups (id, code, project). Group members are not part of the list: read one "
        "group with member_group_get."
    ),
)
async def member_group_list(ctx: Context, args: MemberGroupListArgs) -> Reply:
    rows, total = await ctx.http.get_page(
        f"{_base(args.project_id)}/member-groups", params={"page": args.page, "size": args.size}
    )
    if not isinstance(rows, list):
        raise ResponseShapeError(
            "member_group_list: Unexpected response shape from the member group endpoint: expected a list."
        )
    if rows and isinstance(rows[0], list):  # the endpoint wraps the list one level deeper: [[{...}]]
        rows = rows[0]
    return list_reply(rows, total)


class MemberGroupGetArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    member_group_id: str = Field(description="Member group id (from member_group_list).")


@tool(
    "member_group_get",
    kind="read",
    description=(
        "Get one member group with its members (id and name). The group id is what tasks and templates take as "
        "projectMemberGroupId."
    ),
)
async def member_group_get(ctx: Context, args: MemberGroupGetArgs) -> Reply:
    result = await ctx.http.get(f"{_base(args.project_id)}/member-groups/{args.member_group_id}")
    if not isinstance(result, dict):
        raise ResponseShapeError(
            "member_group_get: Unexpected response shape from the member group endpoint: expected an object."
        )
    return Reply(data=result)


# ---------------------------------------------------------------------------
# templates

_SNAKE_TO_CAMEL = {
    "template_name": "templateName",
    "due_date": "dueDate",
    "due_date_flag": "dueDateFlag",
    "milestone_id": "milestoneId",
    "tag_ids": "tagIds",
    "is_default": "isDefault",
}


class _MemberRef(Args):
    organizationMemberId: str = Field(description="Organization member id.")


class _EmailRef(Args):
    emailAddress: str = Field(description="Email address of the external user.")
    name: str | None = Field(None, description="Display name (optional).")


class _GroupRef(Args):
    projectMemberGroupId: str = Field(description="Project member group id (from member_group_list).")


class TemplateUser(Args):
    """One assignee or reference: member, emailUser or group."""

    type: Literal["member", "emailUser", "group"] = Field(description="Which of the three objects below is set.")
    member: _MemberRef | None = Field(None, description="Set when type is 'member'.")
    emailUser: _EmailRef | None = Field(None, description="Set when type is 'emailUser'.")
    group: _GroupRef | None = Field(None, description="Set when type is 'group'.")

    @model_validator(mode="after")
    def _needs_matching_object(self) -> TemplateUser:
        if getattr(self, self.type) is None:
            raise ValueError(f"type '{self.type}' needs a '{self.type}' object")
        return self


class TemplateUsers(Args):
    """Assignees (to) and references (cc)."""

    to: list[TemplateUser] | None = Field(None, description="Assignees. Replaces the whole side when given.")
    cc: list[TemplateUser] | None = Field(None, description="References. Replaces the whole side when given.")


class TemplateText(Args):
    """A body or guide text."""

    mimeType: Literal["text/x-markdown", "text/html"] | None = Field(
        None, description="'text/x-markdown' (default) or 'text/html'."
    )
    content: str | None = Field(None, description="The text. Required: a body or guide without it is refused.")


class TemplateObj(Args):
    """A task template. camelCase keys are canonical; template_name, due_date, due_date_flag, milestone_id,
    tag_ids and is_default are accepted as spellings of the same keys."""

    templateName: str | None = Field(None, description="Template name. Required to create; optional to update.")
    users: TemplateUsers | None = Field(None, description="Assignees and references.")
    body: TemplateText | None = Field(None, description="Task body.")
    guide: TemplateText | None = Field(None, description="Writing guide shown to the author.")
    subject: str | None = Field(None, description="Task subject.")
    dueDate: str | None = Field(None, description="Due date, ISO 8601.")
    dueDateFlag: bool | None = Field(None, description="Whether the template sets a due date.")
    milestoneId: str | None = Field(None, description="Milestone id.")
    tagIds: list[str] | None = Field(
        None, description="Numeric tag ids only (names are not resolved here; see tag_list)."
    )
    isDefault: bool | None = Field(None, description="Whether this is the project's default template.")
    priority: Literal["highest", "high", "normal", "low", "lowest", "none"] | None = Field(
        None, description="Task priority."
    )

    _spelling: dict[str, str] = PrivateAttr(default_factory=dict)

    @model_validator(mode="wrap")
    @classmethod
    def _canonical_keys(cls, data: Any, handler: Any) -> Any:
        spelling: dict[str, str] = {}
        if isinstance(data, dict):
            fixed: dict[str, Any] = {}
            for key, value in data.items():
                canon = _SNAKE_TO_CAMEL.get(key, key)
                if canon in fixed:
                    raise ValueError(f"'{canon}' was given twice ({spelling[canon]} and {key})")
                fixed[canon] = value
                spelling[canon] = key
            data = fixed
        obj = handler(data)
        if isinstance(obj, cls):
            obj._spelling = spelling
        return obj


def _user_wire(user: TemplateUser) -> dict[str, Any]:
    sub = getattr(user, user.type)
    return {"type": user.type, user.type: sub.model_dump(exclude_none=True)}


def _identity(ref: Any) -> str:
    """member:<id>, emailUser:<address>, group:<id>; <type>:? when unknown."""
    if not isinstance(ref, dict):
        return "?:?"
    kind = ref.get("type")
    sub = ref.get(kind) if isinstance(kind, str) else None
    key = {"member": "organizationMemberId", "emailUser": "emailAddress", "group": "projectMemberGroupId"}.get(
        kind if isinstance(kind, str) else ""
    )
    value = sub.get(key) if isinstance(sub, dict) and key else None
    return f"{kind}:{value}" if value else f"{kind}:?"


def _reduce_current_user(item: Any) -> Any:
    """A user as the template GET returns it, cut down to the identity the PUT wants."""
    if not isinstance(item, dict):
        return item
    kind = item.get("type")
    sub = item.get(kind) if isinstance(kind, str) else None
    if kind == "member" and isinstance(sub, dict):
        return {"type": kind, "member": {"organizationMemberId": sub.get("organizationMemberId")}}
    if kind == "emailUser" and isinstance(sub, dict):
        mail = {"emailAddress": sub.get("emailAddress")}
        if sub.get("name"):
            mail["name"] = sub["name"]
        return {"type": kind, "emailUser": mail}
    if kind == "group" and isinstance(sub, dict):
        return {"type": kind, "group": {"projectMemberGroupId": sub.get("projectMemberGroupId")}}
    return {"type": kind} if kind else item


def _text_wire(tool_name: str, part_name: str, part: TemplateText | None) -> dict[str, Any] | None:
    if part is None:
        return None
    if part.content is None:
        raise InputError(
            f"{tool_name}: template.{part_name} must carry a 'content' string; a mimeType-only {part_name} is refused."
        )
    mime = part.mimeType or MARKDOWN
    return {"mimeType": mime, "content": write_form(part.content, mime)}


def _template_view(template: Any) -> Any:
    """Caller-facing template: markdown body and guide get their escaped tildes restored."""
    if not isinstance(template, dict):
        return template
    out = dict(template)
    for key in ("body", "guide"):
        part = out.get(key)
        if isinstance(part, dict) and isinstance(part.get("content"), str) and part["content"]:
            out[key] = {**part, "content": read_view(part["content"], part.get("mimeType"), inline=False)}
    return out


class TemplateListArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    page: int = _page_field()
    size: int = _size_field(20)


@tool(
    "template_list",
    kind="read",
    description=("List a project's task templates. The list carries no body or guide: read those with template_get."),
)
async def template_list(ctx: Context, args: TemplateListArgs) -> Reply:
    rows, total = await ctx.http.get_page(
        f"{_base(args.project_id)}/templates", params={"page": args.page, "size": args.size}
    )
    if isinstance(rows, list):
        rows = [_template_view(r) for r in rows]
    return list_reply(rows, total)


class TemplateGetArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    template_id: str = Field(description="Template id (from template_list).")
    interpolation: bool = Field(False, description="Replace macros such as ${year} in the text with actual values.")


@tool(
    "template_get",
    kind="read",
    description=(
        "Get one task template with its body and guide, assignees, tags, milestone and due date. Set "
        "interpolation to receive macros such as ${year} already filled in."
    ),
)
async def template_get(ctx: Context, args: TemplateGetArgs) -> Reply:
    result = await ctx.http.get(
        f"{_base(args.project_id)}/templates/{args.template_id}",
        params={"interpolation": True if args.interpolation else None},
    )
    return Reply(data=_template_view(result))


class TemplateCreateArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    template: TemplateObj = Field(description="The template to create; templateName is required.")


@tool(
    "template_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a task template in a project. templateName is required; body and guide need a content string. "
        "tagIds takes numeric tag ids only (check them with tag_list). A users object sets both sides, an omitted "
        "side being empty. Returns the API result, normally the new template's id."
    ),
)
async def template_create(ctx: Context, args: TemplateCreateArgs) -> Reply:
    t = args.template
    if not t.templateName:
        raise InputError("template_create: template.templateName is required to create a template.")
    payload: dict[str, Any] = {"templateName": t.templateName}
    if t.users is not None:
        payload["users"] = {
            "to": [_user_wire(u) for u in t.users.to or []],
            "cc": [_user_wire(u) for u in t.users.cc or []],
        }
    for key in ("body", "guide"):
        wire = _text_wire("template_create", key, getattr(t, key))
        if wire is not None:
            payload[key] = wire
    for key in ("subject", "dueDate", "dueDateFlag", "milestoneId", "tagIds", "priority"):
        value = getattr(t, key)
        if value is not None:
            payload[key] = value
    payload["isDefault"] = t.isDefault if t.isDefault is not None else False
    result = await ctx.http.post(f"{_base(args.project_id)}/templates", json=payload)
    return _written(result)


class TemplateUpdateArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    template_id: str = Field(description="Template id to change.")
    template: TemplateObj = Field(
        description="Only the fields to change; templateName may be omitted. tagIds and users.to/users.cc are the "
        "complete final lists, not additions. A null value is ignored, it never clears a field."
    )


async def _tag_label_map(ctx: Context, project_id: str) -> dict[str, str]:
    try:
        tags = await project_tags(ctx, project_id)
    except (ToolError, httpx.HTTPError):
        return {}
    return {str(t.get("id")): sanitize_for_prose(t.get("name", "")) for t in tags if t.get("id") is not None}


def _labelled(ids: list[str], names: dict[str, str]) -> str:
    return "[" + ", ".join(f"{i} ({names[i]})" if i in names else i for i in ids) + "]"


def _diff(before: list[str], after: list[str]) -> tuple[list[str], list[str]]:
    removed = [x for x in dict.fromkeys(before) if x not in after]
    added = [x for x in dict.fromkeys(after) if x not in before]
    return removed, added


def _null_ignored(t: TemplateObj) -> list[str]:
    labels: list[str] = []
    for canon in type(t).model_fields:
        if canon not in t.model_fields_set:
            continue
        spelled = t._spelling.get(canon, canon)
        value = getattr(t, canon)
        if value is None:
            labels.append("users (no 'to'/'cc' key)" if canon == "users" else spelled)
        elif canon == "users":
            sides = t.users.model_fields_set  # type: ignore[union-attr]
            if not ({"to", "cc"} & sides):
                labels.append("users (no 'to'/'cc' key)")
            else:
                labels.extend(f"users.{s}" for s in ("to", "cc") if s in sides and getattr(t.users, s) is None)
    return labels


@tool(
    "template_update",
    kind="write",
    idempotent=True,
    description=(
        "Update a task template; fields you omit keep their current value. The template is read first and tagIds, "
        "milestoneId, dueDate, isDefault, templateName and each users side you leave out are filled from it, "
        "because Dooray would otherwise erase them. tagIds and users.to/users.cc are replaced by what you send: "
        "pass the complete final list. A null is ignored, never a clear. Fails without writing when the read "
        "fails. Returns the API result plus notices listing what was replaced."
    ),
)
async def template_update(ctx: Context, args: TemplateUpdateArgs) -> Reply:
    t = args.template
    body = _text_wire("template_update", "body", t.body)
    guide = _text_wire("template_update", "guide", t.guide)
    pid = args.project_id
    current = await ctx.http.get(f"{_base(pid)}/templates/{args.template_id}")
    if not isinstance(current, dict):
        raise ResponseShapeError(
            "template_update: Unexpected response shape from the template endpoint; nothing was changed."
        )

    payload: dict[str, Any] = {}
    name = t.templateName if t.templateName is not None else current.get("templateName")
    if name is not None:
        payload["templateName"] = name
    for key, value in (("body", body), ("guide", guide)):
        if value is not None:
            payload[key] = value
    for key in ("subject", "dueDateFlag", "priority"):
        value = getattr(t, key)
        if value is not None:
            payload[key] = value

    cur_tags = [str(x["id"]) for x in current.get("tags") or [] if isinstance(x, dict) and x.get("id") is not None]
    payload["tagIds"] = list(t.tagIds) if t.tagIds is not None else cur_tags
    milestone = current.get("milestone")
    milestone_id = t.milestoneId
    if milestone_id is None and isinstance(milestone, dict):
        milestone_id = milestone.get("id")
    if milestone_id is not None:
        payload["milestoneId"] = milestone_id
    due = t.dueDate if t.dueDate is not None else current.get("dueDate")
    if due is not None:
        payload["dueDate"] = due
    is_default = t.isDefault if t.isDefault is not None else current.get("isDefault")
    if is_default is not None:
        payload["isDefault"] = is_default

    side_changes: list[tuple[str, list[str], list[str]]] = []
    if t.users is not None:
        cur_users = current.get("users") if isinstance(current.get("users"), dict) else {}
        merged: dict[str, list[Any]] = {}
        for side in ("to", "cc"):
            given = getattr(t.users, side)
            before = [_reduce_current_user(i) for i in cur_users.get(side) or []]
            merged[side] = [_user_wire(u) for u in given] if given is not None else before
            side_changes.append((side, [_identity(i) for i in before], [_identity(i) for i in merged[side]]))
        payload["users"] = merged

    result = await ctx.http.put(f"{_base(pid)}/templates/{args.template_id}", json=payload)

    notices: list[str] = []
    if set(cur_tags) != set(payload["tagIds"]):
        names = await _tag_label_map(ctx, pid)
        removed, added = _diff(cur_tags, payload["tagIds"])
        parts = []
        if removed:
            parts.append(f"removed {_labelled(removed, names)}")
        if added:
            parts.append(f"added {_labelled(added, names)}")
        parts.append(f"now {_labelled(list(dict.fromkeys(payload['tagIds'])), names)}")
        notices.append(f"template_update replaced tags: {', '.join(parts)}.")
    for side, before, after in side_changes:
        if set(before) == set(after):
            continue
        removed, added = _diff(before, after)
        parts = []
        if removed:
            parts.append(f"removed [{', '.join(removed)}]")
        if added:
            parts.append(f"added [{', '.join(added)}]")
        notices.append(f"template_update replaced users.{side}: {', '.join(parts)}.")
    ignored = _null_ignored(t)
    if ignored:
        notices.append(
            "template_update left these at their current value (a null is ignored, it does not clear): "
            f"{', '.join(ignored)}."
        )
    return _written(result, notices)


class TemplateDeleteArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    template_id: str = Field(description="Template id to delete.")


@tool(
    "template_delete",
    kind="destructive",
    idempotent=False,
    description="Delete a task template from a project. The deletion cannot be undone. Returns the API result.",
)
async def template_delete(ctx: Context, args: TemplateDeleteArgs) -> Reply:
    result = await ctx.http.delete(f"{_base(args.project_id)}/templates/{args.template_id}")
    return _written(result)


# ---------------------------------------------------------------------------
# tags


class TagListArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    page: int = _page_field()
    size: int = _size_field(100)


@tool(
    "tag_list",
    kind="read",
    description=(
        "List a project's tags with color and tag group. A tag in a group is named 'group: tag'. Tags of a "
        "mandatory group (tagGroup.mandatory=true) must be covered, at least one per group, in the tagIds of "
        "task_create. Projects with more than 100 tags need page advanced."
    ),
)
async def tag_list(ctx: Context, args: TagListArgs) -> Reply:
    rows, total = await ctx.http.get_page(
        f"{_base(args.project_id)}/tags", params={"page": args.page, "size": args.size}
    )
    return list_reply(rows, total)


class TagGetArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    tag_id: str = Field(description="Tag id (from tag_list).")


@tool(
    "tag_get",
    kind="read",
    description="Get one tag's name, color and tag group (null when the tag has no group).",
)
async def tag_get(ctx: Context, args: TagGetArgs) -> Reply:
    return Reply(data=await ctx.http.get(f"{_base(args.project_id)}/tags/{args.tag_id}"))


class TagCreateArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    name: str = Field(min_length=1, description="Tag name; 'group:tag' (colon, no space) puts it in a group.")
    color: str = Field("ffffff", pattern=r"^[0-9a-fA-F]{6}$", description="Tag color as six hex digits without '#'.")


@tool(
    "tag_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a tag in a project. Write 'group:tag' (no space after the colon) to put it in a tag group; reads "
        "show 'group: tag' with a space, and whether pasting that read form also assigns the group is not "
        "confirmed. A group's mandatory and select-one flags are set with tag_group_update. Renaming, recoloring "
        "and deleting tags is not supported: do it in the Dooray web UI. Returns the API result, normally the new "
        "tag's id."
    ),
)
async def tag_create(ctx: Context, args: TagCreateArgs) -> Reply:
    result = await ctx.http.post(f"{_base(args.project_id)}/tags", json={"name": args.name, "color": args.color})
    return _written(result)


class TagGroupUpdateArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    tag_group_id: str = Field(description="Tag group id: tagGroup.id of a tag in tag_list.")
    mandatory: bool | None = Field(
        None, description="true: every new task must carry a tag of this group. Omitted, left unchanged."
    )
    select_one: bool | None = Field(
        None, description="true: a task may carry only one tag of this group. Omitted, left unchanged."
    )


@tool(
    "tag_group_update",
    kind="write",
    idempotent=True,
    description=(
        "Set a project tag group's mandatory and/or select-one flag; a flag that is not passed keeps its value. The "
        "group must have at least one tag (groups are found through tag_list). Cannot rename the group or change "
        "its tags. Returns the flags before and after."
    ),
)
async def tag_group_update(ctx: Context, args: TagGroupUpdateArgs) -> Reply:
    tool_name = "tag_group_update"
    body: dict[str, bool] = {}
    if args.mandatory is not None:
        body["mandatory"] = args.mandatory
    if args.select_one is not None:
        body["selectOne"] = args.select_one
    if not body:
        raise InputError(f"{tool_name}: Pass mandatory or select_one (or both); nothing was sent.")
    gid = args.tag_group_id.strip()
    tags = await project_tags(ctx, args.project_id, refresh=True)
    group = next(
        (t["tagGroup"] for t in tags if isinstance(t.get("tagGroup"), dict) and str(t["tagGroup"].get("id")) == gid),
        None,
    )
    if group is None:
        raise InputError(
            f"{tool_name}: No tag of project '{args.project_id}' belongs to tag group '{gid}', so it was not updated. "
            "Find the group id as tagGroup.id in tag_list."
        )
    before = {"mandatory": group.get("mandatory"), "selectOne": group.get("selectOne")}
    try:
        await ctx.http.put(f"{_base(args.project_id)}/tag-groups/{gid}", json=body)
    finally:
        forget_project_tags(ctx, args.project_id)
    return Reply(
        data={"tagGroupId": gid, "name": group.get("name"), "before": before, "after": {**before, **body}}
    )


# ---------------------------------------------------------------------------
# milestones

_DATE_NOTE = "Format YYYY-MM-DD+HH:MM, the UTC offset right after the date (for example 2026-01-01+09:00)."


class MilestoneListArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    page: int = _page_field()
    size: int = _size_field(100)
    status: Literal["open", "closed"] = Field("open", description="Milestone status to list.")


@tool(
    "milestone_list",
    kind="read",
    description=(
        "List a project's milestones with status and period. Only open ones are listed by default: read the closed "
        "ones with status=closed."
    ),
)
async def milestone_list(ctx: Context, args: MilestoneListArgs) -> Reply:
    rows, total = await ctx.http.get_page(
        f"{_base(args.project_id)}/milestones",
        params={"page": args.page, "size": args.size, "status": args.status},
    )
    return list_reply(rows, total)


class MilestoneGetArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    milestone_id: str = Field(description="Milestone id (from milestone_list).")


@tool(
    "milestone_get",
    kind="read",
    description="Get one milestone's status and period (startedAt, endedAt, closedAt, createdAt, updatedAt).",
)
async def milestone_get(ctx: Context, args: MilestoneGetArgs) -> Reply:
    return Reply(data=await ctx.http.get(f"{_base(args.project_id)}/milestones/{args.milestone_id}"))


class MilestoneCreateArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    name: str = Field(min_length=1, description="Milestone name.")
    started_at: str = Field(description="Start date. " + _DATE_NOTE)
    ended_at: str = Field(description="End date. " + _DATE_NOTE)


@tool(
    "milestone_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a milestone in a project. The dates are passed to Dooray as given; only the form "
        "YYYY-MM-DD+HH:MM (for example 2026-01-01+09:00) is confirmed to work. Returns the API result, normally "
        "the new milestone's id."
    ),
)
async def milestone_create(ctx: Context, args: MilestoneCreateArgs) -> Reply:
    result = await ctx.http.post(
        f"{_base(args.project_id)}/milestones",
        json={"name": args.name, "startedAt": args.started_at, "endedAt": args.ended_at},
    )
    return _written(result)


class MilestoneUpdateArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    milestone_id: str = Field(description="Milestone id to change.")
    name: str | None = Field(None, description="New name.")
    status: Literal["open", "closed"] | None = Field(None, description="New status; 'closed' closes the milestone.")
    started_at: str | None = Field(None, description="New start date. " + _DATE_NOTE)
    ended_at: str | None = Field(None, description="New end date. " + _DATE_NOTE)


@tool(
    "milestone_update",
    kind="write",
    idempotent=True,
    description=(
        "Change a milestone's name, status or period; at least one of name, status, started_at, ended_at is "
        "required. Omitted fields keep their current values: the tool reads the milestone first and sends all four "
        "fields, because the API refuses an update without status. Returns the API result."
    ),
)
async def milestone_update(ctx: Context, args: MilestoneUpdateArgs) -> Reply:
    payload = {
        key: value
        for key, value in (
            ("name", args.name),
            ("status", args.status),
            ("startedAt", args.started_at),
            ("endedAt", args.ended_at),
        )
        if value is not None
    }
    if not payload:
        raise InputError("milestone_update needs at least one of name, status, started_at or ended_at to change.")
    path = f"{_base(args.project_id)}/milestones/{args.milestone_id}"
    current = await ctx.http.get(path) or {}
    body = {key: current.get(key) for key in ("name", "status", "startedAt", "endedAt") if current.get(key) is not None}
    body.update(payload)
    result = await ctx.http.put(path, json=body)
    return _written(result)


class MilestoneDeleteArgs(Args):
    project_id: str = Field(description=_PROJECT_ID)
    milestone_id: str = Field(description="Milestone id to delete.")


@tool(
    "milestone_delete",
    kind="destructive",
    idempotent=False,
    description=(
        "Delete a milestone from a project. The deletion cannot be undone, and what happens to tasks attached to "
        "it is not confirmed. Returns the API result."
    ),
)
async def milestone_delete(ctx: Context, args: MilestoneDeleteArgs) -> Reply:
    result = await ctx.http.delete(f"{_base(args.project_id)}/milestones/{args.milestone_id}")
    return _written(result)
