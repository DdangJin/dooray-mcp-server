"""Resource reservation tools: categories, resources and reservations (``/reservation/v1``)."""

from __future__ import annotations

from typing import Any, Literal

import httpx
from pydantic import Field, StrictBool, StrictStr, ValidationError

from ..context import Context
from ..errors import DoorayApiError, InputError, ResponseShapeError, ToolError
from ..registry import Args, flatten_schema, tool
from ..reply import Reply, list_reply

BASE = "/reservation/v1"

ACL_NOTE = (
    "The reservation service must be enabled for the API token; without it every reservation tool fails with HTTP 403."
)

_DEFAULT_SIZE = 20
_RANGE_SCOPES = ("whole", "this", "wholeFromThis")


def _ok(result: Any) -> Reply:
    """Write/delete replies: the API result, or a small object when the API sent none (D1)."""
    return Reply(data={"ok": True} if result is None else result)


# ---------------------------------------------------------------------------
# nested request objects (validated by hand so the caller gets precise messages)


class _Alarm(Args):
    action: Literal["mail"] = Field("mail", description="Alarm channel; only 'mail' is accepted.")
    trigger: StrictStr = Field(description="iCalendar-style trigger, for example 'TRIGGER:-PT10M' (10 minutes before).")


class _Recurrence(Args):
    frequency: Literal["daily", "weekly", "monthly", "yearly"] = Field(description="Repetition unit.")
    interval: int = Field(1, ge=1, description="Repeat every N units.")
    until: StrictStr = Field(description="End of the repetition, ISO8601 with a UTC offset.")
    byday: str | None = Field(None, description="Weekdays, e.g. 'MO,TU,WE' or '1MO,-1FR'.")
    bymonthday: str | None = Field(None, description="Day of the month, '1' to '31'.")
    bymonth: str | None = Field(None, description="Month, '1' to '12'.")
    timezoneName: StrictStr = Field("Asia/Seoul", description="Time zone name.")  # noqa: N815


class _ReservationCreate(Args):
    resourceId: StrictStr = Field(description="Resource id (resource_list with reservable_only=true).")  # noqa: N815
    subject: StrictStr = Field(description="Reservation title.")
    startedAt: StrictStr = Field(description="Start, ISO8601 with a UTC offset.")  # noqa: N815
    endedAt: StrictStr = Field(description="End, ISO8601 with a UTC offset.")  # noqa: N815
    wholeDayFlag: StrictBool = Field(False, description="All-day reservation.")  # noqa: N815
    class_: Literal["public", "private"] = Field("public", alias="class", description="Visibility.")
    recurrenceRule: _Recurrence | None = Field(None, description="Repeat rule.")  # noqa: N815
    alarms: list[_Alarm] | None = Field(None, description="Alarms.")


class _ReservationUpdate(Args):
    subject: StrictStr = Field(description="Reservation title.")
    startedAt: StrictStr = Field(description="Start, ISO8601 with a UTC offset.")  # noqa: N815
    endedAt: StrictStr = Field(description="End, ISO8601 with a UTC offset.")  # noqa: N815
    wholeDayFlag: StrictBool | None = Field(None, description="All-day flag; filled from the stored value if omitted.")  # noqa: N815
    class_: Literal["public", "private"] | None = Field(
        None, alias="class", description="Visibility; filled from the stored value if omitted."
    )
    updateType: Literal["whole", "this", "wholeFromThis"] = Field(  # noqa: N815
        "this", description="Scope of the change for a repeating reservation."
    )
    recurrenceRule: _Recurrence | None = Field(None, description="Repeat rule (needs updateType 'whole').")  # noqa: N815
    alarms: list[_Alarm] | None = Field(None, description="Alarms.")


def _schema_of(model: type[Args]) -> dict[str, Any]:
    return flatten_schema(model.model_json_schema())


_CREATE_KEYS = "resourceId, subject, startedAt, endedAt, wholeDayFlag, class, recurrenceRule, alarms"
_UPDATE_KEYS = "subject, startedAt, endedAt, wholeDayFlag, class, updateType, recurrenceRule, alarms"
_RECURRENCE_KEYS = "frequency, interval, until, byday, bymonthday, bymonth, timezoneName"
_ALARM_KEYS = "action, trigger"


_EXPECTED = {
    "class": "'public' or 'private'",
    "updateType": "'whole', 'this' or 'wholeFromThis'",
    "frequency": "'daily', 'weekly', 'monthly' or 'yearly'",
    "action": "'mail'",
}


