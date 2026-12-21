"""Wiki tools: wikis, pages, page files, page comments and shared links (B1, B2, B6, B9, B12-B16, B18, B32, B33)."""

from __future__ import annotations

import copy
import json
import logging
import re
from pathlib import Path
from typing import Any, Literal

from pydantic import AliasChoices, Field

from ..context import Context
from ..errors import DoorayApiError, GuardRefusal, InputError, OwnershipMismatch, ResponseShapeError, ToolError
from ..files import snapshot_stem, source_notice
from ..ledger import READ_MARK_TTL, sha256_hex
from ..registry import Args, NoArgs, tool
from ..reply import Reply, list_reply
from ..safety import check_id, scan_outbound
from ..text import (
    MARKDOWN,
    MERMAID_FIELD_HINT,
    body_in_file_marker,
    body_marker_refusal,
    entity_preservation_notice,
    escape_lone_tildes,
    invisible_chars_notice,
    is_body_marker,
    is_markdown,
    noop_body_notice,
    read_view,
    same_body,
    sanitize_for_prose,
    write_form,
)
from ._wiki_ref import (
    OWNER_KIND,
    WikiRef,
    forget_owner,
    lookup_page_wiki,
    normalize_page_id,
    raise_for_wiki_404,
    remember_owner,
    resolve_wiki,
)

log = logging.getLogger(__name__)

_WIKIS = "/wiki/v1/wikis"
_PAGES = "/wiki/v1/pages"

PAGE_READ = "wiki_page_read"  # key "{wiki_id}:{page_id}" -> {"version", "digest"}
PAGE_LAST_WIKI = "wiki_page_last_read_wiki"  # key page_id -> wiki_id of the last read
COMMENT_READ = "wiki_comment_read"  # key "{page_id}:{comment_id}" -> sha256 of the stored body

_VERSION_CONFLICT = "최신 버전이 아니"  # Dooray's (Korean) optimistic-lock rejection text
_DIGITS = re.compile(r"[0-9]+")
_PERSONAL_PAGE_SIZE = 50
_PERSONAL_MAX_PAGES = 20

_MENTION_HINT = (
    "Mention a member as [@Display Name](dooray://0/members/{organizationMemberId}); Dooray fills in the tenant id "
    "and nickname when it saves, so leave that filled-in form untouched when you read it back."
)
_PAGING_NOTE = "The response has no total count: when exactly `size` items come back, request the next page."
_MIME_DESC = (
    "Body format: text/x-markdown (default) or text/html. Dooray stores wiki comments as markdown either way; "
    "text/html only turns off this server's lone-tilde escaping, so a single '~' may then render as strikethrough."
)


# ---------------------------------------------------------------------------
# shared pieces


def _page_path(wiki_id: str, page_id: str, *rest: str) -> str:
    return "/".join([f"{_WIKIS}/{wiki_id}/pages/{page_id}", *rest])


def _require_list(result: Any, what: str) -> list[Any]:
    if not isinstance(result, list):
        raise ResponseShapeError(f"Unexpected response: the {what} was not an array.")
    return result


def _body_parts(obj: Any) -> tuple[str | None, str]:
    """(mimeType, stored content) of an object's ``body``; a missing body or content counts as ''."""
    body = obj.get("body") if isinstance(obj, dict) else None
    if not isinstance(body, dict):
        return None, ""
    content = body.get("content")
    return body.get("mimeType"), content if isinstance(content, str) else ""


def _set_body_content(obj: dict[str, Any], content: str) -> None:
    body = obj.get("body")
    if isinstance(body, dict):
        body["content"] = content


def _plain_digits(param: str, value: str, tool_name: str) -> str:
    text = value.strip()
    if not _DIGITS.fullmatch(text):
        raise InputError(f"{tool_name}: {param} must be a numeric id (ASCII digits), got '{sanitize_for_prose(text)}'.")
    return text


def _ok(result: Any) -> Any:
    return {"ok": True} if result in (None, {}, []) else result


def _deliver_body(
    ctx: Context,
    obj: dict[str, Any],
    raw: str,
    mime: str | None,
    *,
    output_file: str | None,
    stem: str,
    label: str,
    send_back: str,
) -> list[str]:
    """Put the caller-facing body into ``obj`` (inline, or exported to a file with a placeholder) and return
    the notices. Raises (from FileGate) before anything is recorded when the export is refused."""
    export_text = read_view(raw, mime, inline=False)
    notices: list[str] = []
    if output_file or ctx.files.should_offload(len(export_text)):
        path = ctx.files.export(export_text, stem=stem, suffix=".md", output_file=output_file)
        size = path.stat().st_size
        _set_body_content(obj, body_in_file_marker(size, path))
        notices.append(
            f"Body of {label} written to {path} ({size} bytes, mimeType {mime or MARKDOWN}). The file ends with a "
            f"newline; edit it locally, then send it back through content_file of {send_back}. This server never "
            "rewrites that file."
        )
        extras = [invisible_chars_notice(export_text)]
        if is_markdown(mime):
            extras.append(entity_preservation_notice(export_text))
        notices.extend(n for n in extras if n)
        return notices
    display = read_view(raw, mime, inline=True)
    _set_body_content(obj, display)
    extra = invisible_chars_notice(display)
    if extra:
        notices.append(extra)
    return notices


async def _comment_404(ctx: Context, ref: WikiRef, error: DoorayApiError, tool_name: str) -> None:
    """Decide whether a 404 on a comment call belongs to the comment or to the page (rule 6).

    Returns when the page is still in the addressed wiki (the comment is gone); raises otherwise."""
    try:
        actual = await lookup_page_wiki(ctx, ref.page_id)
    except DoorayApiError as lookup_error:
        if lookup_error.status == 404:
            if ctx.ledger.recall(OWNER_KIND, ref.page_id) == ref.wiki_id:
                forget_owner(ctx, ref.page_id)
            raise InputError(
                f"{tool_name}: page '{ref.page_id}' was not found at all (HTTP 404), so its comments cannot be "
                "reached. Check page_id; wiki_page_list shows page ids."
            ) from error
        raise
    if actual is None:
        raise InputError(
            f"{tool_name}: the comment call answered 404 and the page lookup carried no wikiId, so it cannot be told "
            f"whether page '{ref.page_id}' moved or the comment is gone. Read the page with wiki_page_get first."
        ) from error
    if actual == ref.wiki_id:
        return
    if ref.derived:
        await raise_for_wiki_404(ctx, ref, error, tool=tool_name)
    raise OwnershipMismatch(
        f"{tool_name}: wiki_id '{ref.wiki_id}' does not own page '{ref.page_id}'; the page belongs to wiki "
        f"'{actual}', which is why the comment was not found there. Retry with wiki_id='{actual}' or omit wiki_id."
    ) from error


# ---------------------------------------------------------------------------
# wikis


class WikiListArgs(Args):
    page: int = Field(0, ge=0, description="Zero-based page number.")
    size: int = Field(100, ge=1, description="Page size. " + _PAGING_NOTE)


