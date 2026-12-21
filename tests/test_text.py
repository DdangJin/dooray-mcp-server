"""B9 tilde escape / restore and task link label normalization; B3/B6 markers and notices."""

import pytest

from dooray_mcp.text import (
    BODY_FILE_MARKER,
    body_in_file_marker,
    body_omitted_marker,
    entity_preservation_notice,
    escape_lone_tildes,
    find_invisible_chars,
    has_risky_task_link_label,
    invisible_chars_notice,
    is_body_marker,
    normalize_task_link_labels,
    post_write_label_drift_notice,
    read_view,
    same_body,
    sanitize_for_prose,
    unescape_lone_tildes,
    write_form,
)


def test_escape_lone_tildes_prose_and_inline_code():
    src = "range 1~10, path ~/work, ~~old~~ new, `a~b`"
    assert escape_lone_tildes(src) == "range 1\\~10, path \\~/work, ~~old~~ new, `a~b`"


def test_escape_skips_fenced_blocks_and_keeps_escaped():
    src = "```\nx~y\n```\na~b\n~~~sh\nq~r\n~~~~\nalready \\~ here"
    assert escape_lone_tildes(src) == "```\nx~y\n```\na\\~b\n~~~sh\nq~r\n~~~~\nalready \\~ here"


def test_escape_unclosed_fence_leaves_rest_untouched():
    assert escape_lone_tildes("a~\n```py\nb~") == "a\\~\n```py\nb~"


def test_escape_unmatched_backticks_are_literal():
    assert escape_lone_tildes("``x~ `y` z~") == "``x\\~ `y` z\\~"


@pytest.mark.parametrize(
    "content",
    ["a~b", "~start", "end~", "1~10 and ~/x", "~~strike~~ and ~one", "`c~d` ~e", "x ~ y ~ z", "~~~ not fence ~"],
)
def test_restore_inverts_escape(content):
    escaped = escape_lone_tildes(content)
    assert unescape_lone_tildes(escaped) == content
    assert escape_lone_tildes(unescape_lone_tildes(escaped)) == escaped


def test_escape_is_idempotent():
    once = escape_lone_tildes("a~b ~~c~~ \\~ d~")
    assert escape_lone_tildes(once) == once


def test_restore_keeps_escapes_next_to_tildes():
    assert unescape_lone_tildes("\\~\\~") == "\\~\\~"
    assert unescape_lone_tildes("\\~~") == "\\~~"
    assert unescape_lone_tildes("~~\\~") == "~~\\~"
    assert unescape_lone_tildes("1\\~10") == "1~10"


def test_read_view_and_write_form_respect_mime():
    assert read_view("1\\~2 &#91;x&#93;", None, inline=True) == "1~2 [x]"
    assert read_view("1\\~2 &#91;x&#93;", "text/x-markdown", inline=False) == "1~2 &#91;x&#93;"
    assert read_view("1\\~2 &amp;", "text/html", inline=True) == "1\\~2 &amp;"
    assert write_form("a~b", "text/html") == "a~b"
    assert write_form("a~b", None) == "a\\~b"


def test_same_body_ignores_trailing_newlines_only():
    assert same_body("hello", "hello\n\n")
    assert same_body(None, "")
    assert not same_body("hello ", "hello")


def test_body_markers_and_detection():
    omitted = body_omitted_marker(1200)
    in_file = body_in_file_marker(42, "/tmp/x.md")
    assert omitted.startswith(BODY_FILE_MARKER) and "1200 chars, NOT empty" in omitted
    assert "42 bytes" in in_file and "/tmp/x.md" in in_file
    assert body_omitted_marker(0) == "" and body_in_file_marker(0, "/p") == ""
    assert is_body_marker("  " + omitted)
    assert is_body_marker("[body omitted] 12 chars")
    assert not is_body_marker("Quoting it: " + omitted)
    assert not is_body_marker("")


def test_invisible_chars_notice_lists_lines():
    text = "line1\nA\u00a0B\nline3\u200b"
    assert find_invisible_chars(text) == {"\u00a0": [2], "\u200b": [3]}
    notice = invisible_chars_notice(text)
    assert "U+00A0 NO-BREAK SPACE ×1 (line 2)" in notice
    assert "U+200B" in notice
    assert invisible_chars_notice("tab\tand zwj \u200d emoji \ufe0f") is None


def test_entity_preservation_notice():
    notice = entity_preservation_notice("&#91;a&#93; &#91; &quot; &notanentity;")
    assert "&#91; ×2" in notice and "&quot; ×1" in notice and "notanentity" not in notice
    assert entity_preservation_notice("plain & text") is None


def test_sanitize_for_prose():
    assert sanitize_for_prose("a\n\n b\tc ") == "a b c"
    long = sanitize_for_prose("x" * 100)
    assert long == "x" * 80 + "...(truncated)"


DELETED_LINK = '[[배포&#91;1&#93;]](dooray://0/tasks/9000000000000000007 "deleted")'


def test_normalize_rewrites_deleted_task_label():
    text, notices = normalize_task_link_labels(f"see {DELETED_LINK} end")
    assert text == 'see [[배포[1]]](dooray://0/tasks/9000000000000000007 "deleted") end'
    assert len(notices) == 1 and "Rewrote 1" in notices[0]


def test_normalize_handles_grown_chain_and_leaves_live_links():
    grown = "[x &amp;amp;#91;y&amp;amp;#93;](dooray://0/tasks/9000000000000000008)"
    live = "[a &#91;b&#93;](dooray://0/tasks/9000000000000000009)"
    text, notices = normalize_task_link_labels(f"{grown} {live}")
    assert text == f"[x [y]](dooray://0/tasks/9000000000000000008) {live}"
    assert notices


def test_normalize_leaves_unfixable_label():
    keep = '[a &amp; b](dooray://0/tasks/9000000000000000007 "deleted")'
    text, notices = normalize_task_link_labels(keep)
    assert text == keep and notices == []
    assert has_risky_task_link_label(keep)
    assert not has_risky_task_link_label(normalize_task_link_labels(DELETED_LINK)[0])


def test_post_write_drift_notice_only_for_reescaped_labels():
    sent = 'x [a &amp; b](dooray://0/tasks/9000000000000000007 "deleted") y'
    stored = 'x [a &amp;amp; b](dooray://0/tasks/9000000000000000007 "deleted") y'
    notice = post_write_label_drift_notice(sent, stored)
    assert notice and "re-escaped 1" in notice
    assert post_write_label_drift_notice(sent, sent + "\n") is None
    assert post_write_label_drift_notice(sent, stored.replace(" y", " z")) is None
