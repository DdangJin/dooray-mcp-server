"""Dooray mail over the official IMAP service: connection factory and command-whitelisting wrappers.

Tool code never touches an ``imaplib`` object. It asks an :class:`ImapFactory` for a logged-in
:class:`ReadConn` (lookups) or :class:`WriteConn` (``\\Seen`` changes and moves). Each wrapper only has
methods for the commands its side may send, and checks every argument before it reaches ``imaplib``:

- read: LOGIN, LIST, STATUS (MESSAGES UNSEEN), EXAMINE, UID SEARCH, UID FETCH (non-``\\Seen`` items), LOGOUT;
- write: LOGIN, LIST, CAPABILITY, SELECT, UID FETCH (non-``\\Seen`` items), UID STORE ``±FLAGS.SILENT (\\Seen)``,
  UID MOVE (never to trash, spam or drafts), LOGOUT.

Refusals are explicit ``raise`` statements (kept under ``python -O``), never ``assert``.
"""

from __future__ import annotations

import base64
import binascii
import bisect
import imaplib
import re
import ssl
import unicodedata
from collections.abc import Callable, Iterable
from typing import Any, Protocol

from .errors import ToolError
from .settings import DEFAULT_IMAP_HOST

PORT = 993
TIMEOUT = 30
UID_MAX = 4294967295

# FETCH items that never set \Seen (compared after dropping [...] sections, <...> partials and parentheses).
FETCH_ITEMS = frozenset(
    {"UID", "FLAGS", "INTERNALDATE", "RFC822.SIZE", "BODYSTRUCTURE", "ENVELOPE", "BODY.PEEK", "BINARY.PEEK",
     "BINARY.SIZE"}
)
PROTECTED_TARGETS = frozenset({"trash", "spam", "draft"})

_UID_SET = re.compile(r"[1-9]\d{0,9}(?:,[1-9]\d{0,9})*")
_SEARCH_ATOM = re.compile(r"[A-Za-z0-9\-]+")
_LIST_LINE = re.compile(r'^\(([^)]*)\) (?:"[^"]*"|NIL) "([^"\\]*)"$')
_STATUS_TAIL = re.compile(r"\(([^()]*)\)\s*$")
_QUOTED = re.compile(r'"(?:[^"\\]|\\.)*(?:"|\Z)', re.S)
_UID_ITEM = re.compile(r"(?<![A-Za-z0-9.\-])UID (\d+)")
_CHUNK = re.compile(r"[A-Za-z0-9+,]+")


class MailError(ToolError):
    """IMAP traffic failed, a reply could not be read, or a wrapper refused a command."""


class ImapRefused(Exception):
    """The server answered a command with NO or BAD; ``detail`` is its text."""

    def __init__(self, detail: str) -> None:
        super().__init__(detail)
        self.detail = detail


class ListUnreadable(Exception):
    """A LIST entry does not have the one shape this server reads."""


class StatusUnreadable(Exception):
    """A STATUS reply lacks numeric MESSAGES and UNSEEN; ``raw`` is the reply text."""

    def __init__(self, raw: str) -> None:
        super().__init__(raw)
        self.raw = raw


class UidValidityChanged(Exception):
    """The mailbox's UIDVALIDITY differs from the read (or one side has none); nothing was changed."""

    def __init__(self, recorded: int | None, current: int | None) -> None:
        super().__init__(f"UIDVALIDITY {recorded} -> {current}")
        self.recorded = recorded
        self.current = current


def detail_of(data: Any) -> str:
    """Readable text of an imaplib reply payload."""
    if isinstance(data, (list, tuple)):
        parts = [detail_of(d) for d in data if d is not None]
        return " ".join(p for p in parts if p) or "(no detail)"
    if isinstance(data, bytes):
        return data.decode("utf-8", "replace")
    return "" if data is None else str(data)


def error_text(exc: BaseException) -> str:
    return exc.detail if isinstance(exc, ImapRefused) else str(exc)


# ---------------------------------------------------------------------------
# modified UTF-7 mailbox names (RFC 3501 5.1.3)


def _printable(ch: str) -> bool:
    return "\x20" <= ch <= "\x7e"


def _b64_chunk(text: str) -> str:
    return base64.b64encode(text.encode("utf-16-be")).decode("ascii").rstrip("=").replace("/", ",")


