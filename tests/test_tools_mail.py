"""Mail tools: IMAP command whitelists, read-before-modify, mail id resolution, body extraction and moves.

Every test runs against ``FakeImap``, an in-memory stand-in for ``imaplib.IMAP4_SSL`` placed under the real
wrappers; no socket is opened. ``FakeServer.log`` records each command the wrappers sent."""

from __future__ import annotations

import email.policy
import imaplib
import json
import re
import ssl
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage

import pytest
from conftest import Recorder, call_tool, make_ctx, texts

from dooray_mcp import imap as imap_mod
from dooray_mcp.errors import ToolError
from dooray_mcp.imap import (
    DoorayImapFactory,
    MailError,
    ReadConn,
    WriteConn,
    check_fetch_items,
    decode_mailbox,
    encode_mailbox,
    noncanonical_decoding,
    parse_copyuid,
    parse_fetch,
)
from dooray_mcp.ledger import Ledger
from dooray_mcp.tools.mail import MAIL_ID_EPOCH_MS, html_to_text

USER = "user@example.com"
PW = "pw-" + "q" * 9  # assembled at run time; a dummy IMAP password
MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
KST = timedelta(hours=9)


# ---------------------------------------------------------------------------
# fake IMAP server


def internal(dt: datetime) -> str:
    local = dt.astimezone(UTC) + KST
    return f"{local.day:02d}-{MONTHS[local.month - 1]}-{local.year} {local:%H:%M:%S} +0900"


def make_raw(subject="Hello", sender="Alice <alice@example.com>", body="Hi there", *, html=None, attach=None,
             extra=None, cc=None) -> bytes:
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = "Bob <bob@example.com>, carol@example.com"
    if cc:
        msg["Cc"] = cc
    msg["Date"] = "Thu, 15 Jan 2026 12:00:00 +0900"
    msg["Message-ID"] = "<m1@example.com>"
    for key, value in (extra or {}).items():
        msg[key] = value
    if body is not None:
        msg.set_content(body)
        if html is not None:
            msg.add_alternative(html, subtype="html")
    elif html is not None:
        msg.set_content(html, subtype="html")
    for name, data in attach or []:
        msg.add_attachment(data, maintype="application", subtype="pdf", filename=name)
    return msg.as_bytes(policy=email.policy.SMTP)


@dataclass
class Mail:
    raw: bytes
    arrived: datetime = datetime(2026, 1, 15, 3, 0, 0, tzinfo=UTC)
    flags: set[str] = field(default_factory=set)
    bodystructure: str | None = None
    sections: dict[str, bytes] = field(default_factory=dict)
    size_override: int | None = None


class FakeServer:
    def __init__(self) -> None:
        self.boxes: dict[str, dict] = {}
        self.log: list[str] = []
        self.connections = 0
        self.capabilities = ("IMAP4REV1", "MOVE", "UIDPLUS")
        self.fresh_capabilities: tuple[str, ...] | None = None
        self.list_extra: list = []
        self.search_override = None
        self.uidvalidity_on_select: int | None = None
        self.copyuid_override: list[bytes] | None = None
        self.drop_literal: set[int] = set()
        self.login_error: str | None = None
        self.add_box("INBOX")

    def add_box(self, wire, flags=("\\HasNoChildren",), uidvalidity=7):
        self.boxes[wire] = {"flags": list(flags), "uidvalidity": uidvalidity, "mails": {}, "next": 1}
        return self

    def add(self, wire, uid, mail):
        box = self.boxes[wire]
        box["mails"][uid] = mail
        box["next"] = max(box["next"], uid + 1)
        return mail

    def box(self, wire):
        for key, value in self.boxes.items():
            if key == wire or (key.upper() == "INBOX" and wire.upper() == "INBOX"):
                return value
        return None

    def connect(self):
        self.connections += 1
        return FakeImap(self)

    def commands(self) -> list[str]:
        return [entry.split(" ")[0] if not entry.startswith("UID ") else " ".join(entry.split(" ")[:2])
                for entry in self.log]


def _unquote(name: str) -> str:
    return name[1:-1] if name.startswith('"') and name.endswith('"') else name


def _header_block(raw: bytes, fields: list[str]) -> bytes:
    head = raw.split(b"\r\n\r\n", 1)[0].split(b"\r\n")
    kept, keep = [], False
    for line in head:
        if line[:1] in (b" ", b"\t"):
            if keep:
                kept.append(line)
            continue
        keep = line.split(b":", 1)[0].decode().upper() in fields
        if keep:
            kept.append(line)
    return b"\r\n".join(kept) + b"\r\n\r\n"


def _parse_imap_date(text: str):
    day, mon, year = text.split("-")
    return datetime(int(year), MONTHS.index(mon) + 1, int(day)).date()


