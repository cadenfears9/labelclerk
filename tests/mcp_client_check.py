"""Real MCP client check with the official Python SDK (pip 'mcp', in .venv-test). Run: .venv-test/bin/python tests/mcp_client_check.py"""
import asyncio, sys, json
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.client.streamable_http import streamable_http_client

def SC(r):
    return getattr(r, 'structured_content', None) or getattr(r, 'structuredContent', None)

async def exercise(s, label):
    init = await s.initialize()
    tools = await s.list_tools()
    r1 = await s.call_tool("search_substances", {"query": "lactase", "dataset": "GRASNotices", "limit": 3})
    r2 = await s.call_tool("get_gras_notice", {"grn": "GRN 001232", "include_letter_text": True, "max_chars": 600})
    r3 = await s.call_tool("list_datasets", {})
    r4 = await s.call_tool("recent_changes", {"limit": 5})
    r5 = await s.call_tool("get_record", {"dataset": "FoodSubstances", "record_id": "SUCROSE"})
    sc = SC(r1)
    print(label, "| protocol", getattr(init,'protocol_version',None) or init.protocolVersion, "| server", (getattr(init,'server_info',None) or init.serverInfo).name, "| tools", sorted(t.name for t in tools.tools))
    print("  search total", sc["total"], "| gras letters", len(SC(r2)["letters"]), "| datasets", len(SC(r3)["datasets"]),
          "| latest GRAS", SC(r4)["latest_gras_decisions"][0]["grn"], "| sucrose CAS", SC(r5)["record"]["cas_number"],
          "| errors", [r.is_error if hasattr(r,'is_error') else r.isError for r in (r1, r2, r3, r4, r5)])

async def main():
    async with streamable_http_client(sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8787/mcp") as t:
        r, w = t[0], t[1]
        async with ClientSession(r, w) as s:
            await exercise(s, "streamable-http")
    params = StdioServerParameters(command="python3", args=["-m", "fdaapi.mcp"], cwd=str(__import__("pathlib").Path(__file__).resolve().parent.parent))
    async with stdio_client(params) as (r, w):
        async with ClientSession(r, w) as s:
            await exercise(s, "stdio")

asyncio.run(main())
