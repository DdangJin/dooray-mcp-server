"""B15 outbound secret scan, B19-1 id characters, B14-3 credential paths, B19-2/B20 URL checks."""

import pytest
from conftest import pem_block

from dooray_mcp.errors import GuardRefusal
from dooray_mcp.safety import (
    check_id,
    credential_path_reason,
    is_credential_path,
    reject_suspicious_url,
    reject_untrusted_host,
    scan_outbound,
    trusted_hosts,
)


def pem(kind: str = "RSA ") -> str:
    return pem_block(kind)


def long_token() -> str:
    return "0123456789" + "abcdef" + "0123"


@pytest.mark.parametrize("kind", ["", "RSA ", "EC ", "OPENSSH ", "ENCRYPTED "])
def test_pem_private_key_is_refused_anywhere_in_payload(kind):
    payload = {"body": {"content": "intro"}, "list": ["ok", {"deep": pem(kind)}]}
    with pytest.raises(GuardRefusal, match="a PEM private-key block"):
        scan_outbound(payload, None)


def test_pgp_private_block_and_bytes_are_scanned():
    block = pem_block("PGP ", label="PRIVATE KEY BLOCK")
    with pytest.raises(GuardRefusal):
        scan_outbound([block.encode()], None)


def test_marker_without_key_material_and_public_blocks_pass():
    scan_outbound({"c": "explaining the header: " + pem_block("", material=False).split("\n")[0]}, None)
    scan_outbound({"c": pem_block("", label="CERTIFICATE")}, None)
    scan_outbound({"c": pem_block("PGP ", label="PUBLIC KEY BLOCK")}, None)


def test_own_token_is_refused_only_when_long_enough():
    secret = long_token()
    with pytest.raises(GuardRefusal, match="own Dooray API token") as info:
        scan_outbound({"content": f"x {secret} y"}, secret)
    assert secret not in str(info.value)
    scan_outbound({"content": "the word test appears"}, "test")


def test_keys_are_not_scanned():
    secret = long_token()
    scan_outbound({secret: "value"}, secret)


@pytest.mark.parametrize(
    "value, reason",
    [
        ("../x", "'/'"),
        ("9?x=1", "'?'"),
        ("9#a", "'#'"),
        ("9\\a", "backslash"),
        ("9%2f", "'%'"),
        ("9 1", "whitespace"),
        ("9\u200b", "control character"),
        ("..", "only of dots"),
        (".", "only of dots"),
    ],
)
def test_check_id_rejects_path_characters(value, reason):
    with pytest.raises(GuardRefusal, match="channel_id") as info:
        check_id("channel_id", value, tool="message_send")
    assert reason in str(info.value)
    assert str(info.value).startswith("message_send: ")


@pytest.mark.parametrize("value", ["9000000000000000701-20261221T000000Z", "a:b+c.d", 9000000000000000001, ["1", 2]])
def test_check_id_accepts_plain_ids(value):
    check_id("event_id", value)


@pytest.mark.parametrize("value", [True, 1.5, {"id": "1"}, None])
def test_check_id_rejects_other_types(value):
    with pytest.raises(GuardRefusal, match="string or an integer"):
        check_id("file_id", value)


def test_check_id_list_element_name_and_url_hint():
    with pytest.raises(GuardRefusal, match=r"tag_id\[1\]"):
        check_id("tag_id", ["1", "a/b"])
    with pytest.raises(GuardRefusal, match="does not take a URL"):
        check_id("project_id", "https://example.dooray.com/x")


@pytest.mark.parametrize(
    "path",
    [
        "/home/u/.ssh/config",
        "/home/u/.AWS/config",
        "/tmp/work/.ENV",
        "/tmp/.doorayrc",
        "/tmp/id_ed25519",
        "/tmp/server.PEM",
        "/tmp/store.jks",
        "/proc/self/environ",
        "/tmp/claude_desktop_config.json",
    ],
)
def test_credential_paths(path):
    assert is_credential_path(path)


@pytest.mark.parametrize("path", ["/tmp/work/.env.example", "/tmp/credentials-report.md", "/tmp/notes/pem.txt"])
def test_non_credential_paths(path):
    assert credential_path_reason(path) is None


@pytest.mark.parametrize(
    "url",
    [
        "/wiki/v1/wikis/1/pages/2/../../x",
        "/project/v1/posts/1#frag",
        "/project/v1/posts/%2e%2e/x",
        "/project/v1/posts/1%2F2",
        "https://file-api.dooray.com/f/%2e%2e%2fadmin",
        "/a/%25252525252e",
    ],
)
def test_suspicious_urls(url):
    with pytest.raises(GuardRefusal, match="suspicious"):
        reject_suspicious_url(url)


def test_normal_paths_pass():
    reject_suspicious_url("/drive/v1/drives/1/files/2")
    reject_suspicious_url("https://file-api.dooray.com/download/abc")


@pytest.mark.parametrize(
    "url, match",
    [
        ("http://file-api.dooray.com/x", "not https"),
        ("https://file-api.dooray.com.attacker.example/x", "host"),
        ("https://evil-dooray.com/x", "host"),
        ("https://example.dooray.com/x", "host"),
    ],
)
def test_untrusted_redirects(url, match):
    with pytest.raises(GuardRefusal, match=match):
        reject_untrusted_host(url, trusted_hosts("https://api.dooray.com"))


def test_trusted_redirect_hosts():
    allowed = trusted_hosts("https://api.dooray.com")
    reject_untrusted_host("https://file-api.dooray.com/x", allowed)
    reject_untrusted_host("https://API.dooray.com./x", allowed)


@pytest.mark.parametrize(
    "base, hosts",
    [
        ("https://api.dooray.com", {"api.dooray.com", "file-api.dooray.com"}),
        ("https://api.gov-dooray.com", {"api.gov-dooray.com", "file-api.gov-dooray.com"}),
        ("https://API.Dooray.CO.KR", {"api.dooray.co.kr", "file-api.dooray.co.kr"}),
        ("https://dooray.example.com", {"dooray.example.com"}),
        ("https://10.0.0.5:8443", {"10.0.0.5"}),
    ],
)
def test_trusted_hosts_follow_the_api_base(base, hosts):
    assert trusted_hosts(base) == frozenset(hosts)


def test_a_non_default_api_base_does_not_trust_the_default_file_server():
    allowed = trusted_hosts("https://api.gov-dooray.com")
    reject_untrusted_host("https://file-api.gov-dooray.com/x", allowed)
    with pytest.raises(GuardRefusal, match="file-api.gov-dooray.com"):
        reject_untrusted_host("https://file-api.dooray.com/x", allowed)