def _decode(wire: str, *, strict: bool) -> str | None:
    out: list[str] = []
    i = 0
    while i < len(wire):
        ch = wire[i]
        if not _printable(ch):
            return None
        if ch != "&":
            out.append(ch)
            i += 1
            continue
        end = wire.find("-", i + 1)
        if end < 0:
            return None
        chunk = wire[i + 1 : end]
        if not chunk:
            out.append("&")
        else:
            if not _CHUNK.fullmatch(chunk):
                return None
            b64 = chunk.replace(",", "/")
            try:
                text = base64.b64decode(b64 + "=" * (-len(b64) % 4), validate=True).decode("utf-16-be")
            except (binascii.Error, UnicodeDecodeError, ValueError):
                return None
            if strict and (any(_printable(c) for c in text) or _b64_chunk(text) != chunk):
                return None
            out.append(text)
        i = end + 1
    return "".join(out)


def encode_mailbox(name: str) -> str:
    """Wire form of a mailbox name; an ASCII name that already is canonical modified UTF-7 is kept."""
    if name.isascii() and _decode(name, strict=True) is not None:
        return name
    out: list[str] = []
    run: list[str] = []
    for ch in name:
        if _printable(ch):
            if run:
                out.append("&" + _b64_chunk("".join(run)) + "-")
                run.clear()
            out.append("&-" if ch == "&" else ch)
        else:
            run.append(ch)
    if run:
        out.append("&" + _b64_chunk("".join(run)) + "-")
    return "".join(out)


def decode_mailbox(wire: str) -> str:
    """Display form of a wire name; a wire name that is not canonical modified UTF-7 is returned unchanged."""
    decoded = _decode(wire, strict=True)
    return wire if decoded is None else decoded


def noncanonical_decoding(name: str) -> str | None:
    """For an ASCII name that decodes only when the canonical-form rules are relaxed: that decoding."""
    if not name.isascii() or _decode(name, strict=True) is not None:
        return None
    return _decode(name, strict=False)


def mailbox_key(wire: str) -> str:
    """Comparison key of a wire name: INBOX is case-insensitive, every other name is not."""
    return "INBOX" if wire.upper() == "INBOX" else wire


def _quote_wire(wire: str) -> str:
    if not wire or any(c in '"\\' or not _printable(c) for c in wire):
        raise MailError(f"refusing to send the mailbox name {wire!r}: it is not a plain quoted IMAP name")
    return f'"{wire}"'


# ---------------------------------------------------------------------------
# reply parsing


class OutsideQuotes:
    """Regex search over a FETCH meta string that only accepts matches starting outside quoted strings
    (sender-written BODYSTRUCTURE strings can imitate FETCH items)."""

    def __init__(self, text: str) -> None:
        self.text = text
        self._spans = [(m.start(), m.end()) for m in _QUOTED.finditer(text)]
        self._starts = [s for s, _ in self._spans]

    def search(self, pattern: re.Pattern[str], pos: int = 0) -> re.Match[str] | None:
        while True:
            m = pattern.search(self.text, pos)
            if m is None:
                return None
            i = bisect.bisect_right(self._starts, m.start()) - 1
            if i >= 0 and self._spans[i][0] <= m.start() < self._spans[i][1]:
                pos = self._spans[i][1]
                continue
            return m


def parse_fetch(data: Iterable[Any]) -> dict[int, tuple[str, bytes | None]]:
    """Group an imaplib FETCH payload by UID: ``{uid: (meta text, literal bytes or None)}``."""
    items = list(data or [])
    grouped: dict[int, tuple[str, bytes | None]] = {}
    i = 0
    while i < len(items):
        item = items[i]
        i += 1
        if isinstance(item, tuple) and len(item) >= 2:
            meta = item[0] if isinstance(item[0], bytes) else b""
            literal = item[1] if isinstance(item[1], bytes) else None
            if i < len(items) and isinstance(items[i], bytes):
                meta += b" " + items[i]
                i += 1
        elif isinstance(item, bytes):
            meta, literal = item, None
        else:
            continue
        text = meta.decode("utf-8", "replace")
        m = OutsideQuotes(text).search(_UID_ITEM)
        if m is None:
            continue
        uid = int(m.group(1))
        if uid in grouped:
            old_meta, old_literal = grouped[uid]
            text = old_meta + " " + text
            literal = literal if literal else old_literal
        grouped[uid] = (text, literal)
    return grouped


