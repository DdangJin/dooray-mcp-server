"""Input and output safety checks: id path characters (B19), outbound secrets (B15),
credential-shaped local paths (B14) and URL / redirect host checks (B19-2, B20)."""

from __future__ import annotations

import os
import re
import unicodedata
from collections.abc import Iterable
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit

from .errors import GuardRefusal

# ---------------------------------------------------------------------------
# B19-1: ids that end up in a URL path


def _id_problem(value: str) -> str | None:
    if value and set(value) == {"."}:
        return "consists only of dots"
    for ch in value:
        if ch == "/":
            return "contains '/' (slash)"
        if ch == "?":
            return "contains '?'"
        if ch == "#":
            return "contains '#'"
        if ch == "\\":
            return "contains a backslash"
        if ch == "%":
            return "contains '%'"
        if ch.isspace():
            return "contains whitespace"
        if unicodedata.category(ch).startswith("C"):
            return "contains a control character"
    return None


def _preview(value: str, limit: int = 60) -> str:
    cleaned = "".join(" " if (c.isspace() or unicodedata.category(c).startswith("C")) else c for c in value)
    return cleaned if len(cleaned) <= limit else cleaned[:limit] + "..."


def check_id(param: str, value: object, *, tool: str = "", url_accepted: bool = False) -> None:
    """Refuse an id argument that is not a plain path-safe id (B19-1).

    Accepts a string, an int (not bool) or a list of those. ``url_accepted`` only changes the
    hint in the message (the URL itself must have been unwrapped by the caller first)."""
    prefix = f"{tool}: " if tool else ""
    if isinstance(value, list):
        for index, item in enumerate(value):
            check_id(f"{param}[{index}]", item, tool=tool, url_accepted=url_accepted)
        return
    if isinstance(value, bool) or not isinstance(value, (str, int)):
        raise GuardRefusal(
            f"{prefix}argument '{param}' must be a plain Dooray id, a string or an integer (a list of them where "
            f"the tool takes several), but got {type(value).__name__}. No request was sent."
        )
    if isinstance(value, int):
        return
    problem = _id_problem(value)
    if problem is None:
        return
    if url_accepted:
        hint = "the numeric id, or a full Dooray URL"
    elif "://" in value:
        hint = "the bare numeric id; this tool does not take a URL"
    else:
        hint = "only the numeric id (the one a list or search tool returned)"
    raise GuardRefusal(
        f"{prefix}argument '{param}' must be a plain Dooray id, but '{_preview(value)}' {problem}. Ids are placed "
        f"into the API URL path as they are, so a value like this would address a different endpoint; no request "
        f"was sent. Pass {hint}."
    )


# ---------------------------------------------------------------------------
# B15: secrets in outbound content

_PEM_MARKER = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")
_KEY_MATERIAL = re.compile(r"[A-Za-z0-9+/]{40,}")
_PEM_WINDOW = 2000
MIN_TOKEN_LEN = 16


def secret_kind(text: str, token: str | None) -> str | None:
    """Name the kind of secret found in ``text`` (never the value), or None."""
    for marker in _PEM_MARKER.finditer(text):
        window = text[marker.end() : marker.end() + _PEM_WINDOW]
        if _KEY_MATERIAL.search(window):
            return "a PEM private-key block"
    if token and len(token) >= MIN_TOKEN_LEN and token in text:
        return "this server's own Dooray API token"
    return None


def _strings(payload: Any) -> Iterable[str]:
    if isinstance(payload, str):
        yield payload
    elif isinstance(payload, (bytes, bytearray)):
        yield bytes(payload).decode("utf-8", errors="ignore")
    elif isinstance(payload, dict):
        for item in payload.values():
            yield from _strings(item)
    elif isinstance(payload, (list, tuple, set, frozenset)):
        for item in payload:
            yield from _strings(item)


def scan_outbound(payload: Any, token: str | None) -> None:
    """Refuse to send ``payload`` if any string value in it carries a secret (B15). Keys are not inspected."""
    for text in _strings(payload):
        kind = secret_kind(text, token)
        if kind:
            raise GuardRefusal(
                f"Refusing to send content: it appears to contain {kind}. This server never forwards private keys "
                "or its own token as Dooray content, and nothing was sent."
            )


