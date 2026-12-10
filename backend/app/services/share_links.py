"""Share-link lookups and the signed artifact URLs of the public share page (spec 008)."""

import hashlib
import hmac
import uuid
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.models.session_share_link import SessionShareLink
from app.services.messages import artifacts_public_view


async def active_link(db: AsyncSession, token: str) -> SessionShareLink | None:
    """The active link holding ``token``; None when unknown or revoked."""
    return await db.scalar(
        select(SessionShareLink).where(
            SessionShareLink.token == token,
            SessionShareLink.is_active == True,  # noqa: E712
        )
    )


async def active_link_by_id(db: AsyncSession, link_id: uuid.UUID) -> SessionShareLink | None:
    """The active link with this id; None when unknown or revoked."""
    return await db.scalar(
        select(SessionShareLink).where(
            SessionShareLink.id == link_id,
            SessionShareLink.is_active == True,  # noqa: E712
        )
    )


def _artifact_url_key() -> bytes:
    # Derived: the raw secret_key also signs the JWTs, a signature here must never be one.
    secret = get_settings().secret_key.encode()
    return hmac.new(secret, b"inkwest-artifact-url-v1", hashlib.sha256).digest()


def artifact_signature(link_id: uuid.UUID | str, artifact_id: str) -> str:
    """HMAC granting one artifact through one share link; the frame URL never holds the token."""
    msg = f"artifact|{link_id}|{artifact_id}".encode()
    return hmac.new(_artifact_url_key(), msg, hashlib.sha256).hexdigest()


def valid_artifact_signature(link_id: str, artifact_id: str, sig: str) -> bool:
    expected = artifact_signature(link_id, artifact_id).encode()
    return hmac.compare_digest(expected, sig.encode("utf-8", "replace"))


def shared_artifact_fields(data: dict[str, Any], link_id: uuid.UUID) -> dict[str, Any]:
    """The card fields of an artifacts row or event plus what builds its signed URL."""
    view = artifacts_public_view(data)
    aid = view["artifact_id"]
    sig = artifact_signature(link_id, aid) if isinstance(aid, str) else None
    return {**view, "link_id": str(link_id), "sig": sig}
