"""Local file gate: reading caller-named input files (B14), writing exports, spills and
snapshots under the allowed roots (B16, B18), and the scratch TTL sweep (B17)."""

from __future__ import annotations

import logging
import os
import re
import secrets
import time
import unicodedata
from collections.abc import Callable
from datetime import UTC, datetime
from hashlib import sha1
from pathlib import Path

from .errors import GuardRefusal
from .safety import credential_path_reason, secret_kind
from .settings import Settings

log = logging.getLogger(__name__)

SCRATCH_TTL = 7 * 24 * 3600
SWEEP_INTERVAL = 600.0
SCAN_HEAD_BYTES = 1 << 20
_SUFFIX = re.compile(r"^(\.[A-Za-z0-9]+)?$")
_EXT_FROM_NAME = re.compile(r"\.([A-Za-z0-9]+)$")
_PREVIEW_CHARS = 500


def newline_terminated(text: str) -> str:
    """Append one newline unless the text is empty or already ends with one (idempotent)."""
    return text if not text or text.endswith("\n") else text + "\n"


def safe_stem(stem: str) -> str:
    """File-name-safe stem: last path component only, control characters removed."""
    last = stem.replace("\\", "/").rsplit("/", 1)[-1]
    last = "".join(c for c in last if not unicodedata.category(c).startswith("C"))
    return "offload" if last in ("", ".", "..") else last


def extension_of(filename: str | None) -> str:
    """'.ext' read from a file name when the extension is plain ASCII alphanumerics, else ''."""
    if not filename:
        return ""
    m = _EXT_FROM_NAME.search(filename)
    return "." + m.group(1) if m else ""


def snapshot_stem(kind: str, target_id: str, when: datetime | None = None) -> str:
    """B18 name stem: force-snapshot-{kind}-{sha1(id)[:10]}-{UTC time}."""
    stamp = (when or datetime.now(UTC)).astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    digest = sha1(str(target_id).encode("utf-8")).hexdigest()[:10]
    return f"force-snapshot-{kind}-{digest}-{stamp}"


def source_notice(path: Path) -> str:
    """B14 (9): the notice a successful write adds after sending content read from a local file."""
    return f"read local file for this write: {path}"


def _within(path: str, root: Path) -> bool:
    base = os.fspath(root)
    return path == base or path.startswith(base.rstrip(os.sep) + os.sep)