# ---------------------------------------------------------------------------
# B14-3: credential-shaped local paths

_CRED_DIRS = frozenset({".ssh", ".aws", ".gnupg", ".kube", ".docker"})
_CRED_NAMES = frozenset(
    {
        ".env",
        ".netrc",
        ".pgpass",
        ".git-credentials",
        ".doorayrc",
        ".npmrc",
        ".pypirc",
        ".htpasswd",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "credentials",
        ".mcp.json",
        "claude_desktop_config.json",
    }
)
_CRED_EXTS = frozenset({".pem", ".p12", ".pfx", ".keystore", ".jks"})


def credential_path_reason(path: str | os.PathLike[str]) -> str | None:
    """Why a (resolved) path looks like a credential file, or None. Case-insensitive, whole components only."""
    text = os.fspath(path)
    if text == "/proc" or text.startswith("/proc/"):
        return "path is under /proc"
    parts = [p for p in Path(text).parts if p not in ("/", "")]
    for part in parts[:-1]:
        if part.casefold() in _CRED_DIRS:
            return f"path passes through a credential directory ({part})"
    if not parts:
        return None
    name = parts[-1]
    folded = name.casefold()
    if folded in _CRED_DIRS:
        return f"path is a credential directory ({name})"
    if folded in _CRED_NAMES:
        return f"file name '{name}' is a known credential file"
    dot = folded.rfind(".")
    if dot > 0 or (dot == 0 and folded.count(".") > 1):
        ext = folded[dot:]
        if ext in _CRED_EXTS:
            return f"extension '{ext}' is a known key or keystore format"
    return None


def is_credential_path(path: str | os.PathLike[str]) -> bool:
    return credential_path_reason(path) is not None


# ---------------------------------------------------------------------------
# B19-2 / B20: URL checks used by the HTTP layer

_ENCODED_BAD = re.compile(r"%(?:2e|2f|5c)", re.IGNORECASE)


def reject_suspicious_url(url: str) -> None:
    """Refuse a request path or redirect URL that could step outside the intended endpoint."""
    if _ENCODED_BAD.search(url):
        raise GuardRefusal(f"Refusing a suspicious URL (encoded '.', '/' or '\\'): {_preview(url, 120)}")
    decoded = url
    for _ in range(3):
        nxt = unquote(decoded)
        if nxt == decoded:
            break
        decoded = nxt
    else:
        if unquote(decoded) != decoded:
            raise GuardRefusal(f"Refusing a suspicious URL (still changes after 3 rounds of percent-decoding): "
                               f"{_preview(url, 120)}")
    if ".." in decoded or "#" in decoded or "\\" in decoded:
        raise GuardRefusal(f"Refusing a suspicious URL ('..', '#' or '\\' after decoding): {_preview(url, 120)}")


def url_host(url: str) -> str:
    host = urlsplit(url).hostname or ""
    return unquote(host).rstrip(".").lower()


def trusted_hosts(api_base: str) -> frozenset[str]:
    """Hosts that may receive the token on a redirect: the API host, plus ``file-api.<domain>`` when the API host
    is ``api.<domain>``. Only the sibling file server is added, never the whole domain, so a tenant name under
    the same domain is still refused."""
    host = url_host(api_base)
    hosts = {host}
    if host.startswith("api.") and "." in host[4:]:
        hosts.add("file-api." + host[4:])
    return frozenset(hosts)


def reject_untrusted_host(url: str, allowed: Iterable[str]) -> None:
    """Refuse to carry the token to ``url`` unless it is https on an allowed host (B20-4, D12)."""
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise GuardRefusal(
            f"Refusing to follow the redirect: scheme '{parts.scheme}' is not https, and the request carries the "
            "API token."
        )
    host = url_host(url)
    trusted = sorted({h.rstrip(".").lower() for h in allowed if h})
    if host not in trusted:
        raise GuardRefusal(
            f"Refusing to follow the redirect to host '{_preview(host, 80)}': only {' and '.join(trusted)} "
            "(derived from DOORAY_API_BASE) are trusted."
        )