def check_fetch_items(spec: str) -> None:
    """Refuse a FETCH item list unless every item is one that never sets \\Seen."""
    if not isinstance(spec, str):
        raise MailError("refusing IMAP FETCH: the item list must be text")
    names = re.sub(r"\[[^\]]*\]", " ", spec.upper())
    names = re.sub(r"<[^>]*>", " ", names)
    tokens = names.replace("(", " ").replace(")", " ").split()
    bad = [t for t in tokens if t not in FETCH_ITEMS]
    if not tokens or bad:
        raise MailError(
            f"refusing IMAP FETCH {spec!r}: only items that leave the read state alone are sent "
            f"(UID, FLAGS, INTERNALDATE, RFC822.SIZE, BODYSTRUCTURE, ENVELOPE, BODY.PEEK, BINARY.PEEK, BINARY.SIZE)"
        )


def uid_set(uids: Iterable[int]) -> str:
    values = list(uids)
    if not values or any(type(u) is not int or not 1 <= u <= UID_MAX for u in values):
        raise MailError(f"refusing an IMAP UID set {values!r}: UIDs must be integers 1-{UID_MAX}")
    return ",".join(str(u) for u in values)


def parse_list_entry(item: Any) -> tuple[list[str], str]:
    if not isinstance(item, bytes):
        raise ListUnreadable(repr(item))
    try:
        line = item.decode("ascii")
    except UnicodeDecodeError:
        raise ListUnreadable(repr(item)) from None
    m = _LIST_LINE.match(line)
    if m is None:
        raise ListUnreadable(line)
    return m.group(1).split(), m.group(2)


def selectable(flags: Iterable[str]) -> bool:
    lowered = {f.lower() for f in flags}
    return "\\noselect" not in lowered and "\\nonexistent" not in lowered


def parse_status(data: Any) -> tuple[int, int]:
    items = [d for d in (data or []) if d is not None]
    raw = detail_of(items[-1]) if items else ""
    m = _STATUS_TAIL.search(raw)
    if m is None:
        raise StatusUnreadable(raw)
    tokens = m.group(1).split()
    pairs = {tokens[k].upper(): tokens[k + 1] for k in range(0, len(tokens) - 1, 2)}
    messages, unseen = pairs.get("MESSAGES"), pairs.get("UNSEEN")
    if messages is None or unseen is None or not messages.isdigit() or not unseen.isdigit():
        raise StatusUnreadable(raw)
    return int(messages), int(unseen)


def parse_uidvalidity(reply: Any) -> int | None:
    try:
        last = reply[1][-1]
    except (TypeError, IndexError):
        return None
    if isinstance(last, bytes):
        last = last.decode("ascii", "replace")
    if isinstance(last, str) and last.strip().isdigit():
        return int(last.strip())
    return None


def _expand_set(text: str) -> list[int] | None:
    out: list[int] = []
    for piece in text.split(","):
        a, sep, b = piece.partition(":")
        if not a.isdigit() or (sep and not b.isdigit()):
            return None
        lo, hi = int(a), int(b) if sep else int(a)
        step = 1 if hi >= lo else -1
        if len(out) + abs(hi - lo) + 1 > 1000:
            return None
        out.extend(range(lo, hi + step, step))
    return out


def parse_copyuid(data: Any) -> dict[int, int]:
    """``{source uid: destination uid}`` from COPYUID response codes (RFC 4315)."""
    mapping: dict[int, int] = {}
    for item in data or []:
        if isinstance(item, bytes):
            item = item.decode("ascii", "replace")
        if not isinstance(item, str):
            continue
        tokens = item.split()
        if len(tokens) != 3 or not tokens[0].isdigit():
            continue
        src, dst = _expand_set(tokens[1]), _expand_set(tokens[2])
        if src is None or dst is None or len(src) != len(dst):
            continue
        mapping.update(zip(src, dst, strict=True))
    return mapping


# ---------------------------------------------------------------------------
# wrappers


