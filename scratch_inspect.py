import inspect

from mcp.server.auth.handlers import authorize, token, register

print("=== AuthorizationHandler ===")
print(inspect.getsource(authorize))
