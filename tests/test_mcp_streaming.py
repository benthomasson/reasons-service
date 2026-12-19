"""Tests for MCP transport behavior: stateless streaming with keep-alive pings.

Issue #157: with ``json_response=True`` nothing reaches the client until the
tool finishes, so an intermediary proxy with a ``read_timeout`` shorter than
the tool's wall-clock duration severs the connection into a 502 with no
partial result. The server must instead stream responses over SSE, whose
keep-alive pings keep the connection open while a tool runs.
"""

import anyio
import sse_starlette.sse
from mcp.server.fastmcp import FastMCP
from starlette.testclient import TestClient

from reasons_service.mcp import mcp as mcp_server

INIT_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
    "MCP-Protocol-Version": "2025-06-18",
}


def test_mcp_transport_is_stateless_streaming():
    """The production server must be stateless but must NOT buffer single JSON
    responses, which provides no keep-alive channel for proxy read_timeouts."""
    assert mcp_server.settings.stateless_http is True
    assert mcp_server.settings.json_response is False


def test_tool_call_streams_keepalive_pings_before_result(monkeypatch):
    """A long-running tool call must emit SSE keep-alive pings *before* the
    result arrives, so an intermediary proxy read_timeout never fires."""
    app = FastMCP(
        "keepalive-probe",
        stateless_http=True,
        streamable_http_path="/",
        transport_security={"enable_dns_rebinding_protection": False},
    )

    @app.tool()
    async def slow_probe_tool() -> str:
        """Takes ~0.3s to finish."""
        await anyio.sleep(0.3)
        return "finished"

    client_app = app.streamable_http_app()

    # Shrink the ping interval so the test doesn't need to wait 15s.
    monkeypatch.setattr(
        sse_starlette.sse.EventSourceResponse, "DEFAULT_PING_INTERVAL", 0.05
    )

    with TestClient(client_app) as client:
        with client.stream(
            "POST",
            "/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "slow_probe_tool", "arguments": {}},
            },
            headers=INIT_HEADERS,
        ) as resp:
            assert resp.status_code == 200
            # SSE response mode — headers (and pings) flow immediately.
            assert resp.headers["content-type"].startswith(
                "text/event-stream"
            ), resp.headers["content-type"]
            chunks = list(resp.iter_text())

    pings = [c for c in chunks if c.lstrip().startswith(":")]
    results = [c for c in chunks if c.startswith("event: message")]
    assert pings, f"no keep-alive pings observed, chunks={chunks!r}"
    assert any(
        "finished" in c for c in results
    ), f"tool result not observed, chunks={chunks!r}"


def test_json_response_mode_blocks_all_traffic_until_completion(monkeypatch):
    """Regression guard: the buffered-JSON mode this issue is about. It sends
    nothing until the tool completes, so a proxy read_timeout kills the
    request. If someone flips ``json_response`` back on, this fails."""
    app = FastMCP(
        "buffered-probe",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        transport_security={"enable_dns_rebinding_protection": False},
    )

    @app.tool()
    async def slow_probe_tool() -> str:
        """Takes ~0.3s to finish."""
        await anyio.sleep(0.3)
        return "finished"

    client_app = app.streamable_http_app()

    monkeypatch.setattr(
        sse_starlette.sse.EventSourceResponse, "DEFAULT_PING_INTERVAL", 0.05
    )

    with TestClient(client_app) as client:
        with client.stream(
            "POST",
            "/",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "slow_probe_tool", "arguments": {}},
            },
            headers=INIT_HEADERS,
        ) as resp:
            assert resp.status_code == 200
            assert resp.headers["content-type"].startswith("application/json")
            chunks = list(resp.iter_text())

    # Nothing arrives while the tool runs — not even one keep-alive ping.
    assert not any(c.lstrip().startswith(":") for c in chunks), chunks
    assert any("finished" in c for c in chunks)
