"""Calendar tools: calendars, their member lists and events (``/calendar/v1``)."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from typing import Any

from pydantic import Field

from ..context import Context
from ..errors import GuardRefusal, InputError, ResponseShapeError, ToolError
from ..files import snapshot_stem
from ..ledger import READ_MARK_TTL, sha256_hex
from ..registry import Args, NoArgs, tool
from ..reply import Reply
from ..safety import check_id
from ..text import is_markdown, same_body, unescape_lone_tildes, write_form

BASE = "/calendar/v1"
MAX_RANGE = timedelta(days=51)  # the API answers 400 from exactly 51 days; anything shorter is sent
SCOPES = ("this", "whole", "wholeFromThis")
ROLES = ("owner", "delegatee", "all", "read_write", "view", "opaque_view")
DEFAULT_ALARMS = (
    {"action": "app", "trigger": "TRIGGER:-PT10M"},
    {"action": "mail", "trigger": "TRIGGER:-PT10M"},
)
EVENT_KEYS = (
    "subject", "body", "startedAt", "endedAt", "wholeDayFlag", "location", "users", "recurrenceRule",
    "personalSettings",
)
_DATETIME = re.compile(r"^\d{4}-\d{2}-\d{2}[Tt ]\d{2}:\d{2}")


# ---------------------------------------------------------------------------
# small helpers

def _key(calendar_id: str, event_id: str) -> str:
    return f"{calendar_id}:{event_id}"


def _ok(result: Any) -> Any:
    """D1: a write whose API result is empty answers a small object."""
    return {"ok": True} if result in (None, "", [], {}) else result


def _token_of(result: Any) -> str:
    """Freshness token of an event read: a digest of the whole response. updatedAt alone is not enough: it has
    one-second resolution, so a second write within the same second leaves it unchanged."""
    if not isinstance(result, dict):
        return ""
    return sha256_hex(json.dumps(result, sort_keys=True, ensure_ascii=False, default=str))


def _parse_datetime(value: Any, label: str, tool_name: str) -> datetime:
    if not isinstance(value, str) or not _DATETIME.match(value.strip()):
        raise InputError(
            f"{tool_name}: {label} must be an ISO 8601 date-time such as 2026-12-01T00:00:00+09:00."
        )
    try:
        return datetime.fromisoformat(value.strip())
    except ValueError:
        raise InputError(
            f"{tool_name}: {label} must be an ISO 8601 date-time such as 2026-12-01T00:00:00+09:00."
        ) from None


def _check_scope(value: str, param: str, tool_name: str) -> None:
    if value not in SCOPES:
        raise InputError(f"{tool_name}: {param} must be one of this, whole, wholeFromThis.")


def _member_pairs(members: Any) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    if not isinstance(members, list):
        return pairs
    for item in members:
        if not isinstance(item, dict):
            continue
        member = item.get("member")
        member_id = member.get("organizationMemberId") if isinstance(member, dict) else None
        role = item.get("role")
        pairs.append((str(member_id), str(role)))
    return pairs


def _fingerprint(members: Any) -> str:
    """Order-insensitive fingerprint of a member list ((member id, role) pairs); "" when there is no list."""
    if not isinstance(members, list):
        return ""
    return json.dumps(sorted(_member_pairs(members)), ensure_ascii=False)


# ---------------------------------------------------------------------------
# event validation (event_create / event_update)

def _users(users: Any, tool_name: str) -> dict[str, list[dict[str, Any]]]:
    if not isinstance(users, dict):
        raise InputError(f"{tool_name}: event.users must be an object with 'to' and 'cc' lists.")
    cleaned: dict[str, list[dict[str, Any]]] = {}
    for side in ("to", "cc"):
        entries = users.get(side)
        if not isinstance(entries, list):
            raise InputError(f"{tool_name}: event.users.{side} is required and must be a list (use [] for nobody).")
        out: list[dict[str, Any]] = []
        for index, entry in enumerate(entries):
            where = f"users.{side}[{index}]"
            if not isinstance(entry, dict):
                raise InputError(f"{tool_name}: {where} must be an object with a 'type'.")
            kind = entry.get("type")
            if not isinstance(kind, str) or not kind:
                raise InputError(
                    f"{tool_name}: {where} needs a 'type' string (member, emailUser, department or group)."
                )
            variants = {
                "member": ("organizationMemberId",),
                "emailUser": ("emailAddress", "name"),
                "department": ("departmentId",),
                "group": ("projectMemberGroupId",),
            }
            item: dict[str, Any] = {"type": kind}
            if kind in variants:
                inner = entry.get(kind)
                if not isinstance(inner, dict):
                    raise InputError(f"{tool_name}: {where} has type '{kind}' but no '{kind}' object.")
                needed = variants[kind][0]
                if not isinstance(inner.get(needed), str) or not inner[needed]:
                    raise InputError(f"{tool_name}: {where}.{kind} needs a non-empty '{needed}' string.")
                item[kind] = {k: inner[k] for k in variants[kind] if inner.get(k) is not None}
            elif isinstance(entry.get(kind), dict):
                item[kind] = entry[kind]
            out.append(item)
        cleaned[side] = out
    return cleaned


def _recurrence(rule: Any, tool_name: str) -> dict[str, Any] | None:
    if not rule:  # None, {} and "" all mean "no rule"
        return None
    if not isinstance(rule, dict):
        raise InputError(f"{tool_name}: event.recurrenceRule must be an object or null.")
    frequency = rule.get("frequency")
    if not isinstance(frequency, str) or not frequency.strip():
        raise InputError(
            f"{tool_name}: recurrenceRule.frequency must be one of daily, weekly, monthly, yearly; an empty "
            "frequency is rejected by the server (HTTP 400)."
        )
    zone = rule.get("timezoneName")
    if not isinstance(zone, str) or not zone:
        raise InputError(f"{tool_name}: recurrenceRule.timezoneName is required (for example Asia/Seoul).")
    interval = rule.get("interval")
    if interval is not None and (isinstance(interval, bool) or not isinstance(interval, int)):
        raise InputError(f"{tool_name}: recurrenceRule.interval must be an integer or null.")
    until = rule.get("until", "")
    byday = rule.get("byday", "")
    if not isinstance(until, str) or not isinstance(byday, str):
        raise InputError(f"{tool_name}: recurrenceRule.until and recurrenceRule.byday must be strings.")
    out: dict[str, Any] = {"frequency": frequency, "interval": interval, "until": until, "byday": byday}
    for name in ("bymonth", "bymonthday"):
        value = rule.get(name, "")
        if value is None:
            value = ""
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise InputError(f"{tool_name}: recurrenceRule.{name} must be an integer or an empty string.")
        out[name] = value
    out["timezoneName"] = zone
    return out


def _personal(settings: Any, tool_name: str, *, creating: bool) -> dict[str, Any] | None:
    if settings is None:
        return None
    if not isinstance(settings, dict):
        raise InputError(f"{tool_name}: event.personalSettings must be an object with busy and class.")
    busy = settings.get("busy")
    if not isinstance(busy, bool):
        raise InputError(f"{tool_name}: event.personalSettings.busy is required and must be true or false.")
    visibility = settings.get("class")
    if visibility not in ("public", "private"):
        raise InputError(f"{tool_name}: event.personalSettings.class is required and must be 'public' or 'private'.")
    out: dict[str, Any] = {"busy": busy, "class": visibility}
    if "alarms" in settings:
        alarms = settings["alarms"]
        if not isinstance(alarms, list):
            raise InputError(
                f"{tool_name}: event.personalSettings.alarms must be a list of {{action, trigger}} objects "
                "([] means no alarms; null is not accepted)."
            )
        cleaned = []
        for index, alarm in enumerate(alarms):
            if not isinstance(alarm, dict) or not isinstance(alarm.get("action"), str) \
                    or not isinstance(alarm.get("trigger"), str):
                raise InputError(
                    f"{tool_name}: event.personalSettings.alarms[{index}] needs string 'action' (app or mail) and "
                    "'trigger' (for example TRIGGER:-PT10M)."
                )
            cleaned.append({"action": alarm["action"], "trigger": alarm["trigger"]})
        out["alarms"] = cleaned
    elif creating:
        out["alarms"] = [dict(a) for a in DEFAULT_ALARMS]
    return out


def _validate_event(event: Any, tool_name: str, *, creating: bool) -> dict[str, Any]:
    """Return the wire form of ``event`` (camelCase keys, unsendable nested keys dropped) or raise InputError."""
    if not isinstance(event, dict):
        raise InputError(f"{tool_name}: event must be an object.")
    for key in event:
        if key not in EVENT_KEYS:
            raise InputError(f"{tool_name}: event has an unknown key '{key}'.")
    required = ["subject", "body", "startedAt", "endedAt", "wholeDayFlag", "location", "users"]
    if creating:
        required.append("personalSettings")
    for key in required:
        if event.get(key) is None:
            needs = (
                "The event needs subject, body{mimeType,content}, startedAt, endedAt, wholeDayFlag, location "
                "(use \"\" if none), users{to,cc}"
                + (" and personalSettings{busy,class}." if creating else "; personalSettings{busy,class,alarms} is "
                   "optional and left unchanged when omitted.")
            )
            raise InputError(f"{tool_name}: event is missing required key '{key}'. {needs}")
    if not isinstance(event["subject"], str):
        raise InputError(f"{tool_name}: event.subject must be a string.")
    body = event["body"]
    if not isinstance(body, dict) or not isinstance(body.get("mimeType"), str) or not isinstance(
        body.get("content"), str
    ):
        raise InputError(
            f"{tool_name}: event.body must be an object with string 'mimeType' (text/x-markdown or text/html) and "
            "string 'content'."
        )
    wire: dict[str, Any] = {
        "subject": event["subject"],
        "body": {"mimeType": body["mimeType"], "content": body["content"]},
    }
    for key in ("startedAt", "endedAt"):
        wire[key] = _parse_datetime(event[key], f"event.{key}", tool_name).isoformat()
    if not isinstance(event["wholeDayFlag"], bool):
        raise InputError(f"{tool_name}: event.wholeDayFlag must be true or false.")
    wire["wholeDayFlag"] = event["wholeDayFlag"]
    if not isinstance(event["location"], str):
        raise InputError(f"{tool_name}: event.location must be a string (use \"\" if none).")
    wire["location"] = event["location"]
    wire["users"] = _users(event["users"], tool_name)
    rule = _recurrence(event.get("recurrenceRule"), tool_name)
    if rule is not None:
        wire["recurrenceRule"] = rule
    personal = _personal(event.get("personalSettings"), tool_name, creating=creating)
    if personal is not None:
        wire["personalSettings"] = personal
    return wire


def _escaped(wire: dict[str, Any]) -> dict[str, Any]:
    """B9-1: the markdown body with lone tildes escaped (a copy; ``wire`` is untouched)."""
    body = wire["body"]
    return {**wire, "body": {"mimeType": body["mimeType"], "content": write_form(body["content"], body["mimeType"])}}


def _event_digest(event: dict[str, Any]) -> str:
    return sha256_hex(json.dumps(event, sort_keys=True, ensure_ascii=False, default=str))


EVENT_SCHEMA_NOTE = (
    "Event object with camelCase keys: subject, body{mimeType,content}, startedAt, endedAt (ISO 8601 date-times "
    "with a UTC offset, e.g. 2026-12-21T10:00:00+09:00), wholeDayFlag (true: midnight to midnight of the next day), "
    "location (\"\" if none), users{to:[],cc:[]} (entries like {\"type\":\"member\",\"member\":"
    "{\"organizationMemberId\":\"<id>\"}}, or emailUser/department/group with their own id object), optional "
    "recurrenceRule{frequency,interval,until,byday,bymonth,bymonthday,timezoneName}, personalSettings"
    "{busy,class:'public'|'private',alarms:[{action:'app'|'mail',trigger:'TRIGGER:-PT10M'}]}. "
)
EVENT_EXAMPLE = {
    "subject": "Planning",
    "body": {"mimeType": "text/x-markdown", "content": "Agenda"},
    "startedAt": "2026-12-21T10:00:00+09:00",
    "endedAt": "2026-12-21T11:00:00+09:00",
    "wholeDayFlag": False,
    "location": "",
    "users": {"to": [{"type": "member", "member": {"organizationMemberId": "9000000000000000001"}}], "cc": []},
    "personalSettings": {"busy": True, "class": "public"},
}


# ---------------------------------------------------------------------------
# calendars

@tool(
    "calendar_list",
    kind="read",
    description=(
        "List the calendars the caller can see, with the caller's role in each (me.role: owner, all, view, ...) and "
        "no member lists. Pick the target calendar by name and me.role (me.default is not a single-default marker), "
        "and create events only in calendars whose role allows writing. Use calendar_get for one calendar's members; "
        "events come from event_list."
    ),
)
async def calendar_list(ctx: Context, args: NoArgs) -> Reply:
    result = await ctx.http.get(f"{BASE}/calendars")
    if not isinstance(result, list):
        raise ResponseShapeError("calendar_list: unexpected response shape from the calendar list endpoint.")
    return Reply(data=result)


class CalendarGetArgs(Args):
    calendar_id: str = Field(description="Calendar id from calendar_list.")


@tool(
    "calendar_get",
    kind="read",
    description=(
        "Read one calendar including its calendarMemberList, and remember that read so calendar_members_set may "
        "replace the member list. Use it before any member change; it does not list events (use event_list)."
    ),
)
async def calendar_get(ctx: Context, args: CalendarGetArgs) -> Reply:
    result = await ctx.http.get(f"{BASE}/calendars/{args.calendar_id}")
    if not isinstance(result, dict) or not result:
        raise ToolError("calendar_get: the calendar detail response carried no result.")
    fingerprint = _fingerprint(result.get("calendarMemberList"))
    reply = Reply(data=result)
    ctx.ledger.remember("calendar_members", args.calendar_id, fingerprint, ttl=READ_MARK_TTL)
    return reply


class CalendarCreateArgs(Args):
    name: str = Field(description="Calendar name (not empty).")
    color: str | None = Field(None, description="Calendar color as a hex code, for example #1E88E5.")


@tool(
    "calendar_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a new private calendar owned by the caller. Subscription calendars cannot be created with this "
        "tool, and it does not add members or events."
    ),
)
async def calendar_create(ctx: Context, args: CalendarCreateArgs) -> Reply:
    if not args.name.strip():
        raise InputError("calendar_create: name must not be empty.")
    body: dict[str, Any] = {"name": args.name, "type": "private"}
    if args.color:
        body["me"] = {"color": args.color}
    result = await ctx.http.post(f"{BASE}/calendars", json=body)
    return Reply(data=_ok(result))


class MembersSetArgs(Args):
    calendar_id: str = Field(description="Calendar id (the one read with calendar_get).")
    members: list[Any] = Field(
        description=(
            "The COMPLETE member list the calendar should have afterwards, not just the changes; anyone left out "
            "is removed. Start from calendarMemberList of calendar_get. Entries: "
            "{\"type\":\"member\",\"member\":{\"organizationMemberId\":\"<id>\"},\"role\":\"<role>\"}, role one of "
            "owner, delegatee, all, read_write, view, opaque_view."
        ),
        json_schema_extra={"items": {"type": "object"}},
    )


_MEMBER_SHAPE = (
    "Each entry must look like {\"type\":\"member\",\"member\":{\"organizationMemberId\":\"<id>\"},\"role\":"
    "\"<role>\"} (role is one of owner, delegatee, all, read_write, view, opaque_view). The flat form "
    "{organizationMemberId, role} is rejected by the server with HTTP 500."
)


def _normalise_members(members: list[Any]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, entry in enumerate(members):
        def bad(problem: str, index: int = index) -> InputError:
            return InputError(f"calendar_members_set: members[{index}] {problem}. {_MEMBER_SHAPE}")

        if not isinstance(entry, dict):
            raise bad("must be an object")
        member = entry.get("member")
        if "organizationMemberId" in entry and not isinstance(member, dict):
            raise bad("uses the flat shape")
        if not isinstance(member, dict):
            raise bad("has no member object")
        if entry.get("type") != "member":
            raise bad(f"has type '{str(entry.get('type'))[:40]}' but only 'member' is supported")
        member_id = member.get("organizationMemberId")
        if not isinstance(member_id, str) or not member_id:
            raise bad("has no organizationMemberId string")
        role = entry.get("role")
        if role not in ROLES:
            raise bad(f"has role '{str(role)[:40]}' which is not a known role")
        if member_id in seen:
            raise InputError(
                f"calendar_members_set: member '{member_id}' appears more than once in members (members[{index}] "
                "repeats an earlier entry); list each member once."
            )
        seen.add(member_id)
        out.append({"type": "member", "member": {"organizationMemberId": member_id}, "role": role})
    return out


@tool(
    "calendar_members_set",
    kind="destructive",
    idempotent=True,
    description=(
        "Replace the ENTIRE member list of a calendar with the given list; every current member you leave out is "
        "removed and the current owner cannot be removed or demoted. Read the calendar with calendar_get first and "
        "send back its full calendarMemberList with your change applied; a read is good for one write and is "
        "refused when the members changed since. Does not delete the calendar."
    ),
)
async def calendar_members_set(ctx: Context, args: MembersSetArgs) -> Reply:
    cal = args.calendar_id
    if not isinstance(args.members, list):  # defensive: dispatch already requires a list
        raise InputError(
            "calendar_members_set: members must be a list of {\"type\":\"member\",\"member\":"
            "{\"organizationMemberId\":\"<id>\"},\"role\":\"<role>\"} entries."
        )
    sent = _normalise_members(args.members)
    recorded = ctx.ledger.recall("calendar_members", cal)
    if recorded is None:
        raise GuardRefusal(
            f"calendar_members_set: read the calendar first: call calendar_get(calendar_id='{cal}') before "
            "replacing its member list. The PUT replaces the whole list, so you need the current members to keep them."
        )
    current = await ctx.http.get(f"{BASE}/calendars/{cal}")
    listing = current.get("calendarMemberList") if isinstance(current, dict) else None
    if not isinstance(listing, list):
        raise GuardRefusal(
            f"calendar_members_set: cannot read the current member list of calendar '{cal}' (the detail response "
            "has no calendarMemberList), so it is unknown which members this replacement would drop. Nothing was sent."
        )
    if _fingerprint(listing) != recorded:
        ctx.ledger.forget("calendar_members", cal)
        raise GuardRefusal(
            f"calendar_members_set: the member list of calendar '{cal}' changed after you read it, so the list you "
            "are sending is built on a stale copy and the replacement would drop or revert someone else's change. "
            f"Call calendar_get(calendar_id='{cal}') again, apply your change to the current calendarMemberList, "
            "and send the complete list. This refusal cleared your read, so the re-read is required."
        )
    now = dict(_member_pairs(listing))
    wanted = {m["member"]["organizationMemberId"]: m["role"] for m in sent}
    owners = [member_id for member_id, role in now.items() if role == "owner"]
    lost = [member_id for member_id in owners if wanted.get(member_id) != "owner"]
    if lost:
        raise GuardRefusal(
            f"calendar_members_set: refused: this list leaves out, or lowers the role of, the current owner "
            f"{', '.join(lost)} of calendar '{cal}'. The PUT replaces the whole list and the effect of a calendar "
            "losing its owner is unknown and cannot be undone here. Keep every current owner in members with role "
            "'owner' and change only the other members."
        )
    result = await ctx.http.put(f"{BASE}/calendars/{cal}/members", json={"calendarMemberList": sent})
    ctx.ledger.forget("calendar_members", cal)

    removed = [f"{i} ({r})" for i, r in now.items() if i not in wanted]
    added = [f"{i} ({r})" for i, r in wanted.items() if i not in now]
    changed = [f"{i}: {now[i]} -> {r}" for i, r in wanted.items() if i in now and now[i] != r]
    if removed or added or changed:
        notice = (
            f"calendar_members_set replaced the full member list of calendar '{cal}': removed [{', '.join(removed)}], "
            f"added [{', '.join(added)}], role changed [{', '.join(changed)}], now "
            f"[{', '.join(f'{i} ({r})' for i, r in wanted.items())}]"
        )
    else:
        notice = (
            f"calendar_members_set replaced the full member list of calendar '{cal}' with an identical list; "
            "nothing changed."
        )
    return Reply(data=_ok(result), notices=[notice])


# ---------------------------------------------------------------------------
# events

class EventListArgs(Args):
    time_min: str = Field(
        description=(
            "Start of the search range as an ISO 8601 date-time with a UTC offset, e.g. 2026-12-01T00:00:00+09:00."
        )
    )
    time_max: str = Field(description="End of the search range, same format. At most 50 days after time_min.")
    calendar_ids: list[str] | None = Field(
        None, description="Calendar ids to restrict to (ids from calendar_list). Omit or [] for every visible calendar."
    )


@tool(
    "event_list",
    kind="read",
    description=(
        "List events in a time range across all visible calendars or the given calendar_ids. The range may span at "
        "most 50 days per call; split longer periods. Results carry no body and no attendee list (users is empty; "
        "hasOtherAttendees tells whether others attend), and an event on two calendars appears twice; use "
        "event_get for the body and attendees of one event."
    ),
)
async def event_list(ctx: Context, args: EventListArgs) -> Reply:
    start = _parse_datetime(args.time_min, "time_min", "event_list")
    end = _parse_datetime(args.time_max, "time_max", "event_list")
    if (start.tzinfo is None) != (end.tzinfo is None):
        start = start if start.tzinfo else start.replace(tzinfo=UTC)
        end = end if end.tzinfo else end.replace(tzinfo=UTC)
    span = end - start
    if span >= MAX_RANGE:
        raise InputError(
            f"event_list: the range from time_min to time_max is {span.days} days; the calendar API allows at "
            "most 50 days per call (51 days or longer is rejected). Split the period into several event_list calls."
        )
    ids = args.calendar_ids or []
    for index, calendar_id in enumerate(ids):
        if "," in calendar_id:
            raise InputError(f"event_list: calendar_ids[{index}] must be a single calendar id without commas.")
    if ids:
        check_id("calendar_ids", ids, tool="event_list")
    params = {
        "timeMin": datetime.fromisoformat(args.time_min.strip()).isoformat(),
        "timeMax": datetime.fromisoformat(args.time_max.strip()).isoformat(),
        "calendars": ",".join(ids) if ids else None,
    }
    result = await ctx.http.get(f"{BASE}/calendars/*/events", params=params)
    return Reply(data=result)


class EventGetArgs(Args):
    calendar_id: str = Field(description="Calendar the event belongs to (calendar.id in event_list results).")
    event_id: str = Field(
        description=(
            "Event id from event_list. A recurring event's occurrence has its own id of the form "
            "<master id>-YYYYMMDDTHHMMSSZ; use that id to address one occurrence."
        )
    )


@tool(
    "event_get",
    kind="read",
    description=(
        "Read one event in full (body, attendees, files) and remember that read so event_update and event_delete "
        "may change it. Alarms, busy and class are not part of any read response. Use event_list to find events."
    ),
)
async def event_get(ctx: Context, args: EventGetArgs) -> Reply:
    result = await ctx.http.get(f"{BASE}/calendars/{args.calendar_id}/events/{args.event_id}")
    if not isinstance(result, dict) or not result:
        raise ToolError("event_get: the event detail response carried no result.")
    token = _token_of(result)
    shown = dict(result)
    body = shown.get("body")
    if isinstance(body, dict) and isinstance(body.get("content"), str) and is_markdown(body.get("mimeType")):
        shown["body"] = {**body, "content": unescape_lone_tildes(body["content"])}
    reply = Reply(data=shown)
    ctx.ledger.remember("event", _key(args.calendar_id, args.event_id), token, ttl=READ_MARK_TTL)
    return reply


class EventCreateArgs(Args):
    calendar_id: str = Field(
        description="Calendar to create the event in (an id from calendar_list, not an event or project id)."
    )
    event: dict[str, Any] = Field(
        description=EVENT_SCHEMA_NOTE
        + "personalSettings is required; its alarms default to app and mail 10 minutes before the start (this "
        "server's default, not the calendar's).",
        json_schema_extra={"examples": [EVENT_EXAMPLE]},
    )


@tool(
    "event_create",
    kind="write",
    idempotent=False,
    description=(
        "Create one event in one calendar; call once per calendar to create it in several. If personalSettings has "
        "no alarms, an app and a mail alarm 10 minutes before the start are added by this server. The response "
        "carries only the new id: use event_get to see the stored event."
    ),
)
async def event_create(ctx: Context, args: EventCreateArgs) -> Reply:
    wire = _validate_event(args.event, "event_create", creating=True)
    result = await ctx.http.post(f"{BASE}/calendars/{args.calendar_id}/events", json=_escaped(wire))
    return Reply(data=_ok(result))


class EventUpdateArgs(Args):
    calendar_id: str = Field(description="Calendar the event belongs to.")
    event_id: str = Field(description="Event id; a recurring event's occurrence uses <master id>-YYYYMMDDTHHMMSSZ.")
    event: dict[str, Any] = Field(
        description=(
            EVENT_SCHEMA_NOTE
            + "The event as it should be AFTER the update: every key sent replaces the current value, so copy the "
            "unchanged fields from event_get (attendee entries may keep their extra keys; unsendable ones are "
            "dropped). Omit personalSettings to keep alarms, busy and class; if you send it, include alarms "
            "([] means none)."
        ),
        json_schema_extra={"examples": [EVENT_EXAMPLE]},
    )
    update_type: str = Field(
        "this",
        description=(
            "Scope for recurring events: this (this occurrence or a single event), whole (the whole series), "
            "wholeFromThis (this and later occurrences)."
        ),
        json_schema_extra={"enum": list(SCOPES)},
    )
    force: bool = Field(
        False,
        description=(
            "Skip the concurrent-edit and resend checks. Only when the user explicitly said to overwrite concurrent "
            "edits; the replaced event is saved to a scratch file first."
        ),
    )


@tool(
    "event_update",
    kind="write",
    idempotent=True,
    description=(
        "Update one event or a range of a recurring series with the full new event. Call event_get first; the update "
        "is refused if the event changed since that read, or if the same stale event is sent again unmerged. "
        "personalSettings must include alarms when sent (omit it to keep alarms, busy and class), and "
        "update_type 'wholeFromThis' needs event.recurrenceRule or the series is cut short. The response carries "
        "no event: use event_get to verify. Use event_delete to remove an event."
    ),
)
async def event_update(ctx: Context, args: EventUpdateArgs) -> Reply:
    tool_name = "event_update"
    cal, eid = args.calendar_id, args.event_id
    _check_scope(args.update_type, "update_type", tool_name)
    wire = _validate_event(args.event, tool_name, creating=False)
    key = _key(cal, eid)
    mark = ctx.ledger.recall("event", key)
    if mark is None:
        raise GuardRefusal(
            f"{tool_name}: read the event first with event_get(calendar_id='{cal}', event_id='{eid}') before "
            "changing it."
        )
    settings = args.event.get("personalSettings")
    if isinstance(settings, dict) and "alarms" not in settings:
        raise GuardRefusal(
            f"{tool_name}: refused: event.personalSettings for event '{eid}' has no alarms. The update replaces "
            "personalSettings as a whole, so omitting alarms removes the event's alarms, and the current alarms are "
            "not in any read response. To keep alarms, busy and class unchanged, omit personalSettings. To change "
            "busy or class, ask the user which alarms the event should have and send them in "
            "personalSettings.alarms ([] means none). Nothing was written; your read is still valid. force does "
            "not skip this check."
        )

    current: Any = None
    try:
        current = await ctx.http.get(f"{BASE}/calendars/{cal}/events/{eid}")
    except Exception:
        if not args.force:
            raise
    if not isinstance(current, dict):
        current = None

    digest = _event_digest(args.event)
    rejection_key = f"event:{key}"
    if not args.force:
        if _token_of(current) != mark:
            ctx.ledger.note_rejection(rejection_key, digest)
            ctx.ledger.forget("event", key)
            raise GuardRefusal(
                f"{tool_name}: refused to update event '{eid}': it was modified by someone else after you read it, "
                "so the event you are sending is a stale copy and would revert their change (the API has no version "
                f"check). Call event_get(calendar_id='{cal}', event_id='{eid}'), merge your change into the current "
                "event, and send the merged event; resending the same event unmerged is refused again. Use "
                "force=true only if the user explicitly asked to overwrite the concurrent edit, or if this is a "
                "recurring event and the re-read shows nothing actually changed: editing any occurrence of a series "
                "also bumps updatedAt on its untouched sibling occurrences, so this check can flag such edits "
                "wrongly. This refusal cleared your read, so you must re-read first even with force=true."
            )
        if ctx.ledger.is_replay(rejection_key, digest):
            raise GuardRefusal(
                f"{tool_name}: refused: this is the same event that was just rejected as stale for event '{eid}', "
                "resent without merging the concurrent edit. Call event_get again and merge your change into the "
                "current event; only an event that carries both edits is accepted. Use force=true only if the user "
                "explicitly asked to discard the other edit, or if the event's updatedAt was bumped by an edit to a "
                "sibling occurrence rather than to this one."
            )

    notices: list[str] = []
    if args.force:
        path = None
        if current is not None:
            path = ctx.files.snapshot_or_none(
                json.dumps(current, ensure_ascii=False, indent=2), snapshot_stem("calendar-event", eid), ".json"
            )
        notices.append(
            f"force=true: skipped the concurrent-edit check for event '{eid}'. "
            + (f"The pre-overwrite event was saved to: {path}" if path else "No snapshot could be saved.")
        )

    if args.update_type == "wholeFromThis" and "recurrenceRule" not in wire:
        single = current is not None and current.get("recurrenceType") == "none"
        if not single:
            raise GuardRefusal(
                f"{tool_name}: refused: update_type 'wholeFromThis' on recurring event '{eid}' needs "
                "event.recurrenceRule. Sent without one, the targeted occurrence became a single non-recurring event "
                "and the series was cut short, so every later occurrence vanished (measured); with the rule the later "
                f"occurrences were kept. Call event_get(calendar_id='{cal}', event_id='{eid}'), copy its "
                "recurrenceRule into event.recurrenceRule (change only what you mean to; frequency must be set) and "
                "resend. To edit one occurrence only use update_type 'this'; for the whole series use 'whole'. "
                "Nothing was written; your read is still valid. force does not skip this check."
            )

    body_out = _escaped(wire)
    if current is not None and isinstance(current.get("body"), dict):
        old = current["body"]
        if old.get("mimeType") == body_out["body"]["mimeType"] and same_body(
            body_out["body"]["content"], old.get("content")
        ):
            notices.append(
                "The body you sent is identical to the event's current body (trailing newlines ignored), so the "
                "body did not change. If you expected an edit, your search text may have matched nothing: check for "
                "look-alike characters such as non-breaking spaces or HTML entities."
            )

    result = await ctx.http.put(
        f"{BASE}/calendars/{cal}/events/{eid}", params={"updateType": args.update_type}, json=body_out
    )
    ctx.ledger.forget("event", key)
    ctx.ledger.clear_rejections(rejection_key)
    if args.update_type == "wholeFromThis":
        notices.append(
            "update_type 'wholeFromThis' splits a recurring series: earlier occurrences stay under the old master "
            "id with their end cut back, and this occurrence plus later ones become a new series under a new master "
            "id. The id you passed may no longer appear in event_list, so list the events again before another edit."
        )
    return Reply(data=_ok(result), notices=notices)


class EventDeleteArgs(Args):
    calendar_id: str = Field(description="Calendar the event belongs to.")
    event_id: str = Field(description="Event id; a recurring event's occurrence uses <master id>-YYYYMMDDTHHMMSSZ.")
    delete_type: str = Field(
        "this",
        description=(
            "Scope for recurring events: this (only this event), whole (the whole series), wholeFromThis (this and "
            "all later occurrences)."
        ),
        json_schema_extra={"enum": list(SCOPES)},
    )
    force: bool = Field(
        False,
        description=(
            "Skip the concurrent-edit check. Only when the user explicitly said to delete the event regardless of a "
            "concurrent edit; the event is saved to a scratch file first."
        ),
    )


@tool(
    "event_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Delete one event or a range of a recurring series; this cannot be undone. Call event_get first; the delete "
        "is refused if the event was modified since that read. Does not edit events (use event_update)."
    ),
)
async def event_delete(ctx: Context, args: EventDeleteArgs) -> Reply:
    tool_name = "event_delete"
    cal, eid = args.calendar_id, args.event_id
    _check_scope(args.delete_type, "delete_type", tool_name)
    key = _key(cal, eid)
    mark = ctx.ledger.recall("event", key)
    if mark is None:
        raise GuardRefusal(
            f"{tool_name}: read the event first with event_get(calendar_id='{cal}', event_id='{eid}') before "
            "deleting it."
        )
    current: Any = None
    try:
        current = await ctx.http.get(f"{BASE}/calendars/{cal}/events/{eid}")
    except Exception:
        if not args.force:
            raise
    if not isinstance(current, dict):
        current = None
    if not args.force and _token_of(current) != mark:
        ctx.ledger.forget("event", key)
        raise GuardRefusal(
            f"{tool_name}: refused to delete event '{eid}': it was modified by someone else after you read it, so "
            "you may be about to delete content you have not seen. Call "
            f"event_get(calendar_id='{cal}', event_id='{eid}'), check the current event, and call event_delete again. "
            "Use force=true only if the user explicitly asked to delete it regardless of the concurrent edit, or if "
            "this is a recurring event and the re-read shows nothing actually changed (an edit to one occurrence also "
            "bumps updatedAt on its sibling occurrences). This refusal cleared your read, so you must re-read first "
            "even with force=true."
        )
    notices: list[str] = []
    if args.force:
        path = None
        if current is not None:
            path = ctx.files.snapshot_or_none(
                json.dumps(current, ensure_ascii=False, indent=2), snapshot_stem("calendar-event", eid), ".json"
            )
        notices.append(
            f"force=true: skipped the concurrent-edit check before deleting event '{eid}'. "
            + (
                f"The event as it was just before deletion was saved to: {path}"
                if path
                else "No snapshot could be saved."
            )
        )
    result = await ctx.http.post(f"{BASE}/calendars/{cal}/events/{eid}/delete", json={"deleteType": args.delete_type})
    ctx.ledger.forget("event", key)
    ctx.ledger.clear_rejections(f"event:{key}")
    return Reply(data=_ok(result), notices=notices)
