"""Common and address-book tools: clock, organization members, incoming hooks and personal contacts."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import Field

from ..context import Context
from ..errors import DoorayApiError, ResponseShapeError, ToolError
from ..registry import Args, NoArgs, tool
from ..reply import Reply, list_reply
from ..safety import check_id

_MEMBERS = "/common/v1/members"
_HOOKS = "/common/v1/incoming-hooks"
_CONTACTS = "/contacts/v1/contacts"

_INT64_MAX = 2**63 - 1
_PAGING_NOTE = (
    "The result is a list of up to `size` items; when exactly `size` items come back, request the next page."
)
_HOOK_LIMIT_NOTE = (
    "Note: depending on the API token's permissions this endpoint may answer HTTP 500 "
    "(observed for the incoming-hook endpoints)."
)


# ---------------------------------------------------------------------------
# time


@tool(
    "time_now",
    kind="read",
    idempotent=True,
    description=(
        "Return the current local date and time of the machine running this server as an ISO 8601 string with a "
        "UTC offset and second precision (for example 2026-12-21T14:05:09+09:00). Use it to resolve relative "
        "dates such as 'today' or 'next week' before building time ranges for other tools. Makes no Dooray API call."
    ),
)
async def time_now(ctx: Context, args: NoArgs) -> Reply:
    return Reply(text=datetime.now().astimezone().isoformat(timespec="seconds"))


# ---------------------------------------------------------------------------
# members


class MemberGetArgs(Args):
    member_id: str | None = Field(
        None,
        description=(
            "organizationMemberId (digits only), as found in message senders, task assignees and project members. "
            "Omit it to read the token owner's own record."
        ),
    )


def _member_id_or_none(raw: str | None) -> str | None:
    value = (raw or "").strip()
    if not value:
        return None
    if not (value.isascii() and value.isdigit()):
        raise ToolError(
            "member_get: member_id must be ASCII digits only (an organizationMemberId). "
            "To find a member by name use member_search."
        )
    stripped = value.lstrip("0") or "0"
    if len(stripped) > 19 or int(stripped) > _INT64_MAX:
        raise ToolError(
            "member_get: member_id exceeds the largest possible organizationMemberId (2^63-1). "
            "Copy the id from a tool result, or use member_search."
        )
    return value


@tool(
    "member_get",
    kind="read",
    description=(
        "Read one organization member (name, userCode, nickname, e-mail, locale, time zone) by organizationMemberId; "
        "without member_id it returns the member record of the API token's owner, which is how to learn your own "
        "member id. Use member_search to find an id from a name. Does not return the member's projects, tasks or "
        "calendar."
    ),
)
async def member_get(ctx: Context, args: MemberGetArgs) -> Reply:
    member_id = _member_id_or_none(args.member_id)
    if member_id is None:
        result = await ctx.http.get(f"{_MEMBERS}/me")
        if not isinstance(result, dict) or not result:
            raise ToolError(
                "member_get: the API returned no member record for the current token. "
                "Retry, or look the person up with member_search."
            )
        return Reply(data=result)
    check_id("member_id", member_id, tool="member_get")
    try:
        result = await ctx.http.get(f"{_MEMBERS}/{member_id}")
    except DoorayApiError as exc:
        if exc.status == 404:
            raise ToolError(
                "member_get: no member exists for this member_id. Copy the id from a tool result "
                "(message sender, task assignee, project member) or find it with member_search."
            ) from exc
        raise
    return Reply(data=result)


class MemberSearchArgs(Args):
    name: str = Field(
        description="Part of the member's name; matching is by substring, so a short term returns several people."
    )
    page: int = Field(0, ge=0, description="Zero-based page number.")
    size: int = Field(20, ge=1, description="Page size. " + _PAGING_NOTE)


@tool(
    "member_search",
    kind="read",
    description=(
        "Search organization members by part of their name to find an organizationMemberId for assignee, mention "
        "or messenger arguments of other tools. Returns a list of member records (empty when nothing matches); "
        "it does not search by e-mail or userCode. Use member_get without arguments for your own record."
    ),
)
async def member_search(ctx: Context, args: MemberSearchArgs) -> Reply:
    if not args.name.strip():
        raise ToolError(
            "member_search: name is empty. Pass part of the person's name; to read your own record call "
            "member_get without arguments."
        )
    result, total = await ctx.http.get_page(
        _MEMBERS, params={"name": args.name, "page": args.page, "size": args.size}
    )
    return list_reply(result, total)


# ---------------------------------------------------------------------------
# incoming hooks


class HookCreateArgs(Args):
    name: str = Field(description="Bot name shown in Dooray for messages sent through the hook.")
    service_type: Literal["github", "jenkins", "trello", "newrelic", "jira", "bitbucket", "ifttt", "incoming"] = (
        Field(description="Kind of external service that will post to the hook.")
    )
    project_ids: list[str] = Field(description="Ids of the projects the hook posts into.")


@tool(
    "hook_create",
    kind="write",
    idempotent=False,
    description=(
        "Create an incoming webhook that lets an external service (GitHub, Jenkins, Jira, a generic sender, ...) "
        "post messages into the given projects. Returns the new hook's id and webhook URL; keep the id for "
        "hook_get and hook_delete. Treat the returned URL as a secret. " + _HOOK_LIMIT_NOTE
    ),
)
async def hook_create(ctx: Context, args: HookCreateArgs) -> Reply:
    for index, project_id in enumerate(args.project_ids):
        check_id(f"project_ids[{index}]", project_id, tool="hook_create")
    result = await ctx.http.post(
        _HOOKS,
        json={"name": args.name, "serviceType": args.service_type, "projectIds": args.project_ids},
    )
    return Reply(data=result)


class HookIdArgs(Args):
    hook_id: str = Field(description="Incoming hook id (the `id` returned by hook_create).")


@tool(
    "hook_get",
    kind="read",
    description=(
        "Read one incoming webhook: its name, service type, connected projects and webhook URL. Use it to check a "
        "hook created with hook_create. Does not list hooks and does not return delivery history. "
        + _HOOK_LIMIT_NOTE
    ),
)
async def hook_get(ctx: Context, args: HookIdArgs) -> Reply:
    result = await ctx.http.get(f"{_HOOKS}/{args.hook_id}")
    return Reply(data=result)


@tool(
    "hook_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Delete an incoming webhook; external services that still post to its URL will stop reaching Dooray. "
        "Deleting cannot be undone. The API also answers success for ids that never existed, so success does not "
        "prove the hook existed (check with hook_get first when that matters). " + _HOOK_LIMIT_NOTE
    ),
)
async def hook_delete(ctx: Context, args: HookIdArgs) -> Reply:
    await ctx.http.delete(f"{_HOOKS}/{args.hook_id}")
    return Reply(
        data={"deleted": True, "hook_id": args.hook_id},
        notices=[
            "hook_delete: the API reports success even for an id that never existed, "
            "so success does not prove the hook existed."
        ],
    )


# ---------------------------------------------------------------------------
# contacts


class ContactListArgs(Args):
    page: int = Field(0, ge=0, description="Zero-based page number.")
    size: int = Field(20, ge=1, description="Page size. " + _PAGING_NOTE)


def _require_list(result: Any, method_path: str) -> list[Any]:
    if not isinstance(result, list):
        raise ResponseShapeError(f"Unexpected response shape from {method_path}: expected a list.")
    return result


@tool(
    "contact_list",
    kind="read",
    description=(
        "List the caller's personal address-book contacts page by page, including phones, e-mails and notes. "
        "Use contact_search to find a person by keyword instead of paging. Does not search the organization "
        "directory (use member_search for colleagues)."
    ),
)
async def contact_list(ctx: Context, args: ContactListArgs) -> Reply:
    result, total = await ctx.http.get_page(_CONTACTS, params={"page": args.page, "size": args.size})
    return list_reply(_require_list(result, f"GET {_CONTACTS}"), total)


class ContactGetArgs(Args):
    contact_id: str = Field(description="Contact id (the `id` of a contact_list or contact_search item).")


@tool(
    "contact_get",
    kind="read",
    description=(
        "Read one personal address-book contact in full (name, company, job title, phones, e-mails, note). "
        "Use contact_list or contact_search first to get the contact id."
    ),
)
async def contact_get(ctx: Context, args: ContactGetArgs) -> Reply:
    result = await ctx.http.get(f"{_CONTACTS}/{args.contact_id}")
    if not isinstance(result, dict):
        raise ResponseShapeError(f"Unexpected response shape from GET {_CONTACTS}/{{id}}: expected an object.")
    return Reply(data=result)


class ContactSearchArgs(Args):
    query: str = Field(description="Search keyword matched against the caller's contacts.")
    page: int | None = Field(None, ge=0, description="Optional zero-based page number, passed to the API as given.")
    size: int | None = Field(None, ge=1, description="Optional page size, passed to the API as given.")


@tool(
    "contact_search",
    kind="read",
    description=(
        "Search the caller's personal address book by keyword and return matching contact summaries (id, name, "
        "nickname, company, department, jobTitle, emailAddress). Summaries carry no phone numbers or e-mail "
        "lists: take the id to contact_get for the full record. Returns an empty list when nothing matches."
    ),
)
async def contact_search(ctx: Context, args: ContactSearchArgs) -> Reply:
    if not args.query.strip():
        raise ToolError(
            "contact_search: query is empty. Pass a keyword, or use contact_list to page through all contacts."
        )
    params = {"page": args.page, "size": args.size}
    result = await ctx.http.post(f"{_CONTACTS}/search", params=params, json={"all": [args.query]})
    if result is None:
        result = []
    return Reply(data=_require_list(result, f"POST {_CONTACTS}/search"))
