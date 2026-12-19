import inspect

import mcp.server.streamable_http as sh

src = inspect.getsource(sh).splitlines()
for i in range(440, 480):
    print(f"{i}: {src[i-1]}")
