import inspect

from mcp.server.auth import routes as routes_pkg

src = inspect.getsource(routes_pkg)
idx = src.find("load_access_token")
print("load_access_token in routes:", idx)
for name in ["token_verification", "verify_token", "provider_to_verifier", "TokenVerifier"]:
    print(name, name in src)

import mcp.server.auth.routes as r
print([n for n in dir(r) if "verif" in n.lower() or "provider" in n.lower()])

# Find where the provider's load_access_token is wired as a TokenVerifier
import mcp.server.fastmcp.server as fms
fms_src = inspect.getsource(fms)
for name in ["load_access_token", "verify_token"]:
    i = fms_src.find(name)
    print(name, i)
    if i >= 0:
        print(fms_src[max(0, i - 1500):i + 800])