def _path(loc: tuple[Any, ...]) -> str:
    out = ""
    for part in loc:
        out += f"[{part}]" if isinstance(part, int) else (f".{part}" if out else str(part))
    return out


def _allowed_keys(top_keys: str, container: tuple[Any, ...]) -> str:
    if not container:
        return top_keys
    if container[0] == "recurrenceRule":
        return _RECURRENCE_KEYS
    return _ALARM_KEYS


def _parse(tool_name: str, model: type[Args], raw: dict[str, Any], top_keys: str) -> Any:
    try:
        return model.model_validate(raw)
    except ValidationError as exc:
        problems = []
        for err in exc.errors(include_input=False, include_url=False):
            loc = tuple(err.get("loc", ()))
            kind = err.get("type")
            if kind == "extra_forbidden":
                where = "reservation" + (("." + _path(loc[:-1])) if loc[:-1] else "")
                problems.append(
                    f"Unknown key '{loc[-1]}' in {where}; allowed keys are {_allowed_keys(top_keys, loc[:-1])}."
                )
            elif kind == "missing":
                problems.append(f"reservation.{_path(loc)} is required.")
            elif kind == "literal_error":
                expected = _EXPECTED.get(str(loc[-1])) or err.get("ctx", {}).get("expected")
                problems.append(f"reservation.{_path(loc)} must be {expected}.")
            else:
                problems.append(f"reservation.{_path(loc)}: {err.get('msg', 'invalid value')}.")
        raise InputError(f"{tool_name}: " + " ".join(problems)) from None


def _wire(model: Any) -> dict[str, Any]:
    return model.model_dump(by_alias=True, exclude_none=True)


def _expect_list(result: Any, what: str) -> list[Any]:
    if not isinstance(result, list):
        raise ResponseShapeError(f"Unexpected response from the reservation service: expected a list of {what}.")
    return result


def _expect_object(result: Any, what: str) -> dict[str, Any]:
    if not isinstance(result, dict):
        raise ResponseShapeError(f"Unexpected response from the reservation service: expected a {what} object.")
    return result


# ---------------------------------------------------------------------------
# categories and resources


class CategoryListArgs(Args):
    page: int = Field(0, ge=0, description="Zero-based page number.")
    size: int = Field(_DEFAULT_SIZE, ge=1, description="Page size; the official documentation caps it at 20.")


@tool(
    "resource_category_list",
    kind="read",
    description=(
        "List the categories of reservable resources (meeting rooms, office equipment, vehicles, ...). Use it to "
        "find a category id for resource_list. Returns id, type and name per category, not the resources themselves. "
        + ACL_NOTE
    ),
)
async def resource_category_list(ctx: Context, args: CategoryListArgs) -> Reply:
    result, total = await ctx.http.get_page(
        f"{BASE}/resource-categories", params={"page": args.page, "size": args.size}
    )
    return list_reply(_expect_list(result, "resource categories"), total)


class ResourceListArgs(Args):
    category_id: str | None = Field(
        None, description="Only resources of this category (id from resource_category_list)."
    )
    reservable_only: bool = Field(
        False,
        description=(
            "false lists every resource in use (administrator view); true lists only the resources the current "
            "user may reserve. Use true when picking a resource to book."
        ),
    )
    page: int = Field(0, ge=0, description="Zero-based page number; ignored when reservable_only is true.")
    size: int = Field(_DEFAULT_SIZE, ge=1, description="Page size; ignored when reservable_only is true.")


@tool(
    "resource_list",
    kind="read",
    description=(
        "List reservable resources, optionally of one category. With reservable_only=true it returns only what the "
        "current user may book and is not paged. Returns id, name and use per resource; call resource_get for the "
        "operating hours and approval settings. " + ACL_NOTE
    ),
)
async def resource_list(ctx: Context, args: ResourceListArgs) -> Reply:
    category = args.category_id or None
    notices: list[str] = []
    if args.reservable_only:
        result, total = await ctx.http.get_page(
            f"{BASE}/reservable-resources", params={"resourceCategoryId": category}
        )
        if args.page != 0 or args.size != _DEFAULT_SIZE:
            notices.append(
                "page and size are ignored when reservable_only is true; the full reservable list was returned."
            )
    else:
        result, total = await ctx.http.get_page(
            f"{BASE}/resources",
            params={"page": args.page, "size": args.size, "resourceCategoryId": category},
        )
    return list_reply(_expect_list(result, "resources"), total, notices)


