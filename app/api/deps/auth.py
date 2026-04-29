"""Application-level API key authentication dependency.

Cloud Run / IAP provides the primary security boundary for this service.  This
dependency adds a second, application-level check using a ``Bearer`` token so
operators can rotate credentials independently of the IAP configuration.

Usage
-----
Wire this dependency onto any mutation endpoint that should require a valid
API key:

    from app.api.deps.auth import require_api_key

    @router.post("/orders", dependencies=[Depends(require_api_key)])
    async def place_order(...): ...

Environment variables
---------------------
APP_AUTH_ENABLED  – set to False to disable the check entirely (dev / test).
APP_API_KEY       – the expected secret value.  Must be non-empty when
                    APP_AUTH_ENABLED is True or a startup warning is emitted.
"""

from __future__ import annotations

import secrets
from typing import Annotated

from fastapi import Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import get_settings

# HTTPBearer parses the ``Authorization: Bearer <token>`` header.
# auto_error=False means we handle the 401 ourselves for a consistent response body.
_bearer_scheme = HTTPBearer(auto_error=False)


async def require_api_key(
    credentials: Annotated[
        HTTPAuthorizationCredentials | None,
        Depends(_bearer_scheme),
    ] = None,
) -> None:
    """FastAPI dependency that enforces the application-level Bearer token check.

    - When ``APP_AUTH_ENABLED`` is ``False``, returns immediately (no-op).
    - When ``APP_AUTH_ENABLED`` is ``True``:
      * The ``Authorization: Bearer <token>`` header must be present.
      * The token must match ``APP_API_KEY`` via a constant-time comparison.
      * Raises ``HTTP 401`` if the header is absent.
      * Raises ``HTTP 403`` if the token does not match.

    Constant-time comparison (``secrets.compare_digest``) prevents timing-oracle
    attacks that could allow an attacker to enumerate valid tokens byte-by-byte.
    """
    settings = get_settings()

    if not settings.APP_AUTH_ENABLED:
        return

    if credentials is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Authorization: Bearer <token> header.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    provided = credentials.credentials
    expected = settings.APP_API_KEY

    # Reject immediately when APP_API_KEY is not configured — an empty expected
    # value would make compare_digest vacuously true for empty tokens.
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Server misconfiguration: APP_API_KEY is not set.",
        )

    if not secrets.compare_digest(provided.encode(), expected.encode()):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid API key.",
        )
