"""Tests that MCP read tools never perform state-changing writes (issue #148)."""

import asyncio
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import reasons_service.mcp as mcp_module
from reasons_service.mcp import list_topics

DOMAIN_ID = "00000000-0000-0000-0000-000000000001"


def _mock_client(get_json):
    """Build a MagicMock standing in for httpx.AsyncClient recording GET/POST calls."""
    get_resp = MagicMock()
    get_resp.raise_for_status = MagicMock()
    get_resp.json.return_value = get_json

    post_resp = MagicMock()
    post_resp.raise_for_status = MagicMock()

    client = MagicMock()
    client.get = AsyncMock(return_value=get_resp)
    client.post = AsyncMock(return_value=post_resp)
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)
    return client


def _run_list_topics(client):
    with patch.object(mcp_module, "_require_scope"), patch.object(
        mcp_module, "_resolve", new=AsyncMock(return_value=DOMAIN_ID)
    ), patch.object(mcp_module.httpx, "AsyncClient", return_value=client):
        return asyncio.run(list_topics(domain=DOMAIN_ID))


def test_list_topics_does_not_generate_topics_when_empty():
    """A read tool must not fall back to the write-only /topics/generate endpoint."""
    client = _mock_client({"items": [], "total": 0, "limit": 50, "offset": 0})

    result = _run_list_topics(client)

    assert client.post.await_count == 0
    assert client.get.await_count == 1
    assert json.loads(result) == {"items": [], "total": 0, "limit": 50, "offset": 0}


def test_list_topics_returns_topics_without_extra_requests():
    """Non-empty topic lists come back verbatim from a single GET."""
    payload = {
        "items": [{"name": "auth", "label": "Auth", "description": "", "belief_count": 3, "curated": False}],
        "total": 1,
        "limit": 50,
        "offset": 0,
    }
    client = _mock_client(payload)

    result = _run_list_topics(client)

    assert client.post.await_count == 0
    assert client.get.await_count == 1
    assert json.loads(result) == payload


@pytest.mark.asyncio
async def test_list_topics_async_no_write_on_empty():
    """Async variant: no POST to /topics/generate even when items is empty."""
    get_resp = MagicMock()
    get_resp.raise_for_status = MagicMock()
    get_resp.json.return_value = {"items": [], "total": 0, "limit": 50, "offset": 0}

    client = MagicMock()
    client.get = AsyncMock(return_value=get_resp)
    client.post = AsyncMock()
    client.__aenter__ = AsyncMock(return_value=client)
    client.__aexit__ = AsyncMock(return_value=False)

    with patch.object(mcp_module, "_require_scope"), patch.object(
        mcp_module, "_resolve", new=AsyncMock(return_value=DOMAIN_ID)
    ), patch.object(mcp_module.httpx, "AsyncClient", return_value=client):
        result = await list_topics(domain=DOMAIN_ID)

    assert client.post.await_count == 0
    assert client.get.await_count == 1
    assert json.loads(result)["items"] == []
