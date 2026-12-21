"""Operator settings read once from the environment at start-up."""

from __future__ import annotations

import os
import re
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit

DEFAULT_API_BASE = "https://api.dooray.com"
DEFAULT_IMAP_HOST = "imap.dooray.com"
DEFAULT_INLINE_MAX_CHARS = 25000
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"^(?=.{{1,253}}$){_LABEL}(?:\.{_LABEL})*$")


def _api_base(value: str | None) -> str:
    """``https://host[:port]`` with no path, query, fragment or credentials; the token is sent there."""
    if value is None:
        return DEFAULT_API_BASE
    bad = ValueError(
        f"DOORAY_API_BASE must be an https origin such as https://api.dooray.com (no path, query or credentials), "
        f"got {value!r}"
    )
    try:
        parts = urlsplit(value)
        port = parts.port
    except ValueError:
        raise bad from None
    host = (parts.hostname or "").lower()
    if (
        parts.scheme.lower() != "https"
        or not _HOSTNAME.match(host)
        or parts.username is not None
        or parts.path not in ("", "/")
        or parts.query
        or parts.fragment
    ):
        raise bad
    return f"https://{host}" + (f":{port}" if port is not None else "")


def _imap_host(value: str | None) -> str:
    if value is None:
        return DEFAULT_IMAP_HOST
    host = value.lower()
    if not _HOSTNAME.match(host):
        raise ValueError(f"DOORAY_IMAP_HOST must be a bare host name such as imap.dooray.com, got {value!r}")
    return host


def _clean(env: Mapping[str, str], name: str) -> str | None:
    value = env.get(name)
    if value is None:
        return None
    value = value.strip()
    return value or None


def resolve_dir(value: str) -> Path:
    """Expand ``~`` and return the absolute, symlink-free form of a directory setting."""
    return Path(os.path.realpath(os.path.expanduser(value)))


def _roots(value: str | None) -> tuple[Path, ...]:
    if not value:
        return ()
    out: list[Path] = []
    for piece in value.split(os.pathsep):
        piece = piece.strip()
        if piece:
            out.append(resolve_dir(piece))
    return tuple(out)


def default_scratch_dir() -> Path:
    return resolve_dir(os.path.join(tempfile.gettempdir(), "dooray-mcp"))


@dataclass(frozen=True)
class Settings:
    token: str = field(repr=False)
    api_base: str = DEFAULT_API_BASE
    inline_max_chars: int = DEFAULT_INLINE_MAX_CHARS
    scratch_dir: Path = field(default_factory=default_scratch_dir)
    output_roots: tuple[Path, ...] = ()
    input_roots: tuple[Path, ...] = ()
    imap_host: str = DEFAULT_IMAP_HOST
    imap_username: str | None = None
    imap_password: str | None = field(default=None, repr=False)
    log_level: str = "INFO"
    issue_prompt: bool = True

    @classmethod
    def from_env(cls, env: Mapping[str, str], token: str) -> Settings:
        raw_max = _clean(env, "DOORAY_INLINE_MAX_CHARS")
        if raw_max is None:
            inline_max = DEFAULT_INLINE_MAX_CHARS
        else:
            try:
                inline_max = int(raw_max)
            except ValueError:
                raise ValueError(f"DOORAY_INLINE_MAX_CHARS must be an integer, got {raw_max!r}") from None

        scratch = _clean(env, "DOORAY_SCRATCH_DIR")
        level = (_clean(env, "LOG_LEVEL") or "INFO").upper()
        pw = env.get("DOORAY_IMAP_PASSWORD")
        return cls(
            token=token,
            api_base=_api_base(_clean(env, "DOORAY_API_BASE")),
            imap_host=_imap_host(_clean(env, "DOORAY_IMAP_HOST")),
            inline_max_chars=inline_max,
            scratch_dir=resolve_dir(scratch) if scratch else default_scratch_dir(),
            output_roots=_roots(_clean(env, "DOORAY_OUTPUT_ALLOWED_ROOTS")),
            input_roots=_roots(_clean(env, "DOORAY_INPUT_ALLOWED_ROOTS")),
            imap_username=_clean(env, "DOORAY_IMAP_USERNAME"),
            imap_password=pw,
            log_level=level if level in _LOG_LEVELS else "INFO",
            issue_prompt=(_clean(env, "DOORAY_MCP_ISSUE_PROMPT") or "1").lower() not in ("0", "false", "no", "off"),
        )
