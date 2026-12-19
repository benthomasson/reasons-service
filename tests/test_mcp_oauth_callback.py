"""Tests for Google ID token signature verification in the MCP OAuth callback.

Issue #89: the callback used to base64-decode the JWT payload without
verifying the signature. These tests confirm that only tokens signed by a
key published in Google's JWKS (with valid iss/aud/exp claims) are accepted.
"""

import asyncio
import base64
import json
import warnings
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from reasons_service.mcp import (
    _google_key_set,
    _jwks_cache,
    _verify_google_id_token,
    google_oauth_callback,
)

CLIENT_ID = "test-client-id-123"
KID = "google-signing-key-1"


def _make_jwk(public_key, kid: str) -> dict:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from authlib.jose import JsonWebKey

    pem = public_key.public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    )
    jwk = json.loads(JsonWebKey.import_key(pem).as_json())
    jwk["kid"] = kid
    jwk["alg"] = "RS256"
    return jwk


def _make_id_token(private_key, claims: dict, kid: str = KID) -> str:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from authlib.jose import jwt

    return jwt.encode({"alg": "RS256", "kid": kid, "typ": "JWT"}, claims, private_key).decode()


def _claims(**overrides) -> dict:
    claims = {
        "iss": "https://accounts.google.com",
        "aud": CLIENT_ID,
        "email": "user@example.com",
        "email_verified": True,
        "exp": 9999999999,
    }
    claims.update(overrides)
    return claims


def _http_response(json_data=None, status_code: int = 200):
    resp = MagicMock()
    resp.status_code = status_code
    resp.raise_for_status.return_value = None
    resp.text = ""
    if json_data is not None:
        resp.json.return_value = json_data
    return resp


def _mock_async_client(get_response=None, post_response=None):
    """Build an httpx.AsyncClient mock whose GET/POST return canned responses."""
    client = MagicMock()
    if get_response is not None:
        client.get = AsyncMock(return_value=get_response)
    if post_response is not None:
        client.post = AsyncMock(return_value=post_response)
    cm = MagicMock()
    cm.__aenter__ = AsyncMock(return_value=client)
    cm.__aexit__ = AsyncMock(return_value=False)
    return cm, client


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


@pytest.fixture
def signing_key():
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


@pytest.fixture(autouse=True)
def _settings():
    """The aud claim is validated against settings.google_client_id at call time."""
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.google_client_id = CLIENT_ID
        mock_settings.google_client_secret = "secret"
        mock_settings.mcp_issuer_url = "https://mcp.example.com/mcp"
        yield mock_settings


@pytest.fixture(autouse=True)
def _reset_jwks_cache():
    _jwks_cache["key_set"] = None
    yield
    _jwks_cache["key_set"] = None


@pytest.fixture
def jwks(signing_key):
    """Fake Google JWKS document containing the test signing key."""
    return {"keys": [_make_jwk(signing_key.public_key(), KID)]}


def _patch_httpx(get_response=None, post_response=None):
    cm, client = _mock_async_client(get_response, post_response)
    return patch("reasons_service.mcp.httpx.AsyncClient", return_value=cm), client


# --- Signature verification ---


class TestSignatureVerification:
    def test_valid_token_accepted(self, signing_key, jwks):
        token = _make_id_token(signing_key, _claims())
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            claims = asyncio.run(_verify_google_id_token(token))
        assert claims["email"] == "user@example.com"

    def test_tampered_signature_rejected(self, signing_key, jwks):
        """Flipping bits in the signature must fail verification."""
        token = _make_id_token(signing_key, _claims())
        token = token[:-4] + ("AAAA" if token[-4:] != "AAAA" else "BBBB")
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            with pytest.raises(Exception):
                asyncio.run(_verify_google_id_token(token))

    def test_token_signed_with_wrong_key_rejected(self, signing_key, jwks):
        """A token signed by a key that is not in Google's JWKS must be rejected."""
        attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        token = _make_id_token(attacker_key, _claims())
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            with pytest.raises(Exception):
                asyncio.run(_verify_google_id_token(token))

    def test_unknown_kid_rejected_after_jwks_refresh(self, signing_key, jwks):
        """Unknown kid triggers a JWKS refresh; a still-unknown key is rejected."""
        attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        token = _make_id_token(attacker_key, _claims(), kid="unknown-kid")
        p, client = _patch_httpx(get_response=_http_response(jwks))
        client.get = AsyncMock(
            side_effect=[_http_response(jwks), _http_response(jwks)]
        )
        with p:
            with pytest.raises(Exception):
                asyncio.run(_verify_google_id_token(token))
        assert client.get.await_count == 2

    def test_rotated_kid_accepted_after_refresh(self, signing_key, jwks):
        """When Google rotates keys, a token with the new kid verifies after refresh."""
        new_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        rotated_jwks = {"keys": [_make_jwk(new_key.public_key(), "rotated-kid")]}
        token = _make_id_token(new_key, _claims(), kid="rotated-kid")

        p, client = _patch_httpx(get_response=_http_response(jwks))
        client.get = AsyncMock(
            side_effect=[_http_response(jwks), _http_response(rotated_jwks)]
        )
        with p:
            claims = asyncio.run(_verify_google_id_token(token))
        assert claims["email"] == "user@example.com"
        assert client.get.await_count == 2

    def test_garbage_token_rejected(self, jwks):
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            with pytest.raises(Exception):
                asyncio.run(_verify_google_id_token("not-a-jwt"))

    def test_alg_none_rejected(self, signing_key, jwks):
        """Unsigned (alg=none) tokens must never be accepted."""
        token = (
            _b64(json.dumps({"alg": "none", "kid": KID, "typ": "JWT"}).encode())
            + "."
            + _b64(json.dumps(_claims()).encode())
            + "."
        )
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            with pytest.raises(Exception):
                asyncio.run(_verify_google_id_token(token))


