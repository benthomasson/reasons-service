import inspect

import mcp.server.transport_security as ts
import mcp.server.fastmcp.server as fms
import mcp.server.auth.settings as aus
import mcp.shared.auth as sa

print("=== transport_security.py ===")
print(inspect.getsource(ts))
print("=== FastMCP init sig ===")
print(inspect.signature(fms.FastMCP.__init__))
print("=== streamable_http_app source ===")
print(inspect.getsource(fms.FastMCP.streamable_http_app))
