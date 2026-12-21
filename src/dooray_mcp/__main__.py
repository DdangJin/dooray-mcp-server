"""Entry point: ``dooray-mcp-server`` / ``python -m dooray_mcp`` (stdio transport)."""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time

from .auth import missing_token_message, resolve_token
from .settings import Settings

log = logging.getLogger("dooray_mcp")


async def _serve(settings: Settings, files) -> None:
    from mcp.server.stdio import stdio_server

    from .app import build_server
    from .context import Context
    from .http import DoorayHttp
    from .ledger import Ledger

    http = DoorayHttp(settings)
    ctx = Context(settings=settings, http=http, ledger=Ledger(), files=files)
    server = build_server(ctx)
    try:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(read_stream, write_stream, server.create_initialization_options())
    finally:
        await http.aclose()


def main() -> None:
    found = resolve_token(os.environ)
    if not found:
        sys.stderr.write(missing_token_message(os.environ) + "\n")
        sys.exit(1)
    try:
        settings = Settings.from_env(os.environ, found)
    except ValueError as exc:
        sys.stderr.write(f"dooray-mcp: invalid setting: {exc}\n")
        sys.exit(1)
    logging.basicConfig(
        stream=sys.stderr, level=settings.log_level, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )

    from .files import FileGate

    files = FileGate(settings)
    try:
        removed = files.sweep_scratch(time.time())
        if removed:
            log.info("removed %d expired scratch file(s)", removed)
    except Exception:  # noqa: BLE001 - the sweep must never block start-up
        log.warning("scratch sweep failed", exc_info=True)

    import dooray_mcp.tools  # noqa: F401 - registers every tool module

    try:
        asyncio.run(_serve(settings, files))
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
