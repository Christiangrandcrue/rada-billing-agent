"""Проверка подключения к MCP ЮKassa: список инструментов и их параметры.

    MCP_TOKEN_FILE=~/.yk_mcp_token python -m scripts.mcp_probe
"""
import asyncio
import json
import sys

import aiohttp

from rada.config import Settings
from rada.mcp_client import McpClient


async def main() -> None:
    s = Settings.from_env()
    async with aiohttp.ClientSession() as http:
        mcp = McpClient(s.mcp_url, s.mcp_token, http)
        await mcp.connect()
        if len(sys.argv) > 2:
            print(json.dumps(await mcp.call(sys.argv[1], json.loads(sys.argv[2])), ensure_ascii=False, indent=1)[:4000])
            return
        for name, tool in sorted(mcp.tools.items()):
            print("==", name)
            print((tool.get("description") or "")[:400])
            print(json.dumps(tool.get("inputSchema", {}), ensure_ascii=False)[:3000])


if __name__ == "__main__":
    asyncio.run(main())