class FakeImap:
    def __init__(self, server: FakeServer) -> None:
        self.s = server
        self.capabilities = server.capabilities
        self.literal = None
        self.sel = None
        self.sel_wire = None
        self.pending: dict[str, list] = {}

    def login(self, user, password):
        self.s.log.append("LOGIN")
        if self.s.login_error:
            raise imaplib.IMAP4.error(self.s.login_error)
        return "OK", [b"logged in"]

    def logout(self):
        self.s.log.append("LOGOUT")
        return "BYE", [b"bye"]

    def capability(self):
        self.s.log.append("CAPABILITY")
        return "OK", [" ".join(self.s.fresh_capabilities or self.s.capabilities).encode()]

    def list(self, *args):
        self.s.log.append("LIST")
        lines = [f'({" ".join(b["flags"])}) "/" "{wire}"'.encode() for wire, b in self.s.boxes.items()]
        return "OK", lines + self.s.list_extra

    def status(self, mailbox, names):
        self.s.log.append(f"STATUS {mailbox} {names}")
        box = self.s.box(_unquote(mailbox))
        unseen = sum(1 for m in box["mails"].values() if "\\Seen" not in m.flags)
        return "OK", [f"{mailbox} (MESSAGES {len(box['mails'])} UNSEEN {unseen})".encode()]

    def select(self, mailbox, readonly=False):
        self.s.log.append(("EXAMINE " if readonly else "SELECT ") + mailbox)
        box = self.s.box(_unquote(mailbox))
        if box is None:
            return "NO", [b"Mailbox does not exist"]
        self.sel, self.sel_wire = box, _unquote(mailbox)
        value = self.s.uidvalidity_on_select if (self.s.uidvalidity_on_select and not readonly) else box["uidvalidity"]
        self.pending["UIDVALIDITY"] = [str(value).encode()]
        return "OK", [str(len(box["mails"])).encode()]

    def response(self, code):
        return code, self.pending.pop(code, [None])

    def uid(self, command, *args):
        self.s.log.append(" ".join(["UID", command, *args]))
        handler = getattr(self, "_" + command.lower())
        return handler(*args)

    # -- UID commands ------------------------------------------------------

    def _search(self, *args):
        literal, self.literal = self.literal, None
        if self.s.search_override is not None:
            return "OK", [" ".join(str(u) for u in self.s.search_override).encode()]
        terms = list(args)
        if terms[:2] == ["CHARSET", "UTF-8"]:
            terms = terms[2:]
        preds = []
        i = 0
        while i < len(terms):
            word = terms[i].upper()
            if word == "UNSEEN":
                preds.append(lambda m: "\\Seen" not in m.flags)
            elif word in ("SUBJECT", "FROM"):
                needle = literal.decode("utf-8").casefold()
                header = "Subject" if word == "SUBJECT" else "From"
                preds.append(lambda m, h=header, n=needle: n in str(
                    email.message_from_bytes(m.raw, policy=email.policy.default)[h]).casefold())
            elif word in ("SINCE", "BEFORE"):
                day = _parse_imap_date(terms[i + 1])
                if word == "SINCE":
                    preds.append(lambda m, d=day: (m.arrived.astimezone(UTC) + KST).date() >= d)
                else:
                    preds.append(lambda m, d=day: (m.arrived.astimezone(UTC) + KST).date() < d)
                i += 1
            i += 1
        hits = [u for u, m in sorted(self.sel["mails"].items()) if all(p(m) for p in preds)]
        return "OK", [" ".join(str(u) for u in hits).encode()]

    def _fetch(self, uidset, spec):
        out: list = []
        up = spec.upper()
        for seq, uid in enumerate(int(u) for u in uidset.split(",")):
            mail = self.sel["mails"].get(uid)
            if mail is None:
                continue
            parts = []
            if "BODYSTRUCTURE" in up and mail.bodystructure is not None:
                parts.append(f"BODYSTRUCTURE {mail.bodystructure}")
            parts.append(f"UID {uid}")
            if re.search(r"(?<![.+-])\bFLAGS\b", up):
                parts.append(f"FLAGS ({' '.join(sorted(mail.flags))})")
            if "INTERNALDATE" in up:
                parts.append(f'INTERNALDATE "{internal(mail.arrived)}"')
            if "RFC822.SIZE" in up:
                parts.append(f"RFC822.SIZE {mail.size_override or len(mail.raw)}")
            literal = None
            marker = ""
            if m := re.search(r"BODY\.PEEK\[HEADER\.FIELDS \(([^)]*)\)\]", up):
                literal = _header_block(mail.raw, m.group(1).split())
                marker = f"BODY[HEADER.FIELDS ({m.group(1)})]"
            elif m := re.search(r"BODY\.PEEK\[\]<0\.(\d+)>", up):
                literal = mail.raw[: int(m.group(1))]
                marker = "BODY[]<0>"
            elif m := re.search(r"BODY\.PEEK\[([\d.]+)\]", up):
                literal = mail.sections.get(m.group(1))
                marker = f"BODY[{m.group(1)}]"
            if uid in self.s.drop_literal:
                literal = None
            head = f"{seq + 1} (" + " ".join(parts)
            if literal is not None:
                out.append(((head + f" {marker} {{{len(literal)}}}").encode(), literal))
                out.append(b")")
            else:
                out.append((head + ")").encode())
        return "OK", out

    def _store(self, uidset, op, flags):
        for uid in (int(u) for u in uidset.split(",")):
            mail = self.sel["mails"].get(uid)
            if mail is not None:
                (mail.flags.add if op.startswith("+") else mail.flags.discard)("\\Seen")
        return "OK", [None]

    def _move(self, uidset, target):
        dest = self.s.box(_unquote(target))
        src_list, dst_list = [], []
        for uid in (int(u) for u in uidset.split(",")):
            mail = self.sel["mails"].pop(uid, None)
            if mail is None:
                continue
            new = dest["next"]
            dest["mails"][new] = mail
            dest["next"] += 1
            src_list.append(str(uid))
            dst_list.append(str(new))
        code = f"{dest['uidvalidity']} {','.join(src_list)} {','.join(dst_list)}".encode()
        self.pending["COPYUID"] = self.s.copyuid_override if self.s.copyuid_override is not None else [code]
        return "OK", [None]


READ_COMMANDS = ("LOGIN", "LIST", "STATUS", "EXAMINE", "UID SEARCH", "UID FETCH", "LOGOUT")
WRITE_COMMANDS = ("LOGIN", "LIST", "CAPABILITY", "SELECT", "UID FETCH", "UID STORE", "UID MOVE", "LOGOUT")


def assert_read_only(server: FakeServer) -> None:
    for entry in server.log:
        assert entry.startswith(READ_COMMANDS), entry
        if entry.startswith("UID FETCH"):
            spec = entry.split(" ", 3)[3]
            check_fetch_items(spec)
            assert "BODY[" not in spec.upper().replace("BODY.PEEK[", "")
            assert not re.search(r"\bRFC822\b(?!\.SIZE)", spec.upper())
    assert server.log[-1] == "LOGOUT"


def assert_write_whitelist(server: FakeServer) -> None:
    for entry in server.log:
        assert entry.startswith(WRITE_COMMANDS), entry
        if entry.startswith("UID STORE"):
            assert re.fullmatch(r"UID STORE [1-9][0-9,]* [+-]FLAGS\.SILENT \(\\Seen\)", entry), entry
        if entry.startswith("UID FETCH"):
            check_fetch_items(entry.split(" ", 3)[3])
    assert not any(e.startswith(("CLOSE", "EXPUNGE", "UID COPY", "UID EXPUNGE", "EXAMINE")) for e in server.log)
    assert server.log[-1] == "LOGOUT"


class Env:
    def __init__(self, tmp_path, server=None, *, ledger=None, creds=True, **settings):
        self.server = server or FakeServer()
        self.http = Recorder()
        self.factory = DoorayImapFactory(USER, PW, connect=self.server.connect)
        extra = {"imap_username": USER, "imap_password": PW} if creds else {}
        self.ctx = make_ctx(self.http, tmp_path, imap=self.factory, ledger=ledger, **extra, **settings)

    def call(self, name, args=None):
        result = call_tool(self.ctx, name, args or {})
        assert not self.http.requests, "the mail tools never call the Dooray REST API"
        return result

    def ok(self, name, args=None):
        result = self.call(name, args)
        assert not result.is_error, texts(result)
        out = texts(result)
        return json.loads(out[0]), out[1:]

    def err(self, name, args=None) -> str:
        result = self.call(name, args)
        assert result.is_error
        return texts(result)[0]


def mail_id_for(dt: datetime, seq: int = 5) -> str:
    ms = int(dt.timestamp() * 1000)
    return str(((ms - MAIL_ID_EPOCH_MS) << 23) | seq)


def inbox_with(server: FakeServer, n: int = 3) -> FakeServer:
    for uid in range(1, n + 1):
        server.add("INBOX", uid, Mail(make_raw(subject=f"Subject {uid}", sender=f"User{uid} <u{uid}@example.com>"),
                                      flags={"\\Seen"} if uid == 1 else set()))
    return server


# ---------------------------------------------------------------------------
# credentials (B26-2)


