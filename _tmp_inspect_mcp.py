import inspect

from mcp.server.auth.handlers.authorize import AuthorizationHandler

src = inspect.getsource(AuthorizationHandler)
print(src[:16000])
