"""Throwaway introspection helper: inspect FastMCP json_response plumbing."""

import inspect

from mcp.server.fastmcp import FastMCP

m = FastMCP("introspect", stateless_http=True, json_response=False, streamable_http_path="/")
attrs = {a: getattr(m, a) for a in dir(m) if "json" in a.lower() or "stateless" in a.lower()}
print("attrs:", attrs)

src = inspect.getsource(type(m).streamable_http_app)
print("--- streamable_http_app source ---")
print(src)

init_src = inspect.getsource(type(m).__init__)
print("--- __init__ lines mentioning json/stateless ---")
for line in init_src.splitlines():
    if "json" in line or "stateless" in line:
        print(line)
