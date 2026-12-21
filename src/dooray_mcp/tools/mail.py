"""Mail tools over the official Dooray IMAP service: folders, lists, one mail, read state and moves.

There is no mail REST API, so this module never calls ``ctx.http``. Every IMAP command goes through the
whitelisting wrappers of :mod:`dooray_mcp.imap`, and one tool call uses one connection run in a worker thread.
"""

from __future__ import annotations

import asyncio
import email
import email.errors
import email.header
import email.policy
import email.utils
import html.parser
import imaplib
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta, timezone
from typing import Annotated, Any

from pydantic import Field, WithJsonSchema

from ..context import Context
from ..errors import GuardRefusal, InputError, ToolError
from ..imap import (
    UID_MAX,
    DoorayImapFactory,
    ImapFactory,
    ImapRefused,
    ListUnreadable,
    MailError,
    OutsideQuotes,
    ReadConn,
    StatusUnreadable,
    UidValidityChanged,
    WriteConn,
    decode_mailbox,
    encode_mailbox,
    error_text,
    is_control_or_surrogate,
    mailbox_key,
    noncanonical_decoding,
    selectable,
)
from ..registry import Args, tool
from ..reply import Reply
from ..text import sanitize_for_prose

UIDS_MAX = 100
READ_TTL = 1800.0
PARTIAL_FETCH_BYTES = 1048576
CANDIDATE_LIMIT = 2000
FETCH_BATCH = 500
MAIL_ID_EPOCH_MS = 1262304000000
MAIL_ID_TIME_SHIFT = 23
MAIL_ID_MATCH_OFFSETS = frozenset({0, 1, 2})
FUTURE_SLACK_MS = 86400000

_NEEDS = "Needs DOORAY_IMAP_USERNAME and DOORAY_IMAP_PASSWORD set on the server."
_IMAP_ERRORS = (ImapRefused, imaplib.IMAP4.error, OSError)
_POLICY = email.policy.default
_HEADER_ERRORS = (ValueError, TypeError, IndexError, email.errors.HeaderParseError)
_SPECIAL_USE = {"\\all", "\\archive", "\\drafts", "\\flagged", "\\junk", "\\sent", "\\trash"}
_ROLE_TARGETS = {"\\trash": "trash", "\\junk": "spam", "\\drafts": "draft"}
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_URL_FOLDERS = {"inbox": "INBOX", "sent": "sent", "draft": "draft", "archive": "archive", "spam": "spam",
                "trash": "trash"}

_FLAGS = re.compile(r"FLAGS \(([^)]*)\)")
_INTERNALDATE = re.compile(
    r'INTERNALDATE "\s?(\d{1,2})-([A-Za-z]{3})-(\d{4}) (\d{2}):(\d{2}):(\d{2}) ([+-])(\d{2})(\d{2})"'
)
_SIZE = re.compile(r"RFC822\.SIZE (\d+)")
_PARTIAL_MARK = re.compile(r"BODY\[\]<0> \{(\d+)\}")
_BODYSTRUCTURE = re.compile(r"BODYSTRUCTURE \(")
_HEADER_END = re.compile(rb"\r?\n\r?\n")
_TOKEN = re.compile(r"[!#$%&'*+.0-9A-Z^_`a-z{|}~-]+")

_LIST_SPEC = "(UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE)])"
_SUBJECT_SPEC = "(UID FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT)])"
_GET_SPEC = f"(UID FLAGS INTERNALDATE RFC822.SIZE BODYSTRUCTURE BODY.PEEK[]<0.{PARTIAL_FETCH_BYTES}>)"


def _flat(value: object, limit: int = 80) -> str:
    return sanitize_for_prose(value, limit)


def _uid_list(uids: list[int]) -> str:
    return ",".join(str(u) for u in uids)


# ---------------------------------------------------------------------------
# credentials and connections


def _factory(ctx: Context, tool_name: str, verb: str) -> ImapFactory:
    settings = ctx.settings
    username = (settings.imap_username or "").strip()
    if not username or not settings.imap_password:
        raise ToolError(
            f"{tool_name} {verb} Dooray mail over IMAP, but this server has no mail login. Set DOORAY_IMAP_USERNAME "
            "to your full Dooray mail address and DOORAY_IMAP_PASSWORD to the IMAP password from your Dooray mail "
            "settings (https://<tenant>.dooray.com/setting/mail/me/imap: turn IMAP on, then copy the password; it is "
            "not your web login password) in the MCP server's environment, then restart the server. These are "
            "operator settings, not tool arguments."
        )
    if ctx.imap is not None:
        return ctx.imap
    return DoorayImapFactory(username, settings.imap_password, host=settings.imap_host)


# ---------------------------------------------------------------------------
# mailbox names


@dataclass(frozen=True)
class _Box:
    wire: str
    key: str
    name: str  # decoded display name

    @classmethod
    def of(cls, folded: str) -> _Box:
        wire = encode_mailbox(folded)
        return cls(wire, mailbox_key(wire), decode_mailbox(wire))


def _bad_chars(text: str) -> bool:
    return any(c in '"\\' or is_control_or_surrogate(c) for c in text)


def _check_mailbox(value: str, param: str = "mailbox") -> str:
    """Validate a mailbox argument and fold INBOX; returns the name to encode."""
    malformed = InputError(
        f"{param} must be a non-empty name without quotes, backslashes or control characters (for example INBOX, "
        f"sent, draft, archive, spam, trash); got {_flat(repr(value))}."
    )
    if not value or _bad_chars(value):
        raise malformed
    relaxed = noncanonical_decoding(value)
    if relaxed is not None:
        if _bad_chars(relaxed):
            raise malformed
        raise InputError(
            f"{param} '{_flat(value)}' is not canonical modified UTF-7 (it decodes to '{_flat(relaxed)}'); pass "
            f"'{_flat(relaxed)}' or its canonical form '{encode_mailbox(relaxed)}'."
        )
    if _bad_chars(decode_mailbox(encode_mailbox(value))):
        raise malformed
    return "INBOX" if value.upper() == "INBOX" else value


# ---------------------------------------------------------------------------
# read-before-modify ledger (B1): one entry per (mailbox key, UID) with a 30-minute TTL


_UID_KIND = "mail_uid"
_BOX_KIND = "mail_box"


def _uid_key(key: str, uid: int) -> str:
    return f"{key}\n{uid}"


def _forget_box(ctx: Context, key: str) -> None:
    box = ctx.ledger.recall(_BOX_KIND, key)
    if box is not None:
        for uid in box["uids"]:
            ctx.ledger.forget(_UID_KIND, _uid_key(key, uid))
    ctx.ledger.forget(_BOX_KIND, key)


def _record(ctx: Context, key: str, uidvalidity: int | None, uids: list[int]) -> None:
    box = ctx.ledger.recall(_BOX_KIND, key)
    if box is None or box["uidvalidity"] != uidvalidity:
        _forget_box(ctx, key)
        box = {"uidvalidity": uidvalidity, "uids": set()}
    for uid in uids:
        ctx.ledger.remember(_UID_KIND, _uid_key(key, uid), True, ttl=READ_TTL)
        box["uids"].add(uid)
    ctx.ledger.remember(_BOX_KIND, key, box)


def _forget_uids(ctx: Context, key: str, uids: list[int]) -> None:
    box = ctx.ledger.recall(_BOX_KIND, key)
    for uid in uids:
        ctx.ledger.forget(_UID_KIND, _uid_key(key, uid))
        if box is not None:
            box["uids"].discard(uid)