@tool(
    "wiki_list",
    kind="read",
    description=(
        "List the wikis this token can access (project wikis and the personal wiki), one page at a time. Each item "
        "has id, name, type, scope, project and home.pageId (the wiki's root page; top-level pages are its "
        "children, listed by wiki_page_list). " + _PAGING_NOTE + " Returns no pages or page bodies."
    ),
)
async def wiki_list(ctx: Context, args: WikiListArgs) -> Reply:
    result, total = await ctx.http.get_page(_WIKIS, params={"page": args.page, "size": args.size})
    return list_reply(_require_list(result, "wiki list"), total)


@tool(
    "wiki_personal_get",
    kind="read",
    description=(
        "Find the caller's personal (private) wiki among the wikis this token can see and return that one wiki "
        "object (same shape as a wiki_list item). Use it to learn the personal wiki id and its home.pageId. "
        "Returns no pages."
    ),
)
async def wiki_personal_get(ctx: Context, args: NoArgs) -> Reply:
    for page in range(_PERSONAL_MAX_PAGES):
        result = await ctx.http.get(_WIKIS, params={"page": page, "size": _PERSONAL_PAGE_SIZE})
        items = _require_list(result, "wiki list")
        for item in items:
            if isinstance(item, dict) and item.get("type") == "private":
                return Reply(data=item)
        if len(items) < _PERSONAL_PAGE_SIZE:
            break
    raise ToolError(
        "wiki_personal_get: No personal wiki was found among the wikis this token can see (searched up to "
        f"{_PERSONAL_MAX_PAGES} pages of {_PERSONAL_PAGE_SIZE})."
    )


# ---------------------------------------------------------------------------
# pages


class PageListArgs(Args):
    wiki_id: str = Field(description="Wiki id (from wiki_list). Required: it is never derived.")
    parent_page_id: str | None = Field(
        None,
        description=(
            "Numeric id of the parent page. Omit it to get only the wiki's root page (root: true, usually Home); "
            "pass the root id (home.pageId from wiki_list) to list the top-level pages."
        ),
    )


@tool(
    "wiki_page_list",
    kind="read",
    description=(
        "List the pages one level below a parent page of a wiki (id, subject, creator, wikiId, version, "
        "parentPageId, root, createdAt, updatedAt). Call it again with a child id to go deeper. Not paginated. "
        "Returns no page bodies; read a body with wiki_page_get."
    ),
)
async def wiki_page_list(ctx: Context, args: PageListArgs) -> Reply:
    params = None
    if args.parent_page_id is not None and args.parent_page_id.strip():
        params = {"parentPageId": _plain_digits("parent_page_id", args.parent_page_id, "wiki_page_list")}
    result, total = await ctx.http.get_page(f"{_WIKIS}/{args.wiki_id.strip()}/pages", params=params)
    items = _require_list(result, "page list")
    for item in items:
        if isinstance(item, dict) and item.get("id") is not None:
            remember_owner(ctx, str(item["id"]), item.get("wikiId"))
    return list_reply(items, total)


_PAGE_ID_DESC = (
    "Numeric page id, or a Dooray wiki page URL of the form https://<tenant>.dooray.com/wiki/{project-id}/{page-id}, "
    "https://<tenant>.dooray.com/project/pages/{page-id} or dooray://{tenant-id}/pages/{page-id}. Other URLs, "
    "including share links (/share/pages/{token}), are refused."
)
_WIKI_ID_OPTIONAL = (
    "Wiki id. Optional: omitted, it is derived from the page; a value that is not the page's wiki is refused."
)


class PageGetArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC)
    wiki_id: str | None = Field(
        None, description="Wiki id. Optional: given, the page is read under that wiki; omitted, by page id alone."
    )
    output_file: str | None = Field(
        None,
        description=(
            "Absolute path of a file that does not exist yet, inside the scratch directory or "
            "DOORAY_OUTPUT_ALLOWED_ROOTS. The body is written there (newline-terminated, HTML entities kept as "
            "stored) and the response carries a placeholder. Omitted, a body longer than DOORAY_INLINE_MAX_CHARS "
            "is saved to the scratch directory automatically."
        ),
    )


@tool(
    "wiki_page_get",
    kind="read",
    description=(
        "Read one wiki page: metadata (subject, wikiId, version, parentPageId, files with their pageFileId ids) and "
        "its body. Reading the page is required before wiki_page_update can replace its body. The response wikiId "
        "is the page's real wiki and may be passed as wiki_id to other wiki tools. Inline output shows HTML "
        "entities decoded (pages saved from the web UI store entities such as &#91;), so compare body text with "
        "care. Does not return comments or shared links."
    ),
)
async def wiki_page_get(ctx: Context, args: PageGetArgs) -> Reply:
    tool_name = "wiki_page_get"
    pid = normalize_page_id(args.page_id, tool=tool_name)
    check_id("page_id", pid, tool=tool_name)
    given = args.wiki_id.strip() if args.wiki_id and args.wiki_id.strip() else None
    if given:
        try:
            result = await ctx.http.get(_page_path(given, pid))
        except DoorayApiError as exc:
            if exc.status == 404:
                await raise_for_wiki_404(ctx, WikiRef(pid, given, False), exc, tool=tool_name)
            raise
    else:
        result = await ctx.http.get(f"{_PAGES}/{pid}")
    page = copy.deepcopy(result) if isinstance(result, dict) else {}
    owner = page.get("wikiId")
    remember_owner(ctx, pid, owner)
    mime, raw = _body_parts(page)
    subject = sanitize_for_prose(page.get("subject") or "")
    notices = _deliver_body(
        ctx,
        page,
        raw,
        mime,
        output_file=args.output_file,
        stem=f"wiki-{pid}-body",
        label=f"page '{pid}' (subject: {subject})",
        send_back="wiki_page_update",
    )
    mark_wiki = str(owner) if owner else given
    if mark_wiki:
        mark = {"version": page.get("version"), "digest": sha256_hex(raw.rstrip("\n"))}
        ctx.ledger.remember(PAGE_READ, f"{mark_wiki}:{pid}", mark, ttl=READ_MARK_TTL)
        ctx.ledger.remember(PAGE_LAST_WIKI, pid, mark_wiki, ttl=READ_MARK_TTL)
    return Reply(data=page, notices=notices)


class ReferrerMember(Args):
    organizationMemberId: str = Field(description="Member id of the referrer.")  # noqa: N815


class Referrer(Args):
    type: Literal["member"] = Field("member", description="Referrer type; only members can be expressed.")
    member: ReferrerMember


class NewPageBody(Args):
    mimeType: str = Field(MARKDOWN, description="Body format, text/x-markdown by default.")  # noqa: N815
    content: str = Field(
        "",
        description=(
            "Page body (markdown). The key must be present when body is given. " + _MENTION_HINT + " "
            + MERMAID_FIELD_HINT
        ),
    )


