"""Task references: task id / Dooray task URL parsing (B31) and project ownership (B7)."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlsplit

from ..context import Context
from ..errors import DoorayApiError, InputError, OwnershipMismatch, ToolError
from ..safety import check_id
from ..text import sanitize_for_prose

_DIGITS = re.compile(r"[0-9]+")
_TOKEN = re.compile(r"[A-Za-z0-9_-]+")
_URL_SCHEMES = ("http", "https", "dooray")
_ALIASES = frozenset({("project", "tasks"), ("project", "posts"), ("task", "to"), ("task", "cc")})
_ACCEPTED = (
    "https://<tenant>.dooray.com/project/tasks/{task-id}, /project/posts/{task-id}, /task/to/{task-id}, "
    "/task/cc/{task-id}, /task/{project-id}/{task-id}, and the in-text link dooray://{tenant-id}/tasks/{task-id}"
)


@dataclass(frozen=True)
class TaskRef:
    project_id: str
    task_id: str
    # The project-less GET /project/v1/posts/{id} result when resolve_task fetched it (task_get may reuse it).
    overview: dict[str, Any] | None = field(default=None, compare=False, repr=False)


def _prefix(tool: str) -> str:
    return f"{tool}: " if tool else ""


def _is_id(value: str) -> bool:
    return bool(_DIGITS.fullmatch(value))


def _project_link_error(tool: str, project_id: str, code: str | None = None) -> InputError:
    named = f" (project code '{sanitize_for_prose(code)}')" if code else ""
    return InputError(
        f"{_prefix(tool)}{project_id}{named} is a project id, not a task id (the web URL /task/{project_id} opens "
        f"that project's task list). Use project_get or task_list with project_id={project_id}, or pass a task URL "
        f"like https://<tenant>.dooray.com/task/{project_id}/<task-id>."
    )


def parse_task_ref(value: str, *, tool: str = "") -> tuple[str | None, str]:
    """(project id hint from the URL or None, task id). The hint is informational only.

    Plain values must be one ``[A-Za-z0-9_-]+`` token. URLs must have one of the accepted shapes
    (see module constants); anything else raises InputError rather than guessing."""
    raw = str(value)
    text = raw.strip()
    shown = sanitize_for_prose(text)
    if "://" not in text:
        if _TOKEN.fullmatch(text):
            return None, text
        raise InputError(
            f"{_prefix(tool)}'{shown}' is not a valid task id. Pass the numeric task id or a Dooray task URL."
        )
    not_url = InputError(
        f"{_prefix(tool)}'{shown}' is not a Dooray task URL. Accepted forms: {_ACCEPTED}. Otherwise pass the task's "
        "own numeric id; never use a trailing comment, milestone, file or wiki id."
    )
    if any(c.isspace() or unicodedata.category(c).startswith("C") for c in text):
        raise not_url
    try:
        parts = urlsplit(text)
    except ValueError:
        raise not_url from None
    scheme = parts.scheme.lower()
    if scheme not in _URL_SCHEMES:
        raise not_url
    segments = parts.path.rstrip("/").split("/")[1:]
    if any(s == "" for s in segments):
        raise not_url
    n = len(segments)
    if n == 3 and (segments[0], segments[1]) in _ALIASES:
        if _is_id(segments[2]):
            return None, segments[2]
        raise not_url
    if n == 3 and segments[0] in ("project", "task") and _is_id(segments[1]) and _is_id(segments[2]):
        return segments[1], segments[2]
    if n == 2 and scheme == "dooray" and segments[0] in ("tasks", "posts") and _is_id(segments[1]):
        return None, segments[1]
    if n == 2 and scheme != "dooray" and segments[0] in ("project", "task") and _is_id(segments[1]):
        raise _project_link_error(tool, segments[1])
    raise not_url


def task_id_of(value: str, *, tool: str = "", param: str = "task_id") -> str:
    """Normalized task id from an id or URL, with the B19 id check applied to the result."""
    _, task_id = parse_task_ref(value, tool=tool)
    check_id(param, task_id, tool=tool)
    return task_id


async def resolve_task(
    ctx: Context, task_id: str, project_id: str | None, *, verify: bool, tool: str = ""
) -> TaskRef:
    """Normalize ``task_id`` and find its owning project (B7, B31).

    - project_id given and verify=False: trusted, no HTTP.
    - otherwise GET /project/v1/posts/{task_id}; its ``project.id`` is the owner. A given project_id
      that differs raises OwnershipMismatch (nothing else is sent).
    - a 404 there is retried once as a project id: if it is one, InputError points at task_list/project_get;
      otherwise the original 404 propagates."""
    tid = task_id_of(task_id, tool=tool)
    given = str(project_id).strip() if project_id is not None and str(project_id).strip() else None
    if given is not None and not verify:
        return TaskRef(given, tid)
    try:
        overview = await ctx.http.get(f"/project/v1/posts/{tid}")
    except DoorayApiError as exc:
        if exc.status != 404:
            raise
        try:
            project = await ctx.http.get(f"/project/v1/projects/{tid}")
        except DoorayApiError:
            raise exc from None
        code = project.get("code") if isinstance(project, dict) else None
        raise _project_link_error(tool, tid, code) from None
    actual = None
    if isinstance(overview, dict) and isinstance(overview.get("project"), dict):
        actual = overview["project"].get("id")
    if not actual:
        raise ToolError(f"{_prefix(tool)}the task lookup for '{tid}' did not report its project; pass project_id.")
    actual = str(actual)
    if given is not None and given != actual:
        raise OwnershipMismatch(
            f"{_prefix(tool)}project_id '{given}' does not own task '{tid}' — the task belongs to project '{actual}'. "
            "Sent to the wrong project, this call would have landed on whichever task has the same number there, so "
            f"nothing was sent. Use project_id='{actual}' or omit it (it is resolved from task_id)."
        )
    return TaskRef(actual, tid, overview)