class _Conn:
    def __init__(self, raw: Any) -> None:
        self._raw = raw
        self._uidvalidity: int | None = None

    def __enter__(self) -> _Conn:
        return self

    def __exit__(self, *exc: object) -> None:
        self.logout()

    def logout(self) -> None:
        raw, self._raw = self._raw, None
        if raw is None:
            return
        try:
            raw.logout()
        except Exception:  # noqa: BLE001 - a failed LOGOUT must not mask the call's own result
            pass

    def _ok(self, reply: Any) -> Any:
        typ, data = reply
        if typ != "OK":
            raise ImapRefused(detail_of(data))
        return data

    def list_entries(self) -> list[tuple[list[str], str]]:
        """LIST "" "*": ``[(flags, wire name)]``; an entry of any other shape raises ListUnreadable."""
        data = self._ok(self._raw.list())
        return [parse_list_entry(item) for item in data if item is not None]

    def uidvalidity(self) -> int | None:
        return self._uidvalidity

    def _open(self, wire: str, *, readonly: bool) -> None:
        self._ok(self._raw.select(_quote_wire(wire), readonly=readonly))
        self._uidvalidity = parse_uidvalidity(self._raw.response("UIDVALIDITY"))

    def _fetch(self, uids: str, spec: str) -> dict[int, tuple[str, bytes | None]]:
        check_fetch_items(spec)
        return parse_fetch(self._ok(self._raw.uid("FETCH", uids, spec)))


class ReadConn(_Conn):
    """Read-only session: EXAMINE, STATUS, UID SEARCH and peeking UID FETCH only."""

    def examine(self, wire: str) -> None:
        self._open(wire, readonly=True)

    def status(self, wire: str) -> tuple[int, int]:
        return parse_status(self._ok(self._raw.status(_quote_wire(wire), "(MESSAGES UNSEEN)")))

    def search(self, criteria: list[str], literal: bytes | None = None) -> list[int]:
        for token in criteria:
            if not isinstance(token, str) or not _SEARCH_ATOM.fullmatch(token):
                raise MailError(f"refusing IMAP SEARCH criterion {token!r}: only plain atoms are sent")
        self._raw.literal = literal
        data = self._ok(self._raw.uid("SEARCH", *criteria))
        first = data[0] if data else b""
        return [int(t) for t in detail_of(first).split()] if first else []

    def fetch(self, uids: Iterable[int], spec: str) -> dict[int, tuple[str, bytes | None]]:
        return self._fetch(uid_set(uids), spec)

    def uid(self, command: str, *args: str) -> Any:
        """Generic UID entry point: SEARCH and peeking FETCH only."""
        cmd = str(command).upper()
        if cmd == "FETCH" and len(args) == 2:
            if not _UID_SET.fullmatch(str(args[0])):
                raise MailError(f"refusing IMAP UID FETCH on {args[0]!r}: a plain comma list of UIDs is required")
            return self._fetch(args[0], args[1])
        if cmd == "SEARCH":
            return self.search(list(args))
        raise MailError(f"refusing IMAP UID {cmd}: a mail read sends only UID SEARCH and UID FETCH (PEEK)")


