"""Temporary probe: inspect McpError API and FastMCP exception handling."""

import asyncio
import inspect
import json

import httpx
from mcp import types as mcp_types
from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import McpError
from mcp.shared.memory import create_connected_server_and_client_session

print("--- constants in mcp.types ---")
for n in (
    "PARSE_ERROR",
    "PARSER_ERROR",
    "INVALID_REQUEST",
    "METHOD_NOT_FOUND",
    "INVALID_PARAMS",
    "INTERNAL_ERROR",
    "RESOURCE_UNAVAILABLE",
):
    print(n, "=", getattr(mcp_types, n, "<missing>"))

print()
print("--- ErrorData model ---")
print(mcp_types.ErrorData.model_fields)

print()
print("--- McpError signature ---")
print(inspect.signature(McpError.__init__))
print(inspect.getsource(McpError))

server = FastMCP("probe", stateless_http=True, json_response=True)


@server.tool()
async def raise_mcp_error() -> str:
    raise McpError(mcp_types.ErrorData(code=mcp_types.INVALID_PARAMS, message="scope missing"))


@server.tool()
async def raise_mcp_error_two_args() -> str:
    raise McpError(mcp_types.INVALID_PARAMS, "positional style")


@server.tool()
async def raise_httpx_connect_error() -> str:
    raise httpx.ConnectError("connection refused")


@server.tool()
async def raise_httpx_status_error() -> str:
    request = httpx.Request("GET", "http://x/api/domains")
    response = httpx.Response(500, request=request)
    request.response = response
    raise httpx.HTTPStatusError("Server error", request=request, response=response)


async def main():
    async with create_connected_server_and_client_session(server) as client:
        async with client:
            for tool in (
                "raise_mcp_error",
                "raise_mcp_error_two_args",
                "raise_httpx_connect_error",
                "raise_httpx_status_error",
            ):
                try:
                    result = await client.call_tool(tool, {})
                    print(f"{tool}: OK result={result}")
                except Exception as e:
                    print(f"{tool}: {type(e).__module__}.{type(e).__name__}: {e!r}")
                    if hasattr(e, "error"):
                        print(f"    .error = {e.error!r}")
                    if hasattr(e, "data"):
                        print(f"    .data = {e.data!r}")


asyncio.run(main())