def _require_read(ctx: Context, tool_name: str, box: _Box, uids: list[int]) -> int | None:
    record = ctx.ledger.recall(_BOX_KIND, box.key)
    missing = [u for u in uids if record is None or ctx.ledger.recall(_UID_KIND, _uid_key(box.key, u)) is None]
    if missing:
        name = _flat(box.name)
        raise GuardRefusal(
            f"{tool_name} changes mail only by UIDs this server has listed: UID(s) {_uid_list(missing)} in mailbox "
            f"'{name}' were not returned by a mail_list or mail_get call in this session (or that read expired). "
            f"Call mail_list(mailbox='{name}') first, check the subjects, then pass those UIDs."
        )
    return record["uidvalidity"]


def _uidvalidity_refusal(ctx: Context, box: _Box, exc: UidValidityChanged) -> GuardRefusal:
    _forget_box(ctx, box.key)
    name = _flat(box.name)
    if exc.current is None or exc.recorded is None:
        return GuardRefusal(
            f"Mailbox '{name}' reported no UIDVALIDITY, so a UID cannot be tied to one mail; nothing was changed. "
            "Change it in the Dooray web app."
        )
    return GuardRefusal(
        f"Mailbox '{name}' was renumbered since it was read (UIDVALIDITY {exc.recorded} -> {exc.current}), so the "
        f"UIDs from that read may name other mails; nothing was changed. Call mail_list(mailbox='{name}') again and "
        "use the new UIDs."
    )


# ---------------------------------------------------------------------------
# argument checks shared by the write tools


def _check_uids(value: Any) -> list[int]:
    ok = (
        isinstance(value, list)
        and 1 <= len(value) <= UIDS_MAX
        and all(type(u) is int and 1 <= u <= UID_MAX for u in value)
    )
    if not ok:
        raise InputError(
            f"uids must be a list of 1-{UIDS_MAX} IMAP UIDs (integers 1-{UID_MAX}) from mail_list or mail_get of the "
            f"same mailbox; got {_flat(repr(value), 200)}."
        )
    return list(dict.fromkeys(value))


# ---------------------------------------------------------------------------
# FETCH meta and header readers


def _seen(meta: OutsideQuotes) -> bool:
    m = meta.search(_FLAGS)
    return bool(m) and any(f.lower() == "\\seen" for f in m.group(1).split())


def _internal_date(meta: OutsideQuotes) -> datetime | None:
    m = meta.search(_INTERNALDATE)
    if m is None:
        return None
    day, mon, year, hh, mm, ss, sign, oh, om = m.groups()
    try:
        month = [x.lower() for x in _MONTHS].index(mon.lower()) + 1
        offset = timedelta(hours=int(oh), minutes=int(om)) * (1 if sign == "+" else -1)
        local = datetime(int(year), month, int(day), int(hh), int(mm), int(ss), tzinfo=timezone(offset))
    except ValueError:
        return None
    return local.astimezone(UTC)


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.isoformat()


def _size(meta: OutsideQuotes) -> int | None:
    m = meta.search(_SIZE)
    return int(m.group(1)) if m else None


def _headers_of(raw: bytes) -> email.message.EmailMessage:
    return email.message_from_bytes(raw, policy=_POLICY)


def _raw_header(msg: email.message.Message, name: str) -> str | None:
    for key, value in msg.raw_items():
        if key.lower() == name.lower():
            try:
                return str(email.header.make_header(email.header.decode_header(value)))
            except (email.errors.HeaderParseError, LookupError, UnicodeError):
                return str(value)
    return None


def _header_text(msg: email.message.Message, name: str) -> str | None:
    try:
        value = msg[name]
        return None if value is None else str(value)
    except _HEADER_ERRORS:
        return _raw_header(msg, name)


def _header_addresses(msg: email.message.Message, name: str) -> list[str]:
    try:
        value = msg[name]
        if value is None:
            return []
        addresses = getattr(value, "addresses", None)
        if addresses is None:
            return [str(value)]
        return [str(a) for a in addresses]
    except _HEADER_ERRORS:
        raw = _raw_header(msg, name)
        return [] if raw is None else [raw]


def _address_of(sender: str | None) -> str | None:
    if not sender:
        return None
    address = email.utils.parseaddr(sender)[1].strip().lower()
    return address if "@" in address else None


def _subject_of(literal: bytes | None) -> str | None:
    return None if literal is None else _header_text(_headers_of(literal), "Subject")


# ---------------------------------------------------------------------------
# body extraction


