"""Process-memory record of reads (read marks) and refused payloads (replay block).

Entries may expire: ``remember(..., ttl=seconds)``; ``recall`` returns None once an entry is
past its expiry. Time comes from a monotonic clock that tests can inject."""

from __future__ import annotations

import hashlib
import json
import time
from collections.abc import Callable
from typing import Any

READ_MARK_TTL = 1800.0
REJECTION_TTL = 1800.0


def sha256_hex(text: str | None) -> str:
    """Lower-case hex sha256 of the UTF-8 text (None counts as the empty string)."""
    return hashlib.sha256((text or "").encode("utf-8")).hexdigest()


def _canonical(value: Any) -> str:
    if isinstance(value, dict):
        inner = ",".join(f"{json.dumps(str(k), ensure_ascii=False)}:{_canonical(v)}" for k, v in sorted(value.items()))
        return "{" + inner + "}"
    if isinstance(value, (list, tuple, set, frozenset)):
        return "[" + ",".join(sorted(_canonical(v) for v in value)) + "]"
    return json.dumps(value, ensure_ascii=False, default=str)


def collection_digest(value: Any) -> str:
    """Order-insensitive digest of a list/dict structure (lists are compared as multisets)."""
    return sha256_hex(_canonical(value))


class Ledger:
    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._items: dict[tuple[str, str], tuple[Any, float | None]] = {}
        self._rejections: dict[str, tuple[str, float | None]] = {}

    def _deadline(self, ttl: float | None) -> float | None:
        return None if ttl is None else self._clock() + ttl

    def _alive(self, deadline: float | None) -> bool:
        return deadline is None or self._clock() < deadline

    def remember(self, kind: str, key: str, value: Any, ttl: float | None = None) -> None:
        """Store ``value``; ``ttl`` seconds until it expires (None: kept for the process lifetime)."""
        self._items[(kind, key)] = (value, self._deadline(ttl))

    def recall(self, kind: str, key: str) -> Any | None:
        entry = self._items.get((kind, key))
        if entry is None:
            return None
        value, deadline = entry
        if not self._alive(deadline):
            del self._items[(kind, key)]
            return None
        return value

    def forget(self, kind: str, key: str) -> None:
        self._items.pop((kind, key), None)

    def note_rejection(self, key: str, digest: str, ttl: float | None = REJECTION_TTL) -> None:
        """Remember the digest of a payload refused as stale (one digest per key, the last wins)."""
        self._rejections[key] = (digest, self._deadline(ttl))

    def is_replay(self, key: str, digest: str) -> bool:
        entry = self._rejections.get(key)
        if entry is None:
            return False
        stored, deadline = entry
        if not self._alive(deadline):
            del self._rejections[key]
            return False
        return stored == digest

    def clear_rejections(self, key: str) -> None:
        self._rejections.pop(key, None)