class NewPage(Args):
    parentPageId: str = Field(  # noqa: N815
        validation_alias=AliasChoices("parentPageId", "parent_page_id"),
        description=(
            "Parent page id. For a top-level page use the wiki's root page id (home.pageId from wiki_list); "
            "otherwise take it from wiki_page_list. It must be a page of the same wiki (not checked by the server)."
        ),
    )
    subject: str = Field(description="Page title.")
    body: NewPageBody | None = Field(
        None, description="{mimeType, content}. Required unless content_file is given."
    )
    attachFileIds: list[str] = Field(  # noqa: N815
        default_factory=list,
        validation_alias=AliasChoices("attachFileIds", "attach_file_ids"),
        description=(
            "Ignored by the server on page creation (the new page gets no attachments); upload files to the "
            "created page with wiki_file_upload instead."
        ),
    )
    referrers: list[Referrer] = Field(
        default_factory=list, description='Referrers, each {"type": "member", "member": {"organizationMemberId": ...}}.'
    )


class PageCreateArgs(Args):
    wiki_id: str = Field(description="Wiki to create the page in. Required: it names the target and is never derived.")
    page: NewPage = Field(description="The new page.")
    content_file: str | None = Field(
        None,
        description=(
            "Absolute path of a UTF-8 file whose content becomes the markdown body; faster for long bodies. "
            "Mutually exclusive with page.body.content."
        ),
    )


@tool(
    "wiki_page_create",
    kind="write",
    idempotent=False,
    description=(
        "Create a new page in a wiki under the given parent page, with a subject and a markdown body (inline in "
        "page.body or from content_file). Note: wiki pages cannot be deleted through the API (web UI only), so "
        "every page created here, including test pages, stays. Returns the API result for the new page; read the "
        "page back with wiki_page_get."
    ),
)
async def wiki_page_create(ctx: Context, args: PageCreateArgs) -> Reply:
    tool_name = "wiki_page_create"
    spec = args.page
    notices: list[str] = []
    source: Path | None = None
    if args.content_file:
        if spec.body is not None and spec.body.content:
            raise InputError(f"{tool_name}: page.body.content and content_file are mutually exclusive; pass only one.")
        content, source = ctx.files.read_source_text(args.content_file, "content_file")
        mime = MARKDOWN
    else:
        if spec.body is None or "content" not in spec.body.model_fields_set:
            raise InputError(
                f"{tool_name}: A page body with a 'content' key is required: pass page.body={{'mimeType': "
                "'text/x-markdown', 'content': ...}} or content_file with an absolute path."
            )
        content, mime = spec.body.content, spec.body.mimeType
    if is_body_marker(content):
        raise InputError(body_marker_refusal(tool_name))
    payload = {
        "parentPageId": spec.parentPageId,
        "subject": spec.subject,
        "body": {"mimeType": mime, "content": write_form(content, mime)},
        "attachFileIds": list(spec.attachFileIds),
        "referrers": [r.model_dump() for r in spec.referrers],
    }
    result = await ctx.http.post(f"{_WIKIS}/{args.wiki_id.strip()}/pages", json=payload)
    if source is not None:
        notices.append(source_notice(source))
    if spec.attachFileIds:
        notices.append(
            "The server ignores attachFileIds on page creation, so the new page has no attachments. Upload files to "
            "the created page with wiki_file_upload instead."
        )
    return Reply(data=_ok(result), notices=notices)


class PageUpdateArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC)
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)
    subject: str | None = Field(
        None,
        description=(
            "New title. May be combined with a body change; alone it renames the page without a prior read."
        ),
    )
    content: str | None = Field(
        None,
        description=(
            "New ENTIRE page body (markdown); replaces the current body. Mutually exclusive with content_file. "
            "Embed an image uploaded with wiki_file_upload as ![](/page-files/{pageFileId}). " + _MENTION_HINT + " "
            + MERMAID_FIELD_HINT
        ),
    )
    content_file: str | None = Field(
        None, description="Absolute path of a UTF-8 file whose content becomes the new body (e.g. a file exported "
        "by wiki_page_get output_file and edited)."
    )
    force: bool = Field(
        False,
        description=(
            "Overwrite without the version lock and the replay check. Only when the user explicitly asked to "
            "discard a concurrent edit; the replaced body is saved to a scratch file first. A prior wiki_page_get "
            "is still required."
        ),
    )


def _snapshot_page(ctx: Context, page_id: str, result: Any) -> str:
    mime, raw = _body_parts(result)
    text = read_view(raw, mime, inline=False)
    path = ctx.files.snapshot_or_none(text, snapshot_stem("wiki-page", page_id), ".md")
    if path is None:
        return (
            f"force=true skipped the concurrent-edit check for page '{page_id}', but the current content could not "
            "be saved first (see server logs)."
        )
    return (
        f"force=true skipped the concurrent-edit check for page '{page_id}'. The content this write replaced "
        f"({path.stat().st_size} bytes) was saved to {path}."
    )


