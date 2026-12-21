"""Project tags: the cached tag list, name -> id resolution and mandatory tag groups (B4)."""

from __future__ import annotations

import logging
import re
from typing import Any

from ..context import Context
from ..errors import GuardRefusal, InputError
from ..text import sanitize_for_prose

log = logging.getLogger(__name__)

TAG_CACHE_TTL = 3600.0
_CACHE_KIND = "project_tags"
_PAGE_SIZE = 100
_MAX_PAGES = 100
_COLON = re.compile(r"\s*:\s*")


def sanitize_prose(s: object) -> str:
    """Whitespace collapsed, trimmed, cut at 80 chars: for names other people chose, in error text."""
    return sanitize_for_prose(s)


async def project_tags(ctx: Context, project_id: str, *, refresh: bool = False) -> list[dict[str, Any]]:
    """Every tag of the project (pages of 100 read sequentially), cached per project for an hour."""
    if not refresh:
        cached = ctx.ledger.recall(_CACHE_KIND, project_id)
        if cached is not None:
            return cached
    tags: list[dict[str, Any]] = []
    for page in range(_MAX_PAGES):
        rows = await ctx.http.get(f"/project/v1/projects/{project_id}/tags", params={"page": page, "size": _PAGE_SIZE})
        rows = rows if isinstance(rows, list) else []
        tags.extend(r for r in rows if isinstance(r, dict))
        if len(rows) < _PAGE_SIZE:
            break
    ctx.ledger.remember(_CACHE_KIND, project_id, tags, ttl=TAG_CACHE_TTL)
    return tags


def forget_project_tags(ctx: Context, project_id: str) -> None:
    """Drop the cached tag list, so the next mandatory-group check reads the groups again."""
    ctx.ledger.forget(_CACHE_KIND, project_id)


def _norm(s: str) -> str:
    return _COLON.sub(":", s.strip()).casefold()


def _bare_name(tag: dict[str, Any]) -> str | None:
    group = tag.get("tagGroup")
    name = str(tag.get("name") or "")
    if not isinstance(group, dict) or not group.get("name"):
        return None
    gname = str(group["name"])
    if not name.startswith(gname):
        return None
    rest = name[len(gname) :].lstrip()
    if not rest.startswith(":"):
        return None
    return rest[1:].strip()


def _match(token: str, tags: list[dict[str, Any]]) -> list[dict[str, Any]]:
    exact = [t for t in tags if t.get("name") == token]
    if exact:
        return exact
    wanted = _norm(token)
    normalized = [t for t in tags if _norm(str(t.get("name") or "")) == wanted]
    if normalized:
        return normalized
    return [t for t in tags if (bare := _bare_name(t)) is not None and _norm(bare) == wanted]


def _tag_line(tag: dict[str, Any]) -> str:
    return f'"{sanitize_prose(tag.get("name", ""))}" (id: {tag.get("id")})'


def _resolve_all(tokens: list[str], tags: list[dict[str, Any]], param: str) -> tuple[list[str | None], list[str]]:
    out: list[str | None] = []
    missing: list[str] = []
    for token in tokens:
        if token.isascii() and token.isdigit():
            out.append(token)
            continue
        hits = _match(token, tags)
        if len(hits) > 1:
            candidates = ", ".join(_tag_line(t) for t in hits)
            raise InputError(
                f"Tag name '{sanitize_prose(token)}' is ambiguous in this project. Candidates: {candidates}. Retry "
                f"with the full 'group: name' form or the numeric tag id in {param}."
            )
        if hits:
            out.append(str(hits[0].get("id")))
        else:
            out.append(None)
            missing.append(token)
    return out, missing