@pytest.mark.parametrize(
    ("name", "args", "verb"),
    [
        ("mail_folder_list", {}, "reads"),
        ("mail_list", {"mailbox": 'bad"name'}, "reads"),
        ("mail_get", {"mail_id": "not a ref"}, "reads"),
        ("mail_mark", {"uids": [1], "read": True}, "changes"),
        ("mail_move", {"uids": [1], "target_mailbox": "archive"}, "changes"),
    ],
)
def test_missing_credentials_refuse_before_any_connection(tmp_path, name, args, verb):
    env = Env(tmp_path, creds=False)
    text = env.err(name, args)
    assert text.startswith(f"{name} {verb} Dooray mail over IMAP, but this server has no mail login.")
    assert "DOORAY_IMAP_USERNAME" in text and "DOORAY_IMAP_PASSWORD" in text
    assert env.server.connections == 0


def test_blank_username_counts_as_missing(tmp_path):
    env = Env(tmp_path, creds=False, imap_username="   ", imap_password=PW)
    assert "no mail login" in env.err("mail_folder_list")
    assert env.server.connections == 0


# ---------------------------------------------------------------------------
# mail_folder_list


def test_folder_list_reports_counts_roles_and_decoded_names(tmp_path):
    server = FakeServer()
    korean = "받은편지 보관"
    server.add_box("trash", ("\\HasNoChildren", "\\Trash"), 3)
    server.add_box(encode_mailbox(korean))
    server.add_box("parent", ("\\Noselect", "\\HasChildren"))
    inbox_with(server)
    env = Env(tmp_path, server)
    data, notices = env.ok("mail_folder_list")
    assert data["count"] == 3
    assert data["folders"] == [
        {"mailbox": "INBOX", "total": 3, "unread": 2, "special_use": None},
        {"mailbox": "trash", "total": 0, "unread": 0, "special_use": "\\Trash"},
        {"mailbox": korean, "total": 0, "unread": 0, "special_use": None},
    ]
    assert notices == []
    assert server.commands() == ["LOGIN", "LIST", "STATUS", "STATUS", "STATUS", "LOGOUT"]
    assert server.log[2] == 'STATUS "INBOX" (MESSAGES UNSEEN)'
    assert_read_only(server)


def test_folder_list_unread_only(tmp_path):
    server = inbox_with(FakeServer()).add_box("archive")
    data, _ = Env(tmp_path, server).ok("mail_folder_list", {"unread_only": True})
    assert [f["mailbox"] for f in data["folders"]] == ["INBOX"]
    assert data["count"] == 1


def test_folder_list_refuses_an_unreadable_list_entry(tmp_path):
    server = FakeServer()
    server.list_extra = [(b'(\\HasNoChildren) "/" {5}', b"weird")]
    text = Env(tmp_path, server).err("mail_folder_list")
    assert text.startswith("IMAP LIST returned a mailbox entry this server cannot read, so no folder list was built.")
    assert not any(e.startswith("STATUS") for e in server.log)
    assert server.log[-1] == "LOGOUT"


# ---------------------------------------------------------------------------
# mail_list


def test_mail_list_newest_first_with_paging_and_read_only_commands(tmp_path):
    server = inbox_with(FakeServer(), 5)
    env = Env(tmp_path, server)
    data, notices = env.ok("mail_list", {"page": 1, "size": 2})
    assert (data["mailbox"], data["total"], data["page"], data["size"]) == ("INBOX", 5, 1, 2)
    assert [m["uid"] for m in data["mails"]] == [3, 2]
    row = data["mails"][0]
    assert row == {
        "uid": 3,
        "date": "Thu, 15 Jan 2026 12:00:00 +0900",
        "internal_date": "2026-01-15T03:00:00+00:00",
        "from": "User3 <u3@example.com>",
        "from_address": "u3@example.com",
        "subject": "Subject 3",
        "seen": False,
    }
    assert notices == []
    assert server.log[1] == 'EXAMINE "INBOX"'
    assert server.log[2] == "UID SEARCH ALL"
    assert server.log[3] == "UID FETCH 3,2 (UID FLAGS INTERNALDATE BODY.PEEK[HEADER.FIELDS (SUBJECT FROM DATE)])"
    assert_read_only(server)
    # the read never changed any flag
    assert {u: m.flags for u, m in server.boxes["INBOX"]["mails"].items()}[1] == {"\\Seen"}
    assert all(not m.flags for u, m in server.boxes["INBOX"]["mails"].items() if u != 1)


def test_mail_list_page_out_of_range_is_empty(tmp_path):
    data, _ = Env(tmp_path, inbox_with(FakeServer())).ok("mail_list", {"page": 5})
    assert data["mails"] == [] and data["total"] == 3


def test_mail_list_filters_intersect_and_use_utf8_literals(tmp_path):
    server = FakeServer()
    server.add("INBOX", 1, Mail(make_raw(subject="주간 보고", sender="Alice <alice@example.com>")))
    server.add("INBOX", 2, Mail(make_raw(subject="주간 보고", sender="Bob <bob@example.com>")))
    server.add("INBOX", 3, Mail(make_raw(subject="Other", sender="Alice <alice@example.com>")))
    data, _ = Env(tmp_path, server).ok("mail_list", {"subject": "주간", "sender": "alice", "unread_only": True})
    assert [m["uid"] for m in data["mails"]] == [1]
    assert data["mails"][0]["subject"] == "주간 보고"
    searches = [e for e in server.log if e.startswith("UID SEARCH")]
    assert searches == ["UID SEARCH CHARSET UTF-8 UNSEEN SUBJECT", "UID SEARCH CHARSET UTF-8 UNSEEN FROM"]


def test_mail_list_page_and_size_bounds(tmp_path):
    env = Env(tmp_path)
    assert env.err("mail_list", {"size": 101}) == (
        "mail_list needs page >= 0 and 1 <= size <= 100; got page=0, size=101.")
    assert "page=-1" in env.err("mail_list", {"page": -1})
    assert env.server.connections == 0


def test_mail_list_refuses_a_page_with_a_missing_header(tmp_path):
    server = inbox_with(FakeServer())
    server.drop_literal = {2}
    text = Env(tmp_path, server).err("mail_list")
    assert text == "IMAP returned no data for UID(s) 2 in mailbox 'INBOX'; no list was built. Retry the call."


def test_mail_list_unknown_mailbox(tmp_path):
    server = FakeServer()
    text = Env(tmp_path, server).err("mail_list", {"mailbox": "nothere"})
    assert text.startswith("Cannot open mailbox 'nothere' read-only: Mailbox does not exist.")
    assert server.log[-1] == "LOGOUT"


def test_korean_mailbox_raw_and_encoded_forms_are_the_same_mailbox(tmp_path):
    server = FakeServer()
    name = "보관함"
    wire = encode_mailbox(name)
    server.add_box(wire)
    server.add(wire, 4, Mail(make_raw()))
    env = Env(tmp_path, server)
    first, _ = env.ok("mail_list", {"mailbox": name})
    second, _ = env.ok("mail_list", {"mailbox": wire})
    assert first == second and first["mailbox"] == name
    assert f'EXAMINE "{wire}"' in server.log
    # a read under the raw name authorises a write under the encoded one
    data, _ = env.ok("mail_mark", {"mailbox": wire, "uids": [4], "read": True})
    assert data["mailbox"] == name


