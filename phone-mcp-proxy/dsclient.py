import asyncio
from mcp import ClientSession
from mcp.client.streamable_http import streamablehttp_client
async def _run(url, headers, fn):
    async with streamablehttp_client(url, headers=headers) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize(); return await fn(s)
def list_tools(url, headers=None):
    async def f(s): return (await s.list_tools()).tools
    return asyncio.run(_run(url, headers or {}, f))
def call_tool(url, name, args, headers=None):
    async def f(s):
        r = await s.call_tool(name, args)
        return ''.join(getattr(c, 'text', '') for c in r.content), bool(r.isError)
    return asyncio.run(_run(url, headers or {}, f))