@tool(
    "wiki_page_update",
    kind="write",
    idempotent=True,
    description=(
        "Replace a wiki page's whole body and/or rename it. A body change needs a prior wiki_page_get of the page "
        "(its version is sent so a concurrent edit is detected: the server rejects a stale version and this tool "
        "refuses the same body again until it is merged); a rename alone needs no read. The body is written first, "
        "then the title. Every success clears the read mark, so read the page again before the next body edit. "
        "Returns {pageId, wikiId, bodyUpdated, subjectUpdated}, not the page."
    ),
)
async def wiki_page_update(ctx: Context, args: PageUpdateArgs) -> Reply:
    tool_name = "wiki_page_update"
    if args.content is not None and args.content_file:
        raise InputError(f"{tool_name}: content and content_file are mutually exclusive; pass at most one.")
    has_body = args.content is not None or bool(args.content_file)
    if not has_body and args.subject is None:
        raise InputError(f"{tool_name}: Pass at least one of content, content_file or subject.")
    pid = normalize_page_id(args.page_id, tool=tool_name)
    check_id("page_id", pid, tool=tool_name)
    notices: list[str] = []
    ref: WikiRef | None = None
    body_updated = False

    if has_body:
        source: Path | None = None
        if args.content_file:
            new, source = ctx.files.read_source_text(args.content_file, "content_file")
        else:
            new = args.content or ""
        if is_body_marker(new):
            raise InputError(body_marker_refusal(tool_name))
        scan_outbound(new, ctx.settings.token)
        ref = await resolve_wiki(ctx, pid, args.wiki_id, tool=tool_name)
        key = f"{ref.wiki_id}:{pid}"
        mark = ctx.ledger.recall(PAGE_READ, key)
        if not isinstance(mark, dict):
            other = ctx.ledger.recall(PAGE_LAST_WIKI, pid)
            if other and other != ref.wiki_id:
                raise GuardRefusal(
                    f"{tool_name}: This page was last read under wiki '{other}', not under wiki '{ref.wiki_id}' — it "
                    f"may have moved. Call wiki_page_get with page_id '{pid}' (it reports the current wiki_id), then "
                    "repeat."
                )
            text = (
                f"{tool_name}: this call replaces the ENTIRE page body, so read it first: call wiki_page_get with "
                f"page_id '{pid}' (use output_file to edit locally, then send it back through content_file)."
            )
            if not ref.derived:
                text += (
                    " If you already read it, the wiki_id you passed is not the page's wiki; use the wikiId from "
                    "that read."
                )
            raise GuardRefusal(text)
        digest = sha256_hex(new)
        replay_key = f"wiki-page:{key}"
        if not args.force and ctx.ledger.is_replay(replay_key, digest):
            raise GuardRefusal(
                f"{tool_name}: This exact content was just rejected as a conflict for page '{pid}' — it was resent "
                "without merging the other edit. Re-read with wiki_page_get (output_file), merge, then send the "
                "merged body. Use force=true only if the user explicitly asked to discard the other edit."
            )
        if args.force:
            try:
                current = await ctx.http.get(_page_path(ref.wiki_id, pid))
                notices.append(_snapshot_page(ctx, pid, current))
            except Exception:  # noqa: BLE001 - the snapshot must never block the write it protects
                log.warning("wiki page snapshot read failed", exc_info=True)
                notices.append(
                    f"force=true skipped the concurrent-edit check for page '{pid}', but the current content could "
                    "not be saved first (see server logs)."
                )
        escaped = escape_lone_tildes(new)
        unchanged = mark.get("digest") == sha256_hex(escaped.rstrip("\n"))
        version = None if args.force else mark.get("version")
        payload: dict[str, Any] = {"body": {"mimeType": MARKDOWN, "content": escaped}}
        if version is not None:
            payload["version"] = version
        try:
            await ctx.http.put(_page_path(ref.wiki_id, pid, "content"), json=payload)
        except DoorayApiError as exc:
            if exc.status == 404:
                ctx.ledger.forget(PAGE_READ, key)
                await raise_for_wiki_404(ctx, ref, exc, tool=tool_name)
            server_text = f"{exc.api_message or ''} {exc.body_text or ''}"
            if exc.status == 500 and _VERSION_CONFLICT in server_text:
                ctx.ledger.forget(PAGE_READ, key)
                ctx.ledger.note_rejection(replay_key, digest)
                raise GuardRefusal(
                    f"{tool_name}: Page '{pid}' was changed by someone else after you read it (version {version}), so "
                    "the edit was rejected to avoid overwriting their work. Re-read with wiki_page_get, merge your "
                    "change into the latest content, and send the merged body — resending this same content is "
                    "refused again. Use force=true only if the user explicitly asked to discard the other edit; this "
                    "refusal also cleared the read mark, so even with force=true you must re-read first."
                ) from exc
            raise
        body_updated = True
        ctx.ledger.forget(PAGE_READ, key)
        ctx.ledger.clear_rejections(replay_key)
        if source is not None:
            notices.append(source_notice(source))
        if unchanged:
            notices.append(noop_body_notice("the page body you last read"))

    subject_updated = False
    if args.subject is not None:
        if ref is None:
            ref = await resolve_wiki(ctx, pid, args.wiki_id, tool=tool_name)
        try:
            await ctx.http.put(_page_path(ref.wiki_id, pid, "title"), json={"subject": args.subject})
        except Exception as exc:
            if body_updated:
                raise ToolError(
                    f"{tool_name}: Page '{pid}' is half updated: the new body was saved but the rename failed. Do not "
                    "resend the body; retry the rename alone (subject only, no prior read needed). The body write "
                    f"cleared the read mark, so a further body edit needs wiki_page_get again. Rename error: {exc}"
                ) from exc
            if isinstance(exc, DoorayApiError) and exc.status == 404:
                await raise_for_wiki_404(ctx, ref, exc, tool=tool_name)
            raise
        subject_updated = True
        ctx.ledger.forget(PAGE_READ, f"{ref.wiki_id}:{pid}")

    return Reply(
        data={"pageId": pid, "wikiId": ref.wiki_id, "bodyUpdated": body_updated, "subjectUpdated": subject_updated},
        notices=notices,
    )


async def _scoped_page(ctx: Context, ref: WikiRef, tool_name: str) -> dict[str, Any]:
    """GET the page under ``ref.wiki_id``; a 404 becomes the moved-page or ownership error."""
    try:
        page = await ctx.http.get(_page_path(ref.wiki_id, ref.page_id))
    except DoorayApiError as exc:
        if exc.status == 404:
            await raise_for_wiki_404(ctx, ref, exc, tool=tool_name)
        raise
    if not isinstance(page, dict):
        raise ResponseShapeError(f"{tool_name}: Unexpected response: the page lookup returned no page object.")
    remember_owner(ctx, ref.page_id, page.get("wikiId"))
    return page


class PageDeleteArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC)
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)
    force: bool = Field(
        False,
        description=(
            "Delete without a prior wiki_page_get and even if the page changed since that read. Does NOT skip the "
            "root-page refusal or the wiki ownership check."
        ),
    )


@tool(
    "wiki_page_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Delete one wiki page. The API has no restore, so the page must have been read with wiki_page_get in this "
        "session and be unchanged since, unless force=true; its body is saved to a scratch file first and the path "
        "is returned. Child pages are not deleted: the server re-attaches them under the deleted page's parent, and "
        "the response says how many moved. The wiki's root page is refused. Attachments and comments go with the "
        "page."
    ),
)
async def wiki_page_delete(ctx: Context, args: PageDeleteArgs) -> Reply:
    tool_name = "wiki_page_delete"
    ref = await resolve_wiki(ctx, args.page_id, args.wiki_id, tool=tool_name)
    pid = ref.page_id
    page = await _scoped_page(ctx, ref, tool_name)
    if page.get("root"):
        raise GuardRefusal(
            f"{tool_name}: Page '{pid}' is the root page of wiki '{ref.wiki_id}'; it was NOT deleted. force=true does "
            "not skip this check."
        )
    owner = str(page.get("wikiId") or ref.wiki_id)
    mime, raw = _body_parts(page)
    if not args.force:
        mark = ctx.ledger.recall(PAGE_READ, f"{owner}:{pid}")
        if mark is None:
            raise GuardRefusal(
                f"{tool_name}: Refusing to delete page '{pid}': deletion cannot be undone through the API. Read it "
                "first with wiki_page_get so you know what is removed, or pass force=true."
            )
        if mark.get("digest") != sha256_hex(raw.rstrip("\n")):
            raise GuardRefusal(
                f"{tool_name}: Page '{pid}' changed since it was read (version {mark.get('version')} -> "
                f"{page.get('version')}); it was NOT deleted. Read it again with wiki_page_get, or pass force=true."
            )
    snapshot = ctx.files.snapshot_or_none(read_view(raw, mime, inline=False), snapshot_stem("wiki-page", pid), ".md")
    if snapshot is None and not args.force:
        raise GuardRefusal(
            f"{tool_name}: The page body could not be saved to the scratch directory first (see server logs), so "
            f"page '{pid}' was NOT deleted. Pass force=true to delete without the saved copy."
        )
    children = await ctx.http.get(f"{_WIKIS}/{owner}/pages", params={"parentPageId": pid})
    child_count = len(children) if isinstance(children, list) else 0
    try:
        await ctx.http.delete(_page_path(ref.wiki_id, pid))
    except DoorayApiError as exc:
        if exc.status == 404:
            await raise_for_wiki_404(ctx, ref, exc, tool=tool_name)
        raise
    ctx.ledger.forget(PAGE_READ, f"{owner}:{pid}")
    ctx.ledger.forget(PAGE_LAST_WIKI, pid)
    forget_owner(ctx, pid)
    parent = page.get("parentPageId")
    notices: list[str] = []
    if snapshot is not None:
        notices.append(f"The deleted page's body ({snapshot.stat().st_size} bytes) was saved to {snapshot}.")
    else:
        notices.append("force=true: the deleted page's body could not be saved first (see server logs).")
    if child_count:
        notices.append(
            f"{child_count} child page(s) were not deleted; the server re-attaches them under page '{parent}', the "
            "deleted page's parent."
        )
    return Reply(
        data={
            "pageId": pid,
            "wikiId": owner,
            "deleted": True,
            "childCount": child_count,
            "childrenMovedTo": parent,
            "snapshot": str(snapshot) if snapshot is not None else None,
        },
        notices=notices,
    )


class PageMoveArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC)
    target_parent_page_id: str = Field(
        description="Numeric id of the page to become the new parent (in target_wiki_id when that is given)."
    )
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)
    target_wiki_id: str | None = Field(
        None,
        description=(
            "Wiki to move the page into. Omitted, the page stays in its wiki. Moving between wikis is documented by "
            "Dooray but was not exercised by this server's live checks."
        ),
    )
    with_children: bool | None = Field(
        None,
        description=(
            "true moves the page with its child pages (the API default when omitted); false moves the page alone and "
            "leaves its children where they are."
        ),
    )
    before_page_id: str | None = Field(
        None,
        description=(
            "Sibling order under the new parent: a sibling page id places the page right after it, '0' places it "
            "first. Omitted, the order is left to the server."
        ),
    )


_MAX_ANCESTORS = 100


async def _is_inside(ctx: Context, wiki_id: str, page_id: str, target: str, tool_name: str) -> bool:
    """True when ``target`` is ``page_id`` or one of its descendants (walks the target's parent chain)."""
    current: str | None = target
    for _ in range(_MAX_ANCESTORS):
        if current is None:
            return False
        if current == page_id:
            return True
        node = await ctx.http.get(_page_path(wiki_id, current))
        if not isinstance(node, dict) or node.get("root"):
            return False
        parent = node.get("parentPageId")
        current = str(parent) if parent else None
    raise ToolError(f"{tool_name}: The target's parent chain is deeper than {_MAX_ANCESTORS} pages; nothing was moved.")


@tool(
    "wiki_page_move",
    kind="write",
    idempotent=True,
    description=(
        "Move a wiki page under another parent page, optionally into another wiki and to a given sibling position. "
        "Child pages move along unless with_children=false. Moving a page under itself or one of its own "
        "descendants is refused. Attachments, comments and the page id are kept. After the call the page is read "
        "back and the response reports the parent it really has. Does not change the title or body (use "
        "wiki_page_update)."
    ),
)
async def wiki_page_move(ctx: Context, args: PageMoveArgs) -> Reply:
    tool_name = "wiki_page_move"
    ref = await resolve_wiki(ctx, args.page_id, args.wiki_id, tool=tool_name)
    pid = ref.page_id
    target = _plain_digits("target_parent_page_id", args.target_parent_page_id, tool_name)
    target_wiki = (
        _plain_digits("target_wiki_id", args.target_wiki_id, tool_name)
        if args.target_wiki_id and args.target_wiki_id.strip()
        else None
    )
    before = None
    if args.before_page_id is not None and args.before_page_id.strip():
        before = _plain_digits("before_page_id", args.before_page_id, tool_name)
    same_wiki = target_wiki is None or target_wiki == ref.wiki_id
    if same_wiki and await _is_inside(ctx, ref.wiki_id, pid, target, tool_name):
        raise InputError(
            f"{tool_name}: Page '{target}' is page '{pid}' or one of its descendants; a page cannot be moved under "
            "itself. Nothing was moved."
        )
    body: dict[str, Any] = {"targetParentPageId": target}
    if target_wiki is not None:
        body["targetWikiId"] = target_wiki
    if args.with_children is not None:
        body["withChildren"] = args.with_children
    if before is not None:
        body["beforePageId"] = before
    try:
        await ctx.http.post(_page_path(ref.wiki_id, pid, "move"), json=body)
    except DoorayApiError as exc:
        if exc.status == 404:
            await raise_for_wiki_404(ctx, ref, exc, tool=tool_name)
        raise
    forget_owner(ctx, pid)
    where = target_wiki or ref.wiki_id
    after = await ctx.http.get(_page_path(where, pid))
    parent = after.get("parentPageId") if isinstance(after, dict) else None
    parent = str(parent) if parent is not None else None
    if isinstance(after, dict):
        remember_owner(ctx, pid, after.get("wikiId"))
    moved = parent == target
    notices = [] if moved else [
        f"{tool_name}: The server accepted the move, but reading page '{pid}' back shows it is NOT under "
        f"'{target}' (its parent is '{parent}'). Check the ids and the target wiki with wiki_page_get."
    ]
    return Reply(data={"pageId": pid, "wikiId": where, "parentPageId": parent, "moved": moved}, notices=notices)


# ---------------------------------------------------------------------------
# page files


class FileUploadArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC)
    file_path: str = Field(
        description=(
            "Absolute path of the local file to attach. The file at that path is sent as it is, so make sure it is "
            "the file you intend to publish; credential files are refused."
        )
    )
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)


@tool(
    "wiki_file_upload",
    kind="write",
    idempotent=False,
    description=(
        "Attach one local file to a wiki page and return {id, pageFileId, attachFileId}. Embed it in the body as "
        "![](/page-files/{pageFileId}) through wiki_page_update. Re-uploading the same name issues a new id. "
        "Does not change the page body."
    ),
)
async def wiki_file_upload(ctx: Context, args: FileUploadArgs) -> Reply:
    tool_name = "wiki_file_upload"
    pid = normalize_page_id(args.page_id, tool=tool_name)
    check_id("page_id", pid, tool=tool_name)
    source = ctx.files.upload_source(args.file_path, "file_path")
    ref = await resolve_wiki(ctx, pid, args.wiki_id, tool=tool_name)
    try:
        result = await ctx.http.upload(_page_path(ref.wiki_id, pid, "files"), source, data={"type": "general"})
    except DoorayApiError as exc:
        if exc.status == 404 or (exc.soft and exc.code == 404):
            await raise_for_wiki_404(ctx, ref, exc, tool=tool_name)
        raise
    return Reply(
        data=_ok(result),
        notices=[
            source_notice(source),
            "To embed the file in the page body, reference it as ![](/page-files/{pageFileId}); deleting or "
            "replacing a file does not rewrite existing references, and re-uploading the same name issues a NEW "
            "pageFileId. When replacing, upload the new file first, update the body to the new id, then delete the "
            "old file with wiki_file_delete.",
        ],
    )


class FileDeleteArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC + " The page the file is attached to.")
    file_id: str = Field(description="pageFileId of the file to delete (as returned by wiki_file_upload).")
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)
    force: bool = Field(
        False,
        description=(
            "Delete even if the page body still references the file. Does NOT skip the check that the file "
            "belongs to this page."
        ),
    )


def _count_refs(body: str, file_id: str) -> int:
    return len(re.findall(rf"(?<![0-9]){re.escape(file_id)}(?![0-9])", body))


@tool(
    "wiki_file_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Permanently delete one file attached to a wiki page. Refused when the file is not among the page's files "
        "(the server would delete by file id alone) or, unless force=true, while the page body still references it "
        "(a /page-files/ embed would break with no marker). Comments are not checked for references. Does not "
        "edit the page body."
    ),
)
async def wiki_file_delete(ctx: Context, args: FileDeleteArgs) -> Reply:
    tool_name = "wiki_file_delete"
    pid = normalize_page_id(args.page_id, tool=tool_name)
    check_id("page_id", pid, tool=tool_name)
    fid = args.file_id.strip()
    given = args.wiki_id.strip() if args.wiki_id and args.wiki_id.strip() else None
    remembered = ctx.ledger.recall(OWNER_KIND, pid)
    candidate = given or remembered
    derived = given is None
    refs: int | None = None
    try:
        page = await ctx.http.get(_page_path(candidate, pid) if candidate else f"{_PAGES}/{pid}")
    except DoorayApiError as exc:
        if exc.status == 404:
            if candidate is None or remembered == candidate:
                forget_owner(ctx, pid)
            where = f"under wiki '{candidate}'" if candidate else "at all"
            extra = " wiki_id was omitted and the remembered wiki was dropped." if derived and candidate else ""
            raise OwnershipMismatch(
                f"{tool_name}: Page '{pid}' was not found {where} (HTTP 404), so file '{fid}' was NOT deleted. The "
                "page may belong to another wiki or not exist. The server does not check a file DELETE against its "
                "path — it deletes by file id whatever wiki or page the path names — so this server refuses "
                "instead. Call wiki_page_get (wiki_id may be omitted) to learn the real wiki, then retry. force=true "
                f"does not skip this check.{extra}"
            ) from exc
        if candidate is None:
            raise
        log.warning("wiki_file_delete reference check failed", exc_info=True)
        page = None
    except Exception:
        if candidate is None:
            raise
        log.warning("wiki_file_delete reference check failed", exc_info=True)
        page = None
    wiki = candidate
    if isinstance(page, dict):
        actual = page.get("wikiId")
        if candidate is None:
            if not actual:
                raise InputError(
                    f"{tool_name}: The page lookup carried no wikiId, so the wiki could not be derived and file "
                    f"'{fid}' was NOT deleted; pass wiki_id."
                )
            wiki = str(actual)
        elif actual and str(actual) != candidate:
            raise OwnershipMismatch(
                f"{tool_name}: page '{pid}' belongs to wiki '{actual}', not '{candidate}', so file '{fid}' was NOT "
                f"deleted. Retry with wiki_id='{actual}' or omit wiki_id. force=true does not skip this check."
            )
        remember_owner(ctx, pid, actual)
        files = page.get("files")
        if isinstance(files, list):
            ids = {str(f.get("id")) for f in files if isinstance(f, dict)}
            if fid not in ids:
                raise OwnershipMismatch(
                    f"{tool_name}: File '{fid}' is not among the files of page '{pid}' (wiki '{wiki}'), so it was "
                    "NOT deleted. The server would delete it by file id alone even if it belongs to another page, "
                    "so this server refuses. Check page_id and file_id: wiki_page_get lists the page's files with "
                    "their ids. force=true does not skip this check."
                )
            refs = _count_refs(_body_parts(page)[1], fid)
        else:
            log.warning("wiki_file_delete: page response carried no files list")
    elif wiki is None:
        raise ToolError(f"{tool_name}: the page lookup returned no page, so file '{fid}' was NOT deleted.")
    if refs and not args.force:
        raise GuardRefusal(
            f"{tool_name}: File '{fid}' is still referenced {refs} time(s) in this page's body. Deleting it leaves "
            "the reference behind with no marker at all — a /page-files/ embed just breaks. Safe order: upload the "
            "replacement, update the body to the NEW pageFileId (wiki_page_update), then delete this one. To delete "
            "anyway, retry with force=true."
        )
    result = await ctx.http.delete(_page_path(wiki, pid, "files", fid))
    notices: list[str] = []
    unverified = (
        "The reference check itself failed (see server logs), so references and the file's ownership by this page "
        "were NOT verified."
    )
    if args.force:
        if refs is None:
            detail = unverified
        elif refs:
            detail = f"The file was still referenced {refs} time(s) in the page body."
        else:
            detail = "No references were found in the page body."
        notices.append(f"force=true skipped the reference-check guard for wiki_file_delete. {detail}")
    elif refs is None:
        notices.append(f"{tool_name}: the reference check itself failed (see server logs), so references and the "
                       "file's ownership by this page were NOT verified.")
    return Reply(data=_ok(result), notices=notices)


# ---------------------------------------------------------------------------
# comments


class CommentListArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC)
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)
    page: int = Field(0, ge=0, description="Zero-based page number of the comment list.")
    size: int = Field(
        20,
        ge=1,
        description=(
            "Comments per page. " + _PAGING_NOTE + " Only the comments of the returned page are marked as read for "
            "wiki_comment_update."
        ),
    )
    output_file: str | None = Field(
        None,
        description=(
            "Absolute path of a file that does not exist yet, inside the scratch directory or "
            "DOORAY_OUTPUT_ALLOWED_ROOTS. The whole list is written there as JSON (HTML entities kept as stored) "
            "and the response carries only the count and the path."
        ),
    )


