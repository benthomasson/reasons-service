"""Scratch: verify Tool.run handles Context and check how report_progress reaches the session."""

import inspect

from mcp.server.fastmcp.tools import base as tools_base

src = inspect.getsource(tools_base)
print(src)
