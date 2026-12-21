"""Body text transforms and the notices that describe them (B3, B6, B9, B16)."""

from __future__ import annotations

import html
import re
import unicodedata
from collections import Counter
from html.entities import html5

MARKDOWN = "text/x-markdown"
HTML = "text/html"

MERMAID_FIELD_HINT = (
    "For diagrams, use a mermaid code fence instead of ASCII art; layout guidance is in the server instructions."
)


def is_markdown(mime: str | None) -> bool:
    """A missing mimeType counts as markdown; only an explicit non-markdown type opts out."""
    return not mime or mime.strip().lower() == MARKDOWN


# ---------------------------------------------------------------------------
# fences and inline code (shared by escape / unescape)

_FENCE_OPEN = re.compile(r"^\s*(`{3,}|~{3,})(.*)$")


def _fence_open(line: str) -> tuple[str, int] | None:
    m = _FENCE_OPEN.match(line)
    if not m:
        return None
    run = m.group(1)
    if run[0] == "`" and "`" in m.group(2):
        return None  # CommonMark: a backtick fence's info string has no backticks (that is inline code)
    return run[0], len(run)


def _fence_closes(line: str, char: str, length: int) -> bool:
    stripped = line.strip()
    return len(stripped) >= length and set(stripped) == {char}


def _backtick_span_end(line: str, start: int) -> tuple[int, int]:
    """For a backtick run at ``start``: (end of the opening run, end of the closing run or -1)."""
    j = start
    while j < len(line) and line[j] == "`":
        j += 1
    width = j - start
    k = j
    while k < len(line):
        if line[k] != "`":
            k += 1
            continue
        r = k
        while r < len(line) and line[r] == "`":
            r += 1
        if r - k == width:
            return j, r
        k = r
    return j, -1


def _map_prose_lines(text: str, transform) -> str:
    lines = text.split("\n")
    out: list[str] = []
    fence: tuple[str, int] | None = None
    for line in lines:
        if fence is not None:
            out.append(line)
            if _fence_closes(line, *fence):
                fence = None
            continue
        opened = _fence_open(line)
        if opened is not None:
            fence = opened
            out.append(line)
            continue
        out.append(transform(line))
    return "\n".join(out)


def _escape_line(line: str) -> str:
    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch == "`":
            j, close = _backtick_span_end(line, i)
            end = close if close != -1 else j
            out.append(line[i:end])
            i = end
        elif ch == "\\":
            out.append(line[i : i + 2])
            i += 2
        elif ch == "~":
            j = i
            while j < n and line[j] == "~":
                j += 1
            out.append("\\~" if j - i == 1 else line[i:j])
            i = j
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _unescape_line(line: str) -> str:
    out: list[str] = []
    i, n = 0, len(line)
    while i < n:
        ch = line[i]
        if ch == "`":
            j, close = _backtick_span_end(line, i)
            end = close if close != -1 else j
            out.append(line[i:end])
            i = end
        elif ch == "\\":
            pair = line[i : i + 2]
            if pair == "\\~":
                prev_tilde = bool(out) and out[-1].endswith("~")
                rest = line[i + 2 :]
                next_tilde = rest.startswith("~") or rest.startswith("\\~")
                out.append("\\~" if prev_tilde or next_tilde else "~")
            else:
                out.append(pair)
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def escape_lone_tildes(s: str) -> str:
    """B9-1: turn every single '~' outside code into '\\~' (runs of two or more stay as strikethrough)."""
    return _map_prose_lines(s, _escape_line)


def unescape_lone_tildes(s: str) -> str:
    """B9-2: undo escape_lone_tildes for display, except where '~' would join a neighbouring '~'."""
    return _map_prose_lines(s, _unescape_line)


def html_unescape_inline(content: str, mime: str | None) -> str:
    """B9-2 (6): decode HTML entities in inline markdown output; html bodies are left as stored."""
    return html.unescape(content) if is_markdown(mime) else content


def read_view(content: str | None, mime: str | None, *, inline: bool) -> str:
    """Caller-facing form of a stored body: markdown gets tildes restored, and entities decoded when inline."""
    text = content or ""
    if not is_markdown(mime):
        return text
    text = unescape_lone_tildes(text)
    return html.unescape(text) if inline else text


def write_form(content: str, mime: str | None) -> str:
    """Form sent to Dooray: lone tildes escaped for markdown, html untouched."""
    return escape_lone_tildes(content) if is_markdown(mime) else content


