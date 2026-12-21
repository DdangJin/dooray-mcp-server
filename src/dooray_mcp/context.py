"""Per-process state handed to every tool handler."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .files import FileGate
from .http import DoorayHttp
from .ledger import Ledger
from .settings import Settings


@dataclass
class Context:
    settings: Settings
    http: DoorayHttp
    ledger: Ledger
    files: FileGate
    # The mail domain's IMAP connection factory. None in production: mail tools then build the
    # real factory from ``settings``. Tests inject a fake factory here.
    imap: Any = None