class ResourceGetArgs(Args):
    resource_id: str = Field(description="Resource id from resource_list.")


@tool(
    "resource_get",
    kind="read",
    description=(
        "Read one resource's settings: operating hours, reservation unit, whether approval is required, repeat "
        "limits, and its users and managers. Does not return the resource's reservations; use reservation_list. "
        + ACL_NOTE
    ),
)
async def resource_get(ctx: Context, args: ResourceGetArgs) -> Reply:
    result = await ctx.http.get(f"{BASE}/resources/{args.resource_id}")
    return Reply(data=_expect_object(result, "resource"))


# ---------------------------------------------------------------------------
# reservations


class ReservationListArgs(Args):
    time_min: str = Field(description="Start of the range, ISO8601 with a UTC offset, e.g. 2024-01-01T00:00:00+09:00.")
    time_max: str = Field(description="End of the range, same format as time_min.")
    resource_ids: list[str] | None = Field(None, description="Only reservations of these resources.")
    page: int = Field(0, ge=0, description="Zero-based page number.")
    size: int = Field(_DEFAULT_SIZE, ge=1, description="Page size; the official documentation caps it at 20.")


@tool(
    "reservation_list",
    kind="read",
    description=(
        "List resource reservations that fall inside a time range, optionally limited to some resources. Returns "
        "the reservation summaries (id, resource, subject, times); call reservation_get for one reservation. "
        "Occurrences of a repeating reservation appear one by one. " + ACL_NOTE
    ),
)
async def reservation_list(ctx: Context, args: ReservationListArgs) -> Reply:
    params: dict[str, Any] = {
        "timeMin": args.time_min,
        "timeMax": args.time_max,
        "page": args.page,
        "size": args.size,
    }
    if args.resource_ids:
        params["resourceIds"] = ",".join(args.resource_ids)
    result, total = await ctx.http.get_page(f"{BASE}/resource-reservations", params=params)
    return list_reply(_expect_list(result, "reservations"), total)


class ReservationGetArgs(Args):
    reservation_id: str = Field(
        description=(
            "Reservation id. One occurrence of a repeating reservation is '<id>-YYYYMMDDTHHMMSSZ' where the suffix "
            "is that occurrence's start time in UTC."
        )
    )


@tool(
    "reservation_get",
    kind="read",
    description=(
        "Read one reservation (or one occurrence of a repeating one). Returns the stored reservation as the API "
        "reports it. " + ACL_NOTE
    ),
)
async def reservation_get(ctx: Context, args: ReservationGetArgs) -> Reply:
    result = await ctx.http.get(f"{BASE}/resource-reservations/{args.reservation_id}")
    return Reply(data=_expect_object(result, "reservation"))


_RESERVATION_FIELDS = (
    "camelCase keys. Times are ISO8601 with a UTC offset and are sent unchanged. recurrenceRule needs frequency "
    "(daily, weekly, monthly, yearly) and until; interval defaults to 1 and timezoneName to Asia/Seoul. alarms is "
    "a list of {action: 'mail', trigger: 'TRIGGER:-PT10M'}."
)


class ReservationCreateArgs(Args):
    reservation: dict[str, Any] = Field(
        description=(
            "Reservation to create: resourceId, subject, startedAt, endedAt (required); wholeDayFlag (default "
            "false), class ('public' default, or 'private'), recurrenceRule, alarms (optional); " + _RESERVATION_FIELDS
        ),
        json_schema_extra=_schema_of(_ReservationCreate),
    )


@tool(
    "reservation_create",
    kind="write",
    idempotent=False,
    description=(
        "Reserve one resource for a time range, optionally repeating. Use resource_list with reservable_only=true to "
        "pick the resource. Returns the new reservation id (and the master id for a repeating one). Retrying a "
        "request whose outcome is unknown can double-book, so list the range first. " + ACL_NOTE
    ),
)
async def reservation_create(ctx: Context, args: ReservationCreateArgs) -> Reply:
    model = _parse("reservation_create", _ReservationCreate, args.reservation, _CREATE_KEYS)
    try:
        result = await ctx.http.post(f"{BASE}/resource-reservations", json=_wire(model))
    except httpx.TransportError as exc:
        if isinstance(exc, (httpx.ConnectError, httpx.ConnectTimeout)):
            raise
        raise ToolError(
            f"reservation_create: the connection failed ({type(exc).__name__}). The request may or may not have "
            "been processed; list reservations for the time range before retrying."
        ) from exc
    return _ok(result)