def same_body(a: str | None, b: str | None) -> bool:
    """Equal after dropping all trailing newlines (None counts as empty)."""
    return (a or "").rstrip("\n") == (b or "").rstrip("\n")


# ---------------------------------------------------------------------------
# body markers (B3, B16)

BODY_FILE_MARKER = "[dooray-mcp] BODY "
_LEGACY_MARKERS = ("[body omitted]", "[body in file]")


def body_omitted_marker(n_chars: int) -> str:
    if n_chars <= 0:
        return ""
    return (
        f"{BODY_FILE_MARKER}OMITTED ({n_chars} chars, NOT empty). Re-read with include_body=true or output_file to "
        "see it. task_update keeps this body unless you send a new one; never send this placeholder as content."
    )


def body_in_file_marker(n_bytes: int, path: object) -> str:
    if n_bytes <= 0:
        return ""
    return (
        f"{BODY_FILE_MARKER}IN FILE ({n_bytes} bytes, NOT empty): {path}. Read that file to see it; do not treat "
        "this as an empty body and do not send this text back as content."
    )


def is_body_marker(content: str | None) -> bool:
    """True when content *starts* (after leading whitespace) with a read-time placeholder."""
    if not content:
        return False
    head = content.lstrip()
    return head.startswith(BODY_FILE_MARKER) or head.lower().startswith(_LEGACY_MARKERS)


def body_marker_refusal(tool: str) -> str:
    return (
        f"{tool}: the content is a read-time placeholder ({BODY_FILE_MARKER.strip()} ...), not real text. Re-read "
        "the object with output_file to get its body, then send your actual edit."
    )


# ---------------------------------------------------------------------------
# B6 notices

INVISIBLE_CHARS = ("\u00a0", "\u202f", "\u3000", "\u200b", "\ufeff", "\u2028", "\u2029", "\u200e", "\u200f", "\u00ad")
_MAX_LINES_LISTED = 10


def find_invisible_chars(text: str) -> dict[str, list[int]]:
    """Map each look-alike/invisible character present to the 1-based line numbers of its occurrences."""
    found: dict[str, list[int]] = {}
    for number, line in enumerate(text.split("\n"), start=1):
        for ch in line:
            if ch in INVISIBLE_CHARS:
                found.setdefault(ch, []).append(number)
    return found


def invisible_chars_notice(text: str) -> str | None:
    found = find_invisible_chars(text)
    if not found:
        return None
    parts = []
    for ch in INVISIBLE_CHARS:
        if ch not in found:
            continue
        occurrences = found[ch]
        lines = sorted(set(occurrences))
        shown = ", ".join(str(n) for n in lines[:_MAX_LINES_LISTED])
        if len(lines) > _MAX_LINES_LISTED:
            shown += f" and {len(lines) - _MAX_LINES_LISTED} more"
        word = "line" if len(lines) == 1 else "lines"
        name = unicodedata.name(ch, "UNNAMED")
        parts.append(f"U+{ord(ch):04X} {name} ×{len(occurrences)} ({word} {shown})")
    return (
        "This body contains characters that look like spaces or nothing but are not plain spaces: "
        + "; ".join(parts)
        + ". A plain-space search will not match them."
    )


_ENTITY = re.compile(r"&(?:#[0-9]+|#[xX][0-9a-fA-F]+|[A-Za-z][A-Za-z0-9]{1,31});")


def entity_preservation_notice(text: str) -> str | None:
    found = (m.group(0) for m in _ENTITY.finditer(text))
    counts: Counter[str] = Counter(e for e in found if e[1] == "#" or e[1:] in html5)
    if not counts:
        return None
    listed = ", ".join(f"{entity} ×{n}" for entity, n in counts.items())
    return (
        f"The exported file keeps these HTML entities exactly as stored: {listed}. The inline text showed them "
        "decoded, so a string copied from the inline text may not be found in the file."
    )


def noop_body_notice(compared_to: str) -> str:
    """``compared_to`` names the reference, e.g. "the task's current body" or "the page body you last read"."""
    return (
        f"The body you sent is identical to {compared_to} (compared after this server's tilde escape, ignoring "
        "trailing newlines), so the body part of this write changed nothing. If you meant to edit it, your edit "
        "matched nothing: the text may contain look-alike spaces (U+00A0) or HTML entities such as &#91; that a "
        "plain-text match skips. Re-read with output_file and follow the notes in that response."
    )


