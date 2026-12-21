"""Wiki page references: page id / wiki page URL parsing and wiki id resolution (B13, B32)."""

from __future__ import annotations

import re
import unicodedata
from typing import NamedTuple, NoReturn
from urllib.parse import urlsplit

from ..context import Context
from ..errors import DoorayApiError, GuardRefusal, InputError, OwnershipMismatch
from ..safety import check_id
from ..text import sanitize_for_prose

OWNER_KIND = "wiki_owner"
_DIGITS = re.compile(r"[0-9]+")
_ACCEPTED = (
    "https://<tenant>.dooray.com/wiki/{project-or-wiki-id}/{page-id}, https://<tenant>.dooray.com/project/pages/"
    "{page-id} or dooray://{tenant-id}/pages/{page-id}"
)


class WikiRef(NamedTuple):
    page_id: str
    wiki_id: str
    derived: bool  # True when the server chose wiki_id (it was omitted by the caller)


def _prefix(tool: str) -> str:
    return f"{tool}: " if tool else ""


def normalize_page_id(value: object, *, tool: str = "") -> str:
    """Numeric page id from an id or an accepted wiki page URL; anything else raises InputError."""
    text = str(value).strip()
    bad = InputError(
        f"{_prefix(tool)}'{sanitize_for_prose(text)}' is not a wiki page id. Pass the numeric page id or a Dooray "
        f"wiki page URL ({_ACCEPTED})."
    )
    if "://" not in text:
        if _DIGITS.fullmatch(text):
            return text
        raise bad
    if any(c.isspace() or unicodedata.category(c).startswith("C") for c in text):
        raise bad
    try:
        parts = urlsplit(text)
    except ValueError:
        raise bad from None
    scheme = parts.scheme.lower()
    segments = parts.path.rstrip("/").split("/")[1:]
    if any(s == "" for s in segments):
        raise bad
    if scheme in ("http", "https") and parts.netloc:
        if len(segments) == 3 and segments[0] == "wiki" and _DIGITS.fullmatch(segments[1]):
            if _DIGITS.fullmatch(segments[2]):
                return segments[2]
        if len(segments) == 3 and segments[:2] == ["project", "pages"] and _DIGITS.fullmatch(segments[2]):
            return segments[2]
    if scheme == "dooray" and _DIGITS.fullmatch(parts.netloc or "") and len(segments) == 2:
        if segments[0] == "pages" and _DIGITS.fullmatch(segments[1]):
            return segments[1]
    raise bad


def remember_owner(ctx: Context, page_id: str, wiki_id: str | None) -> None:
    """Record the wiki a page response reported (``result.wikiId``) for later wiki_id derivation."""
    if wiki_id:
        ctx.ledger.remember(OWNER_KIND, page_id, str(wiki_id))


def forget_owner(ctx: Context, page_id: str) -> None:
    ctx.ledger.forget(OWNER_KIND, page_id)


async def lookup_page_wiki(ctx: Context, page_id: str) -> str | None:
    """GET /wiki/v1/pages/{page_id} (no wiki in the path) and return its ``wikiId`` (also remembered).
    HTTP failures propagate as DoorayApiError."""
    result = await ctx.http.get(f"/wiki/v1/pages/{page_id}")
    wiki = result.get("wikiId") if isinstance(result, dict) else None
    if wiki:
        remember_owner(ctx, page_id, str(wiki))
        return str(wiki)
    return None


async def resolve_wiki(ctx: Context, page_id: object, wiki_id: object | None, *, tool: str = "") -> WikiRef:
    """Normalize ``page_id`` and pick the wiki to address (B32).

    Omitted wiki_id: the remembered owner, else the project-less page lookup (404 -> InputError).
    Given wiki_id: used as is, unless a remembered owner differs; then the page lookup decides and a
    different real owner raises OwnershipMismatch."""
    pid = normalize_page_id(page_id, tool=tool)
    check_id("page_id", pid, tool=tool)
    given = str(wiki_id).strip() if wiki_id is not None and str(wiki_id).strip() else None
    if given is None:
        owner = ctx.ledger.recall(OWNER_KIND, pid)
        if owner:
            return WikiRef(pid, owner, True)
        try:
            owner = await lookup_page_wiki(ctx, pid)
        except DoorayApiError as exc:
            if exc.status == 404:
                raise InputError(
                    f"{_prefix(tool)}page '{pid}' was not found when looking up its wiki (HTTP 404). Check page_id; "
                    "wiki_page_list shows page ids."
                ) from None
            raise
        if not owner:
            raise InputError(f"{_prefix(tool)}the page lookup for '{pid}' carried no wikiId; pass wiki_id.")
        return WikiRef(pid, owner, True)
    check_id("wiki_id", given, tool=tool)
    remembered = ctx.ledger.recall(OWNER_KIND, pid)
    if remembered and remembered != given:
        actual = await lookup_page_wiki(ctx, pid)
        if actual and actual != given:
            raise ownership_error(tool, pid, given, actual)
    return WikiRef(pid, given, False)


def ownership_error(tool: str, page_id: str, given: str, actual: str) -> OwnershipMismatch:
    return OwnershipMismatch(
        f"{_prefix(tool)}page '{page_id}' belongs to wiki '{actual}', not '{given}'; nothing was sent. Omit wiki_id or "
        f"use '{actual}'."
    )


async def raise_for_wiki_404(ctx: Context, ref: WikiRef, error: DoorayApiError, *, tool: str = "") -> NoReturn:
    """Turn a 404 from a wiki-scoped call into the right error (B32 4-5).

    derived: the remembered owner is dropped and a GuardRefusal says the page may have moved (no retry).
    explicit: the project-less lookup is tried once; a different owner raises OwnershipMismatch, otherwise
    the original error is re-raised."""
    if ctx.ledger.recall(OWNER_KIND, ref.page_id) == ref.wiki_id:
        forget_owner(ctx, ref.page_id)
    if ref.derived:
        raise GuardRefusal(
            f"{_prefix(tool)}wiki '{ref.wiki_id}', derived from page '{ref.page_id}' because wiki_id was omitted, no "
            "longer has that page (HTTP 404). The page may have moved to another wiki or been removed; the "
            f"remembered wiki was dropped and nothing was retried. Call wiki_page_get(page_id='{ref.page_id}') to "
            "learn its current wiki, then repeat."
        ) from error
    try:
        actual = await lookup_page_wiki(ctx, ref.page_id)
    except DoorayApiError:
        raise error from None
    if actual and actual != ref.wiki_id:
        raise ownership_error(tool, ref.page_id, ref.wiki_id, actual) from error
    raise error
