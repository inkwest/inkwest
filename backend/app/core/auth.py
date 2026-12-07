"""
OIDC Authentication module.

Handles OAuth2/OIDC authentication flow and JWT session management.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import httpx
import jwt
from fastapi import Response
from jwt import PyJWKClient

from app.core.config import get_settings

logger = logging.getLogger(__name__)

# JWT settings
JWT_ALGORITHM = "HS256"
JWT_EXPIRATION_HOURS = 24
WS_TICKET_EXPIRATION_SECONDS = 10
# Token classes signed with settings.secret_key on JWT_ALGORITHM: "session" + "ws" (this
# module) and "mcp-proxy" (app.services.mcp_proxy_token). All verifiers MUST enforce both
# `aud` and `type` so the classes can't be substituted on the shared key.

# Session cookie. The session JWT is delivered to the browser as an HttpOnly
# cookie (never readable by JS) instead of a bearer token in localStorage, so an
# XSS can't exfiltrate it. SameSite=Lax blocks cross-site forged requests (the
# SPA is same-origin in prod, same-site in dev), so no separate CSRF token is
# needed. Secure is gated on production because dev runs over plain HTTP.
SESSION_COOKIE_NAME = "session_token"


def set_session_cookie(response: Response, token: str) -> None:
    """Attach the session JWT as an HttpOnly cookie on the response."""
    settings = get_settings()
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=token,
        max_age=JWT_EXPIRATION_HOURS * 3600,
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        path="/",
    )


def clear_session_cookie(response: Response) -> None:
    """Remove the session cookie (logout). Attributes must match set_cookie."""
    settings = get_settings()
    response.delete_cookie(
        key=SESSION_COOKIE_NAME,
        path="/",
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
    )


# OIDC login CSRF: the `state` is also bound to a short-lived HttpOnly cookie so the browser
# that STARTED the login is the only one that can complete it. Without this, an attacker who
# holds a valid (code, state) for their own identity could feed it to a victim's callback and
# log the victim into the attacker's account (login CSRF / session fixation).
OIDC_STATE_COOKIE_NAME = "inkwest_oidc_state"


def set_oidc_state_cookie(response: Response, state: str, max_age: int) -> None:
    """Bind the OIDC state to the initiating browser (scoped to the callback path)."""
    settings = get_settings()
    response.set_cookie(
        key=OIDC_STATE_COOKIE_NAME,
        value=state,
        max_age=max_age,
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
        path="/api/auth",
    )


def clear_oidc_state_cookie(response: Response) -> None:
    """Remove the OIDC state cookie. Attributes must match set_oidc_state_cookie."""
    settings = get_settings()
    response.delete_cookie(
        key=OIDC_STATE_COOKIE_NAME,
        path="/api/auth",
        httponly=True,
        secure=settings.app_env == "production",
        samesite="lax",
    )


class AuthError(Exception):
    """Authentication error."""

    pass


def _idp_error_fields(response: httpx.Response) -> dict[str, Any]:
    """RFC 6749 §5.2 error fields of a token endpoint response (e.g. Entra AADSTS codes)."""
    try:
        body = response.json()
    except ValueError:
        return {"status": response.status_code}
    if not isinstance(body, dict):
        return {"status": response.status_code}
    # Security: allowlisted keys only, the raw body is never logged.
    return {
        "status": response.status_code,
        "idp_error": body.get("error"),
        "idp_error_codes": body.get("error_codes"),
        "idp_error_description": str(body.get("error_description") or "")[:500],
    }


class OIDCClient:
    """
    OIDC client for authentication.

    Handles discovery, token exchange, and ID token validation.
    """

    def __init__(self) -> None:
        self.settings = get_settings()
        self._discovery_doc: dict[str, Any] | None = None
        self._jwks_client: PyJWKClient | None = None

    @property
    def is_enabled(self) -> bool:
        """Check if OIDC is enabled and configured."""
        return (
            self.settings.oidc_enabled
            and self.settings.oidc_issuer_url is not None
            and self.settings.oidc_client_id is not None
        )

    async def get_discovery_document(self) -> dict[str, Any]:
        """Fetch OIDC discovery document."""
        if self._discovery_doc is not None:
            return self._discovery_doc

        if not self.settings.oidc_issuer_url:
            raise AuthError("OIDC issuer URL not configured")

        discovery_url = (
            f"{self.settings.oidc_issuer_url.rstrip('/')}/.well-known/openid-configuration"
        )

        async with httpx.AsyncClient() as client:
            try:
                response = await client.get(discovery_url, timeout=10.0)
                response.raise_for_status()
                self._discovery_doc = response.json()
                return self._discovery_doc
            except httpx.HTTPError as e:
                logger.error(
                    "oidc_discovery_fetch_failed",
                    extra={"reason": str(e), "error_type": type(e).__name__},
                )
                raise AuthError(f"Failed to fetch OIDC configuration: {e}")

    async def get_authorization_url(self, state: str) -> str:
        """
        Get the authorization URL for OIDC login.

        Args:
            state: Random state for CSRF protection

        Returns:
            Authorization URL to redirect user to
        """
        discovery = await self.get_discovery_document()
        auth_endpoint = discovery.get("authorization_endpoint")

        if not auth_endpoint:
            raise AuthError("Authorization endpoint not found in discovery document")

        scopes = self.settings.oidc_scopes.split()
        redirect_uri = (
            self.settings.oidc_redirect_uri or f"{self.settings.frontend_url}/api/auth/callback"
        )

        params = {
            "client_id": self.settings.oidc_client_id,
            "response_type": "code",
            "scope": " ".join(scopes),
            "redirect_uri": redirect_uri,
            "state": state,
        }

        return f"{auth_endpoint}?{httpx.QueryParams(params)}"

    async def exchange_code(self, code: str) -> dict[str, Any]:
        """
        Exchange authorization code for tokens.

        Args:
            code: Authorization code from callback

        Returns:
            Token response containing access_token, id_token, etc.
        """
        discovery = await self.get_discovery_document()
        token_endpoint = discovery.get("token_endpoint")

        if not token_endpoint:
            raise AuthError("Token endpoint not found in discovery document")

        redirect_uri = (
            self.settings.oidc_redirect_uri or f"{self.settings.frontend_url}/api/auth/callback"
        )

        data = {
            "grant_type": "authorization_code",
            "code": code,
            "client_id": self.settings.oidc_client_id,
            "client_secret": self.settings.oidc_client_secret,
            "redirect_uri": redirect_uri,
        }

        async with httpx.AsyncClient() as client:
            try:
                response = await client.post(
                    token_endpoint,
                    data=data,
                    timeout=10.0,
                )
                response.raise_for_status()
                result: dict[str, Any] = response.json()
                return result
            except httpx.HTTPError as e:
                extra: dict[str, Any] = {"reason": str(e), "error_type": type(e).__name__}
                if isinstance(e, httpx.HTTPStatusError):
                    extra.update(_idp_error_fields(e.response))
                logger.error("oidc_token_exchange_failed", extra=extra)
                raise AuthError(f"Failed to exchange code: {e}")

    async def validate_id_token(self, id_token: str) -> dict[str, Any]:
        """
        Validate and decode an ID token.

        Args:
            id_token: The ID token from token exchange

        Returns:
            Decoded token claims
        """
        discovery = await self.get_discovery_document()
        jwks_uri = discovery.get("jwks_uri")

        if not jwks_uri:
            raise AuthError("JWKS URI not found in discovery document")

        # Get JWKS client
        if self._jwks_client is None:
            self._jwks_client = PyJWKClient(jwks_uri)

        try:
            # Get signing key
            signing_key = self._jwks_client.get_signing_key_from_jwt(id_token)

            # Decode and validate token
            claims: dict[str, Any] = jwt.decode(
                id_token,
                signing_key.key,
                algorithms=["RS256", "ES256"],
                audience=self.settings.oidc_client_id,
                issuer=self.settings.oidc_issuer_url,
            )

            return claims

        except jwt.ExpiredSignatureError:
            raise AuthError("ID token has expired")
        except jwt.InvalidTokenError as e:
            logger.error(
                "oidc_id_token_invalid", extra={"reason": str(e), "error_type": type(e).__name__}
            )
            raise AuthError(f"Invalid ID token: {e}")

    def extract_roles(self, claims: dict[str, Any]) -> list[str]:
        """
        Extract roles from token claims.

        Args:
            claims: Decoded token claims

        Returns:
            List of role names
        """
        # Navigate the claim path (e.g., "realm_access.roles" for Keycloak)
        claim_path = self.settings.oidc_roles_claim.split(".")
        value = claims

        for key in claim_path:
            if isinstance(value, dict):
                value = value.get(key, [])
            else:
                return []

        if isinstance(value, list):
            return [str(r) for r in value]
        elif isinstance(value, str):
            return [value]

        return []

    def extract_user_info(self, claims: dict[str, Any]) -> dict[str, Any]:
        """
        Extract user information from token claims.

        Args:
            claims: Decoded token claims

        Returns:
            Dict with user info
        """
        return {
            "oidc_subject": claims.get("sub"),
            "email": claims.get("email", claims.get("preferred_username", "")),
            "display_name": claims.get("name", claims.get("email", "Unknown")),
            "roles": self.extract_roles(claims),
        }


def create_session_token(user_id: UUID, roles: list[str]) -> str:
    """
    Create a JWT session token for the user.

    Args:
        user_id: User's UUID
        roles: User's roles

    Returns:
        JWT token string
    """
    settings = get_settings()
    now = datetime.now(UTC)

    payload = {
        "sub": str(user_id),
        "roles": roles,
        "iat": now,
        "exp": now + timedelta(hours=JWT_EXPIRATION_HOURS),
        "type": "session",
    }

    return jwt.encode(payload, settings.secret_key, algorithm=JWT_ALGORITHM)


def verify_session_token(token: str) -> dict[str, Any] | None:
    """
    Verify and decode a session token.

    Args:
        token: JWT token string

    Returns:
        Decoded payload or None if invalid
    """
    settings = get_settings()

    try:
        payload: dict[str, Any] = jwt.decode(
            token,
            settings.secret_key,
            algorithms=[JWT_ALGORITHM],
        )

        if payload.get("type") != "session":
            return None

        return payload

    except jwt.ExpiredSignatureError:
        logger.debug("Session token expired")
        return None
    except jwt.InvalidTokenError as e:
        logger.debug(f"Invalid session token: {e}")
        return None


def extract_ws_ticket(protocol_header: str) -> str | None:
    """Extract ticket from a Sec-WebSocket-Protocol header value (ticket|<token> format)."""
    for proto in (p.strip() for p in protocol_header.split(",")):
        if proto.startswith("ticket|"):
            return proto[7:]
    return None


def create_ws_ticket(user_id: UUID) -> str:
    """Create a short-lived JWT ticket for WebSocket authentication."""
    settings = get_settings()
    now = datetime.now(UTC)

    payload = {
        "sub": str(user_id),
        "iat": now,
        "exp": now + timedelta(seconds=WS_TICKET_EXPIRATION_SECONDS),
        "type": "ws",
    }

    return jwt.encode(payload, settings.secret_key, algorithm=JWT_ALGORITHM)


def verify_ws_ticket(token: str) -> dict[str, Any] | None:
    """Verify and decode a WebSocket ticket. Returns payload or None if invalid."""
    settings = get_settings()

    try:
        payload: dict[str, Any] = jwt.decode(
            token,
            settings.secret_key,
            algorithms=[JWT_ALGORITHM],
        )

        if payload.get("type") != "ws":
            return None

        return payload

    except jwt.ExpiredSignatureError:
        logger.debug("WebSocket ticket expired")
        return None
    except jwt.InvalidTokenError as e:
        logger.debug(f"Invalid WebSocket ticket: {e}")
        return None


def get_user_from_token(payload: dict[str, Any]) -> dict[str, Any]:
    """
    Extract user info from token payload.

    Args:
        payload: Decoded JWT payload

    Returns:
        User info dict
    """
    return {
        "user_id": UUID(payload["sub"]),
        "roles": payload.get("roles", []),
    }


# Singleton OIDC client
_oidc_client: OIDCClient | None = None


def get_oidc_client() -> OIDCClient:
    """Get the OIDC client singleton."""
    global _oidc_client
    if _oidc_client is None:
        _oidc_client = OIDCClient()
    return _oidc_client