def sanitize_for_prose(s: object, limit: int = 80) -> str:
    """Collapse whitespace runs to one space, trim, and cut at ``limit`` chars with '...(truncated)'."""
    text = re.sub(r"\s+", " ", "".join(" " if unicodedata.category(c) == "Cc" else c for c in str(s))).strip()
    return text if len(text) <= limit else text[:limit] + "...(truncated)"


# ---------------------------------------------------------------------------
# B9-3 task link labels

_TASK_LINK = re.compile(
    r"\[(?P<label>(?:[^\[\]\n]|\[[^\[\]\n]*\](?!\())*)\]"
    r"\((?P<target>dooray://[^)\s/]+/tasks/\d+)(?P<title>[ \t]+\"[^\"\n]*\")?\)"
)
_GROWN_CHAIN = re.compile(r"&(?:amp;)+(?:amp;|#\d+;)")
_BRACKET_ENTITY = re.compile(r"&(?:amp;)*#(91|93);")
_AMP_LAYERS = re.compile(r"&(?:amp;)+")


def _title_of(match: re.Match[str]) -> str | None:
    raw = match.group("title")
    return raw.strip()[1:-1] if raw else None


def _is_risky(match: re.Match[str]) -> bool:
    label = match.group("label")
    if "&" not in label:
        return False
    return _title_of(match) == "deleted" or bool(_GROWN_CHAIN.search(label))


def _balanced(label: str) -> bool:
    depth = 0
    for ch in label:
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0


def _rewritten_label(label: str) -> str | None:
    new = _BRACKET_ENTITY.sub(lambda m: "[" if m.group(1) == "91" else "]", label)
    if new == label or "&" in new or "](" in new or not _balanced(new):
        return None
    return new


def normalize_task_link_labels(s: str) -> tuple[str, list[str]]:
    """B9-3: rewrite bracket entities in risky dooray:// task link labels; returns (text, notices)."""
    changed = 0

    def repl(match: re.Match[str]) -> str:
        nonlocal changed
        if not _is_risky(match):
            return match.group(0)
        new = _rewritten_label(match.group("label"))
        if new is None:
            return match.group(0)
        changed += 1
        return f"[{new}]({match.group('target')}{match.group('title') or ''})"

    out = _TASK_LINK.sub(repl, s)
    if not changed:
        return out, []
    return out, [
        f"Rewrote {changed} dooray:// task link label(s) from bracket entities (&#91; / &#93;, at any escape depth) "
        "to literal [ ]. Dooray adds escape layers to the '&' of a label that links a deleted task on every save, "
        "while a label without '&' is stored unchanged."
    ]


def has_risky_task_link_label(s: str) -> bool:
    """True when a risky task link label remains (one normalize_task_link_labels could not fix)."""
    return any(_is_risky(m) for m in _TASK_LINK.finditer(s))


def _decoded_label(label: str) -> str:
    return html.unescape(_AMP_LAYERS.sub("&", label))


def post_write_label_drift_notice(sent: str, stored: str) -> str | None:
    """B9-3 (5): a notice only when the stored body differs from the sent one by re-escaped labels alone."""
    if same_body(sent, stored):
        return None
    sent_links = list(_TASK_LINK.finditer(sent))
    stored_links = list(_TASK_LINK.finditer(stored))
    if len(sent_links) != len(stored_links):
        return None

    def skeleton(text: str) -> str:
        return _TASK_LINK.sub(lambda m: f"[\x00]({m.group('target')}{m.group('title') or ''})", text).rstrip("\n")

    if skeleton(sent) != skeleton(stored):
        return None
    drifted = 0
    for a, b in zip(sent_links, stored_links, strict=True):
        la, lb = a.group("label"), b.group("label")
        if la == lb:
            continue
        if "&" not in la or _decoded_label(la) != _decoded_label(lb):
            return None
        drifted += 1
    if not drifted:
        return None
    return (
        f"Dooray re-escaped {drifted} task link label(s) during this save; the rest of the body is stored as sent. "
        "Those labels could not be sent without '&' (they hold an '&' other than a bracket entity, unbalanced "
        "brackets, or a bracket pair followed by '(' that would read as a link). Each save of a deleted task's "
        "label adds escape layers again."
    )
