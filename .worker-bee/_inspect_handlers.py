import inspect

import mcp.server.auth.handlers.authorize as az
import mcp.server.auth.handlers.register as rg
import mcp.server.auth.handlers.token as tk
import mcp.server.auth.routes as rt

print("=== authorize handler ===")
print(inspect.getsource(az))
print("=== register handler ===")
print(inspect.getsource(rg))