@pytest.mark.parametrize("bad", ['in"box', "a\\b", "tab\there", "", "&AAo-"])
def test_mailbox_names_that_escape_quoting_are_refused(tmp_path, bad):
    env = Env(tmp_path)
    assert env.err("mail_list", {"mailbox": bad}).startswith("mailbox must be a non-empty name without quotes")
    assert env.server.connections == 0


def test_non_canonical_modified_utf7_is_refused_with_its_canonical_form(tmp_path):
    env = Env(tmp_path)
    text = env.err("mail_list", {"mailbox": "&AGE-"})
    assert text == ("mailbox '&AGE-' is not canonical modified UTF-7 (it decodes to 'a'); pass 'a' or its canonical "
                    "form 'a'.")


# ---------------------------------------------------------------------------
# modified UTF-7 and parsing helpers


def test_modified_utf7_round_trip_and_ampersand_rules():
    assert encode_mailbox("R&D") == "R&-D"
    assert encode_mailbox("a&-b") == "a&-b"
    assert decode_mailbox("a&-b") == "a&b"
    for name in ("받은편지", "Mix 한글 & text", "emoji 😀"):
        wire = encode_mailbox(name)
        assert wire.isascii() and decode_mailbox(wire) == name
        assert encode_mailbox(wire) == wire  # never double-encoded
    assert noncanonical_decoding("&AGE-") == "a"
    assert noncanonical_decoding("R&D") is None


def test_fetch_grouping_ignores_items_imitated_inside_quoted_strings():
    data = [
        (b'1 (BODYSTRUCTURE ("APPLICATION" "PDF" ("NAME" "x UID 99 FLAGS (\\\\Seen)") NIL NIL "BASE64" 4 NIL) '
         b"UID 5 FLAGS () BODY[]<0> {3}", b"abc"),
        b")",
    ]
    grouped = parse_fetch(data)
    assert list(grouped) == [5]
    assert grouped[5][1] == b"abc"


def test_copyuid_parsing_expands_ranges_and_drops_bad_items():
    assert parse_copyuid([b"9 2,4:5 10:12"]) == {2: 10, 4: 11, 5: 12}
    assert parse_copyuid([b"9 3:1 7:9"]) == {3: 7, 2: 8, 1: 9}
    assert parse_copyuid([b"9 1,2 7", b"x 1 2", None, b"9 1:5000 1:5000"]) == {}


def test_html_to_text():
    markup = "<html><head><title>t</title><style>p{}</style></head><body><p>Hello&nbsp;<b>you</b></p>" \
             "<div>line <a href='https://example.com'>link</a></div><script>x()</script><br><br><br>end</body></html>"
    assert html_to_text(markup) == "Hello\xa0you\n\nline link\n\nend"


# ---------------------------------------------------------------------------
# wrapper whitelists (B26-3, B26-4)


def _read_conn(server):
    return DoorayImapFactory(USER, PW, connect=server.connect).open_read()


def _write_conn(server):
    return DoorayImapFactory(USER, PW, connect=server.connect).open_write()


@pytest.mark.parametrize("spec", ["(UID BODY[])", "(BODY[HEADER])", "(RFC822)", "(RFC822.TEXT)", "(UID X-GM-MSGID)",
                                  "()", "(BINARY[1])"])
def test_read_wrapper_refuses_fetch_items_that_set_seen(spec):
    server = inbox_with(FakeServer())
    with _read_conn(server) as conn:
        conn.examine("INBOX")
        with pytest.raises(MailError):
            conn.fetch([1], spec)
    assert not any(e.startswith("UID FETCH") for e in server.log)


def test_read_wrapper_has_no_write_paths():
    server = FakeServer()
    with _read_conn(server) as conn:
        assert isinstance(conn, ReadConn)
        for missing in ("select_rw", "store_seen", "move", "allow", "expunge", "close", "copy", "append"):
            assert not hasattr(conn, missing)
        for command in ("STORE", "MOVE", "COPY", "EXPUNGE"):
            with pytest.raises(MailError, match="mail read sends only"):
                conn.uid(command, "1", "x")
        with pytest.raises(MailError):
            conn.search(['"injected"'])
    assert server.commands() == ["LOGIN", "LOGOUT"]


def test_write_wrapper_refusals():
    server = inbox_with(FakeServer())
    with _write_conn(server) as conn:
        assert isinstance(conn, WriteConn)
        conn.allow([1, 2])
        conn.select_rw("INBOX", 7)
        cases = [
            ("STORE", "1", "+FLAGS", "(\\Deleted)"),
            ("STORE", "1", "+FLAGS.SILENT", "(\\Deleted)"),
            ("STORE", "1", "FLAGS.SILENT", "(\\Seen)"),
            ("STORE", "1:5", "+FLAGS.SILENT", "(\\Seen)"),
            ("STORE", "*", "+FLAGS.SILENT", "(\\Seen)"),
            ("STORE", "3", "+FLAGS.SILENT", "(\\Seen)"),
            ("MOVE", "1", '"Trash"'),
            ("MOVE", "1", '"SPAM"'),
            ("MOVE", "9", '"archive"'),
            ("FETCH", "1", "(RFC822)"),
            ("COPY", "1", '"archive"'),
            ("EXPUNGE", "1"),
            ("SEARCH", "ALL"),
        ]
        for case in cases:
            with pytest.raises(MailError):
                conn.uid(*case)
        with pytest.raises(MailError, match="this call did not ask for"):
            conn.store_seen([3], True)
        for missing in ("expunge", "close", "copy", "append", "delete", "create", "examine"):
            assert not hasattr(conn, missing)
    assert not any(e.startswith(("UID STORE", "UID MOVE", "UID COPY", "UID EXPUNGE", "UID SEARCH", "UID FETCH"))
                   for e in server.log)
    assert all(not m.flags or m.flags == {"\\Seen"} for m in server.boxes["INBOX"]["mails"].values())


# ---------------------------------------------------------------------------
# connection factory


def test_default_connection_verifies_tls_and_scrubs_the_password(monkeypatch):
    seen = {}

    class StubSSL:
        def __init__(self, host, port, *, ssl_context=None, timeout=None):
            seen.update(host=host, port=port, ctx=ssl_context, timeout=timeout)

        def login(self, user, password):
            raise imaplib.IMAP4.error(f"[AUTHENTICATIONFAILED] bad login {password}")

        def logout(self):
            seen["logout"] = True

    monkeypatch.setattr(imap_mod.imaplib, "IMAP4_SSL", StubSSL)
    with pytest.raises(MailError) as caught:
        DoorayImapFactory(USER, PW).open_read()
    assert (seen["host"], seen["port"], seen["timeout"]) == ("imap.dooray.com", 993, 30)
    assert isinstance(seen["ctx"], ssl.SSLContext)
    assert seen["ctx"].verify_mode == ssl.CERT_REQUIRED and seen["ctx"].check_hostname
    message = str(caught.value)
    assert message.startswith(f"IMAP login failed for {USER}:") and PW not in message
    assert seen["logout"]


def test_connect_failure_message(monkeypatch):
    def boom(*a, **k):
        raise OSError("network unreachable")

    monkeypatch.setattr(imap_mod.imaplib, "IMAP4_SSL", boom)
    with pytest.raises(MailError, match=r"^Cannot connect to imap\.dooray\.com:993: network unreachable$"):
        DoorayImapFactory(USER, PW).open_write()


