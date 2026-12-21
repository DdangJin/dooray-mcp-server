"""Operator settings read once from the environment at start-up."""

from __future__ import annotations

import os
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_API_BASE = "https://api.dooray.com"
DEFAULT_INLINE_MAX_CHARS = 25000
_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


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
    imap_username: str | None = None
    imap_password: str | None = field(default=None, repr=False)
    log_level: str = "INFO"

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
            inline_max_chars=inline_max,
            scratch_dir=resolve_dir(scratch) if scratch else default_scratch_dir(),
            output_roots=_roots(_clean(env, "DOORAY_OUTPUT_ALLOWED_ROOTS")),
            input_roots=_roots(_clean(env, "DOORAY_INPUT_ALLOWED_ROOTS")),
            imap_username=_clean(env, "DOORAY_IMAP_USERNAME"),
            imap_password=pw,
            log_level=level if level in _LOG_LEVELS else "INFO",
        )