async def resolve_tag_tokens(ctx: Context, project_id: str, tokens: list[str], *, tool: str, param: str) -> list[str]:
    """Turn tag names or ids into ids, in input order. All-numeric input needs no HTTP. A name not found
    triggers one refreshed tag list; a failed tag-list read propagates (callers decide fail-open/closed)."""
    cleaned = [str(t).strip() for t in tokens]
    if all(t.isascii() and t.isdigit() for t in cleaned):
        return cleaned
    tags = await project_tags(ctx, project_id)
    ids, missing = _resolve_all(cleaned, tags, param)
    if missing:
        tags = await project_tags(ctx, project_id, refresh=True)
        ids, missing = _resolve_all(cleaned, tags, param)
    if missing:
        names = ", ".join(f"'{sanitize_prose(m)}'" for m in missing)
        listing = "\n".join(f"  - {_tag_line(t)}" for t in tags) or "  (the project has no tags)"
        raise InputError(
            f"{tool} could not resolve these {param} entries to tags: {names}. Available tags in this project:\n"
            f"{listing}\nRetry with an exact tag name or a numeric tag id from that list; leave other fields unchanged."
        )
    return [i for i in ids if i is not None]


def _missing_groups(tags: list[dict[str, Any]], provided: set[str]) -> list[tuple[str, list[dict[str, Any]]]]:
    groups: dict[str, tuple[str, list[dict[str, Any]]]] = {}
    for tag in tags:
        group = tag.get("tagGroup")
        if isinstance(group, dict) and group.get("mandatory") is True:
            gid = str(group.get("id") or group.get("name"))
            groups.setdefault(gid, (str(group.get("name") or gid), []))[1].append(tag)
    return [
        (name, members)
        for name, members in groups.values()
        if not any(str(t.get("id")) in provided for t in members)
    ]


async def check_mandatory_tags(ctx: Context, project_id: str, tag_ids: list[str], *, tool: str) -> None:
    """Refuse (GuardRefusal) when ``tag_ids`` covers no tag of some mandatory tag group. A failed first
    tag-list read propagates; a failed refresh keeps the first verdict."""
    tags = await project_tags(ctx, project_id)
    provided = {str(t) for t in tag_ids}
    missing = _missing_groups(tags, provided)
    known = {str(t.get("id")) for t in tags}
    if missing and provided - known:
        try:
            tags = await project_tags(ctx, project_id, refresh=True)
            missing = _missing_groups(tags, provided)
        except Exception:  # noqa: BLE001 - keep the cached verdict
            log.warning("tag list refresh failed for project %s", project_id, exc_info=True)
    if not missing:
        return
    listing = "\n".join(
        f"  - {sanitize_prose(name)}: " + ", ".join(_tag_line(t) for t in members) for name, members in missing
    )
    if tool == "task_create":
        raise GuardRefusal(
            "task_create requires at least one tag from every mandatory tag group, and none was given for:\n"
            f"{listing}\nRetry the same request unchanged except for adding tagIds (names like \"Type: Bug\" or "
            "numeric ids both work); do not rewrite the body."
        )
    raise GuardRefusal(
        f"{tool}: the tag list this call would leave on the task covers none of these mandatory tag groups:\n"
        f"{listing}\nRetry the same call with add_tag_ids=[\"<group>: <tag>\"] (keeps the task's current tags; names "
        "or ids accepted). If you send changes.tagIds instead, include a tag from each group above; that list replaces "
        "the task's tags entirely."
    )


async def enrich_task_tags(ctx: Context, project_id: str, tags: Any) -> Any:
    """A new tag list with missing ``name`` filled from the project tag list; on any failure (or a
    non-list input) the input is returned unchanged. Output only: never store the result as a read mark."""
    if not isinstance(tags, list) or not tags:
        return tags
    if all(isinstance(t, dict) and t.get("name") for t in tags):
        return tags
    try:
        known = {str(t.get("id")): t for t in await project_tags(ctx, project_id)}
    except Exception:  # noqa: BLE001 - enrichment is best effort
        log.debug("tag enrichment skipped for project %s", project_id, exc_info=True)
        return tags
    out = []
    for tag in tags:
        if isinstance(tag, dict) and not tag.get("name") and str(tag.get("id")) in known:
            out.append({**tag, "name": known[str(tag.get("id"))].get("name")})
        else:
            out.append(tag)
    return out
