import asyncio
import os
import sys

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///data/reasons.db")
sys.path.insert(0, "/tmp/fix-issue-da_ec5_y/repo")

import httpx

import reasons_service.mcp as m


async def run():
    old = m._shared_client()
    await m._close_shared_client()
    new = m._shared_client()
    print("inside run: new is_closed =", new.is_closed, "| _client is new?", m._client is new)
    await m._close_shared_client()
    return old, new


m._client = None
old, new = asyncio.run(run())
print("module _client after:", m._client)
print("new is_closed after loop closed:", new.is_closed)

# So is_closed flips once the loop that created the client is closed!
# Confirm: create a client on one loop, check on another.
async def mk():
    c = httpx.AsyncClient()
    return c


c1 = asyncio.run(mk())
print("c1 is_closed (its loop gone):", c1.is_closed)
