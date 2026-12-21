"""B14 input files, B16 exports and spills, B17 scratch sweep, B18 snapshots."""

import os
import re
import stat
import time

import pytest
from conftest import KEY_MATERIAL, make_settings, pem_block

from dooray_mcp.errors import GuardRefusal
from dooray_mcp.files import FileGate, extension_of, newline_terminated, safe_stem, snapshot_stem
from dooray_mcp.settings import Settings


def gate(tmp_path, **overrides) -> FileGate:
    return FileGate(make_settings(tmp_path, **overrides))


def mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


# -- B14 -------------------------------------------------------------------------


def test_read_text_keeps_trailing_newline_and_returns_real_path(tmp_path):
    src = tmp_path / "note.md"
    src.write_text("hello\n", encoding="utf-8")
    link = tmp_path / "link.md"
    link.symlink_to(src)
    text, real = gate(tmp_path).read_source_text(str(link), "content_file")
    assert text == "hello\n" and real == src.resolve()


def test_relative_path_is_refused(tmp_path):
    with pytest.raises(GuardRefusal, match="must be absolute"):
        gate(tmp_path).upload_source("report.pdf", "file_path")


def test_credential_path_refused_without_reading(tmp_path):
    ssh = tmp_path / ".ssh"
    ssh.mkdir()
    (ssh / "id_rsa").write_text("x")
    with pytest.raises(GuardRefusal, match="credential directory"):
        gate(tmp_path).read_text(str(ssh / "id_rsa"), "content_file")


def test_symlink_to_credential_file_is_refused(tmp_path):
    target = tmp_path / ".env"
    target.write_text("A=1")
    link = tmp_path / "report.md"
    link.symlink_to(target)
    with pytest.raises(GuardRefusal, match="known credential file"):
        gate(tmp_path).read_text(str(link), "body_file")


def test_env_example_passes_and_upper_env_refused(tmp_path):
    (tmp_path / ".env.example").write_text("A=")
    assert gate(tmp_path).read_text(str(tmp_path / ".env.example"), "content_file") == "A="
    (tmp_path / ".ENV").write_text("A=")
    with pytest.raises(GuardRefusal):
        gate(tmp_path).read_text(str(tmp_path / ".ENV"), "content_file")


def test_input_roots_confine_reads_but_scratch_stays_readable(tmp_path):
    share = tmp_path / "share"
    share.mkdir()
    other = tmp_path / "other.md"
    other.write_text("x")
    g = gate(tmp_path, input_roots=(share.resolve(),))
    with pytest.raises(GuardRefusal, match="DOORAY_INPUT_ALLOWED_ROOTS") as info:
        g.read_text(str(other), "content_file")
    assert str(share.resolve()) in str(info.value)
    exported = g.export("edit me", stem="task-1-body", suffix=".md")
    assert g.read_text(str(exported), "content_file") == "edit me\n"


def test_missing_file_and_private_key_content(tmp_path):
    g = gate(tmp_path)
    with pytest.raises(GuardRefusal, match="not found"):
        g.read_text(str(tmp_path / "nope.md"), "content_file")
    key = tmp_path / "notes.txt"
    key.write_text(pem_block("RSA ") + "\n")
    with pytest.raises(GuardRefusal, match="PEM private-key block") as info:
        g.upload_source(str(key), "file_path")
    assert KEY_MATERIAL not in str(info.value)


def test_binary_upload_source_passes(tmp_path):
    blob = tmp_path / "a.png"
    blob.write_bytes(b"\x89PNG\xff\xfe\x00")
    assert gate(tmp_path).upload_source(str(blob), "file_path") == blob.resolve()


# -- B16 -------------------------------------------------------------------------


def test_scratch_export_new_name_each_call_and_modes(tmp_path):
    g = gate(tmp_path)
    a = g.export("body", stem="task-9000000000000000001-body", suffix=".md")
    b = g.export("body", stem="task-9000000000000000001-body", suffix=".md")
    assert a != b
    assert re.fullmatch(r"task-9000000000000000001-body\.[0-9a-f]{8}\.md", a.name)
    assert a.read_text() == "body\n"
    assert mode(a) == 0o600 and mode(g.scratch_dir) == 0o700


def test_stem_is_sanitized_and_token_goes_before_extension(tmp_path):
    g = gate(tmp_path)
    p = g.export("x", stem="../../etc/mail.box", suffix=".json")
    assert p.parent == g.scratch_dir and re.fullmatch(r"mail\.box\.[0-9a-f]{8}\.json", p.name)
    assert safe_stem("..") == "offload" and safe_stem("a\\b") == "b"


