"""Live checks against a real Dooray tenant. Prints tool names and verdicts, never response values.

    uv run python scripts/live_check.py                 # read-only smoke: a few list/get calls
    uv run python scripts/live_check.py --write         # also the write checks on the test resources below
    uv run python scripts/live_check.py --write --only calendar --only wiki_tree   # just these sections

The write checks create, change and delete data, so they only use the ids in live-resources.toml (gitignored;
copy live-resources.example.toml). Use a project, wiki, drive, calendar and channel made for testing: tasks
cannot be deleted through the API, so each run leaves one closed task behind. A section whose key is missing is
skipped. The token comes from DOORAY_API_TOKEN (or the macOS keychain); the mail section needs
DOORAY_IMAP_USERNAME and DOORAY_IMAP_PASSWORD. Two independent contexts (A, B) stand for two clients, so the
freshness guards are exercised with real concurrent edits.

Exit code: 0 all passed, 1 some check failed, 2 could not run (no token, bad resources file).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import tempfile
import time
import tomllib
from pathlib import Path

import dooray_mcp.tools  # noqa: F401 - registers the tools
from dooray_mcp.app import dispatch
from dooray_mcp.auth import resolve_token
from dooray_mcp.context import Context
from dooray_mcp.files import FileGate
from dooray_mcp.http import DoorayHttp
from dooray_mcp.ledger import Ledger
from dooray_mcp.settings import Settings

ROOT = Path(__file__).resolve().parent.parent
TAG = "[dooray-mcp live-verify]"
SMOKE = [
    ("time_now", {}),
    ("member_get", {}),
    ("project_list", {"size": 1}),
    ("calendar_list", {}),
    ("wiki_list", {"size": 1}),
    ("drive_list", {}),
    ("channel_list", {}),
]

R: dict[str, str] = {}
SCRATCH = Path(tempfile.mkdtemp(prefix="dooray-live-"))
results: list[tuple[str, bool, str]] = []
created: dict[str, object] = {}
leftovers: list[str] = []


class Skip(Exception):
    pass


def need(key: str) -> str:
    value = R.get(key)
    if not value:
        raise Skip(f"{key} is not set in the resources file")
    return value


def make_ctx(token: str) -> Context:
    env = dict(os.environ)
    env["DOORAY_SCRATCH_DIR"] = str(SCRATCH)
    settings = Settings.from_env(env, token)
    return Context(settings=settings, http=DoorayHttp(settings), ledger=Ledger(), files=FileGate(settings))


async def call(ctx, name, args):
    return await dispatch(ctx, name, args)


def text(result) -> str:
    return "\n".join(c.text for c in result.content)


def data(result):
    try:
        return json.loads(result.content[0].text)
    except (ValueError, IndexError):
        return None


def shape(value, depth=0):
    if depth > 2:
        return "…"
    if isinstance(value, dict):
        return {k: shape(v, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [shape(value[0], depth + 1)] if value else []
    return type(value).__name__


def items_of(value):
    return value.get("items", []) if isinstance(value, dict) else (value or [])


def record(label, ok, detail=""):
    results.append((label, bool(ok), detail))
    print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"  — {detail}" if detail and not ok else ""))


def brief(r):
    d = data(r)
    return json.dumps(shape(d))[:300] if d is not None else text(r)[:300]


async def step(ctx, label, name, args, *, expect_error=False, needle=None):
    r = await call(ctx, name, args)
    ok = bool(r.is_error) == expect_error and (needle is None or needle in text(r))
    record(label, ok, brief(r))
    return r


def get_id(r, *keys):
    d = data(r) or {}
    for k in keys or ("id",):
        if isinstance(d, dict) and d.get(k):
            return str(d[k])
    return None


def notices(r):
    return [c.text for c in r.content[1:]]


async def smoke(a, b):
    for name, args in SMOKE:
        r = await call(a, name, args)
        record(f"{name} (read)", not r.is_error, text(r)[:200])


async def tasks(a, b):
    pid = need("task_project")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    r = await step(
        a,
        "task_create",
        "task_create",
        {
            "project_id": pid,
            "task": {
                "subject": f"{TAG} task {stamp}",
                "body": {"mimeType": "text/x-markdown", "content": "created by live verify"},
            },
        },
    )
    tid = get_id(r)
    if not tid:
        return
    created["task"] = tid
    leftovers.append(f"task {tid} in task_project (no delete API; closed at the end)")
    await step(a, "task_get (A)", "task_get", {"task_id": tid, "project_id": pid})
    r = await step(
        a,
        "task_update subject+body",
        "task_update",
        {
            "task_id": tid,
            "project_id": pid,
            "changes": {
                "subject": f"{TAG} task {stamp} (updated)",
                "body": {"mimeType": "text/x-markdown", "content": "body v2"},
            },
        },
    )
    g = data(await call(a, "task_get", {"task_id": tid, "project_id": pid})) or {}
    record(
        "task_update persisted (subject, body)",
        g.get("subject", "").endswith("(updated)") and (g.get("body") or {}).get("content", "").strip() == "body v2",
    )
    # B: independent client changes the body after A's read
    await step(b, "task_get (B)", "task_get", {"task_id": tid, "project_id": pid})
    await step(
        b,
        "task_update by B",
        "task_update",
        {
            "task_id": tid,
            "project_id": pid,
            "changes": {"body": {"mimeType": "text/x-markdown", "content": "body by B"}},
        },
    )
    stale = {
        "task_id": tid,
        "project_id": pid,
        "changes": {"body": {"mimeType": "text/x-markdown", "content": "body v3 by A"}},
    }
    await step(a, "B2 stale body refused for A", "task_update", stale, expect_error=True)
    # Without a re-read this is refused by B1 (read mark cleared), not by the replay digest guard.
    await step(a, "resend without re-read refused (B1)", "task_update", stale, expect_error=True, needle="task_get")
    await step(
        a,
        "force without re-read refused (refusal cleared the read mark)",
        "task_update",
        {**stale, "force": True},
        expect_error=True,
        needle="task_get",
    )
    await step(a, "task_get (A re-read)", "task_get", {"task_id": tid, "project_id": pid})
    await step(b, "task_get (B again)", "task_get", {"task_id": tid, "project_id": pid})
    await step(
        b,
        "task_update by B again",
        "task_update",
        {
            "task_id": tid,
            "project_id": pid,
            "changes": {"body": {"mimeType": "text/x-markdown", "content": "body by B 2"}},
        },
    )
    r = await step(a, "B18 force overwrite", "task_update", {**stale, "force": True})
    record("B18 force snapshot notice", any("snapshot" in n.lower() or "saved" in n.lower() for n in notices(r)))
    g = data(await call(a, "task_get", {"task_id": tid, "project_id": pid})) or {}
    record("force body persisted", (g.get("body") or {}).get("content", "").strip() == "body v3 by A")
    # merge: a subject-only change keeps the body (the force write consumed the read mark, so read first)
    await step(a, "task_get (A before merge check)", "task_get", {"task_id": tid, "project_id": pid})
    await step(
        a,
        "task_update subject only",
        "task_update",
        {"task_id": tid, "project_id": pid, "changes": {"subject": f"{TAG} task {stamp} (merged)"}},
    )
    g = data(await call(a, "task_get", {"task_id": tid, "project_id": pid})) or {}
    record("B5 merge kept body", (g.get("body") or {}).get("content", "").strip() == "body v3 by A")

    # comments
    r = await step(
        a, "task_comment_create", "task_comment_create", {"task_id": tid, "project_id": pid, "content": "comment v1"}
    )
    cid = get_id(r)
    if cid:
        await step(
            a, "task_comment_get (A)", "task_comment_get", {"task_id": tid, "comment_id": cid, "project_id": pid}
        )
        await step(
            b, "task_comment_get (B)", "task_comment_get", {"task_id": tid, "comment_id": cid, "project_id": pid}
        )
        await step(
            b,
            "task_comment_update by B",
            "task_comment_update",
            {"task_id": tid, "comment_id": cid, "project_id": pid, "content": "comment by B"},
        )
        await step(
            a,
            "B2 stale comment refused for A",
            "task_comment_update",
            {"task_id": tid, "comment_id": cid, "project_id": pid, "content": "comment by A"},
            expect_error=True,
        )
        await step(
            a, "task_comment_get (A again)", "task_comment_get", {"task_id": tid, "comment_id": cid, "project_id": pid}
        )
        await step(
            a,
            "task_comment_update after re-read",
            "task_comment_update",
            {"task_id": tid, "comment_id": cid, "project_id": pid, "content": "comment v2"},
        )
        await step(
            a, "task_comment_delete", "task_comment_delete", {"task_id": tid, "comment_id": cid, "project_id": pid}
        )

    # files
    src = SCRATCH / f"task-upload-{stamp}.txt"
    src.write_text("task attachment v1\n")
    r = await step(
        a, "task_file_upload", "task_file_upload", {"task_id": tid, "file_path": str(src), "project_id": pid}
    )
    fid = get_id(r)
    if fid:
        r = await step(
            a, "task_file_get raw", "task_file_get", {"task_id": tid, "file_id": fid, "media": "raw", "project_id": pid}
        )
        record("task file round trip content", "task attachment v1" in text(r) or _file_in(r, "task attachment v1"))
        await step(a, "task_file_delete", "task_file_delete", {"task_id": tid, "file_id": fid, "project_id": pid})

    # workflow, then close
    wf = data(await call(a, "workflow_list", {"project_id": pid})) or {}
    working = [w for w in wf.get("items", []) if w.get("class") == "working"]
    if working:
        await step(
            a,
            "task_set_workflow working",
            "task_set_workflow",
            {"task_id": tid, "workflow_id": working[0]["id"], "project_id": pid},
        )
    await step(a, "task_complete", "task_complete", {"task_id": tid, "project_id": pid})
    g = data(await call(a, "task_get", {"task_id": tid, "project_id": pid})) or {}
    record("task closed", g.get("workflowClass") == "closed" or g.get("closed") is True)


def _file_in(r, needle):
    for word in text(r).replace("'", " ").split():
        p = Path(word.rstrip(".,)"))
        if p.is_absolute() and p.exists():
            try:
                return needle in p.read_text(errors="replace")
            except OSError:
                return False
    return False


async def wiki(a, b):
    wid = need("wiki")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    top = data(await call(a, "wiki_page_list", {"wiki_id": wid})) or {}
    items = top.get("items", []) if isinstance(top, dict) else top
    parent = items[0]["id"] if items else None
    page = {"subject": f"{TAG} page {stamp}", "body": {"mimeType": "text/x-markdown", "content": "page v1"}}
    if parent:
        page["parentPageId"] = parent
    r = await step(a, "wiki_page_create", "wiki_page_create", {"wiki_id": wid, "page": page})
    pg = get_id(r)
    if not pg:
        return
    created["wiki_page"] = pg
    await step(a, "wiki_page_get (A)", "wiki_page_get", {"page_id": pg})
    await step(
        a,
        "wiki_page_update content+subject",
        "wiki_page_update",
        {"page_id": pg, "subject": f"{TAG} page {stamp} (updated)", "content": "page v2"},
    )
    g = data(await call(a, "wiki_page_get", {"page_id": pg})) or {}
    record("wiki update persisted", "page v2" in json.dumps(g) and "(updated)" in json.dumps(g))
    await step(b, "wiki_page_get (B)", "wiki_page_get", {"page_id": pg})
    await step(b, "wiki_page_update by B", "wiki_page_update", {"page_id": pg, "content": "page by B"})
    await step(
        a,
        "B2 stale wiki body refused for A",
        "wiki_page_update",
        {"page_id": pg, "content": "page v3 by A"},
        expect_error=True,
    )
    await step(a, "wiki_page_get (A re-read)", "wiki_page_get", {"page_id": pg})
    await step(b, "wiki_page_get (B again)", "wiki_page_get", {"page_id": pg})
    await step(b, "wiki_page_update by B again", "wiki_page_update", {"page_id": pg, "content": "page by B 2"})
    r = await step(
        a,
        "wiki force overwrite (version lock path)",
        "wiki_page_update",
        {"page_id": pg, "content": "page v3 by A", "force": True},
    )
    g = data(await call(a, "wiki_page_get", {"page_id": pg})) or {}
    record("wiki force body persisted", "page v3 by A" in json.dumps(g))

    r = await step(a, "wiki_comment_create", "wiki_comment_create", {"page_id": pg, "content": "wiki comment v1"})
    cid = get_id(r)
    if cid:
        await step(
            a,
            "wiki_comment_delete without read refused (D11)",
            "wiki_comment_delete",
            {"page_id": pg, "comment_id": cid},
            expect_error=True,
        )
        await step(a, "wiki_comment_get (A)", "wiki_comment_get", {"page_id": pg, "comment_id": cid})
        await step(b, "wiki_comment_get (B)", "wiki_comment_get", {"page_id": pg, "comment_id": cid})
        await step(
            b, "wiki_comment_update by B", "wiki_comment_update", {"page_id": pg, "comment_id": cid, "content": "by B"}
        )
        await step(
            a,
            "B2 stale wiki comment refused for A",
            "wiki_comment_update",
            {"page_id": pg, "comment_id": cid, "content": "by A"},
            expect_error=True,
        )
        await step(a, "wiki_comment_get (A again)", "wiki_comment_get", {"page_id": pg, "comment_id": cid})
        await step(
            a,
            "wiki_comment_update after re-read",
            "wiki_comment_update",
            {"page_id": pg, "comment_id": cid, "content": "wiki comment v2"},
        )
        await step(a, "wiki_comment_get (before delete)", "wiki_comment_get", {"page_id": pg, "comment_id": cid})
        await step(a, "wiki_comment_delete", "wiki_comment_delete", {"page_id": pg, "comment_id": cid})

    src = SCRATCH / f"wiki-upload-{stamp}.txt"
    src.write_text("wiki attachment\n")
    r = await step(a, "wiki_file_upload", "wiki_file_upload", {"page_id": pg, "file_path": str(src)})
    d = data(r) or {}
    fid = next((str(d[k]) for k in ("pageFileId", "id", "fileId") if isinstance(d, dict) and d.get(k)), None)
    if fid:
        await step(a, "wiki_file_delete", "wiki_file_delete", {"page_id": pg, "file_id": fid})
    else:
        record("wiki_file_upload returned a file id", False, brief(r))
    await step(a, "wiki_page_get (before delete)", "wiki_page_get", {"page_id": pg})
    await step(a, "wiki_page_delete", "wiki_page_delete", {"page_id": pg})
    r = await call(a, "wiki_page_get", {"page_id": pg})
    record("wiki page gone after delete", bool(r.is_error))


async def drive(a, b):
    did = need("drive")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = data(await call(a, "drive_file_list", {"drive_id": did, "sub_types": "root"})) or {}
    items = root.get("items", []) if isinstance(root, dict) else root
    if not items:
        record("drive root folder found", False)
        return
    parent = items[0]["id"]
    name = f"live-verify-{stamp}.txt"
    r = await step(
        a,
        "drive_file_upload (inline)",
        "drive_file_upload",
        {"drive_id": did, "parent_id": parent, "content": "drive v1\n", "file_name": name},
    )
    fid = get_id(r)
    if not fid:
        return
    await step(a, "drive_file_rename", "drive_file_rename", {"file_id": fid, "name": f"renamed-{name}"})
    newsrc = SCRATCH / f"drive-replace-{stamp}.txt"
    newsrc.write_text("drive v2 replaced\n")
    r = await step(a, "drive_file_replace", "drive_file_replace", {"file_id": fid, "file_path": str(newsrc)})
    d = data(r) or {}
    new_id = str(d.get("file_id") or "") or None
    prev_id = str(d.get("previous_file_id") or "") or None
    target = new_id or fid
    r = await step(a, "drive_file_get raw after replace", "drive_file_get", {"file_id": target, "media": "raw"})
    record("replace content and name kept", "drive v2 replaced" in text(r) or _file_in(r, "drive v2 replaced"))
    meta = data(await call(a, "drive_file_get", {"file_id": target})) or {}
    record("replace kept renamed name", meta.get("name") == f"renamed-{name}")
    await step(a, "drive_file_delete (trash)", "drive_file_delete", {"file_id": target})
    await step(a, "drive_file_delete permanent", "drive_file_delete", {"file_id": target, "permanent": True})
    if prev_id and prev_id != target:
        await step(
            a,
            "drive_file_delete permanent (replaced original)",
            "drive_file_delete",
            {"file_id": prev_id, "permanent": True},
        )


async def calendar(a, b):
    cal = need("calendar")
    day = time.strftime("%Y-%m-%d", time.localtime(time.time() + 86400))
    ev = {
        "subject": f"{TAG} event",
        "startedAt": f"{day}T10:00:00+09:00",
        "endedAt": f"{day}T10:30:00+09:00",
        "wholeDayFlag": False,
        "location": "",
        "body": {"mimeType": "text/x-markdown", "content": "event body"},
        "users": {"to": [], "cc": []},
    }
    r = await step(
        a,
        "event_create",
        "event_create",
        {"calendar_id": cal, "event": {**ev, "personalSettings": {"busy": True, "class": "private"}}},
    )
    eid = get_id(r)
    if not eid:
        return
    await step(a, "event_get (A)", "event_get", {"calendar_id": cal, "event_id": eid})
    await step(
        a,
        "B11 personalSettings without alarms refused",
        "event_update",
        {"calendar_id": cal, "event_id": eid, "event": {**ev, "personalSettings": {"busy": True, "class": "private"}}},
        expect_error=True,
    )
    await step(
        a,
        "event_update",
        "event_update",
        {"calendar_id": cal, "event_id": eid, "event": {**ev, "subject": f"{TAG} event v2"}},
    )
    g = data(await call(a, "event_get", {"calendar_id": cal, "event_id": eid})) or {}
    record("event_update persisted", "event v2" in json.dumps(g))
    await step(a, "event_get (A after update)", "event_get", {"calendar_id": cal, "event_id": eid})
    await step(b, "event_get (B)", "event_get", {"calendar_id": cal, "event_id": eid})
    await step(
        b,
        "event_update by B",
        "event_update",
        {"calendar_id": cal, "event_id": eid, "event": {**ev, "subject": f"{TAG} event B"}},
    )
    await step(
        a,
        "B2 stale event refused for A",
        "event_update",
        {"calendar_id": cal, "event_id": eid, "event": {**ev, "subject": f"{TAG} event A"}},
        expect_error=True,
    )
    await step(
        a, "event_delete stale refused (D11)", "event_delete", {"calendar_id": cal, "event_id": eid}, expect_error=True
    )
    await step(a, "event_get (A again)", "event_get", {"calendar_id": cal, "event_id": eid})
    await step(a, "event_delete", "event_delete", {"calendar_id": cal, "event_id": eid})
    r = await call(a, "event_get", {"calendar_id": cal, "event_id": eid})
    record("event gone after delete", bool(r.is_error) or "deleted" in text(r).lower())
    # members: read then set the same list (no effective change)
    c = data(await call(a, "calendar_get", {"calendar_id": cal})) or {}
    members = c.get("calendarMemberList") or []
    if members:
        await step(
            a, "calendar_members_set (same list)", "calendar_members_set", {"calendar_id": cal, "members": members}
        )
        c2 = data(await call(a, "calendar_get", {"calendar_id": cal})) or {}
        record(
            "calendar members unchanged",
            json.dumps(c2.get("calendarMemberList"), sort_keys=True) == json.dumps(members, sort_keys=True),
        )


async def messenger(a, b):
    ch = need("messenger_channel")
    r = await step(
        a,
        "message_send channel",
        "message_send",
        {"target_type": "channel", "channel_id": ch, "text": f"{TAG} test message (will be deleted)"},
    )
    lid = get_id(r) or get_id(r, "logId")
    if not lid:
        return
    await step(
        a,
        "message_update",
        "message_update",
        {"channel_id": ch, "log_id": lid, "text": f"{TAG} edited (will be deleted)"},
    )
    await step(a, "message_delete", "message_delete", {"channel_id": ch, "log_id": lid})


async def project_writes(a, b):
    pid = need("task_project")
    day = time.strftime("%Y-%m-%d")
    r = await step(
        a,
        "milestone_create",
        "milestone_create",
        {"project_id": pid, "name": f"{TAG} ms", "started_at": f"{day}+09:00", "ended_at": f"{day}+09:00"},
    )
    mid = get_id(r)
    if mid:
        await step(
            a, "milestone_update", "milestone_update", {"project_id": pid, "milestone_id": mid, "name": f"{TAG} ms v2"}
        )
        await step(a, "milestone_delete", "milestone_delete", {"project_id": pid, "milestone_id": mid})
    r = await step(
        a,
        "template_create",
        "template_create",
        {
            "project_id": pid,
            "template": {"templateName": f"{TAG} tpl", "body": {"mimeType": "text/x-markdown", "content": "tpl body"}},
        },
    )
    tpl = get_id(r)
    if tpl:
        await step(
            a,
            "template_update (name only, merge)",
            "template_update",
            {"project_id": pid, "template_id": tpl, "template": {"templateName": f"{TAG} tpl v2"}},
        )
        g = data(await call(a, "template_get", {"project_id": pid, "template_id": tpl})) or {}
        record("B10 template merge kept body", "tpl body" in json.dumps(g) and "tpl v2" in json.dumps(g))
        await step(a, "template_delete", "template_delete", {"project_id": pid, "template_id": tpl})


async def mail(a, b):
    if not (os.environ.get("DOORAY_IMAP_USERNAME") and os.environ.get("DOORAY_IMAP_PASSWORD")):
        raise Skip("DOORAY_IMAP_USERNAME / DOORAY_IMAP_PASSWORD are not set")
    folders = data(await call(a, "mail_folder_list", {})) or {}
    inbox = data(await call(a, "mail_list", {"mailbox": "INBOX", "size": 1})) or {}
    mails = inbox.get("mails") or []
    if not mails:
        record("mail: INBOX has a mail", False)
        return
    m = mails[0]
    uid, seen = m["uid"], bool(m["seen"])
    await step(a, "mail_mark toggle", "mail_mark", {"mailbox": "INBOX", "uids": [uid], "read": not seen})
    now = data(await call(a, "mail_list", {"mailbox": "INBOX", "size": 1})) or {}
    record("mail seen flag toggled", bool((now.get("mails") or [{}])[0].get("seen")) == (not seen))
    await step(a, "mail_mark restore", "mail_mark", {"mailbox": "INBOX", "uids": [uid], "read": seen})
    now = data(await call(a, "mail_list", {"mailbox": "INBOX", "size": 1})) or {}
    record("mail seen flag restored", bool((now.get("mails") or [{}])[0].get("seen")) == seen)
    await step(
        a,
        "mail_move to Trash refused",
        "mail_move",
        {"mailbox": "INBOX", "uids": [uid], "target_mailbox": _special(folders, "trash") or "Trash"},
        expect_error=True,
    )
    target = next(
        (f["mailbox"] for f in folders.get("folders", []) if f["mailbox"] != "INBOX" and not f.get("special_use")), None
    )
    if not target:
        record("mail: user folder for move round trip", False)
        return
    r = await step(
        a, "mail_move to user folder", "mail_move", {"mailbox": "INBOX", "uids": [uid], "target_mailbox": target}
    )
    print("      mail_move result shape:", brief(r))
    back = data(await call(a, "mail_list", {"mailbox": target, "size": 20})) or {}
    match = [
        x for x in back.get("mails", []) if x["subject"] == m["subject"] and x["internal_date"] == m["internal_date"]
    ]
    record("moved mail found in target", len(match) == 1)
    if match:
        await step(
            a,
            "mail_move back to INBOX",
            "mail_move",
            {"mailbox": target, "uids": [match[0]["uid"]], "target_mailbox": "INBOX"},
        )
        final = data(await call(a, "mail_list", {"mailbox": "INBOX", "size": 5})) or {}
        record(
            "mail back in INBOX",
            any(
                x["subject"] == m["subject"] and x["internal_date"] == m["internal_date"]
                for x in final.get("mails", [])
            ),
        )
    else:
        leftovers.append("a mail moved out of INBOX could not be located for the move back")


def _special(folders, role):
    for f in folders.get("folders", []):
        if role in str(f.get("special_use") or "").lower():
            return f["mailbox"]
    return None


async def wiki_tree(a, b):
    """wiki_page_move and wiki_page_delete on a small A/B/C tree; every page is deleted at the end."""
    wid = need("wiki")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = items_of(data(await call(a, "wiki_page_list", {"wiki_id": wid})))[0]["id"]
    made: list[str] = []

    async def create(name, parent):
        r = await call(
            a,
            "wiki_page_create",
            {
                "wiki_id": wid,
                "page": {
                    "subject": f"{TAG} {name} {stamp}",
                    "parentPageId": parent,
                    "body": {"mimeType": "text/x-markdown", "content": f"{name} body"},
                },
            },
        )
        pid = get_id(r)
        made.append(pid)
        return pid

    pa = await create("A", root)
    pb = await create("B", root)
    pc = await create("C", pa)
    try:
        r = await step(a, "wiki_page_move C under B", "wiki_page_move", {"page_id": pc, "target_parent_page_id": pb})
        record("move reports the new parent", (data(r) or {}).get("parentPageId") == pb)
        await step(
            a,
            "wiki_page_move C back under A, alone, first",
            "wiki_page_move",
            {"page_id": pc, "target_parent_page_id": pa, "with_children": False, "before_page_id": "0"},
        )
        await step(
            a,
            "move A under its own child refused",
            "wiki_page_move",
            {"page_id": pa, "target_parent_page_id": pc},
            expect_error=True,
            needle="under itself",
        )
        await step(
            a,
            "wiki_page_delete without a read refused",
            "wiki_page_delete",
            {"page_id": pa},
            expect_error=True,
            needle="wiki_page_get",
        )
        await step(a, "wiki_page_get A", "wiki_page_get", {"page_id": pa})
        r = await step(a, "wiki_page_delete A (has a child)", "wiki_page_delete", {"page_id": pa})
        made.remove(pa)
        d = data(r) or {}
        record("child count and new parent reported", d.get("childCount") == 1 and d.get("childrenMovedTo") == root)
        record("deleted body saved", bool(d.get("snapshot")) and Path(d["snapshot"]).read_text().startswith("A body"))
        c = data(await call(a, "wiki_page_get", {"page_id": pc})) or {}
        record("child re-attached under the deleted page's parent", str(c.get("parentPageId")) == str(root))
        await step(
            a,
            "root page delete refused",
            "wiki_page_delete",
            {"page_id": root, "force": True},
            expect_error=True,
            needle="root page",
        )
    finally:
        for pid in made:
            await call(a, "wiki_page_delete", {"page_id": pid, "force": True})
            gone = (await call(a, "wiki_page_get", {"page_id": pid})).is_error
            record("test page removed", gone)
            if not gone:
                leftovers.append(f"wiki page {pid}")


async def drive_copy(a, b):
    did = need("drive")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    root = items_of(data(await call(a, "drive_file_list", {"drive_id": did, "sub_types": "root"})))[0]["id"]
    prefix = f"live-verify-copy-{stamp}"
    r = await step(
        a,
        "drive_file_upload (copy source)",
        "drive_file_upload",
        {"drive_id": did, "parent_id": root, "content": "copy me\n", "file_name": f"{prefix}.txt"},
    )
    if not get_id(r):
        return
    try:
        await step(a, "drive_file_copy", "drive_file_copy", {"file_id": get_id(r), "destination_folder_id": root})
    finally:
        listing = items_of(data(await call(a, "drive_file_list", {"drive_id": did, "parent_id": root, "size": 200})))
        hits = [f for f in listing if str(f.get("name", "")).startswith(prefix)]
        record("copy listed next to the source", len(hits) == 2)
        for f in hits:
            await step(
                a,
                "drive_file_delete permanent (copy test)",
                "drive_file_delete",
                {"drive_id": did, "file_id": f["id"], "permanent": True},
            )


async def tag_group(a, b):
    pid = need("mandatory_tag_project")
    rows = items_of(data(await call(a, "tag_list", {"project_id": pid, "size": 100})))
    group = next((t["tagGroup"] for t in rows if t.get("tagGroup")), None)
    if group is None:
        raise Skip("mandatory_tag_project has no tag group")
    orig = {"mandatory": group["mandatory"], "select_one": group["selectOne"]}
    try:
        await step(
            a,
            "tag_group_update flips select_one",
            "tag_group_update",
            {"project_id": pid, "tag_group_id": group["id"], "select_one": not orig["select_one"]},
        )
        rows = items_of(data(await call(a, "tag_list", {"project_id": pid, "size": 100})))
        now = next(t["tagGroup"] for t in rows if t.get("tagGroup") and t["tagGroup"]["id"] == group["id"])
        record(
            "flip persisted and mandatory kept",
            now["selectOne"] is (not orig["select_one"]) and now["mandatory"] is orig["mandatory"],
        )
    finally:
        await step(
            a, "tag_group_update restore", "tag_group_update", {"project_id": pid, "tag_group_id": group["id"], **orig}
        )


WRITE_SECTIONS = (tasks, wiki, wiki_tree, drive, drive_copy, calendar, messenger, project_writes, tag_group, mail)


def load_resources(path: Path) -> dict[str, str]:
    with open(path, "rb") as fh:
        raw = tomllib.load(fh)
    return {k: str(v).strip() for k, v in raw.items() if str(v).strip()}


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--write", action="store_true", help="also run the write checks on the test resources")
    parser.add_argument("--resources", type=Path, default=ROOT / "live-resources.toml")
    parser.add_argument(
        "--only",
        action="append",
        choices=[s.__name__ for s in WRITE_SECTIONS],
        help="run only this write section (repeatable; implies --write)",
    )
    opts = parser.parse_args()
    token = resolve_token(os.environ)
    if not token:
        print("no Dooray API token (DOORAY_API_TOKEN or the macOS keychain)", file=sys.stderr)
        return 2
    sections = [smoke]
    if opts.write or opts.only:
        try:
            R.update(load_resources(opts.resources))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            print(f"cannot read {opts.resources}: {exc}", file=sys.stderr)
            return 2
        sections += [s for s in WRITE_SECTIONS if not opts.only or s.__name__ in opts.only]
    a, b = make_ctx(token), make_ctx(token)
    try:
        for section in sections:
            print(f"== {section.__name__}")
            try:
                await section(a, b)
            except Skip as why:
                print(f"SKIP  {section.__name__}: {why}")
            except Exception as exc:  # noqa: BLE001 - keep going; report the section as failed
                record(f"{section.__name__} crashed", False, f"{type(exc).__name__}: {str(exc)[:200]}")
    finally:
        await a.http.aclose()
        await b.http.aclose()
    fails = [r for r in results if not r[1]]
    print(f"== total={len(results)} pass={len(results) - len(fails)} fail={len(fails)} scratch={SCRATCH}")
    for item in leftovers:
        print("leftover:", item)
    return 1 if fails else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