# --- Claim validation ---


class TestClaimValidation:
    def test_wrong_audience_rejected(self, signing_key, jwks):
        """Tokens minted for another client must not be accepted (token confusion)."""
        token = _make_id_token(signing_key, _claims(aud="some-other-client"))
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            with pytest.raises(Exception):
                asyncio.run(_verify_google_id_token(token))

    def test_wrong_issuer_rejected(self, signing_key, jwks):
        token = _make_id_token(signing_key, _claims(iss="https://evil.example.com"))
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            with pytest.raises(Exception):
                asyncio.run(_verify_google_id_token(token))

    def test_expired_token_rejected(self, signing_key, jwks):
        token = _make_id_token(signing_key, _claims(exp=100))
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            with pytest.raises(Exception):
                asyncio.run(_verify_google_id_token(token))

    def test_missing_exp_rejected(self, signing_key, jwks):
        claims = _claims()
        del claims["exp"]
        token = _make_id_token(signing_key, claims)
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            with pytest.raises(Exception):
                asyncio.run(_verify_google_id_token(token))

    def test_short_issuer_form_accepted(self, signing_key, jwks):
        """Google has historically issued tokens with the bare-host issuer."""
        token = _make_id_token(signing_key, _claims(iss="accounts.google.com"))
        p, _ = _patch_httpx(get_response=_http_response(jwks))
        with p:
            claims = asyncio.run(_verify_google_id_token(token))
        assert claims["email"] == "user@example.com"


# --- JWKS handling ---


class TestJwksCache:
    def test_key_set_cached_across_calls(self, signing_key, jwks):
        token = _make_id_token(signing_key, _claims())
        p, client = _patch_httpx(get_response=_http_response(jwks))
        with p:
            asyncio.run(_verify_google_id_token(token))
            asyncio.run(
                _verify_google_id_token(_make_id_token(signing_key, _claims(email="b@c.com")))
            )
        assert client.get.await_count == 1

    def test_jwks_fetch_failure_raises(self, signing_key):
        bad = _http_response(status_code=500)
        bad.raise_for_status.side_effect = httpx.HTTPError("boom")
        p, _ = _patch_httpx(get_response=bad)
        with p:
            with pytest.raises(Exception):
                asyncio.run(_google_key_set())


# --- Callback integration ---


def _callback_request(code: str = "g", state: str = "state-123") -> MagicMock:
    request = MagicMock()
    request.query_params = {"code": code, "state": state}
    return request


def _make_provider():
    from mcp.server.auth.provider import AuthorizationParams

    provider = MagicMock()
    provider._pending_auth = {
        "state-123": {"params": MagicMock(spec=AuthorizationParams), "client_id": "mcp-client"}
    }
    provider._auth_codes = {}
    return provider


class TestCallbackIntegration:
    """The /oauth/callback route must reject unverified ID tokens."""

    @staticmethod
    def _run_callback(id_token: str, jwks, provider):
        """Simulate a token exchange returning id_token, then run the callback."""
        _jwks_cache["key_set"] = None
        token_resp = _http_response({"id_token": id_token})

        p, _ = _patch_httpx(
            get_response=_http_response(jwks), post_response=token_resp
        )
        with p, patch("reasons_service.mcp._provider", provider):
            return asyncio.run(google_oauth_callback(_callback_request()))

    def test_callback_rejects_forged_token(self, signing_key, jwks):
        """A forged ID token returned by a MITM'd token exchange must not log in."""
        provider = _make_provider()

        attacker_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        forged = _make_id_token(attacker_key, _claims())

        response = self._run_callback(forged, jwks, provider)

        assert response.status_code == 502
        assert "verify" in response.body.decode().lower()
        # No MCP authorization code may be issued for a forged identity
        assert provider._auth_codes == {}

    def test_callback_rejects_tampered_payload(self, signing_key, jwks):
        """Swapping the payload for a different email must fail verification."""
        provider = _make_provider()

        legit = _make_id_token(signing_key, _claims(email="victim@example.com"))
        header_b64, _, sig = legit.split(".")
        forged_payload = _b64(json.dumps(_claims(email="attacker@example.com")).encode())
        tampered = f"{header_b64}.{forged_payload}.{sig}"

        response = self._run_callback(tampered, jwks, provider)

        assert response.status_code == 502
        assert provider._auth_codes == {}

    def test_callback_rejects_expired_token(self, signing_key, jwks):
        """Even a correctly-signed expired token must not authenticate."""
        provider = _make_provider()
        expired = _make_id_token(signing_key, _claims(exp=100))

        response = self._run_callback(expired, jwks, provider)

        assert response.status_code == 502
        assert provider._auth_codes == {}
