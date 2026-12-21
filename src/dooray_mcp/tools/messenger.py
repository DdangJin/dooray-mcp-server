"""Messenger tools: channels and channel messages (``/messenger/v1``). Plain text only."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
from pydantic import Field, StrictInt

from ..context import Context
from ..errors import DoorayApiError, GuardRefusal, InputError, ResponseShapeError, ToolError
from ..registry import Args, NoArgs, tool
from ..reply import Reply
from ..safety import check_id

BASE = "/messenger/v1"

_NAME_KIND = "messenger_member_name"
_NAME_TTL = 3600.0
_NAME_CONCURRENCY = 4
_MAX_REQUESTS = 5
_DEFAULT_SIZE = 50
_MAX_SIZE = 1000

_NOT_UNDOABLE = "This server has no tool to undo it."


def _ok(result: Any) -> Reply:
    """Write/delete replies: the API result, or a small object when the API sent none (D1)."""
    return Reply(data={"ok": True} if result is None else result)


# ---------------------------------------------------------------------------
# channels


def _participant(element: Any) -> Any:
    if not isinstance(element, dict):
        return element
    slim: dict[str, Any] = {}
    member_id = element.get("organizationMemberId") or element.get("id")
    if member_id:
        slim["organizationMemberId"] = member_id
    name = element.get("name")
    if isinstance(name, str) and name:
        slim["name"] = name
    return slim or element


def _slim_channel(channel: Any) -> Any:
    if not isinstance(channel, dict):
        return channel
    out = {k: v for k, v in channel.items() if k != "users"}
    if "users" in channel and channel["users"] is None:
        return out
    users = channel.get("users")
    participants = users.get("participants") if isinstance(users, dict) else None
    out["participants"] = [_participant(p) for p in participants] if isinstance(participants, list) else []
    return out


@tool(
    "channel_list",
    kind="read",
    description=(
        "List the messenger channels I belong to. Each item's id is the channel_id the other messenger tools take; "
        "pick the item whose title exactly matches the channel the user named and ask when none or several match. "
        "A direct channel has no title, so its other side is identified by participants. Thread channels are not "
        "listed: take a thread's channel id from a message's thread.channelId. Returns every channel at once "
        "(no paging)."
    ),
)
async def channel_list(ctx: Context, args: NoArgs) -> Reply:
    result = await ctx.http.get(f"{BASE}/channels")
    if not isinstance(result, list):
        raise ResponseShapeError("Unexpected response from the messenger service: expected a list of channels.")
    return Reply(data=[_slim_channel(c) for c in result])


class ChannelCreateArgs(Args):
    member_ids: list[str] = Field(
        min_length=1,
        description="Members to invite: organization member ids, or email addresses when id_type is 'email'.",
    )
    id_type: str = Field(
        "member-id",
        description="Kind of the values in member_ids: 'member-id' or 'email'.",
        json_schema_extra={"enum": ["member-id", "email"]},
    )
    text: str = Field("", description="First message to send while creating the channel; nothing is sent when empty.")


@tool(
    "channel_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a messenger channel with the given members and optionally send a first message. The title and the "
        "channel type cannot be set. Returns the API's description of the created channel; whether an existing "
        "channel with the same members is reused is unverified."
    ),
)
async def channel_create(ctx: Context, args: ChannelCreateArgs) -> Reply:
    if args.id_type not in ("member-id", "email"):
        raise InputError("channel_create: id_type must be 'member-id' or 'email'.")
    body: dict[str, Any] = {"memberIds": args.member_ids}
    if args.text:
        body["text"] = args.text
    result = await ctx.http.post(f"{BASE}/channels", params={"idType": args.id_type}, json=body)
    return _ok(result)


class ChannelIdArgs(Args):
    channel_id: str = Field(description="Channel id.")


@tool(
    "channel_join",
    kind="write",
    idempotent=False,
    description=(
        "Join a messenger channel by id. This server cannot list channels I have not joined, so use an id the user "
        "gave. An unknown channel id may be answered with HTTP 401. Returns the API result."
    ),
)
async def channel_join(ctx: Context, args: ChannelIdArgs) -> Reply:
    result = await ctx.http.post(f"{BASE}/channels/{args.channel_id}/members/join")
    return _ok(result)


@tool(
    "channel_leave",
    kind="destructive",
    idempotent=True,
    description=(
        "Leave a messenger channel. channel_join can re-enter it, but a private channel may need an invitation. "
        "An unknown channel id may be answered with HTTP 401. Returns the API result."
    ),
)
async def channel_leave(ctx: Context, args: ChannelIdArgs) -> Reply:
    result = await ctx.http.post(f"{BASE}/channels/{args.channel_id}/members/leave")
    return _ok(result)


# ---------------------------------------------------------------------------
# message_list


class MessageListArgs(Args):
    channel_id: str = Field(
        description="Numeric channel id from channel_list, or a message's thread.channelId to read that thread."
    )
    size: StrictInt | None = Field(
        _DEFAULT_SIZE,
        description="Number of messages to return, 1 to 1000 (default 50). Page further with the returned cursors.",
        json_schema_extra={"minimum": 1, "maximum": _MAX_SIZE},
    )
    before_log_id: str | None = Field(
        None,
        description=(
            "Read messages older than this message id (excluded), newest first. Use next_before_log_id from the "
            "previous call. Not together with after_log_id."
        ),
    )
    after_log_id: str | None = Field(
        None,
        description=(
            "Read messages newer than this message id (excluded), oldest first. Use next_after_log_id from the "
            "previous call. Not together with before_log_id."
        ),
    )


def _is_numeric(value: str) -> bool:
    return bool(value) and value.isascii() and value.isdigit()


async def _member_names(ctx: Context, logs: list[Any]) -> None:
    """Best effort: fill ``sender.member.name`` from the member directory. Never fails the call."""
    members: dict[str, list[dict[str, Any]]] = {}
    for item in logs:
        sender = item.get("sender") if isinstance(item, dict) else None
        member = sender.get("member") if isinstance(sender, dict) else None
        if isinstance(member, dict) and member.get("organizationMemberId") not in (None, ""):
            members.setdefault(str(member["organizationMemberId"]), []).append(member)
    if not members:
        return
    gate = asyncio.Semaphore(_NAME_CONCURRENCY)

    async def lookup(member_id: str) -> None:
        name = ctx.ledger.recall(_NAME_KIND, member_id)
        if not name:
            try:
                check_id("organizationMemberId", member_id)
                async with gate:
                    found = await ctx.http.get(f"/common/v1/members/{member_id}")
            except (DoorayApiError, httpx.TransportError, GuardRefusal):
                return
            name = found.get("name") if isinstance(found, dict) else None
            if not isinstance(name, str) or not name:
                return
            ctx.ledger.remember(_NAME_KIND, member_id, name, ttl=_NAME_TTL)
        for member in members[member_id]:
            member["name"] = name

    await asyncio.gather(*(lookup(member_id) for member_id in members))


def _first_page_error(exc: DoorayApiError, channel_id: str, cursor: str | None) -> ToolError | None:
    detail = exc.api_message or ""
    if exc.status in (404, 500):
        at = f" at message id {cursor}" if cursor else ""
        check = " and that the message id comes from this channel's message_list output" if cursor else ""
        return ToolError(
            f"message_list: The messenger API failed for channel {channel_id}{at}. Check that channel_id comes from "
            f"channel_list (or a message's thread.channelId){check}; if it does, the failure may be on the server "
            f"side, so retry once. ({detail})"
        )
    if exc.code == -300308:
        return ToolError(
            f"message_list: Message id {cursor} is not in channel {channel_id}. Use an id from this channel's "
            f"message_list output; ids of deleted messages still work as cursors. ({detail})"
        )
    if exc.code == -300211:
        return ToolError(
            f"message_list: Channel {channel_id} was not found or cannot be read. Take channel_id from "
            f"channel_list or from a message's thread.channelId. ({detail})"
        )
    return None


@tool(
    "message_list",
    kind="read",
    description=(
        "Read messages of a messenger channel or thread page by page with message-id cursors: by default the newest "
        "messages first, or with after_log_id the messages newer than that id, oldest first. Returns logs (the API "
        "items, with sender.member.name filled in where it can be looked up), order, next_before_log_id, "
        "next_after_log_id and reached_end; pass the matching next_* value to continue. Webhook and app (bot) "
        "messages may hold their real content in attachments[].fields[].value instead of text, and for webhook "
        "messages sender.member (and the filled-in name) may not be the person who posted. A message with a thread "
        "object has replies in the channel thread.channelId. This read path is not listed in the official API "
        "documentation and may change."
    ),
)
async def message_list(ctx: Context, args: MessageListArgs) -> Reply:
    channel_id = args.channel_id.strip()
    if not _is_numeric(channel_id):
        raise InputError(
            "message_list: channel_id must be a numeric channel id; take it from channel_list or from a message's "
            "thread.channelId."
        )
    size = _DEFAULT_SIZE if args.size is None else args.size
    if not 1 <= size <= _MAX_SIZE:
        raise InputError(
            "message_list: size must be an integer from 1 to 1000; to read more, page with next_before_log_id or "
            "next_after_log_id."
        )
    before = (args.before_log_id or "").strip() or None
    after = (args.after_log_id or "").strip() or None
    if before and after:
        raise InputError(
            "message_list: Pass either before_log_id (older messages, newest first) or after_log_id (newer messages, "
            "oldest first), not both."
        )
    for cursor in (before, after):
        if cursor is not None and not _is_numeric(cursor):
            raise InputError(
                "message_list: before_log_id (or after_log_id) must be a numeric message id; use an id returned by "
                "message_list."
            )

    forward = after is not None
    cursor = after if forward else before
    first_cursor = cursor
    path = f"{BASE}/channels/{channel_id}/logs"
    logs: list[Any] = []
    requests = 0
    reached_end = False
    failure: str | None = None
    while len(logs) < size and requests < _MAX_REQUESTS:
        params: dict[str, Any] = {"size": size - len(logs), "logId": cursor}
        if forward:
            params["direction"] = "next"
        try:
            page = await ctx.http.get(path, params=params)
        except (DoorayApiError, httpx.TransportError) as exc:
            if requests == 0:
                if isinstance(exc, DoorayApiError):
                    mapped = _first_page_error(exc, channel_id, first_cursor)
                    if mapped is not None:
                        raise mapped from exc
                raise
            failure = exc.api_message if isinstance(exc, DoorayApiError) and exc.api_message else type(exc).__name__
            break
        requests += 1
        if not isinstance(page, list):
            if requests == 1:
                raise ResponseShapeError("Unexpected response from the messenger service: expected a list of messages.")
            failure = "unexpected response shape"
            break
        if not page:
            reached_end = True
            break
        taken = page[: size - len(logs)]
        logs.extend(taken)
        last = taken[-1].get("id") if isinstance(taken[-1], dict) else None
        if last is None:
            break
        cursor = str(last)

    await _member_names(ctx, logs)

    last_id = str(logs[-1]["id"]) if logs and isinstance(logs[-1], dict) and logs[-1].get("id") is not None else None
    if forward:
        next_before = None
        next_after = last_id if last_id is not None else after
    else:
        next_before = None if (not logs or reached_end) else last_id
        next_after = None
    data = {
        "logs": logs,
        "order": "oldest_first" if forward else "newest_first",
        "next_before_log_id": next_before,
        "next_after_log_id": next_after,
        "reached_end": reached_end,
    }
    if forward:
        if reached_end:
            notice = (
                "reached_end=true: the API returned no newer messages; "
                f"poll again later with after_log_id={next_after}."
            )
        else:
            notice = f"next_after_log_id={next_after}: pass it as after_log_id to read newer messages."
    elif reached_end:
        notice = "reached_end=true: the API returned no older messages; paging stops here."
    else:
        notice = f"next_before_log_id={next_before}: pass it as before_log_id to read older messages."
    notices = [notice]
    if failure is not None:
        notices.append(
            f"A follow-up request failed, so this page holds {len(logs)} of {size} messages; call again with "
            f"next_before_log_id (or next_after_log_id when reading newer messages) to continue. ({failure})"
        )
    return Reply(data=data, notices=notices)


# ---------------------------------------------------------------------------
# sending, editing, deleting


class MessageSendArgs(Args):
    target_type: str = Field(
        description="Where to send: 'channel' (a channel or an existing thread), 'member' (direct message) or "
        "'thread' (start a new thread from text).",
        json_schema_extra={"enum": ["channel", "member", "thread"]},
    )
    text: str = Field(description="Plain text to send. Markup such as mermaid is not rendered in the messenger.")
    channel_id: str | None = Field(
        None,
        description=(
            "Channel id for target_type 'channel' or 'thread': the channel_list item whose title exactly matches the "
            "channel the user named, or a message's thread.channelId to answer inside a thread. Never use an id seen "
            "in a URL, project or task."
        ),
    )
    member_id: str | None = Field(
        None, description="Recipient's organization member id for target_type 'member' (find it with member_search)."
    )


@tool(
    "message_send",
    kind="write",
    idempotent=False,
    description=(
        "Send a plain-text message to a channel, directly to a member, or as the first message of a new thread. Never "
        "guess a channel from its name: when no channel_list title matches exactly, or several do, ask the user. "
        "Returns the API result; for channel and thread sends it holds the new message's id (the log_id for "
        "message_update and message_delete) and channelId, and for a new thread channelId is the new thread's "
        "channel. To reply in an existing thread, send with target_type 'channel' and that thread's channel id. "
        "Markup is not rendered."
    ),
)
async def message_send(ctx: Context, args: MessageSendArgs) -> Reply:
    kind = args.target_type
    if kind == "channel":
        if not args.channel_id:
            raise InputError("message_send: channel_id is required when target_type is 'channel'.")
        path, body = f"{BASE}/channels/{args.channel_id}/logs", {"text": args.text}
    elif kind == "thread":
        if not args.channel_id:
            raise InputError("message_send: channel_id is required when target_type is 'thread'.")
        path, body = f"{BASE}/channels/{args.channel_id}/threads/create-and-send", {"text": args.text}
    elif kind == "member":
        if not args.member_id:
            raise InputError("message_send: member_id is required when target_type is 'member'.")
        path = f"{BASE}/channels/direct-send"
        body = {"text": args.text, "organizationMemberId": args.member_id}
    else:
        raise InputError("message_send: target_type must be 'channel', 'member' or 'thread'.")
    result = await ctx.http.post(path, json=body)
    return _ok(result)


class MessageUpdateArgs(Args):
    channel_id: str = Field(description="Channel holding the message; for a thread reply, the thread's channelId.")
    log_id: str = Field(description="Message id: result.id of message_send, or the id of a message_list item.")
    text: str = Field(description="The complete new text; it replaces the old text, nothing is appended.")


@tool(
    "message_update",
    kind="write",
    idempotent=True,
    description=(
        "Replace the text of a message I sent. The whole text is replaced and nothing is appended, so include "
        "the parts that should stay. Only my own messages can be edited; an unknown log_id may be answered with HTTP "
        "401. Returns the API result."
    ),
)
async def message_update(ctx: Context, args: MessageUpdateArgs) -> Reply:
    result = await ctx.http.put(
        f"{BASE}/channels/{args.channel_id}/logs/{args.log_id}", json={"text": args.text}
    )
    return _ok(result)


class MessageDeleteArgs(Args):
    channel_id: str = Field(description="Channel holding the message; for a thread reply, the thread's channelId.")
    log_id: str = Field(description="Message id: result.id of message_send, or the id of a message_list item.")


@tool(
    "message_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Delete a message I sent. " + _NOT_UNDOABLE + " The deleted message no longer appears in message_list. "
        "Delete only the message the user explicitly pointed at and ask first when the target is ambiguous. An "
        "unknown log_id may be answered with HTTP 401. Returns the API result."
    ),
)
async def message_delete(ctx: Context, args: MessageDeleteArgs) -> Reply:
    result = await ctx.http.delete(f"{BASE}/channels/{args.channel_id}/logs/{args.log_id}")
    return _ok(result)