@tool(
    "wiki_comment_list",
    kind="read",
    description=(
        "Read one page of a wiki page's comments (id, page, createdAt, modifiedAt, creator, body) and mark each "
        "returned comment as read, which wiki_comment_update requires. " + _PAGING_NOTE + " Does not return the "
        "page body."
    ),
)
async def wiki_comment_list(ctx: Context, args: CommentListArgs) -> Reply:
    tool_name = "wiki_comment_list"
    ref = await resolve_wiki(ctx, args.page_id, args.wiki_id, tool=tool_name)
    try:
        result, total = await ctx.http.get_page(
            _page_path(ref.wiki_id, ref.page_id, "comments"), params={"page": args.page, "size": args.size}
        )
    except DoorayApiError as exc:
        if exc.status == 404:
            await raise_for_wiki_404(ctx, ref, exc, tool=tool_name)
        raise
    items = _require_list(result, "comment list")
    inline = not args.output_file
    shown: list[Any] = []
    marks: list[tuple[str, str]] = []
    for item in items:
        if not isinstance(item, dict):
            shown.append(item)
            continue
        mime, raw = _body_parts(item)
        copy_ = copy.deepcopy(item)
        _set_body_content(copy_, read_view(raw, mime, inline=inline))
        shown.append(copy_)
        if item.get("id") is not None:
            marks.append((str(item["id"]), sha256_hex(raw)))
    if args.output_file:
        text = json.dumps(shown, ensure_ascii=False, indent=2)
        path = ctx.files.export(text, stem=f"wiki-{ref.page_id}-comments", suffix=".json", output_file=args.output_file)
        reply = Reply(
            data={"count": len(shown), "file": str(path)},
            notices=[
                f"{len(shown)} comment(s) of page '{ref.page_id}' written to {path} as JSON (HTML entities kept as "
                "stored). This server never rewrites that file."
            ],
        )
    else:
        reply = list_reply(shown, total)
    for cid, digest in marks:
        ctx.ledger.remember(COMMENT_READ, f"{ref.page_id}:{cid}", digest, ttl=READ_MARK_TTL)
    return reply


class CommentGetArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC)
    comment_id: str = Field(description="Numeric comment id.")
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)
    output_file: str | None = Field(
        None,
        description=(
            "Absolute path of a file that does not exist yet, inside the scratch directory or "
            "DOORAY_OUTPUT_ALLOWED_ROOTS. The body is written there (newline-terminated, HTML entities kept as "
            "stored) for editing and sending back through content_file of wiki_comment_update."
        ),
    )


@tool(
    "wiki_comment_get",
    kind="read",
    description=(
        "Read one comment of a wiki page and mark it as read, which wiki_comment_update and wiki_comment_delete "
        "require. Inline output shows HTML entities decoded. Does not return the page or other comments."
    ),
)
async def wiki_comment_get(ctx: Context, args: CommentGetArgs) -> Reply:
    tool_name = "wiki_comment_get"
    ref = await resolve_wiki(ctx, args.page_id, args.wiki_id, tool=tool_name)
    cid = args.comment_id.strip()
    try:
        result = await ctx.http.get(_page_path(ref.wiki_id, ref.page_id, "comments", cid))
    except DoorayApiError as exc:
        if exc.status != 404:
            raise
        await _comment_404(ctx, ref, exc, tool_name)
        raise InputError(
            f"{tool_name}: Comment '{cid}' on page '{ref.page_id}' was not found (HTTP 404); it may have been "
            "deleted — wiki comment deletion is permanent."
        ) from exc
    comment = copy.deepcopy(result) if isinstance(result, dict) else {}
    mime, raw = _body_parts(comment)
    notices = _deliver_body(
        ctx,
        comment,
        raw,
        mime,
        output_file=args.output_file,
        stem=f"wiki-comment-{cid}-body",
        label=f"comment '{cid}' on page '{ref.page_id}'",
        send_back="wiki_comment_update",
    )
    ctx.ledger.remember(COMMENT_READ, f"{ref.page_id}:{cid}", sha256_hex(raw), ttl=READ_MARK_TTL)
    return Reply(data=comment, notices=notices)


class CommentCreateArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC + " The page to comment on.")
    content: str = Field(description="Comment text. " + _MENTION_HINT + " " + MERMAID_FIELD_HINT)
    mime_type: Literal["text/x-markdown", "text/html"] = Field(MARKDOWN, description=_MIME_DESC)
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)


@tool(
    "wiki_comment_create",
    kind="write",
    idempotent=False,
    description=(
        "Add one comment to a wiki page. Returns the API result for the new comment; read it back with "
        "wiki_comment_get. Does not change the page."
    ),
)
async def wiki_comment_create(ctx: Context, args: CommentCreateArgs) -> Reply:
    tool_name = "wiki_comment_create"
    if is_body_marker(args.content):
        raise InputError(f"{tool_name}: The comment content is a read-time placeholder, not a real body.")
    pid = normalize_page_id(args.page_id, tool=tool_name)
    check_id("page_id", pid, tool=tool_name)
    content = write_form(args.content, args.mime_type)
    scan_outbound(content, ctx.settings.token)
    ref = await resolve_wiki(ctx, pid, args.wiki_id, tool=tool_name)
    try:
        result = await ctx.http.post(
            _page_path(ref.wiki_id, pid, "comments"), json={"body": {"mimeType": args.mime_type, "content": content}}
        )
    except DoorayApiError as exc:
        if exc.status == 404:
            await raise_for_wiki_404(ctx, ref, exc, tool=tool_name)
        raise
    return Reply(data=_ok(result))


class CommentUpdateArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC + " The page the comment is on.")
    comment_id: str = Field(description="Numeric id of the comment to replace.")
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)
    content: str | None = Field(
        None,
        description=(
            "New ENTIRE comment text; exactly one of content or content_file. " + _MENTION_HINT + " "
            + MERMAID_FIELD_HINT
        ),
    )
    content_file: str | None = Field(
        None, description="Absolute path of a UTF-8 file whose content becomes the new comment text."
    )
    mime_type: Literal["text/x-markdown", "text/html"] | None = Field(
        None, description="Omitted, the comment keeps its current format. " + _MIME_DESC
    )
    force: bool = Field(
        False,
        description=(
            "Skip the concurrent-edit checks (staleness and replay). Only when the user explicitly asked to "
            "overwrite; the replaced text is saved to a scratch file first. A prior read is still required."
        ),
    )