def test_production_factory_is_built_from_settings(tmp_path, monkeypatch):
    server = inbox_with(FakeServer())
    monkeypatch.setattr(imap_mod.imaplib, "IMAP4_SSL", lambda *a, **k: server.connect())
    ctx = make_ctx(Recorder(), tmp_path, imap_username=USER, imap_password=PW)
    result = call_tool(ctx, "mail_folder_list", {})
    assert not result.is_error, texts(result)
    assert server.connections == 1


def test_imap_host_comes_from_settings(tmp_path, monkeypatch):
    seen = {}

    def connect(host, port, **kw):
        seen.update(host=host, port=port)
        raise OSError("refused")

    monkeypatch.setattr(imap_mod.imaplib, "IMAP4_SSL", connect)
    ctx = make_ctx(Recorder(), tmp_path, imap_username=USER, imap_password=PW, imap_host="imap.gov-dooray.com")
    result = call_tool(ctx, "mail_folder_list", {})
    assert result.is_error and "Cannot connect to imap.gov-dooray.com:993" in texts(result)[0]
    assert seen == {"host": "imap.gov-dooray.com", "port": 993}


def test_login_failure_surfaces_as_tool_error(tmp_path):
    server = FakeServer()
    server.login_error = "[AUTHENTICATIONFAILED] Authentication failed."
    text = Env(tmp_path, server).err("mail_folder_list")
    assert text.startswith(f"IMAP login failed for {USER}: [AUTHENTICATIONFAILED]")
    assert issubclass(MailError, ToolError)


# ---------------------------------------------------------------------------
# mail_get


def test_mail_get_by_uid_reads_plain_body_and_attachment_list(tmp_path):
    server = FakeServer()
    raw = make_raw(body="Plain text body\n", html="<p>html</p>", attach=[("report.pdf", b"%PDF-1.4 data")],
                   cc="Dan <dan@example.com>")
    server.add("INBOX", 7, Mail(raw, flags=set()))
    env = Env(tmp_path, server)
    data, notices = env.ok("mail_get", {"mail_id": "7"})
    assert data == {
        "uid": 7,
        "mailbox": "INBOX",
        "message_id": "<m1@example.com>",
        "date": "Thu, 15 Jan 2026 12:00:00 +0900",
        "internal_date": "2026-01-15T03:00:00+00:00",
        "from": "Alice <alice@example.com>",
        "to": ["Bob <bob@example.com>", "carol@example.com"],
        "cc": ["Dan <dan@example.com>"],
        "subject": "Hello",
        "seen": False,
        "body": "Plain text body\r\n",  # the text/plain body is returned unprocessed (wire CRLF kept)
        "body_format": "text/plain",
        "attachments": [{"filename": "report.pdf", "content_type": "application/pdf", "size": 13}],
        "attachment_size_basis": "decoded",
        "resolved_by": "uid",
    }
    assert len(notices) == 1 and notices[0].startswith("[dooray-mcp] UID 7 was read from INBOX because mailbox")
    assert server.log[-2] == ("UID FETCH 7 (UID FLAGS INTERNALDATE RFC822.SIZE BODYSTRUCTURE "
                              "BODY.PEEK[]<0.1048576>)")
    assert_read_only(server)
    assert server.boxes["INBOX"]["mails"][7].flags == set()


def test_mail_get_explicit_mailbox_has_no_inbox_notice_and_converts_html(tmp_path):
    server = FakeServer().add_box("sent")
    server.add("sent", 2, Mail(make_raw(body=None, html="<div>Only <b>html</b></div><p>second</p>")))
    data, notices = Env(tmp_path, server).ok("mail_get", {"mail_id": "2", "mailbox": "sent"})
    assert data["body"] == "Only html\n\nsecond" and data["body_format"] == "text/html"
    assert data["mailbox"] == "sent" and notices == []


def test_mail_get_missing_uid(tmp_path):
    text = Env(tmp_path).err("mail_get", {"mail_id": "42", "mailbox": "INBOX"})
    assert text == "No mail with UID 42 in mailbox 'INBOX'. List UIDs with mail_list."


@pytest.mark.parametrize("offset", [0, 1, 2])
def test_mail_id_matches_by_arrival_time_within_two_seconds(tmp_path, offset):
    arrival = datetime(2026, 1, 15, 3, 0, 0, 300000, tzinfo=UTC)
    server = FakeServer()
    server.add("INBOX", 11, Mail(make_raw(subject="Target"), arrived=arrival.replace(microsecond=0)
                                 + timedelta(seconds=offset)))
    server.add("INBOX", 12, Mail(make_raw(subject="Far"), arrived=arrival + timedelta(hours=3)))
    data, notices = Env(tmp_path, server).ok("mail_get", {"mail_id": mail_id_for(arrival)})
    assert data["uid"] == 11 and data["resolved_by"] == "mail_id_time_match"
    assert notices == ["[dooray-mcp] UID 11 was matched by arrival time (from 1 second before to 2 seconds after the "
                       "time in the mail id), not by identity: another mail arriving in that span would look the "
                       "same. Confirm subject and sender."]
    assert any(re.fullmatch(r"UID SEARCH SINCE 14-Jan-2026 BEFORE 17-Jan-2026", e) for e in server.log)
    assert_read_only(server)


@pytest.mark.parametrize("offset", [3, -1])
def test_mail_id_outside_the_window_does_not_match(tmp_path, offset):
    arrival = datetime(2026, 1, 15, 3, 0, 0, tzinfo=UTC)
    server = FakeServer()
    server.add("INBOX", 11, Mail(make_raw(), arrived=arrival + timedelta(seconds=offset)))
    mail_id = mail_id_for(arrival)
    text = Env(tmp_path, server).err("mail_get", {"mail_id": mail_id})
    assert text.startswith(f"No mail in mailbox 'INBOX' matches mail id {mail_id} (arrival 2026-01-15T03:00:00")
    # header FETCH is only sent for mails inside the arrival window
    assert not any("HEADER.FIELDS" in e for e in server.log)


def test_mail_id_ambiguous_by_time_lists_candidates(tmp_path):
    arrival = datetime(2026, 1, 15, 3, 0, 0, tzinfo=UTC)
    server = FakeServer()
    server.add("INBOX", 21, Mail(make_raw(subject="One\tfake  line"), arrived=arrival))
    server.add("INBOX", 22, Mail(make_raw(subject="Two"), arrived=arrival + timedelta(seconds=1)))
    text = Env(tmp_path, server).err("mail_get", {"mail_id": mail_id_for(arrival)})
    assert "matches 2 mails in mailbox 'INBOX' by arrival time; none was chosen." in text
    lines = text.split("\n")
    assert len(lines) == 3
    assert lines[1].startswith("  uid=21 | arrived 2026-01-15T03:00:00+00:00 | from Alice <alice@example.com> |")
    assert lines[2].endswith("subject Two")


