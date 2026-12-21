"""Start the real server over stdio and talk to it with the MCP client."""

import asyncio
import os
import sys

from mcp.client.session import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from test_catalogue import CATALOGUE


async def _roundtrip(tmp_path):
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOORAY_")}
    env["DOORAY_API_TOKEN"] = "test"
    env["DOORAY_SCRATCH_DIR"] = str(tmp_path / "scratch")
    params = StdioServerParameters(command=sys.executable, args=["-m", "dooray_mcp"], env=env)
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        tools = await session.list_tools()
        now = await session.call_tool("time_now", {})
    return init, tools, now


def test_stdio_roundtrip(tmp_path):
    init, tools, now = asyncio.run(_roundtrip(tmp_path))
    assert init.server_info.name == "dooray-mcp"
    assert init.instructions
    assert {t.name for t in tools.tools} == set(CATALOGUE)
    assert len(tools.tools) == len(CATALOGUE)
    assert now.is_error is False