class FileGate:
    def __init__(self, settings: Settings, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.settings = settings
        self._clock = clock
        self._last_sweep: float | None = None

    # -- locations ---------------------------------------------------------

    @property
    def scratch_dir(self) -> Path:
        return self.settings.scratch_dir

    def output_roots(self) -> tuple[Path, ...]:
        return (self.scratch_dir, *self.settings.output_roots)

    def _ensure_scratch(self) -> None:
        self.scratch_dir.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(self.scratch_dir, 0o700)
        except OSError:
            pass
        self._maybe_sweep()

    # -- B14: input files ----------------------------------------------------

    def resolve_source(self, path: str, param: str) -> Path:
        """Validate a caller-named input path (B14 1-6) and return its real path. Reads nothing but the
        first MiB for the secret check."""
        expanded = os.path.expanduser(str(path))
        if not os.path.isabs(expanded):
            raise GuardRefusal(
                f"{param}: Path must be absolute (got '{path}'). Pass an absolute local path (a leading ~ is expanded)."
            )
        real = os.path.realpath(expanded)
        reason = credential_path_reason(real)
        if reason:
            raise GuardRefusal(
                f"{param}: Refusing to read '{real}' as upload or body content: {reason}. This server never sends "
                "credential-shaped local files to Dooray."
            )
        roots = self.settings.input_roots
        if roots and not any(_within(real, r) for r in (*roots, self.scratch_dir)):
            allowed = ", ".join(os.fspath(r) for r in (*roots, self.scratch_dir))
            raise GuardRefusal(
                f"{param}: Refusing to read '{real}': DOORAY_INPUT_ALLOWED_ROOTS is set and the path is outside it. "
                f"Allowed roots: [{allowed}]. The operator can add a legitimate source directory to that variable."
            )
        if not os.path.isfile(real):
            raise GuardRefusal(f"{param}: file not found (or not a regular file): '{real}'.")
        try:
            with open(real, "rb") as fh:
                head = fh.read(SCAN_HEAD_BYTES).decode("utf-8", errors="ignore")
        except OSError:
            head = ""
        kind = secret_kind(head, self.settings.token)
        if kind:
            raise GuardRefusal(
                f"{param}: Refusing to read '{real}': its content appears to contain {kind}. This server never sends "
                "private keys or its own API token to Dooray."
            )
        return Path(real)

    def read_source_text(self, path: str, param: str) -> tuple[str, Path]:
        """Validated UTF-8 read: (full text, real path). The trailing newline is kept."""
        real = self.resolve_source(path, param)
        try:
            return real.read_text(encoding="utf-8"), real
        except UnicodeDecodeError:
            raise GuardRefusal(f"{param}: '{real}' is not UTF-8 text.") from None

    def read_text(self, path: str, param: str) -> str:
        return self.read_source_text(path, param)[0]

    def upload_source(self, path: str, param: str) -> Path:
        return self.resolve_source(path, param)

    # -- B16: writes ---------------------------------------------------------

    def _resolve_output(self, output_file: str) -> Path:
        expanded = os.path.expanduser(str(output_file))
        if not os.path.isabs(expanded):
            raise GuardRefusal(
                f"output_file must be an absolute path (got '{output_file}'). A leading ~ is expanded."
            )
        real = os.path.realpath(expanded)
        if not any(_within(real, r) for r in self.output_roots()):
            allowed = ", ".join(os.fspath(r) for r in self.output_roots())
            raise GuardRefusal(
                f"Refusing to write output_file outside the allowed roots: {real}. Allowed roots: [{allowed}]. Use a "
                "path under the scratch directory, or ask the operator to add the directory to "
                "DOORAY_OUTPUT_ALLOWED_ROOTS."
            )
        parent = os.path.dirname(real)
        if not os.path.isdir(parent):
            raise GuardRefusal(f"Output directory does not exist: {parent}.")
        return Path(real)

    def check_output_target(self, output_file: str) -> Path:
        """Validate ``output_file`` before any expensive work: inside the roots, parent exists, file absent."""
        target = self._resolve_output(output_file)
        if os.path.lexists(target):
            raise GuardRefusal(
                f"Refusing to overwrite the existing file {target}. Choose a path that does not exist yet."
            )
        return target

    def _write_new(self, target: Path, payload: bytes) -> None:
        # Last-moment root check inside the write itself, whoever assembled the path.
        if not any(_within(os.fspath(target), r) for r in self.output_roots()):
            raise GuardRefusal(f"Refusing to write outside the allowed roots: {target}.")
        try:
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        except FileExistsError:
            raise GuardRefusal(
                f"Refusing to overwrite the existing file {target}. Choose a path that does not exist yet."
            ) from None
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(payload)
        finally:
            try:
                os.chmod(target, 0o600)
            except OSError:
                pass

    def export(self, data: str | bytes, *, stem: str, suffix: str = "", output_file: str | None = None) -> Path:
        """Write ``data`` to a new file and return its path. Text is UTF-8 and newline-terminated; bytes are
        written unchanged. With ``output_file`` the caller's path is used (allowed roots, must not exist);
        otherwise a fresh scratch name ``{stem}.{hex8}{suffix}``."""
        payload = data if isinstance(data, bytes) else newline_terminated(data).encode("utf-8")
        if output_file:
            target = self._resolve_output(output_file)
            self._maybe_sweep()
        else:
            if not _SUFFIX.match(suffix):
                suffix = ""
            self._ensure_scratch()
            target = self.scratch_dir / f"{safe_stem(stem)}.{secrets.token_hex(4)}{suffix}"
        self._write_new(target, payload)
        return target

    def inline_or_offload(
        self, text: str, stem: str, *, suffix: str = ".json", tool: str | None = None, extra_chars: int = 0
    ) -> tuple[str, Path | None]:
        """B16-2 spill: when ``len(text) + extra_chars`` exceeds the inline limit, save ``text`` to a new
        scratch file and return a pointer instead. A limit of 0 or less disables this."""
        limit = self.settings.inline_max_chars
        if limit <= 0 or len(text) + extra_chars <= limit:
            return text, None
        path = self.export(text, stem=stem, suffix=suffix)
        size = path.stat().st_size
        label = tool or stem
        pointer = (
            f"Output of '{label}' was large ({len(text)} chars) and saved to: {path}. Bytes: {size}. "
            f"Preview: {text[:_PREVIEW_CHARS]}"
        )
        return pointer, path

    def should_offload(self, n_chars: int) -> bool:
        """True when a body of ``n_chars`` exceeds the inline limit (B16-2 (2)); False when disabled."""
        limit = self.settings.inline_max_chars
        return limit > 0 and n_chars > limit

    # -- B18 -----------------------------------------------------------------

    def snapshot(self, text: str, stem: str, suffix: str = ".txt") -> Path:
        """Save content about to be overwritten under a fresh scratch name. Raises on failure."""
        return self.export(text, stem=stem, suffix=suffix)

    def snapshot_or_none(self, text: str, stem: str, suffix: str = ".txt") -> Path | None:
        """Best-effort snapshot: logs and returns None instead of raising."""
        try:
            return self.snapshot(text, stem, suffix)
        except Exception:  # noqa: BLE001 - snapshots must never block the write they protect
            log.warning("force snapshot could not be saved", exc_info=True)
            return None

    # -- B17 -----------------------------------------------------------------

    def sweep_scratch(self, now: float) -> int:
        """Delete regular files directly under the scratch dir whose mtime is older than 7 days.
        Never follows or deletes symlinks, never enters subdirectories, never raises."""
        self._last_sweep = self._clock()
        cutoff = now - SCRATCH_TTL
        removed = 0
        try:
            entries = list(os.scandir(self.scratch_dir))
        except OSError:
            return 0
        for entry in entries:
            try:
                if entry.is_symlink() or not entry.is_file(follow_symlinks=False):
                    continue
                if entry.stat(follow_symlinks=False).st_mtime < cutoff:
                    os.unlink(entry.path)
                    removed += 1
            except OSError:
                continue
        return removed

    def _maybe_sweep(self) -> None:
        if self._last_sweep is not None and self._clock() - self._last_sweep < SWEEP_INTERVAL:
            return
        try:
            self.sweep_scratch(time.time())
        except Exception:  # noqa: BLE001
            log.warning("scratch sweep failed", exc_info=True)
