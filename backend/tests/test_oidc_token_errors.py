"""Token endpoint failures log the IdP error code, never the raw body."""

import logging
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.core.auth import AuthError, OIDCClient, _idp_error_fields

TOKEN_URL = "https://login.microsoftonline.com/t/oauth2/v2.0/token"

# Fields of an Entra 401 (expired client secret).
ENTRA_EXPIRED_SECRET = {
    "error": "invalid_client",
    "error_codes": [7000222],
    "error_description": "AADSTS7000222: The provided client secret keys for app "
    "'00000000-0000-0000-0000-000000000000' are expired.",
}


def _resp(status: int, **kw: object) -> httpx.Response:
    return httpx.Response(status, request=httpx.Request("POST", TOKEN_URL), **kw)  # type: ignore[arg-type]


def test_entra_error_fields() -> None:
    fields = _idp_error_fields(_resp(401, json=ENTRA_EXPIRED_SECRET))
    assert fields["status"] == 401
    assert fields["idp_error"] == "invalid_client"
    assert fields["idp_error_codes"] == [7000222]
    assert fields["idp_error_description"].startswith("AADSTS7000222")


def test_unlisted_keys_are_dropped() -> None:
    fields = _idp_error_fields(_resp(400, json={"error": "x", "access_token": "tok-secret"}))
    assert "tok-secret" not in repr(fields)
    assert set(fields) == {"status", "idp_error", "idp_error_codes", "idp_error_description"}


@pytest.mark.parametrize(
    "kw", [{"text": "<html>502 Bad Gateway</html>"}, {"json": ["not", "a", "dict"]}]
)
def test_non_object_body_keeps_status_only(kw: dict[str, object]) -> None:
    assert _idp_error_fields(_resp(502, **kw)) == {"status": 502}


def test_description_is_capped() -> None:
    fields = _idp_error_fields(_resp(400, json={"error_description": "a" * 5000}))
    assert len(fields["idp_error_description"]) == 500


async def _exchange_log(caplog: pytest.LogCaptureFixture, handler: object) -> logging.LogRecord:
    client = OIDCClient()
    client.get_discovery_document = AsyncMock(return_value={"token_endpoint": TOKEN_URL})  # type: ignore[method-assign]
    transport = httpx.MockTransport(handler)  # type: ignore[arg-type]
    real_client = httpx.AsyncClient
    with (
        patch("app.core.auth.httpx.AsyncClient", lambda: real_client(transport=transport)),
        caplog.at_level(logging.ERROR, logger="app.core.auth"),
        pytest.raises(AuthError, match="Failed to exchange code"),
    ):
        await client.exchange_code("code")
    (rec,) = (r for r in caplog.records if r.getMessage() == "oidc_token_exchange_failed")
    return rec


async def test_exchange_code_logs_idp_error(caplog: pytest.LogCaptureFixture) -> None:
    rec = await _exchange_log(caplog, lambda _req: httpx.Response(401, json=ENTRA_EXPIRED_SECRET))
    assert rec.idp_error_codes == [7000222]  # type: ignore[attr-defined]
    assert rec.status == 401  # type: ignore[attr-defined]
    assert rec.error_type == "HTTPStatusError"  # type: ignore[attr-defined]


async def test_exchange_code_timeout_keeps_error_type(caplog: pytest.LogCaptureFixture) -> None:
    def timeout(_req: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("")  # httpcore timeouts carry an empty message

    rec = await _exchange_log(caplog, timeout)
    assert rec.error_type == "ReadTimeout"  # type: ignore[attr-defined]
    assert not hasattr(rec, "idp_error")