class ReservationUpdateArgs(Args):
    reservation_id: str = Field(
        description="Reservation id. One occurrence of a repeating reservation is '<id>-YYYYMMDDTHHMMSSZ' (UTC)."
    )
    reservation: dict[str, Any] = Field(
        description=(
            "New content: subject, startedAt, endedAt (required); wholeDayFlag and class (optional; omitted ones are "
            "filled from the stored reservation); updateType ('this' default, 'whole', 'wholeFromThis') chooses how "
            "much of a repeating reservation changes; recurrenceRule (needs updateType 'whole'), alarms. "
            + _RESERVATION_FIELDS
        ),
        json_schema_extra=_schema_of(_ReservationUpdate),
    )


def _json_bool(value: bool) -> str:
    return "true" if value else "false"


@tool(
    "reservation_update",
    kind="write",
    idempotent=True,
    description=(
        "Change a reservation. Omitted wholeDayFlag and class are read from the stored reservation first (one extra "
        "GET) so the update does not reset them; pass both to skip that read. For a repeating reservation set "
        "updateType in the reservation object to choose between this occurrence, the whole series, or this and later. "
        "Returns the API result. " + ACL_NOTE
    ),
)
async def reservation_update(ctx: Context, args: ReservationUpdateArgs) -> Reply:
    model = _parse("reservation_update", _ReservationUpdate, args.reservation, _UPDATE_KEYS)
    body = _wire(model)
    path = f"{BASE}/resource-reservations/{args.reservation_id}"
    notices: list[str] = []
    if model.wholeDayFlag is None or model.class_ is None:
        try:
            stored = await ctx.http.get(path)
        except (DoorayApiError, httpx.TransportError) as exc:
            reason = exc.api_message if isinstance(exc, DoorayApiError) and exc.api_message else type(exc).__name__
            raise ToolError(
                f"reservation_update: the current reservation could not be read ({reason}), so nothing was "
                "changed. Retry, or pass both wholeDayFlag and class to skip the read."
            ) from exc
        stored = stored if isinstance(stored, dict) else {}
        filled: list[str] = []
        if model.wholeDayFlag is None:
            flag = stored.get("wholeDayFlag")
            if isinstance(flag, bool):
                body["wholeDayFlag"] = flag
                filled.append(f"wholeDayFlag={_json_bool(flag)}")
            else:
                notices.append(
                    "No wholeDayFlag was sent: you left it out and the stored reservation reported none, so the "
                    "update carries no wholeDayFlag key. Pass wholeDayFlag explicitly to set it."
                )
        if model.class_ is None:
            visibility = stored.get("class")
            if visibility in ("public", "private"):
                body["class"] = visibility
                filled.append(f"class='{visibility}'")
            else:
                notices.append(
                    "No class was sent: you left it out and the stored reservation reported none, so the update "
                    "carries no class key; the server's handling of an absent class is unverified. Pass class "
                    "explicitly to set visibility."
                )
        if filled:
            notices.insert(
                0, "Omitted fields were filled from the stored reservation before saving: " + ", ".join(filled) + "."
            )
    result = await ctx.http.put(path, json=body)
    reply = _ok(result)
    reply.notices = notices
    return reply


class ReservationDeleteArgs(Args):
    reservation_id: str = Field(
        description="Reservation id. One occurrence of a repeating reservation is '<id>-YYYYMMDDTHHMMSSZ' (UTC)."
    )
    delete_type: str = Field(
        "",
        description=(
            "'whole' deletes the whole repeating series, 'this' only this occurrence, 'wholeFromThis' this one and "
            "all later ones; an empty string is for a reservation that does not repeat."
        ),
        json_schema_extra={"enum": ["", *_RANGE_SCOPES]},
    )


@tool(
    "reservation_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Delete a reservation. This server has no tool to restore it. For a repeating reservation always state the "
        "scope in delete_type ('whole', 'this' or 'wholeFromThis'); an empty delete_type is meant for reservations "
        "that do not repeat. " + ACL_NOTE
    ),
)
async def reservation_delete(ctx: Context, args: ReservationDeleteArgs) -> Reply:
    if args.delete_type not in ("", *_RANGE_SCOPES):
        raise InputError("reservation_delete: delete_type must be 'whole', 'this', 'wholeFromThis' or an empty string.")
    result = await ctx.http.delete(
        f"{BASE}/resource-reservations/{args.reservation_id}", json={"deleteType": args.delete_type}
    )
    return _ok(result)