def test_header_match_wins_over_time_matches(tmp_path):
    arrival = datetime(2026, 1, 15, 3, 0, 0, tzinfo=UTC)
    mail_id = mail_id_for(arrival)
    server = FakeServer()
    server.add("INBOX", 31, Mail(make_raw(subject="Received"), arrived=arrival))
    server.add("INBOX", 32, Mail(make_raw(subject="Sent by me", extra={"X-Dooray-Mail-Id": mail_id}),
                                 arrived=arrival + timedelta(seconds=1)))
    data, notices = Env(tmp_path, server).ok("mail_get", {"mail_id": mail_id})
    assert data["uid"] == 32 and data["resolved_by"] == "mail_id_header_match" and notices == []


def test_too_many_candidates_are_refused(tmp_path):
    arrival = datetime(2026, 1, 15, 3, 0, 0, tzinfo=UTC)
    server = FakeServer()
    server.search_override = list(range(1, 2002))
    mail_id = mail_id_for(arrival)
    text = Env(tmp_path, server).err("mail_get", {"mail_id": mail_id})
    assert text.startswith(f"Mail id {mail_id}: mailbox 'INBOX' holds 2001 candidate mails around 2026-01-15, over the "
                           "limit 2000")
    assert not any(e.startswith("UID FETCH") for e in server.log)


def test_future_mail_id_is_refused_before_connecting(tmp_path):
    env = Env(tmp_path)
    text = env.err("mail_get", {"mail_id": "9000000000000000001"})
    assert text.startswith("9000000000000000001 is not a Dooray mail id: it decodes to arrival 2043-")
    assert env.server.connections == 0


@pytest.mark.parametrize(
    ("ref", "start"),
    [
        ("https://example.dooray.com/mail/systems/custom/9000000000000000001", "Unsupported mail folder 'custom'"),
        ("https://example.dooray.com/mail/systems/inbox/12345", "https://example.dooray.com/mail/systems/inbox/12345: "
                                                                "the URL path shape matches"),
        ("https://example.dooray.com/mail/folders/9000000000000000002/", "https://example.dooray.com/mail/folders/"
                                                                         "9000000000000000002/ is a folder list URL"),
        ("https://example.dooray.com/mail/systems/inbox?page=2", "https://example.dooray.com/mail/systems/inbox?page=2 "
                                                                 "is a mailbox list URL"),
        ("https://example.dooray.com/mail/settings", "Unrecognized Dooray mail URL"),
        ("https://mail.example.com/mail/mails/9000000000000000001", "https://mail.example.com/mail/mails/"
                                                                    "9000000000000000001 is not a Dooray mail URL"),
        ("123456789012", "mail_id must be a Dooray mail URL, a mail id, or an IMAP UID"),
        ("0", "mail_id must be"),
        ("4294967296", "mail_id must be"),
        ("12a", "mail_id must be"),
    ],
)
def test_mail_ref_shapes_are_refused_before_connecting(tmp_path, ref, start):
    env = Env(tmp_path)
    assert env.err("mail_get", {"mail_id": ref}).startswith(start)
    assert env.server.connections == 0


def test_system_folder_url_reads_that_folder_and_conflicts_with_another_mailbox(tmp_path):
    arrival = datetime(2026, 1, 15, 3, 0, 0, tzinfo=UTC)
    server = FakeServer().add_box("sent")
    server.add("sent", 3, Mail(make_raw(subject="From sent"), arrived=arrival))
    env = Env(tmp_path, server)
    url = f"HTTPS://Example.Dooray.com/mail/systems/SENT/{mail_id_for(arrival)}?x=1"
    data, _ = env.ok("mail_get", {"mail_id": url})
    assert data["mailbox"] == "sent" and data["uid"] == 3
    text = env.err("mail_get", {"mail_id": url, "mailbox": "archive"})
    assert text == ("The URL points at mailbox 'sent' but mailbox='archive' was also passed; drop mailbox or make them "
                    "agree.")


def test_user_folder_url_searches_every_mailbox(tmp_path):
    arrival = datetime(2026, 1, 15, 3, 0, 0, tzinfo=UTC)
    server = FakeServer().add_box("archive").add_box("projects", uidvalidity=9)
    server.add("projects", 8, Mail(make_raw(subject="In projects"), arrived=arrival))
    env = Env(tmp_path, server)
    data, _ = env.ok("mail_get", {"mail_id": f"https://example.dooray.com/mail/folders/12/{mail_id_for(arrival)}"})
    assert data["mailbox"] == "projects" and data["subject"] == "In projects"
    examined = [e for e in server.log if e.startswith("EXAMINE")]
    assert examined == ['EXAMINE "INBOX"', 'EXAMINE "archive"', 'EXAMINE "projects"', 'EXAMINE "projects"']
    assert_read_only(server)
    # the read is recorded under the mailbox where the mail was found
    moved, _ = env.ok("mail_mark", {"mailbox": "projects", "uids": [8], "read": True})
    assert moved["mails"][0]["seen_after"] is True


def test_large_mail_reads_only_the_body_part(tmp_path):
    server = FakeServer()
    raw = make_raw(body="Plain part\n", attach=[("report.pdf", b"x")])
    structure = (
        '((("TEXT" "PLAIN" ("CHARSET" "utf-8") NIL NIL "7BIT" 11 1 NIL NIL NIL)'
        '("TEXT" "HTML" ("CHARSET" "utf-8") NIL NIL "7BIT" 30 1 NIL NIL NIL) "ALTERNATIVE" ("BOUNDARY" "b2") NIL NIL)'
        '("APPLICATION" "PDF" ("NAME" "a.pdf") NIL NIL "BASE64" 2800000 NIL '
        '("ATTACHMENT" ("FILENAME" "x UID 99 BODY[]<0> {5}.pdf")) NIL) "MIXED" ("BOUNDARY" "b1") NIL NIL)'
    )
    server.add("INBOX", 5, Mail(raw, bodystructure=structure, sections={"1.1": b"Plain part\r\n"},
                                size_override=5_000_000))
    data, _ = Env(tmp_path, server).ok("mail_get", {"mail_id": "5", "mailbox": "INBOX"})
    assert data["body"] == "Plain part\r\n"
    assert data["body_format"] == "text/plain"
    assert data["attachments"] == [{"filename": "x UID 99 BODY[]<0> {5}.pdf", "content_type": "application/pdf",
                                    "size": 2800000}]
    assert data["attachment_size_basis"] == "transfer_encoded"
    assert data["subject"] == "Hello" and data["uid"] == 5
    fetches = [e for e in server.log if e.startswith("UID FETCH")]
    assert fetches[1] == "UID FETCH 5 (UID BODY.PEEK[1.1])"
    assert len(fetches) == 2
    assert_read_only(server)


def test_unparsable_bodystructure_stops_without_fetching_the_whole_mail(tmp_path):
    server = FakeServer()
    server.add("INBOX", 5, Mail(make_raw(), bodystructure='(TEXT "PLAIN" NIL NIL NIL "7BIT" 5 1)',
                                size_override=5_000_000))
    text = Env(tmp_path, server).err("mail_get", {"mail_id": "5", "mailbox": "INBOX"})
    assert text.startswith("IMAP returned a BODYSTRUCTURE for UID 5 in mailbox 'INBOX' that this server cannot parse "
                           "(ValueError); no body was read")
    assert len([e for e in server.log if e.startswith("UID FETCH")]) == 1


