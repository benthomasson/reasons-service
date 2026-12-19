"""Throwaway introspection helper 2: how json_response affects progress/keepalive."""

import inspect

from mcp.server.streamable_http import StreamableHTTPASGIApp, StreamableHTTPSessionManager

print("=== StreamableHTTPSessionManager.__init__ signature ===")
print(inspect.signature(StreamableHTTPSessionManager.__init__))

src = inspect.getsource(StreamableHTTPASGIApp.handle_stream)
print("=== StreamableHTTPASGIApp.handle_stream: lines mentioning json_response/sse ===")
for line in src.splitlines():
    if "json" in line.lower() or "sse" in line.lower() or "keep" in line.lower():
        print(line)

print()
print("=== Context.report_progress ===")
from mcp.server.fastmcp import Context
print(inspect.getsource(Context.report_progress))