class WriteConn(_Conn):
    """Read-write session: SELECT, peeking UID FETCH, UID STORE (\\Seen) and UID MOVE on allowed UIDs only."""

    def __init__(self, raw: Any) -> None:
        super().__init__(raw)
        self._allowed: set[int] = set()

    @property
    def capabilities(self) -> tuple[str, ...]:
        return tuple(str(c).upper() for c in (getattr(self._raw, "capabilities", ()) or ()))

    def fresh_capabilities(self) -> tuple[str, ...]:
        data = self._ok(self._raw.capability())
        items = [d for d in data if d is not None]
        return tuple(detail_of(items[-1]).upper().split()) if items else ()

    def allow(self, uids: Iterable[int]) -> None:
        self._allowed.update(uids)

    def select_rw(self, wire: str, recorded_uidvalidity: int | None) -> None:
        self._open(wire, readonly=False)
        current = self._uidvalidity
        if current is None or recorded_uidvalidity is None or current != recorded_uidvalidity:
            raise UidValidityChanged(recorded_uidvalidity, current)

    def _checked_set(self, command: str, value: str) -> str:
        if not isinstance(value, str) or not _UID_SET.fullmatch(value):
            raise MailError(
                f"refusing IMAP UID {command} on {value!r}: a plain comma list of UIDs is required (no ranges or *)"
            )
        uids = [int(u) for u in value.split(",")]
        outside = [u for u in uids if u not in self._allowed]
        if outside:
            listed = ",".join(str(u) for u in outside)
            raise MailError(f"refusing IMAP UID {command} on UID(s) {listed} this call did not ask for")
        return value

    def uid(self, command: str, *args: str) -> Any:
        """Generic UID entry point; everything but FETCH (PEEK), STORE (\\Seen) and MOVE is refused."""
        cmd = str(command).upper()
        if cmd == "FETCH" and len(args) == 2:
            return self._fetch(self._checked_set(cmd, args[0]), args[1])
        if cmd == "STORE" and len(args) == 3:
            op, flags = str(args[1]).upper(), args[2]
            if op not in ("+FLAGS.SILENT", "-FLAGS.SILENT") or flags != "(\\Seen)":
                raise MailError(
                    f"refusing IMAP UID STORE {args[1]} {args[2]}: only +FLAGS.SILENT or -FLAGS.SILENT (\\Seen) is sent"
                )
            return self._ok(self._raw.uid("STORE", self._checked_set(cmd, args[0]), op, "(\\Seen)"))
        if cmd == "MOVE" and len(args) == 2:
            target = str(args[1])
            if target.startswith('"') and target.endswith('"') and len(target) >= 2:
                target = target[1:-1]
            if decode_mailbox(target).casefold() in PROTECTED_TARGETS:
                raise MailError(f"refusing IMAP UID MOVE to {target!r}: trash, spam and drafts are never targets")
            return self._ok(self._raw.uid("MOVE", self._checked_set(cmd, args[0]), _quote_wire(target)))
        raise MailError(f"refusing IMAP UID {cmd}: a mail write sends only UID FETCH (PEEK), STORE (\\Seen) and MOVE")

    def fetch(self, uids: Iterable[int], spec: str) -> dict[int, tuple[str, bytes | None]]:
        return self.uid("FETCH", uid_set(uids), spec)

    def store_seen(self, uids: Iterable[int], read: bool) -> None:
        self.uid("STORE", uid_set(uids), "+FLAGS.SILENT" if read else "-FLAGS.SILENT", "(\\Seen)")

    def move(self, uids: Iterable[int], target_wire: str) -> dict[int, int]:
        """UID MOVE; returns the server's COPYUID mapping ``{source uid: destination uid}`` (may be empty)."""
        self._raw.response("COPYUID")  # drop any stale code before the command
        self.uid("MOVE", uid_set(uids), target_wire)
        reply = self._raw.response("COPYUID")
        return parse_copyuid(reply[1] if isinstance(reply, tuple) and len(reply) > 1 else None)


# ---------------------------------------------------------------------------
# factories


class ImapFactory(Protocol):
    """Source of logged-in connections; both are context managers that LOGOUT on exit."""

    def open_read(self) -> ReadConn: ...

    def open_write(self) -> WriteConn: ...


class DoorayImapFactory:
    """The only code that opens a real IMAP connection: ``host:993`` with a verifying TLS context."""

    def __init__(
        self,
        username: str,
        password: str,
        *,
        host: str = DEFAULT_IMAP_HOST,
        connect: Callable[[], Any] | None = None,
    ) -> None:
        self._host = host
        self._username = username
        self._password = password
        self._connect = connect or self._default_connect

    def _default_connect(self) -> Any:
        return imaplib.IMAP4_SSL(self._host, PORT, ssl_context=ssl.create_default_context(), timeout=TIMEOUT)

    def _scrub(self, text: str) -> str:
        return text.replace(self._password, "<hidden>") if self._password else text

    def _login(self) -> Any:
        try:
            raw = self._connect()
        except OSError as exc:
            raise MailError(f"Cannot connect to {self._host}:{PORT}: {self._scrub(str(exc))}") from None
        try:
            raw.login(self._username, self._password)
        except imaplib.IMAP4.error as exc:
            _close(raw)
            raise MailError(
                f"IMAP login failed for {self._username}: {self._scrub(str(exc))}. Check DOORAY_IMAP_USERNAME and "
                "DOORAY_IMAP_PASSWORD (the password is the IMAP one, not the web login one); the server reads them "
                "at start, so restart it after a change."
            ) from None
        except OSError as exc:
            _close(raw)
            raise MailError(f"IMAP connection failed during login: {self._scrub(str(exc))}. Retry the call.") from None
        return raw

    def open_read(self) -> ReadConn:
        return ReadConn(self._login())

    def open_write(self) -> WriteConn:
        return WriteConn(self._login())


def _close(raw: Any) -> None:
    try:
        raw.logout()
    except Exception:  # noqa: BLE001 - best-effort cleanup after a failed login
        pass


def is_control_or_surrogate(ch: str) -> bool:
    return unicodedata.category(ch) in ("Cc", "Cs")