def test_mismatched_partial_marker_is_refused(tmp_path):
    server = FakeServer()
    mail = server.add("INBOX", 5, Mail(make_raw()))
    server.drop_literal = set()
    # a server answer whose literal is shorter than its BODY[]<0> marker claims
    original = FakeImap._fetch

    def short(self, uidset, spec):
        typ, out = original(self, uidset, spec)
        meta, literal = out[0]
        return typ, [(meta, literal[:-3]), b")"]

    try:
        FakeImap._fetch = short
        text = Env(tmp_path, server).err("mail_get", {"mail_id": "5", "mailbox": "INBOX"})
    finally:
        FakeImap._fetch = original
    assert text.startswith("IMAP returned an answer for UID 5 in mailbox 'INBOX' that this server cannot read")
    assert mail.flags == set()


def test_long_body_is_written_to_scratch_and_recorded_after_export(tmp_path):
    server = FakeServer().add_box("a/x")
    server.add("a/x", 9, Mail(make_raw(body="line of body text\n" * 20)))
    body = "line of body text\r\n" * 20
    env = Env(tmp_path, server, inline_max_chars=100)
    result = env.call("mail_get", {"mail_id": "9", "mailbox": "a/x"})
    assert not result.is_error
    out = texts(result)
    spilled = re.search(r"saved to: (.+?\.json)\. Bytes", out[0]).group(1)
    data = json.loads(open(spilled, encoding="utf-8").read())
    path = re.search(r"Body written to (.+?) \(", data["body"]).group(1)
    assert "mail-a_2Fx-9-body." in path and path.endswith(".txt")
    assert open(path, encoding="utf-8", newline="").read() == body
    assert (__import__("os").stat(path).st_mode & 0o777) == 0o600
    assert f"({len(body.encode())} bytes, not empty)" in data["body"]
    assert out[1] == f"[dooray-mcp] Mail body written to: {path}\nBytes: {len(body.encode())}"
    # the read was recorded (after the export), so a write on that UID is allowed
    assert not env.call("mail_mark", {"mailbox": "a/x", "uids": [9], "read": False}).is_error


# ---------------------------------------------------------------------------
# mail_mark


def test_mail_mark_after_list_sets_seen_with_the_write_whitelist(tmp_path):
    server = inbox_with(FakeServer())
    env = Env(tmp_path, server)
    env.ok("mail_list")
    server.log.clear()
    data, notices = env.ok("mail_mark", {"uids": [3, 2, 3], "read": True})
    assert data == {
        "mailbox": "INBOX",
        "read": True,
        "mails": [
            {"uid": 3, "subject": "Subject 3", "seen_before": False, "seen_after": True},
            {"uid": 2, "subject": "Subject 2", "seen_before": False, "seen_after": True},
        ],
        "not_found": [],
        "vanished": [],
    }
    assert notices == []
    assert server.log == [
        "LOGIN",
        'SELECT "INBOX"',
        "UID FETCH 3,2 (UID FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT)])",
        "UID STORE 3,2 +FLAGS.SILENT (\\Seen)",
        "UID FETCH 3,2 (UID FLAGS BODY.PEEK[HEADER.FIELDS (SUBJECT)])",
        "LOGOUT",
    ]
    assert_write_whitelist(server)
    # the read mark survives a successful mark: unread again
    data, _ = env.ok("mail_mark", {"uids": [3], "read": False})
    assert data["mails"][0]["seen_after"] is False
    assert "UID STORE 3 -FLAGS.SILENT (\\Seen)" in server.log


def test_mail_mark_without_a_read_is_refused_without_connecting(tmp_path):
    env = Env(tmp_path, inbox_with(FakeServer()))
    text = env.err("mail_mark", {"mailbox": "INBOX", "uids": [101], "read": True})
    assert text.startswith("mail_mark changes mail only by UIDs this server has listed: UID(s) 101 in mailbox 'INBOX'")
    assert "Call mail_list(mailbox='INBOX') first" in text
    assert env.server.connections == 0


def test_partial_read_coverage_refuses_the_whole_call(tmp_path):
    env = Env(tmp_path, inbox_with(FakeServer()))
    env.ok("mail_list", {"size": 1})  # returns UID 3 only
    env.server.log.clear()
    assert "UID(s) 2 in mailbox" in env.err("mail_mark", {"uids": [3, 2], "read": True})
    assert env.server.log == []


def test_uids_read_in_another_mailbox_do_not_count(tmp_path):
    server = inbox_with(FakeServer()).add_box("archive")
    server.add("archive", 3, Mail(make_raw()))
    env = Env(tmp_path, server)
    env.ok("mail_list", {"mailbox": "archive"})
    connections = server.connections
    assert "in mailbox 'INBOX'" in env.err("mail_mark", {"uids": [3], "read": True})
    assert server.connections == connections


def test_read_mark_expires_after_thirty_minutes(tmp_path):
    now = [1000.0]
    env = Env(tmp_path, inbox_with(FakeServer()), ledger=Ledger(clock=lambda: now[0]))
    env.ok("mail_list")
    now[0] += 1799
    env.ok("mail_mark", {"uids": [3], "read": True})
    now[0] += 2
    connections = env.server.connections
    assert "or that read expired" in env.err("mail_mark", {"uids": [3], "read": True})
    assert env.server.connections == connections


def test_uidvalidity_change_refuses_and_clears_the_record(tmp_path):
    server = inbox_with(FakeServer())
    env = Env(tmp_path, server)
    env.ok("mail_list")
    server.uidvalidity_on_select = 8
    server.log.clear()
    text = env.err("mail_mark", {"uids": [3], "read": True})
    assert text.startswith("Mailbox 'INBOX' was renumbered since it was read (UIDVALIDITY 7 -> 8)")
    assert "Call mail_list(mailbox='INBOX') again" in text
    assert not any(e.startswith(("UID STORE", "UID FETCH")) for e in server.log)
    assert server.log[-1] == "LOGOUT"
    connections = server.connections
    assert "were not returned by a mail_list" in env.err("mail_mark", {"uids": [3], "read": True})
    assert server.connections == connections


def test_missing_uidvalidity_refuses(tmp_path):
    server = inbox_with(FakeServer())
    env = Env(tmp_path, server)
    env.ok("mail_list")
    original = FakeImap.select

    def no_uidvalidity(self, mailbox, readonly=False):
        result = original(self, mailbox, readonly)
        if not readonly:
            self.pending.pop("UIDVALIDITY", None)
        return result

    try:
        FakeImap.select = no_uidvalidity
        text = env.err("mail_mark", {"uids": [3], "read": True})
    finally:
        FakeImap.select = original
    assert text.startswith("Mailbox 'INBOX' reported no UIDVALIDITY")