def test_output_file_inside_allowed_root(tmp_path):
    out_root = tmp_path / "outputs"
    out_root.mkdir()
    g = gate(tmp_path, output_roots=(out_root.resolve(),))
    target = out_root / "a.md"
    path = g.export("text", stem="x", output_file=str(target))
    assert path == target.resolve() and target.read_text() == "text\n" and mode(target) == 0o600
    with pytest.raises(GuardRefusal, match="Refusing to overwrite"):
        g.export("other", stem="x", output_file=str(target))
    assert target.read_text() == "text\n"


def test_output_file_outside_roots_and_missing_dir(tmp_path):
    g = gate(tmp_path)
    with pytest.raises(GuardRefusal, match="allowed roots") as info:
        g.export("x", stem="x", output_file=str(tmp_path / "elsewhere.md"))
    assert str(g.scratch_dir) in str(info.value)
    with pytest.raises(GuardRefusal, match="Output directory does not exist"):
        g.export("x", stem="x", output_file=str(g.scratch_dir / "no" / "a.md"))
    with pytest.raises(GuardRefusal, match="absolute"):
        g.export("x", stem="x", output_file="rel.md")


def test_output_file_symlink_is_never_followed(tmp_path):
    g = gate(tmp_path)
    g.scratch_dir.mkdir(parents=True)
    victim = g.scratch_dir / "victim.md"
    victim.write_text("keep")
    (g.scratch_dir / "link.md").symlink_to(victim)
    with pytest.raises(GuardRefusal):
        g.export("x", stem="x", output_file=str(g.scratch_dir / "link.md"))
    assert victim.read_text() == "keep"


def test_bytes_written_verbatim(tmp_path):
    p = gate(tmp_path).export(b"\x00\x01no-newline", stem="drivefile-9", suffix=extension_of("a.tar.GZ"))
    assert p.read_bytes() == b"\x00\x01no-newline" and p.name.endswith(".GZ")
    assert extension_of("weird.t x") == "" and extension_of(None) == ""


def test_newline_terminated_is_idempotent():
    assert newline_terminated("a") == "a\n"
    assert newline_terminated("a\n\n") == "a\n\n"
    assert newline_terminated("") == ""
    assert newline_terminated(newline_terminated("a")) == "a\n"


def test_inline_or_offload_threshold(tmp_path):
    g = gate(tmp_path, inline_max_chars=100)
    assert g.inline_or_offload("x" * 100, "task_list-abcdef12") == ("x" * 100, None)
    text, path = g.inline_or_offload("y" * 150, "task_list-abcdef12", tool="task_list")
    assert path is not None and path.read_text() == "y" * 150 + "\n"
    assert text.startswith("Output of 'task_list' was large (150 chars) and saved to: ")
    assert f"Bytes: {path.stat().st_size}" in text and text.endswith("y" * 150)
    _, again = g.inline_or_offload("y" * 150, "task_list-abcdef12")
    assert again != path
    assert g.inline_or_offload("x" * 90, "s", extra_chars=20)[1] is not None
    assert g.should_offload(101) and not g.should_offload(100)


def test_inline_limit_zero_disables(tmp_path):
    g = gate(tmp_path, inline_max_chars=0)
    assert g.inline_or_offload("z" * 100000, "s") == ("z" * 100000, None)
    assert not g.should_offload(10**9)


def test_settings_from_env(tmp_path):
    env = {
        "DOORAY_INLINE_MAX_CHARS": " 0 ",
        "DOORAY_SCRATCH_DIR": str(tmp_path / "s"),
        "DOORAY_OUTPUT_ALLOWED_ROOTS": f"{tmp_path}{os.pathsep}{os.pathsep}",
        "LOG_LEVEL": "debug",
    }
    s = Settings.from_env(env, "tok")
    assert s.inline_max_chars == 0 and s.scratch_dir == (tmp_path / "s").resolve()
    assert s.output_roots == (tmp_path.resolve(),) and s.input_roots == () and s.log_level == "DEBUG"
    assert Settings.from_env({}, "t").inline_max_chars == 25000
    assert Settings.from_env({"LOG_LEVEL": "loud"}, "t").log_level == "INFO"
    with pytest.raises(ValueError, match="DOORAY_INLINE_MAX_CHARS"):
        Settings.from_env({"DOORAY_INLINE_MAX_CHARS": "lots"}, "t")
    assert "tok" not in repr(s)


