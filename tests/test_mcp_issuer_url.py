"""Tests for MCP_ISSUER_URL trailing-slash normalization (issue #213).

``settings.mcp_issuer_url`` is used both as the OAuth issuer/resource-server
URL and as the prefix for the OAuth callback URL. An operator-supplied value
with a trailing slash used to leak into both, producing double-slash callback
URLs and a non-canonical issuer. These tests pin the normalization.

Note: the field default is read from the environment at import time, so the
env-var path is covered via subprocess tests below (same approach as
tests/test_llm_mode.py).
"""

import json
import os
import subprocess
import sys

import pytest

from reasons_service.config import Settings


# --- Settings normalization (explicit input) ---


class TestMcpIssuerUrlNormalization:
    @pytest.mark.parametrize("trailing", ["", "/", "//", "///"])
    def test_trailing_slashes_are_stripped(self, trailing):
        url = Settings(mcp_issuer_url="https://reasons.example.com/mcp" + trailing).mcp_issuer_url
        assert url == "https://reasons.example.com/mcp"

    def test_value_without_trailing_slash_is_unchanged(self):
        assert Settings(mcp_issuer_url="https://reasons.example.com/mcp").mcp_issuer_url == (
            "https://reasons.example.com/mcp"
        )

    def test_root_only_url_is_not_emptied(self):
        """A bare origin with a trailing slash keeps its origin."""
        assert Settings(mcp_issuer_url="http://localhost:8000/").mcp_issuer_url == (
            "http://localhost:8000"
        )

    def test_callback_prefix_has_no_double_slash(self):
        url = Settings(mcp_issuer_url="https://reasons.example.com/mcp/").mcp_issuer_url
        assert f"{url}/oauth/callback" == "https://reasons.example.com/mcp/oauth/callback"


# --- Normalization of the env-var default and its consumers (clean subprocess import) ---


_SUBPROCESS_ENV = {
    "MCP_ISSUER_URL": "https://reasons.example.com/mcp/",
    "GOOGLE_CLIENT_ID": "test-client-id",
    "GOOGLE_CLIENT_SECRET": "test-client-secret",
    "DATABASE_URL": "sqlite+aiosqlite://",
    "DATABASE_URL_SYNC": "sqlite://",
}


def _run_with_env(code: str) -> dict:
    """Run ``code`` in a subprocess with the MCP env above, return parsed JSON."""
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env={**os.environ, **_SUBPROCESS_ENV},
        timeout=120,
    )
    assert result.returncode == 0, f"stderr: {result.stderr}"
    return json.loads(result.stdout.strip())


CANONICAL = "https://reasons.example.com/mcp"


class TestMcpAuthWiringUsesCanonicalIssuer:
    def test_settings_normalizes_env_default(self):
        data = _run_with_env(
            "import json; from reasons_service.config import Settings; "
            "print(json.dumps({'mcp_issuer_url': Settings().mcp_issuer_url}))"
        )
        assert data["mcp_issuer_url"] == CANONICAL

    def test_callback_and_auth_settings_are_canonical(self):
        code = (
            "import json; "
            "from reasons_service import mcp; "
            "auth = mcp._auth_kwargs['auth']; "
            "print(json.dumps({"
            " 'callback_url': mcp._provider.callback_url,"
            " 'issuer_url': str(auth.issuer_url),"
            " 'resource_server_url': str(auth.resource_server_url),"
            "}))"
        )
        data = _run_with_env(code)
        assert data["callback_url"] == f"{CANONICAL}/oauth/callback"
        assert data["issuer_url"] == CANONICAL
        assert data["resource_server_url"] == CANONICAL

    def test_discovery_metadata_uses_canonical_issuer(self):
        """RFC 9728 / RFC 8414 discovery documents agree on the canonical issuer."""
        code = (
            "import json; "
            "from fastapi.testclient import TestClient; "
            "from reasons_service.app import app; "
            "client = TestClient(app); "
            "prm = client.get('/.well-known/oauth-protected-resource').json(); "
            "asm = client.get('/.well-known/oauth-authorization-server').json(); "
            "print(json.dumps({'prm': prm, 'asm': asm}))"
        )
        data = _run_with_env(code)
        assert data["prm"]["resource"] == CANONICAL
        assert data["prm"]["authorization_servers"] == [CANONICAL]
        assert data["asm"]["issuer"] == CANONICAL
        assert data["asm"]["token_endpoint"] == f"{CANONICAL}/token"