def test_mail_mark_reports_uids_gone_since_the_read(tmp_path):
    server = inbox_with(FakeServer())
    env = Env(tmp_path, server)
    env.ok("mail_list")
    del server.boxes["INBOX"]["mails"][2]
    data, notices = env.ok("mail_mark", {"uids": [2, 3], "read": True})
    assert [m["uid"] for m in data["mails"]] == [3] and data["not_found"] == [2]
    assert notices == ["[dooray-mcp] UID(s) 2 were not in mailbox 'INBOX' (moved or deleted since the read); they "
                       "were not changed."]
    assert "UID STORE 3 +FLAGS.SILENT (\\Seen)" in server.log


def test_mail_mark_sends_no_store_when_nothing_exists(tmp_path):
    server = inbox_with(FakeServer())
    env = Env(tmp_path, server)
    env.ok("mail_list")
    server.boxes["INBOX"]["mails"].clear()
    data, _ = env.ok("mail_mark", {"uids": [1, 2], "read": True})
    assert data["mails"] == [] and data["not_found"] == [1, 2]
    assert not any(e.startswith("UID STORE") for e in server.log)


@pytest.mark.parametrize("uids", [[], [0], [True], ["1"], [4294967296], list(range(1, 102)), None])
def test_uids_argument_shape(tmp_path, uids):
    env = Env(tmp_path)
    assert env.err("mail_mark", {"uids": uids, "read": True}).startswith("uids must be a list of 1-100 IMAP UIDs")
    assert env.server.connections == 0


def test_uids_as_json_text_are_restored(tmp_path):
    env = Env(tmp_path, inbox_with(FakeServer()))
    env.ok("mail_list")
    data, _ = env.ok("mail_mark", {"uids": "[3]", "read": True})
    assert data["mails"][0]["uid"] == 3


@pytest.mark.parametrize("read", ["true", 1, None])
def test_read_must_be_boolean(tmp_path, read):
    env = Env(tmp_path)
    assert env.err("mail_mark", {"uids": [1], "read": read}).startswith("read must be true (mark read) or false")


# ---------------------------------------------------------------------------
# mail_move


def test_mail_move_moves_with_copyuid_and_forgets_moved_uids(tmp_path):
    server = inbox_with(FakeServer()).add_box("archive", uidvalidity=11)
    env = Env(tmp_path, server)
    env.ok("mail_list")
    server.log.clear()
    data, notices = env.ok("mail_move", {"uids": [3, 2], "target_mailbox": "archive"})
    assert data == {
        "mailbox": "INBOX",
        "target_mailbox": "archive",
        "mails": [
            {"uid": 3, "target_uid": 1, "subject": "Subject 3", "seen": False},
            {"uid": 2, "target_uid": 2, "subject": "Subject 2", "seen": False},
        ],
        "not_found": [],
        "unconfirmed": [],
    }
    assert notices == []
    assert server.commands() == ["LOGIN", "LIST", "SELECT", "UID FETCH", "UID MOVE", "LOGOUT"]
    assert 'UID MOVE 3,2 "archive"' in server.log
    assert_write_whitelist(server)
    assert sorted(server.boxes["archive"]["mails"]) == [1, 2]
    connections = server.connections
    assert "were not returned by a mail_list" in env.err("mail_move", {"uids": [3], "target_mailbox": "archive"})
    assert server.connections == connections


@pytest.mark.parametrize(
    ("target", "start"),
    [
        ("trash", "mail_move does not move mail to the trash ('trash')"),
        ("Trash", "mail_move does not move mail to the trash ('Trash')"),
        ("SPAM", "mail_move does not move mail to the spam folder ('SPAM')"),
        ("draft", "mail_move does not move mail to the drafts folder ('draft')"),
        ("&AHQAcgBhAHMAaA-", "target_mailbox '&AHQAcgBhAHMAaA-' is not canonical modified UTF-7"),
    ],
)
def test_mail_move_refuses_protected_names_before_connecting(tmp_path, target, start):
    env = Env(tmp_path, inbox_with(FakeServer()))
    env.ok("mail_list")
    connections = env.server.connections
    text = env.err("mail_move", {"uids": [3], "target_mailbox": target})
    assert text.startswith(start)
    assert env.server.connections == connections


def test_mail_move_refuses_a_protected_role(tmp_path):
    server = inbox_with(FakeServer()).add_box("bin", ("\\HasNoChildren", "\\Trash"))
    env = Env(tmp_path, server)
    env.ok("mail_list")
    server.log.clear()
    assert env.err("mail_move", {"uids": [3], "target_mailbox": "bin"}).startswith(
        "mail_move does not move mail to the trash ('bin')")
    assert server.commands() == ["LOGIN", "LIST", "LOGOUT"]


def test_mail_move_same_mailbox_and_missing_target(tmp_path):
    server = inbox_with(FakeServer())
    env = Env(tmp_path, server)
    env.ok("mail_list")
    assert env.err("mail_move", {"mailbox": "inbox", "uids": [3], "target_mailbox": "INBOX"}) == (
        "target_mailbox is the same mailbox as mailbox ('INBOX'); nothing to move.")
    server.log.clear()
    assert env.err("mail_move", {"uids": [3], "target_mailbox": "nowhere"}).startswith(
        "target_mailbox 'nowhere' is not a mailbox on this account")
    assert not any(e.startswith(("SELECT", "UID")) for e in server.log)


def test_mail_move_needs_the_move_capability(tmp_path):
    server = inbox_with(FakeServer()).add_box("archive")
    server.capabilities = ("IMAP4REV1", "UIDPLUS")
    env = Env(tmp_path, server)
    env.ok("mail_list")
    server.log.clear()
    text = env.err("mail_move", {"uids": [3], "target_mailbox": "archive"})
    assert text.startswith("The IMAP server does not advertise MOVE, so mail cannot be moved")
    assert server.commands() == ["LOGIN", "CAPABILITY", "LOGOUT"]
    # a MOVE advertised only after login is accepted
    server.fresh_capabilities = ("IMAP4REV1", "MOVE")
    data, _ = env.ok("mail_move", {"uids": [3], "target_mailbox": "archive"})
    assert data["mails"][0]["uid"] == 3


def test_mail_move_reports_uids_missing_from_copyuid(tmp_path):
    server = inbox_with(FakeServer()).add_box("archive", uidvalidity=11)
    server.copyuid_override = [b"11 3 40"]
    env = Env(tmp_path, server)
    env.ok("mail_list")
    data, notices = env.ok("mail_move", {"uids": [3, 2], "target_mailbox": "archive"})
    assert data["mails"] == [{"uid": 3, "target_uid": 40, "subject": "Subject 3", "seen": False}]
    assert data["unconfirmed"] == [2]
    assert notices == ["[dooray-mcp] UID(s) 2 were in mailbox 'INBOX' before the move but the server's COPYUID answer "
                       "does not list them, so whether they moved is unknown. Check both mailboxes with mail_list."]


def test_mail_move_without_copyuid_reports_null_target_uids(tmp_path):
    server = inbox_with(FakeServer()).add_box("archive")
    server.copyuid_override = [None]
    env = Env(tmp_path, server)
    env.ok("mail_list")
    data, _ = env.ok("mail_move", {"uids": [3], "target_mailbox": "archive"})
    assert data["mails"] == [{"uid": 3, "target_uid": None, "subject": "Subject 3", "seen": False}]
    assert data["unconfirmed"] == []