def test_settings_hosts_default_to_the_public_cloud():
    s = Settings.from_env({}, "t")
    assert (s.api_base, s.imap_host) == ("https://api.dooray.com", "imap.dooray.com")


def test_settings_hosts_from_env():
    env = {"DOORAY_API_BASE": " https://API.gov-dooray.com/ ", "DOORAY_IMAP_HOST": "IMAP.gov-dooray.com"}
    s = Settings.from_env(env, "t")
    assert (s.api_base, s.imap_host) == ("https://api.gov-dooray.com", "imap.gov-dooray.com")


@pytest.mark.parametrize(
    "env, match",
    [
        ({"DOORAY_API_BASE": "http://api.gov-dooray.com"}, "DOORAY_API_BASE"),
        ({"DOORAY_API_BASE": "https://api.gov-dooray.com/v1"}, "DOORAY_API_BASE"),
        ({"DOORAY_API_BASE": "https://user@api.gov-dooray.com"}, "DOORAY_API_BASE"),
        ({"DOORAY_API_BASE": "https://api.gov-dooray.com?x=1"}, "DOORAY_API_BASE"),
        ({"DOORAY_API_BASE": "api.gov-dooray.com"}, "DOORAY_API_BASE"),
        ({"DOORAY_IMAP_HOST": "imap.gov-dooray.com:993"}, "DOORAY_IMAP_HOST"),
        ({"DOORAY_IMAP_HOST": "https://imap.gov-dooray.com"}, "DOORAY_IMAP_HOST"),
    ],
)
def test_settings_refuse_malformed_hosts(env, match):
    with pytest.raises(ValueError, match=match):
        Settings.from_env(env, "t")


# -- B17 -------------------------------------------------------------------------


def test_sweep_removes_only_old_regular_files(tmp_path):
    g = gate(tmp_path)
    d = g.scratch_dir
    d.mkdir(parents=True)
    now = time.time()
    old_t = now - 8 * 86400
    (d / "old.md").write_text("o")
    (d / "new.md").write_text("n")
    sub = d / "sub"
    sub.mkdir()
    (sub / "inner.md").write_text("i")
    outside = tmp_path / "outside.md"
    outside.write_text("keep")
    (d / "link.md").symlink_to(outside)
    for p in (d / "old.md", sub, sub / "inner.md", outside):
        os.utime(p, (old_t, old_t))
    os.utime(d / "new.md", (now - 86400, now - 86400))
    os.utime(d / "link.md", (old_t, old_t), follow_symlinks=False)
    assert g.sweep_scratch(now) == 1
    assert sorted(p.name for p in d.iterdir()) == ["link.md", "new.md", "sub"]
    assert outside.exists() and (sub / "inner.md").exists()


def test_sweep_missing_dir_returns_zero(tmp_path):
    assert gate(tmp_path).sweep_scratch(time.time()) == 0


def test_sweep_throttled_to_once_per_600s(tmp_path):
    clock = [1000.0]
    g = FileGate(make_settings(tmp_path), clock=lambda: clock[0])
    g.sweep_scratch(time.time())
    stale = g.scratch_dir
    stale.mkdir(parents=True)
    old = stale / "old.md"
    old.write_text("o")
    os.utime(old, (time.time() - 8 * 86400,) * 2)
    g.export("x", stem="a")
    assert old.exists()
    clock[0] += 601
    g.export("x", stem="a")
    assert not old.exists()


# -- B18 -------------------------------------------------------------------------


def test_snapshot_name_and_content(tmp_path):
    g = gate(tmp_path)
    stem = snapshot_stem("task-comment", "9000000000000000901")
    assert re.fullmatch(r"force-snapshot-task-comment-[0-9a-f]{10}-\d{8}T\d{6}Z", stem)
    a = g.snapshot("old text", stem, ".md")
    b = g.snapshot("old text", stem, ".md")
    assert a != b and a.read_text() == "old text\n" and mode(a) == 0o600


def test_snapshot_or_none_swallows_failures(tmp_path):
    blocker = tmp_path / "file-not-dir"
    blocker.write_text("x")
    g = gate(tmp_path, scratch_dir=blocker)
    assert g.snapshot_or_none("t", "force-snapshot-x", ".md") is None
