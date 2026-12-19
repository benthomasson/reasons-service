import inspect

import mcp.shared.auth as sa

print("=== OAuthClientInformationFull.validate_redirect_uri ===")
print(inspect.getsource(sa.OAuthClientInformationFull.validate_redirect_uri))
print("=== InvalidRedirectUriError ===")
print(inspect.getsource(sa.InvalidRedirectUriError))