class _HtmlText(html.parser.HTMLParser):
    _SKIP = frozenset({"script", "style", "head", "title"})
    _BREAK = frozenset({"p", "div", "br", "li", "tr", "table", "h1", "h2", "h3", "h4", "h5", "h6", "blockquote",
                        "hr"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self.skip = 0

    def handle_starttag(self, tag: str, attrs: Any) -> None:
        if tag in self._SKIP:
            self.skip += 1
        elif tag in self._BREAK and not self.skip:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP:
            self.skip = max(0, self.skip - 1)
        elif tag in self._BREAK and not self.skip:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.skip:
            self.parts.append(data)


def html_to_text(markup: str) -> str:
    parser = _HtmlText()
    parser.feed(markup)
    parser.close()
    lines = [line.rstrip() for line in "".join(parser.parts).split("\n")]
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


def _part_text(part: email.message.Message) -> str:
    try:
        content = part.get_content()
    except (LookupError, UnicodeError):
        content = (part.get_payload(decode=True) or b"").decode("utf-8", "replace")
    if isinstance(content, bytes):
        content = content.decode("utf-8", "replace")
    return content if isinstance(content, str) else str(content)


def _choose_body(root: email.message.EmailMessage) -> tuple[Any, str | None]:
    if root.get_content_type() == "message/rfc822":
        return None, None
    part = root.get_body(preferencelist=("plain",))
    if part is not None:
        return part, "text/plain"
    part = root.get_body(preferencelist=("html",))
    if part is not None:
        return part, "text/html"
    return None, None


def _attachments(root: email.message.Message, body_part: Any, size_of: Any) -> list[dict[str, Any]]:
    found: list[dict[str, Any]] = []

    def entry(part: email.message.Message) -> dict[str, Any]:
        return {"filename": part.get_filename(), "content_type": part.get_content_type(), "size": size_of(part)}

    def walk(part: email.message.Message, is_root: bool) -> None:
        if part.get_content_type() == "message/rfc822":
            if not is_root:
                found.append(entry(part))
            return
        if part.get_content_maintype() == "multipart" and part.is_multipart():
            for child in part.get_payload():
                walk(child, False)
            return
        if part is body_part:
            return
        if part.get_content_disposition() == "attachment" or part.get_filename():
            found.append(entry(part))

    walk(root, True)
    return found


def _decoded_size(part: email.message.Message) -> int | None:
    if part.get_content_type() == "message/rfc822":
        return None
    payload = part.get_payload(decode=True)
    return None if payload is None else len(payload)


def _header_fields(msg: email.message.Message) -> dict[str, Any]:
    return {
        "message_id": _header_text(msg, "Message-ID"),
        "date": _header_text(msg, "Date"),
        "from": _header_text(msg, "From"),
        "to": _header_addresses(msg, "To"),
        "cc": _header_addresses(msg, "Cc"),
        "subject": _header_text(msg, "Subject"),
    }


def _body_text(part: Any, fmt: str | None) -> str:
    if part is None:
        return ""
    text = _part_text(part)
    return html_to_text(text) if fmt == "text/html" else text


def _parse_full(raw: bytes) -> dict[str, Any]:
    msg = _headers_of(raw)
    part, fmt = _choose_body(msg)
    attachments = [] if msg.get_content_type() == "message/rfc822" else _attachments(msg, part, _decoded_size)
    return {
        **_header_fields(msg),
        "body": _body_text(part, fmt),
        "body_format": fmt,
        "attachments": attachments,
        "attachment_size_basis": "decoded",
    }


# ---------------------------------------------------------------------------
# BODYSTRUCTURE (partial path for mails over 1 MiB)


@dataclass
class _Node:
    type: str
    subtype: str
    params: dict[str, str]
    id: str | None
    encoding: str | None
    size: int
    disposition: tuple[str, dict[str, str]] | None
    children: list[_Node]
    section: str | None


class _BodyStructureReader:
    def __init__(self, text: str, pos: int) -> None:
        self.text = text
        self.pos = pos

    def value(self) -> Any:
        text = self.text
        if self.pos >= len(text):
            raise ValueError("BODYSTRUCTURE ends early")
        ch = text[self.pos]
        if ch == "(":
            self.pos += 1
            items: list[Any] = []
            while True:
                while self.pos < len(text) and text[self.pos] == " ":
                    self.pos += 1
                if self.pos >= len(text):
                    raise ValueError("unterminated list")
                if text[self.pos] == ")":
                    self.pos += 1
                    break
                items.append(self.value())
            out: Any = items
        elif ch == '"':
            out = self._quoted()
        elif text[self.pos : self.pos + 3].upper() == "NIL":
            self.pos += 3
            out = None
        elif ch in "0123456789":
            start = self.pos
            while self.pos < len(text) and text[self.pos] in "0123456789":
                self.pos += 1
            out = int(text[start : self.pos])
        else:
            raise ValueError(f"unexpected bare atom at offset {self.pos}")
        # RFC 3501 writes multipart bodies back to back ("(...)(...)"), so a list may be followed by "(".
        allowed = " )(" if isinstance(out, list) else " )"
        if self.pos < len(text) and text[self.pos] not in allowed:
            raise ValueError(f"value runs into the next item at offset {self.pos}")
        return out

    def _quoted(self) -> str:
        text = self.text
        self.pos += 1
        buf: list[str] = []
        while True:
            if self.pos >= len(text):
                raise ValueError("unterminated quoted string")
            ch = text[self.pos]
            if ch == '"':
                self.pos += 1
                return "".join(buf)
            if ch == "\\":
                self.pos += 1
                if self.pos >= len(text):
                    raise ValueError("unterminated quoted string")
                ch = text[self.pos]
            if (ord(ch) < 0x20 and ch != "\t") or ch == "\x7f":
                raise ValueError("control character in a quoted string")
            buf.append(ch)
            self.pos += 1


def _token(value: Any) -> str:
    if not isinstance(value, str) or not _TOKEN.fullmatch(value):
        raise TypeError("expected a MIME token")
    return value.lower()


def _opt_str(value: Any) -> str | None:
    if value is not None and not isinstance(value, str):
        raise TypeError("expected a string or NIL")
    return value


def _params(value: Any) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, list) or len(value) % 2:
        raise TypeError("expected a parameter list")
    out: dict[str, str] = {}
    for k in range(0, len(value), 2):
        name, val = value[k], value[k + 1]
        if not isinstance(val, str):
            raise TypeError("expected a parameter value")
        out[_token(name)] = val
    return out


def _disposition(value: Any) -> tuple[str, dict[str, str]] | None:
    if value is None:
        return None
    if not isinstance(value, list) or len(value) != 2:
        raise TypeError("expected a disposition")
    return _token(value[0]), _params(value[1])


def _int(value: Any) -> int:
    if type(value) is not int:
        raise TypeError("expected a number")
    return value


def _child_section(parent: str | None, n: int) -> str | None:
    if parent is None:
        return None
    return str(n) if parent == "" else f"{parent}.{n}"


def _build(node: Any, section: str | None) -> _Node:
    if not isinstance(node, list):
        raise TypeError("expected a body list")
    if node and isinstance(node[0], list):
        i = 0
        while i < len(node) and isinstance(node[i], list):
            i += 1
        subtype = _token(node[i])
        ext = node[i + 1 :]
        children = [_build(child, _child_section(section, n)) for n, child in enumerate(node[:i], 1)]
        return _Node("multipart", subtype, _params(ext[0]) if ext else {}, None, None, 0,
                     _disposition(ext[1]) if len(ext) > 1 else None, children, section)
    mtype, subtype = _token(node[0]), _token(node[1])
    params = _params(node[2])
    content_id = _opt_str(node[3])
    _opt_str(node[4])
    encoding = None if node[5] is None else _token(node[5])
    size = _int(node[6])
    rest = node[7:]
    children: list[_Node] = []
    if mtype == "text":
        _int(rest[0])
        ext = rest[1:]
    elif (mtype, subtype) == ("message", "rfc822"):
        if not isinstance(rest[0], list):
            raise TypeError("expected an envelope")
        children = [_build(rest[1], None)]
        _int(rest[2])
        ext = rest[3:]
    else:
        ext = rest
    if section == "":
        section = "1"
    return _Node(mtype, subtype, params, content_id, encoding, size,
                 _disposition(ext[1]) if len(ext) > 1 else None, children, section)


def _param_text(params: dict[str, str]) -> str:
    return "".join(f'; {k}="{v.replace(chr(92), chr(92) * 2).replace(chr(34), chr(92) + chr(34))}"'
                   for k, v in params.items())


def _mime_header(node: _Node) -> str:
    lines = [f"Content-Type: {node.type}/{node.subtype}{_param_text(node.params)}"]
    if node.encoding:
        lines.append(f"Content-Transfer-Encoding: {node.encoding}")
    if node.id:
        lines.append(f"Content-ID: {node.id}")
    if node.disposition:
        lines.append(f"Content-Disposition: {node.disposition[0]}{_param_text(node.disposition[1])}")
    return "\r\n".join(lines) + "\r\n\r\n"


def _skeleton(node: _Node, index: dict[int, tuple[_Node, Any]]) -> email.message.EmailMessage:
    part = email.message_from_string(_mime_header(node), policy=_POLICY)
    if node.children:
        part.set_payload([_skeleton(child, index) for child in node.children])
    index[id(part)] = (node, part)
    return part


# ---------------------------------------------------------------------------
# reading one mail


def _fetch(conn: ReadConn | WriteConn, uids: list[int], spec: str, name: str, tail: str = "") -> dict:
    try:
        return conn.fetch(uids, spec)
    except _IMAP_ERRORS as exc:
        raise MailError(f"IMAP FETCH failed in mailbox '{name}': {error_text(exc)}{tail}") from None


def _parse_partial(conn: ReadConn, uid: int, name: str, meta: OutsideQuotes, prefix: bytes) -> dict[str, Any]:
    m = meta.search(_BODYSTRUCTURE)
    if m is None:
        raise MailError(f"IMAP returned no BODYSTRUCTURE for UID {uid} in mailbox '{name}'; no body was read. "
                        "Retry the call.")
    index: dict[int, tuple[_Node, Any]] = {}
    try:
        root = _build(_BodyStructureReader(meta.text, m.end() - 1).value(), "")
        skeleton = _skeleton(root, index)
        part, fmt = _choose_body(skeleton)
    except (ValueError, IndexError, TypeError, AttributeError, RecursionError) as exc:
        raise MailError(
            f"IMAP returned a BODYSTRUCTURE for UID {uid} in mailbox '{name}' that this server cannot parse "
            f"({type(exc).__name__}); no body was read, and the whole message is not fetched instead. Open the mail "
            "in the Dooray web app."
        ) from None

    end = _HEADER_END.search(prefix)
    if end is not None:
        header = prefix[: end.end()]
    else:
        got = _fetch(conn, [uid], "(UID BODY.PEEK[HEADER.FIELDS (DATE FROM TO CC SUBJECT MESSAGE-ID)])", name)
        header = got.get(uid, ("", None))[1]
        if header is None:
            raise MailError(f"IMAP returned no header for UID {uid} in mailbox '{name}'; no body was read. "
                            "Retry the call.")

    body = ""
    if part is not None:
        node = index[id(part)][0]
        data = b""
        if node.size > 0:
            got = _fetch(conn, [uid], f"(UID BODY.PEEK[{node.section}])", name)
            data = got.get(uid, ("", None))[1]
            if data is None:
                raise MailError(f"IMAP returned no data for body part {node.section} of UID {uid} in mailbox "
                                f"'{name}'; no body was read. Retry the call.")
        piece = email.message_from_bytes(_mime_header(node).encode("utf-8") + data, policy=_POLICY)
        body = _body_text(piece, fmt)

    if root.type == "message" and root.subtype == "rfc822":
        attachments: list[dict[str, Any]] = []
    else:
        attachments = _attachments(skeleton, part, lambda p: index[id(p)][0].size)
    return {
        **_header_fields(_headers_of(header)),
        "body": body,
        "body_format": fmt,
        "attachments": attachments,
        "attachment_size_basis": "transfer_encoded",
    }


def _read_mail(conn: ReadConn, uid: int, name: str) -> dict[str, Any]:
    got = _fetch(conn, [uid], _GET_SPEC, name)
    meta_text, literal = got.get(uid, ("", None))
    if literal is None:
        raise MailError(f"No mail with UID {uid} in mailbox '{name}'. List UIDs with mail_list.")
    meta = OutsideQuotes(meta_text)
    mark = meta.search(_PARTIAL_MARK)
    if mark is None or int(mark.group(1)) != len(literal):
        raise MailError(
            f"IMAP returned an answer for UID {uid} in mailbox '{name}' that this server cannot read (the message "
            "literal is not the BODY[]<0> it asked for); no body was read, and the whole message is not fetched "
            "instead. Open the mail in the Dooray web app."
        )
    size = _size(meta)
    try:
        if size is not None and size == len(literal):
            parsed = _parse_full(literal)
        else:
            parsed = _parse_partial(conn, uid, name, meta, literal)
    except RecursionError:
        raise MailError(
            f"IMAP returned a message for UID {uid} in mailbox '{name}' that this server cannot parse "
            "(RecursionError); no body was read. Open the mail in the Dooray web app."
        ) from None
    return {"seen": _seen(meta), "internal_date": _iso(_internal_date(meta)), **parsed}


def _examine(conn: ReadConn, box: _Box) -> None:
    name = _flat(box.name)
    try:
        conn.examine(box.wire)
    except ImapRefused as exc:
        raise MailError(
            f"Cannot open mailbox '{name}' read-only: {exc.detail}. System folders are INBOX, sent, draft, archive, "
            "spam, trash; list the account's folders with mail_folder_list."
        ) from None
    except (imaplib.IMAP4.error, OSError) as exc:
        raise MailError(f"IMAP EXAMINE failed for mailbox '{name}': {exc}. Retry the call.") from None


# ---------------------------------------------------------------------------
# mail id references


def _arrival_ms(mail_id: str) -> int:
    return (int(mail_id) >> MAIL_ID_TIME_SHIFT) + MAIL_ID_EPOCH_MS


def _arrival_iso(ms: int) -> str:
    try:
        return datetime.fromtimestamp(ms / 1000, UTC).isoformat()
    except (OverflowError, ValueError, OSError):
        return f"{ms} ms after 1970-01-01T00:00:00Z (beyond year 9999)"


def _url_mail_id(digits: str, shown: str) -> str:
    if not 15 <= len(digits) <= 25:
        raise InputError(f"{shown}: the URL path shape matches but the id is not 15-25 digits, so it is not a Dooray "
                         "mail id.")
    return digits


_END = r"(?=[/?#]|$)"


def parse_mail_ref(ref: str) -> tuple[str, str, str | None]:
    """``(kind, value, url_mailbox)``; kind is ``uid``, ``mail_id`` or ``mail_id_any_mailbox``."""
    raw = ref.strip()
    shown = _flat(raw)
    if re.match(r"(?i)^https?://", raw):
        scheme, _, rest = raw.partition("://")
        cut = re.search(r"[/?#]", rest)
        host, path = (rest[: cut.start()], rest[cut.start() :]) if cut else (rest, "")
        url = f"{scheme.lower()}://{host.lower()}{path}"
        if not re.match(r"^https?://[\w.-]+\.dooray\.com" + _END, url):
            raise InputError(f"{shown} is not a Dooray mail URL (expected https://<tenant>.dooray.com/mail/.../"
                             "<mail id>).")
        if m := re.match(r"^/mail/systems/([^/?#]+)/(\d+)" + _END, path):
            folder = _URL_FOLDERS.get(m.group(1).lower())
            if folder is None:
                raise InputError(
                    f"Unsupported mail folder {_flat(repr(m.group(1)))} in the URL (supported: inbox, sent, draft, "
                    "archive, spam, trash). Find the mail with mail_list and call mail_get with its UID and mailbox."
                )
            return "mail_id", _url_mail_id(m.group(2), shown), folder
        if m := re.match(r"^/mail/mails/(\d+)" + _END, path):
            return "mail_id", _url_mail_id(m.group(1), shown), None
        if m := re.match(r"^/mail/folders/(\d+)/(\d+)" + _END, path):
            return "mail_id_any_mailbox", _url_mail_id(m.group(2), shown), None
        if re.match(r"^/mail/folders/\d+/?(?:[?#].*)?$", path, re.S):
            raise InputError(
                f"{shown} is a folder list URL, not one mail: the number in it is a folder id, not a mail id, so do "
                "not pass it as mail_id. Open one mail in that folder and pass that mail's URL, or find the mail with "
                "mail_list and pass its UID and mailbox."
            )
        if re.match(r"^/mail/systems/[^/?#]+/?(?:[?#].*)?$", path, re.S):
            raise InputError(f"{shown} is a mailbox list URL, not one mail: it has no mail id. Find the mail with "
                             "mail_list and pass its UID to mail_get.")
        if re.match(r"^/mail(?:[/?#]|$)", path):
            raise InputError(
                f"Unrecognized Dooray mail URL {shown}: only /mail/mails/<id>, /mail/systems/<folder>/<id> and "
                "/mail/folders/<folder id>/<id> are read. Find the mail with mail_list and call mail_get with its UID "
                "and mailbox."
            )
        raise InputError(f"{shown} is not a Dooray mail URL (expected https://<tenant>.dooray.com/mail/.../"
                         "<mail id>).")
    if raw.isascii() and raw.isdigit():
        if len(raw) <= 10 and 1 <= int(raw) <= UID_MAX:
            return "uid", raw, None
        if 15 <= len(raw) <= 25:
            return "mail_id", raw, None
    raise InputError(
        "mail_id must be a Dooray mail URL, a mail id, or an IMAP UID (a mail id has 15-25 digits and a UID is "
        f"1-{UID_MAX}, at most 10 digits); got {_flat(repr(raw))}."
    )


@dataclass
class _Candidate:
    box: _Box
    uid: int
    arrived: str | None
    sender: str | None = None
    subject: str | None = None
    by_header: bool = False


def _imap_date(day: datetime) -> str:
    return f"{day.day:02d}-{_MONTHS[day.month - 1]}-{day.year}"


def _time_match(meta: OutsideQuotes, arrival_ms: int) -> tuple[bool, datetime | None]:
    dt = _internal_date(meta)
    if dt is None:
        return False, None
    return int(dt.timestamp()) - arrival_ms // 1000 in MAIL_ID_MATCH_OFFSETS, dt


def _match_mail_id(conn: ReadConn, box: _Box, mail_id: str, arrival_ms: int) -> list[_Candidate]:
    """Candidates for a mail id in the EXAMINEd mailbox: arrival-time matches, flagged when the
    X-Dooray-Mail-Id header equals the id."""
    name = _flat(box.name)
    day = datetime.fromtimestamp(arrival_ms / 1000, UTC)
    since, before = _imap_date(day - timedelta(days=1)), _imap_date(day + timedelta(days=2))
    try:
        uids = sorted(conn.search(["SINCE", since, "BEFORE", before]))
    except _IMAP_ERRORS as exc:
        raise MailError(f"IMAP SEARCH failed in mailbox '{name}': {error_text(exc)}") from None
    if not uids:
        return []
    if len(uids) > CANDIDATE_LIMIT:
        raise MailError(
            f"Mail id {mail_id}: mailbox '{name}' holds {len(uids)} candidate mails around {day.date().isoformat()}, "
            f"over the limit {CANDIDATE_LIMIT}, so no UID was chosen. Find the mail with mail_list (subject or "
            "sender) and call mail_get with its UID."
        )
    incomplete = MailError(f"IMAP returned an incomplete candidate list for mailbox '{name}'; no UID was chosen. "
                           "Retry the call.")
    matched: list[int] = []
    for start in range(0, len(uids), FETCH_BATCH):
        batch = uids[start : start + FETCH_BATCH]
        got = _fetch(conn, batch, "(UID INTERNALDATE)", name)
        for uid in batch:
            if uid not in got:
                raise incomplete
            hit, dt = _time_match(OutsideQuotes(got[uid][0]), arrival_ms)
            if dt is None:
                raise MailError(f"IMAP returned no arrival time for UID {uid} in mailbox '{name}'; no UID was chosen. "
                                "Retry the call.")
            if hit:
                matched.append(uid)
    found: list[_Candidate] = []
    spec = "(UID INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM X-DOORAY-MAIL-ID)])"
    for start in range(0, len(matched), FETCH_BATCH):
        batch = matched[start : start + FETCH_BATCH]
        got = _fetch(conn, batch, spec, name)
        for uid in batch:
            if uid not in got:
                raise incomplete
            meta_text, literal = got[uid]
            hit, dt = _time_match(OutsideQuotes(meta_text), arrival_ms)
            if not hit:
                continue
            cand = _Candidate(box, uid, _iso(dt))
            if literal is not None:
                msg = _headers_of(literal)
                cand.sender = _header_text(msg, "From")
                cand.subject = _header_text(msg, "Subject")
                try:
                    values = msg.get_all("X-Dooray-Mail-Id") or []
                except _HEADER_ERRORS:
                    values = []
                cand.by_header = any(str(v).strip() == mail_id for v in values)
            found.append(cand)
    return found


def _pick(cands: list[_Candidate], mail_id: str, arrival_ms: int, where: str, across: bool) -> tuple[_Candidate, str]:
    headed = [c for c in cands if c.by_header]
    if len(headed) == 1:
        return headed[0], "mail_id_header_match"
    if not headed and len(cands) == 1:
        return cands[0], "mail_id_time_match"
    if not cands:
        raise MailError(where)
    shown, basis = (headed, "by header (the same mail is stored in more than one place)") if headed else (
        cands, "by arrival time")
    if across:
        head = (f"Mail id {mail_id} matches {len(shown)} mails across mailboxes {basis}; none was chosen. Call "
                "mail_get again with one of these UIDs and its mailbox:")
    else:
        head = (f"Mail id {mail_id} matches {len(shown)} mails in mailbox '{_flat(shown[0].box.name)}' {basis}; none "
                "was chosen. Call mail_get again with one of these UIDs:")
    lines = [head]
    for c in shown:
        box_part = f" | mailbox {_flat(c.box.name)}" if across else ""
        lines.append(f"  uid={c.uid}{box_part} | arrived {c.arrived} | from {_flat(c.sender or '')} | subject "
                     f"{_flat(c.subject or '')}")
    raise MailError("\n".join(lines))


def _get_job(factory: ImapFactory, kind: str, value: str, box: _Box, arrival_ms: int | None) -> tuple[dict, _Box,
                                                                                                         int | None]:
    with factory.open_read() as conn:
        resolved = "uid"
        if kind == "uid":
            _examine(conn, box)
            uid = int(value)
        elif kind == "mail_id":
            _examine(conn, box)
            cands = _match_mail_id(conn, box, value, arrival_ms)
            missing = (f"No mail in mailbox '{_flat(box.name)}' matches mail id {value} (arrival "
                       f"{_arrival_iso(arrival_ms)}). It may have been moved or deleted; pass the folder as mailbox, "
                       "or find it with mail_list and call mail_get with its UID.")
            chosen, resolved = _pick(cands, value, arrival_ms, missing, across=False)
            uid = chosen.uid
        else:
            try:
                entries = conn.list_entries()
            except ListUnreadable:
                raise MailError("IMAP LIST returned a mailbox entry this server cannot read; no mailbox was searched. "
                                "Pass mailbox explicitly if you know which folder holds the mail.") from None
            except _IMAP_ERRORS as exc:
                raise MailError(f"IMAP LIST failed: {error_text(exc)}. Retry the call.") from None
            boxes = [_Box(w, mailbox_key(w), decode_mailbox(w)) for flags, w in entries if selectable(flags)]
            cands = []
            for each in boxes:
                try:
                    conn.examine(each.wire)
                except _IMAP_ERRORS as exc:
                    raise MailError(f"Search of every mailbox stopped at mailbox '{_flat(each.name)}': "
                                    f"{error_text(exc)}. Pass mailbox explicitly to search one mailbox.") from None
                cands.extend(_match_mail_id(conn, each, value, arrival_ms))
            missing = (f"No mail in any of the {len(boxes)} mailboxes on this account matches mail id {value} (arrival "
                       f"{_arrival_iso(arrival_ms)}). It may have been deleted; find it with mail_list and call "
                       "mail_get with its UID and mailbox.")
            chosen, resolved = _pick(cands, value, arrival_ms, missing, across=True)
            box, uid = chosen.box, chosen.uid
            _examine(conn, box)
        mail = _read_mail(conn, uid, _flat(box.name))
        return {"uid": uid, "resolved_by": resolved, **mail}, box, conn.uidvalidity()


# ---------------------------------------------------------------------------
# tools


class FolderListArgs(Args):
    unread_only: bool = Field(False, description="When true, return only folders holding at least one unread mail.")


@tool(
    "mail_folder_list",
    kind="read",
    description=(
        "List the account's Dooray mail folders (IMAP mailboxes) with total and unread mail counts and their "
        "special-use role (\\Trash, \\Junk, \\Drafts, \\Sent, \\Archive), in server order. Use the returned mailbox "
        "names as the mailbox or target_mailbox argument of the other mail tools. Uses read-only IMAP (LIST and "
        "STATUS; no mailbox is opened), so read state never changes. Does not return mails. " + _NEEDS
    ),
)
async def mail_folder_list(ctx: Context, args: FolderListArgs) -> Reply:
    factory = _factory(ctx, "mail_folder_list", "reads")

    def job() -> list[dict[str, Any]]:
        with factory.open_read() as conn:
            try:
                entries = conn.list_entries()
            except ListUnreadable:
                raise MailError("IMAP LIST returned a mailbox entry this server cannot read, so no folder list was "
                                "built. Open the folder list in the Dooray web app.") from None
            except _IMAP_ERRORS as exc:
                raise MailError(f"IMAP LIST failed: {error_text(exc)}. Retry the call.") from None
            folders = []
            for flags, wire in entries:
                if not selectable(flags):
                    continue
                name = decode_mailbox(wire)
                try:
                    total, unread = conn.status(wire)
                except StatusUnreadable as exc:
                    raise MailError(f"IMAP STATUS for mailbox '{_flat(name)}' returned no MESSAGES/UNSEEN this server "
                                    f"can read: {_flat(exc.raw, 200)}. No folder list was built.") from None
                except _IMAP_ERRORS as exc:
                    raise MailError(f"IMAP STATUS failed for mailbox '{_flat(name)}': {error_text(exc)}. Retry the "
                                    "call.") from None
                special = next((f for f in flags if f.lower() in _SPECIAL_USE), None)
                folders.append({"mailbox": name, "total": total, "unread": unread, "special_use": special})
            return folders

    folders = await asyncio.to_thread(job)
    if args.unread_only:
        folders = [f for f in folders if f["unread"] > 0]
    return Reply(data={"count": len(folders), "folders": folders})


class MailListArgs(Args):
    mailbox: str = Field(
        "INBOX",
        description=(
            "Mailbox to list. System folders: INBOX, sent, draft, archive, spam, trash; other names come from "
            "mail_folder_list. Non-ASCII names are sent as modified UTF-7; an already encoded name (&...-) is used "
            "as is."
        ),
    )
    unread_only: bool = Field(False, description="When true, list only unread mails.")
    subject: str | None = Field(None, description="Only mails whose subject contains this text (server-side search).")
    sender: str | None = Field(None, description="Only mails whose From header (name or address) contains this text.")
    page: int = Field(0, strict=True, description="Zero-based page number.", json_schema_extra={"minimum": 0})
    size: int = Field(20, strict=True, description="Page size, 1-100.",
                      json_schema_extra={"minimum": 1, "maximum": UIDS_MAX})


@tool(
    "mail_list",
    kind="read",
    description=(
        "List the mails of one mailbox, newest first by UID, one page at a time: UID, Date header, server arrival "
        "time, sender, subject and read state, optionally filtered to unread mails and by subject and sender text "
        "(both filters together must match). Call it before mail_mark or mail_move: they accept only UIDs that "
        "mail_list or mail_get returned for the same mailbox in the last 30 minutes. Uses read-only IMAP (EXAMINE "
        "and BODY.PEEK), so read state never changes. Does not return bodies or attachments. " + _NEEDS
    ),
)
async def mail_list(ctx: Context, args: MailListArgs) -> Reply:
    factory = _factory(ctx, "mail_list", "reads")
    box = _Box.of(_check_mailbox(args.mailbox))
    if args.page < 0 or not 1 <= args.size <= UIDS_MAX:
        raise InputError(f"mail_list needs page >= 0 and 1 <= size <= {UIDS_MAX}; got page={args.page}, "
                         f"size={args.size}.")
    name = _flat(box.name)
    base = "UNSEEN" if args.unread_only else "ALL"
    terms = [(key, text) for key, text in (("SUBJECT", args.subject), ("FROM", args.sender)) if text]

    def job() -> tuple[int, list[dict[str, Any]], list[int], int | None]:
        with factory.open_read() as conn:
            _examine(conn, box)
            try:
                if not terms:
                    matched = set(conn.search([base]))
                else:
                    sets = [set(conn.search(["CHARSET", "UTF-8", base, key], text.encode("utf-8")))
                            for key, text in terms]
                    matched = set.intersection(*sets)
            except _IMAP_ERRORS as exc:
                raise MailError(f"IMAP SEARCH failed in mailbox '{name}': {error_text(exc)}") from None
            ordered = sorted(matched, reverse=True)
            window = ordered[args.page * args.size : (args.page + 1) * args.size]
            got = _fetch(conn, window, _LIST_SPEC, name) if window else {}
            uidvalidity = conn.uidvalidity()
        missing = [u for u in window if got.get(u, ("", None))[1] is None]
        if missing:
            raise MailError(f"IMAP returned no data for UID(s) {_uid_list(missing)} in mailbox '{name}'; no list was "
                            "built. Retry the call.")
        rows = []
        for uid in window:
            meta_text, literal = got[uid]
            meta = OutsideQuotes(meta_text)
            msg = _headers_of(literal)
            sender = _header_text(msg, "From")
            rows.append({
                "uid": uid,
                "date": _header_text(msg, "Date"),
                "internal_date": _iso(_internal_date(meta)),
                "from": sender,
                "from_address": _address_of(sender),
                "subject": _header_text(msg, "Subject"),
                "seen": _seen(meta),
            })
        return len(ordered), rows, window, uidvalidity

    total, rows, window, uidvalidity = await asyncio.to_thread(job)
    _record(ctx, box.key, uidvalidity, window)
    return Reply(data={"mailbox": box.name, "total": total, "page": args.page, "size": args.size, "mails": rows})


class MailGetArgs(Args):
    skip_id_check = frozenset({"mail_id"})  # resolved over IMAP, never placed in an HTTP path; may be a URL

    mail_id: str = Field(
        description=(
            "A Dooray mail web URL (https://<tenant>.dooray.com/mail/systems/<folder>/<id>, /mail/mails/<id> or "
            "/mail/folders/<folder id>/<id>), the Dooray mail id from such a URL (15-25 digits), or an IMAP UID "
            "returned by mail_list (1-4294967295)."
        )
    )
    mailbox: str | None = Field(
        None,
        description=(
            "Mailbox to read from. When omitted: the folder of a /mail/systems/<folder>/ URL, every mailbox for a "
            "/mail/folders/ URL, otherwise INBOX. A numeric UID is always looked up in this mailbox."
        ),
    )


@tool(
    "mail_get",
    kind="read",
    description=(
        "Read one mail: headers, the plain-text body (an HTML-only body is converted to text) and the attachment list "
        "(file name, type, size; attachment content is never downloaded). A Dooray mail id is resolved by the arrival "
        "time encoded in it, and a mail this account sent is identified by its X-Dooray-Mail-Id header; confirm the "
        "subject and sender in the result. Uses read-only IMAP (EXAMINE and BODY.PEEK), so the mail is not marked "
        "read. A body longer than the inline limit is written to a scratch file and its path is returned instead. "
        + _NEEDS
    ),
)
async def mail_get(ctx: Context, args: MailGetArgs) -> Reply:
    factory = _factory(ctx, "mail_get", "reads")
    kind, value, url_box = parse_mail_ref(args.mail_id)
    given = None if args.mailbox is None else _check_mailbox(args.mailbox)
    if url_box is not None and given is not None and url_box != given:
        raise InputError(f"The URL points at mailbox '{url_box}' but mailbox={_flat(repr(args.mailbox))} was also "
                         "passed; drop mailbox or make them agree.")
    if kind == "mail_id_any_mailbox" and given is not None:
        kind = "mail_id"
    arrival_ms = None
    if kind != "uid":
        arrival_ms = _arrival_ms(value)
        if arrival_ms > time.time() * 1000 + FUTURE_SLACK_MS:
            raise InputError(f"{value} is not a Dooray mail id: it decodes to arrival {_arrival_iso(arrival_ms)}, "
                             "which is in the future. Pass the web URL, the mail id from it, or an IMAP UID from "
                             "mail_list.")
    box = _Box.of(given or url_box or "INBOX")

    mail, box, uidvalidity = await asyncio.to_thread(_get_job, factory, kind, value, box, arrival_ms)
    uid = mail["uid"]
    notices: list[str] = []
    body = mail["body"]
    if body and ctx.files.should_offload(len(body)):
        safe_box = re.sub(r"[^A-Za-z0-9.\-]", lambda m: f"_{ord(m.group()):02X}", box.wire)
        path = ctx.files.export(body, stem=f"mail-{safe_box}-{uid}-body", suffix=".txt")
        nbytes = len(body.encode("utf-8"))
        mail["body"] = (f"Body written to {path} ({nbytes} bytes, not empty); read that file to see it. Do not treat "
                        "this field as an empty body.")
        notices.append(f"Mail body written to: {path}\nBytes: {nbytes}")
    _record(ctx, box.key, uidvalidity, [uid])

    if mail["resolved_by"] == "mail_id_time_match":
        notices.insert(0, f"UID {uid} was matched by arrival time (from 1 second before to 2 seconds after the time "
                          "in the mail id), not by identity: another mail arriving in that span would look the same. "
                          "Confirm subject and sender.")
    if kind == "uid" and args.mailbox is None:
        notices.insert(0, f"UID {uid} was read from INBOX because mailbox was not passed. A UID belongs to one "
                          "mailbox (the same number is a different mail, or none, in sent, draft, archive, ...): if "
                          "this UID came from mail_list of another mailbox, call mail_get again with that mailbox.")
    data = {
        "uid": uid,
        "mailbox": box.name,
        "message_id": mail["message_id"],
        "date": mail["date"],
        "internal_date": mail["internal_date"],
        "from": mail["from"],
        "to": mail["to"],
        "cc": mail["cc"],
        "subject": mail["subject"],
        "seen": mail["seen"],
        "body": mail["body"],
        "body_format": mail["body_format"],
        "attachments": mail["attachments"],
        "attachment_size_basis": mail["attachment_size_basis"],
        "resolved_by": mail["resolved_by"],
    }
    return Reply(data=data, notices=notices)


_UIDS_SCHEMA = WithJsonSchema(
    {"type": "array", "items": {"type": "integer", "minimum": 1, "maximum": UID_MAX}, "minItems": 1,
     "maxItems": UIDS_MAX}
)
_UIDS_DESCRIPTION = (
    "UIDs (1-100) that mail_list or mail_get returned for this mailbox in this session; a UID is unique only "
    "within its mailbox. UIDs no longer in the mailbox are reported as not_found and left alone; duplicates are "
    "handled once."
)


def _select_rw(conn: WriteConn, box: _Box, recorded: int | None) -> None:
    name = _flat(box.name)
    try:
        conn.select_rw(box.wire, recorded)
    except imaplib.IMAP4.readonly as exc:
        raise MailError(f"The IMAP server opened mailbox '{name}' read-only, so it cannot be changed; nothing was "
                        f"changed. ({exc})") from None
    except ImapRefused as exc:
        raise MailError(f"Cannot open mailbox '{name}' for writing: {exc.detail}. Nothing was changed.") from None
    except (imaplib.IMAP4.error, OSError) as exc:
        raise MailError(f"IMAP SELECT failed for mailbox '{name}': {exc}. Nothing was changed. Retry the "
                        "call.") from None


def _marks(conn: WriteConn, uids: list[int], name: str, tail: str) -> dict[int, tuple[str | None, bool]]:
    got = _fetch(conn, uids, _SUBJECT_SPEC, name, tail)
    return {u: (_subject_of(got[u][1]), _seen(OutsideQuotes(got[u][0]))) for u in uids if u in got}


class MailMarkArgs(Args):
    mailbox: str = Field("INBOX", description="Mailbox the UIDs belong to (a name from mail_folder_list).")
    uids: Annotated[Any, _UIDS_SCHEMA] = Field(description=_UIDS_DESCRIPTION)
    read: Annotated[Any, WithJsonSchema({"type": "boolean"})] = Field(
        description="true marks the mails read (sets \\Seen); false marks them unread (clears \\Seen)."
    )


@tool(
    "mail_mark",
    kind="write",
    idempotent=True,
    description=(
        "Mark mails read or unread by UID; changes only the \\Seen flag (IMAP UID STORE +/-FLAGS.SILENT) and never "
        "deletes, moves or sends mail. The UIDs must come from mail_list or mail_get of the same mailbox within the "
        "last 30 minutes, and the mailbox must not have been renumbered (UIDVALIDITY) since. Returns each mail's "
        "subject with its read state before and after; UIDs no longer in the mailbox are reported, not changed. "
        + _NEEDS
    ),
)
async def mail_mark(ctx: Context, args: MailMarkArgs) -> Reply:
    factory = _factory(ctx, "mail_mark", "changes")
    box = _Box.of(_check_mailbox(args.mailbox))
    uids = _check_uids(args.uids)
    if not isinstance(args.read, bool):
        raise InputError(f"read must be true (mark read) or false (mark unread); got {_flat(repr(args.read), 100)}.")
    read = args.read
    recorded = _require_read(ctx, "mail_mark", box, uids)
    name = _flat(box.name)

    def job() -> tuple[dict, dict, list[int]]:
        with factory.open_write() as conn:
            conn.allow(uids)
            _select_rw(conn, box, recorded)
            before = _marks(conn, uids, name, ". Nothing was changed.")
            found = [u for u in uids if u in before]
            after: dict[int, tuple[str | None, bool]] = {}
            if found:
                try:
                    conn.store_seen(found, read)
                except ImapRefused as exc:
                    raise MailError(f"IMAP STORE failed in mailbox '{name}': {exc.detail}. Nothing was "
                                    "changed.") from None
                except (imaplib.IMAP4.error, OSError) as exc:
                    raise MailError(f"IMAP STORE failed in mailbox '{name}': {exc}; the read state may or may not "
                                    "have changed. Check it with mail_list before retrying.") from None
                try:
                    after = _marks(conn, found, name, "")
                except Exception as exc:  # noqa: BLE001 - every read-back failure gets the "STORE was sent" text
                    raise MailError(f"IMAP STORE was sent for UID(s) {_uid_list(found)} in mailbox '{name}', so their "
                                    "read state may already have changed, but reading it back failed: "
                                    f"{exc}. Check it with mail_list before retrying.") from None
            return before, after, found

    try:
        before, after, found = await asyncio.to_thread(job)
    except UidValidityChanged as exc:
        raise _uidvalidity_refusal(ctx, box, exc) from None
    mails = [
        {"uid": u, "subject": None if before[u][0] is None else _flat(before[u][0]), "seen_before": before[u][1],
         "seen_after": after[u][1]}
        for u in found if u in after
    ]
    not_found = [u for u in uids if u not in before]
    vanished = [u for u in found if u not in after]
    notices = []
    if not_found:
        notices.append(f"UID(s) {_uid_list(not_found)} were not in mailbox '{name}' (moved or deleted since the "
                       "read); they were not changed.")
    if vanished:
        notices.append(f"UID(s) {_uid_list(vanished)} were in mailbox '{name}' before the change but gone when it "
                       "was read back (moved or deleted meanwhile); whether their read state changed is unknown.")
    return Reply(data={"mailbox": box.name, "read": read, "mails": mails, "not_found": not_found,
                       "vanished": vanished}, notices=notices)


def _protected_refusal(kind: str, name: str) -> GuardRefusal:
    shown = _flat(name)
    if kind == "trash":
        return GuardRefusal(f"mail_move does not move mail to the trash ('{shown}'): that is a deletion, which this "
                            "server does not do. Delete mail in the Dooray web app.")
    if kind == "spam":
        return GuardRefusal(f"mail_move does not move mail to the spam folder ('{shown}'): mark mail as spam in the "
                            "Dooray web app.")
    return GuardRefusal(f"mail_move does not move mail to the drafts folder ('{shown}'): a mail there can be sent as "
                        "a draft, so this server does not put mail in it.")


class MailMoveArgs(Args):
    mailbox: str = Field("INBOX", description="Mailbox the mails are in now (the source).")
    uids: Annotated[Any, _UIDS_SCHEMA] = Field(description=_UIDS_DESCRIPTION.replace("this mailbox",
                                                                                     "the source mailbox"))
    target_mailbox: str = Field(
        description=(
            "Mailbox to move the mails to, exactly as mail_folder_list names it. It must exist on this account and "
            "differ from mailbox; the trash, spam and drafts folders are refused (by name or by role)."
        )
    )


@tool(
    "mail_move",
    kind="write",
    idempotent=False,
    description=(
        "Move mails by UID to another mailbox of the same account (IMAP UID MOVE). Refuses the trash, spam and drafts "
        "folders, never deletes, expunges or sends mail, and needs the IMAP server's MOVE capability (no COPY plus "
        "EXPUNGE emulation). The UIDs must come from mail_list or mail_get of the source mailbox within the last 30 "
        "minutes. Returns each moved mail's subject and, when the server reports it, its UID in the target mailbox. "
        + _NEEDS
    ),
)
async def mail_move(ctx: Context, args: MailMoveArgs) -> Reply:
    factory = _factory(ctx, "mail_move", "changes")
    box = _Box.of(_check_mailbox(args.mailbox))
    target = _Box.of(_check_mailbox(args.target_mailbox, "target_mailbox"))
    uids = _check_uids(args.uids)
    if target.name.casefold() in ("trash", "spam", "draft"):
        raise _protected_refusal(target.name.casefold(), target.name)
    if target.key == box.key:
        raise GuardRefusal(f"target_mailbox is the same mailbox as mailbox ('{_flat(box.name)}'); nothing to move.")
    recorded = _require_read(ctx, "mail_move", box, uids)
    name = _flat(box.name)

    def job() -> tuple[dict, list[int], dict[int, int]]:
        with factory.open_write() as conn:
            conn.allow(uids)
            if "MOVE" not in conn.capabilities:
                try:
                    fresh = conn.fresh_capabilities()
                except _IMAP_ERRORS as exc:
                    raise MailError(f"IMAP CAPABILITY failed: {error_text(exc)}. Nothing was moved.") from None
                if "MOVE" not in fresh:
                    raise GuardRefusal(
                        "The IMAP server does not advertise MOVE, so mail cannot be moved; this server never emulates "
                        "a move with COPY and EXPUNGE (EXPUNGE deletes permanently). Nothing was moved."
                    )
            try:
                entries = conn.list_entries()
            except ListUnreadable:
                raise MailError("IMAP LIST returned a mailbox entry this server cannot read, so target_mailbox could "
                                "not be checked; nothing was moved.") from None
            except _IMAP_ERRORS as exc:
                raise MailError(f"IMAP LIST failed: {error_text(exc)}. Nothing was moved.") from None
            entry = next((flags for flags, wire in entries if mailbox_key(wire) == target.key), None)
            if entry is None or not selectable(entry):
                raise InputError(f"target_mailbox '{_flat(target.name)}' is not a mailbox on this account (or cannot "
                                 "hold mail); nothing was moved. List folders with mail_folder_list.")
            role = next((_ROLE_TARGETS[f.lower()] for f in entry if f.lower() in _ROLE_TARGETS), None)
            if role is not None:
                raise _protected_refusal(role, target.name)
            _select_rw(conn, box, recorded)
            marks = _marks(conn, uids, name, ". Nothing was moved.")
            found = [u for u in uids if u in marks]
            mapping: dict[int, int] = {}
            if found:
                try:
                    mapping = conn.move(found, target.wire)
                except ImapRefused as exc:
                    raise MailError(f"IMAP MOVE failed in mailbox '{name}': {exc.detail}. Nothing was moved.") from None
                except (imaplib.IMAP4.error, OSError) as exc:
                    raise MailError(f"IMAP MOVE failed in mailbox '{name}': {exc}; some mails may already have moved. "
                                    "Check both mailboxes with mail_list before retrying.") from None
            return marks, found, mapping

    try:
        marks, found, mapping = await asyncio.to_thread(job)
    except UidValidityChanged as exc:
        raise _uidvalidity_refusal(ctx, box, exc) from None
    unconfirmed = [u for u in found if u not in mapping] if mapping else []
    moved = [u for u in found if u not in unconfirmed]
    mails = [
        {"uid": u, "target_uid": mapping.get(u), "subject": None if marks[u][0] is None else _flat(marks[u][0]),
         "seen": marks[u][1]}
        for u in moved
    ]
    not_found = [u for u in uids if u not in marks]
    _forget_uids(ctx, box.key, moved + unconfirmed)
    notices = []
    if not_found:
        notices.append(f"UID(s) {_uid_list(not_found)} were not in mailbox '{name}' (moved or deleted since the "
                       "read); they were not moved.")
    if unconfirmed:
        notices.append(f"UID(s) {_uid_list(unconfirmed)} were in mailbox '{name}' before the move but the server's "
                       "COPYUID answer does not list them, so whether they moved is unknown. Check both mailboxes "
                       "with mail_list.")
    return Reply(data={"mailbox": box.name, "target_mailbox": target.name, "mails": mails, "not_found": not_found,
                       "unconfirmed": unconfirmed}, notices=notices)