@tool(
    "wiki_comment_update",
    kind="write",
    idempotent=True,
    description=(
        "Replace a wiki comment's entire text. Requires a prior wiki_comment_get (or wiki_comment_list covering the "
        "comment); refused when the comment changed since that read or was deleted. Returns {pageId, commentId, "
        "updated}, not the comment; read it again with wiki_comment_get to see the stored text."
    ),
)
async def wiki_comment_update(ctx: Context, args: CommentUpdateArgs) -> Reply:
    tool_name = "wiki_comment_update"
    if (args.content is None) == (not args.content_file):
        which = "both" if args.content is not None else "neither"
        raise InputError(
            f"{tool_name} needs exactly one of 'content' (inline text) or 'content_file' (absolute path of a UTF-8 "
            f"file); {which} were given. For long text prefer the file form."
        )
    source: Path | None = None
    if args.content_file:
        new, source = ctx.files.read_source_text(args.content_file, "content_file")
    else:
        new = args.content or ""
    if is_body_marker(new):
        raise InputError(body_marker_refusal(tool_name))
    scan_outbound(new, ctx.settings.token)
    ref = await resolve_wiki(ctx, args.page_id, args.wiki_id, tool=tool_name)
    cid = args.comment_id.strip()
    pid = ref.page_id
    key = f"{pid}:{cid}"
    path = _page_path(ref.wiki_id, pid, "comments", cid)
    try:
        current = await ctx.http.get(path)
    except DoorayApiError as exc:
        if exc.status != 404:
            raise
        await _comment_404(ctx, ref, exc, tool_name)
        raise GuardRefusal(
            f"{tool_name}: Comment '{cid}' on page '{pid}' no longer exists — it was deleted (HTTP 404). Wiki comment "
            "deletion is permanent and the server refuses the PUT as well, so force=true cannot help. Post the text "
            "as a NEW comment with wiki_comment_create."
        ) from exc
    mark = ctx.ledger.recall(COMMENT_READ, key)
    if mark is None:
        raise GuardRefusal(
            f"{tool_name}: this call replaces the ENTIRE comment body, so read it first: call wiki_comment_get "
            f"(page_id '{pid}', comment_id '{cid}'). wiki_comment_list also marks comments as read, but only those on "
            "the page it returns (default first 20); use comment_id or a page/size that covers this comment."
        )
    current_mime, current_raw = _body_parts(current)
    notices: list[str] = []
    replay_key = f"wiki-comment:{key}"
    if args.force:
        snap = ctx.files.snapshot_or_none(current_raw, snapshot_stem("wiki-comment", cid), ".md")
        if snap is None:
            notices.append(
                f"force=true skipped the concurrent-edit check for comment '{cid}' on page '{pid}', but the current "
                "content could not be saved first (see server logs)."
            )
        else:
            notices.append(
                f"force=true skipped the concurrent-edit check for comment '{cid}' on page '{pid}'. The content this "
                f"write replaced ({snap.stat().st_size} bytes) was saved to {snap}; Dooray keeps no history for it."
            )
    else:
        digest = sha256_hex(new)
        if sha256_hex(current_raw) != mark:
            ctx.ledger.note_rejection(replay_key, digest)
            ctx.ledger.forget(COMMENT_READ, key)
            raise GuardRefusal(
                f"{tool_name}: Comment '{cid}' on page '{pid}' was modified by someone else after you read it, so your "
                "content is based on a stale copy and would discard their change. Re-read it with wiki_comment_get "
                "(output_file), merge, then send the merged content — resending this same content is refused again. "
                "Use force=true only if the user explicitly asked to overwrite; this refusal also cleared the read "
                "mark, so even with force=true you must re-read first."
            )
        if ctx.ledger.is_replay(replay_key, digest):
            raise GuardRefusal(
                f"{tool_name}: This exact content was just rejected as stale for comment '{cid}' — it was resent "
                "without merging the concurrent edit. Read the comment again and merge; only content containing both "
                "edits is accepted. Use force=true only if the user explicitly asked to discard the other edit."
            )
    mime = args.mime_type or current_mime or MARKDOWN
    send = write_form(new, mime)
    unchanged = (current_mime or MARKDOWN) == mime and same_body(send, current_raw)
    await ctx.http.put(path, json={"body": {"mimeType": mime, "content": send}})
    ctx.ledger.forget(COMMENT_READ, key)
    ctx.ledger.clear_rejections(replay_key)
    if source is not None:
        notices.append(source_notice(source))
    if unchanged:
        notices.append(noop_body_notice("the comment's current body"))
    return Reply(data={"pageId": pid, "commentId": cid, "updated": True}, notices=notices)


class CommentDeleteArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC + " The page the comment is on.")
    comment_id: str = Field(description="Numeric id of the comment to delete.")
    wiki_id: str | None = Field(None, description=_WIKI_ID_OPTIONAL)
    force: bool = Field(
        False,
        description=(
            "Delete without having read the comment in this session (wiki_comment_get or wiki_comment_list). Only "
            "when the user explicitly named the comment to delete; it skips nothing else."
        ),
    )


@tool(
    "wiki_comment_delete",
    kind="destructive",
    idempotent=True,
    description=(
        "Permanently delete one comment of a wiki page. Note: wiki comment deletion is a hard delete with no way to "
        "restore it, so the comment must have been read in this session with wiki_comment_get or wiki_comment_list "
        "unless force=true. Returns the API result, not the deleted text."
    ),
)
async def wiki_comment_delete(ctx: Context, args: CommentDeleteArgs) -> Reply:
    tool_name = "wiki_comment_delete"
    pid = normalize_page_id(args.page_id, tool=tool_name)
    check_id("page_id", pid, tool=tool_name)
    cid = args.comment_id.strip()
    key = f"{pid}:{cid}"
    if not args.force and ctx.ledger.recall(COMMENT_READ, key) is None:
        raise GuardRefusal(
            f"{tool_name}: Refusing to delete wiki comment {cid}: deletion is permanent. Read it first with "
            "wiki_comment_get (or wiki_comment_list), or pass force=true."
        )
    ref = await resolve_wiki(ctx, pid, args.wiki_id, tool=tool_name)
    try:
        result = await ctx.http.delete(_page_path(ref.wiki_id, pid, "comments", cid))
    except DoorayApiError as exc:
        if exc.status == 404:
            await _comment_404(ctx, ref, exc, tool_name)
        raise
    ctx.ledger.forget(COMMENT_READ, key)
    ctx.ledger.clear_rejections(f"wiki-comment:{key}")
    return Reply(data=_ok(result))


# ---------------------------------------------------------------------------
# shared links


class LinkListArgs(Args):
    url_params = frozenset({"page_id"})
    page_id: str = Field(description=_PAGE_ID_DESC)
    wiki_id: str | None = Field(
        None,
        description=(
            "Wiki id. Optional: omitted, it is derived from the page; given, it is checked against the page's real "
            "wiki on every call (one extra request) and a mismatch is refused."
        ),
    )


@tool(
    "wiki_link_list",
    kind="read",
    description=(
        "List the shared links of a wiki page (id, scope, includeDescendants, sharedLink). A wiki_id that is not "
        "the page's wiki is refused, because the server would answer for any existing wiki. Returns no page body."
    ),
)
async def wiki_link_list(ctx: Context, args: LinkListArgs) -> Reply:
    tool_name = "wiki_link_list"
    pid = normalize_page_id(args.page_id, tool=tool_name)
    check_id("page_id", pid, tool=tool_name)
    given = args.wiki_id.strip() if args.wiki_id and args.wiki_id.strip() else None
    notices: list[str] = []
    if given:
        actual = await lookup_page_wiki(ctx, pid)
        if actual is None:
            notices.append("The page lookup carried no wikiId, so wiki_id was NOT verified as the owner of this page.")
        elif actual != given:
            raise OwnershipMismatch(
                f"{tool_name}: wiki_id '{given}' does not own page '{pid}'; the page belongs to wiki '{actual}'. The "
                "server answers a shared-links request for the page by id alone under any existing wiki, so this "
                f"server refuses a mismatch. Retry with wiki_id='{actual}'."
            )
        ref = WikiRef(pid, given, False)
    else:
        ref = await resolve_wiki(ctx, pid, None, tool=tool_name)
    try:
        result, total = await ctx.http.get_page(_page_path(ref.wiki_id, pid, "shared-links"))
    except DoorayApiError as exc:
        if exc.status == 404:
            await raise_for_wiki_404(ctx, ref, exc, tool=tool_name)
        raise
    return list_reply(result, total, notices)
