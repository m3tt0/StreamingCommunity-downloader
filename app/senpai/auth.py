"""The service token SenpaiReader presents.

One token, stored as its SHA-256 like the MCP token and the sessions: shown
once when generated, never read back, revocable. It identifies a service, not a
person — there is no panel user behind it, which is the point: SenpaiReader's
users are not the panel's, and in open mode the panel has no users at all. What
it can do is fixed by the routes under ``/api/integrations/senpai``: file a
manga request, read the state of its own requests, cancel one not yet decided.
"""

import hashlib
import hmac
import secrets

from fastapi import HTTPException, Request

from app.auth import models

SETTING_TOKEN_HASH = "senpai_token_sha256"


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def generate_token() -> str:
    """Replace the token, returning the only copy of the new one."""
    token = secrets.token_urlsafe(32)
    models.set_setting(SETTING_TOKEN_HASH, _hash(token))
    return token


def revoke_token() -> None:
    models.set_setting(SETTING_TOKEN_HASH, "")


def has_token() -> bool:
    return bool(models.get_setting(SETTING_TOKEN_HASH))


def authenticate(presented: str) -> bool:
    """Fails closed: no stored token means no access, never open access."""
    stored = models.get_setting(SETTING_TOKEN_HASH) or ""
    if not stored or not presented:
        return False
    return hmac.compare_digest(stored, _hash(presented))


def require_token(request: Request) -> None:
    """Route dependency: the bearer token, and nothing else.

    The routes it guards are outside the session middleware's reach
    (``deps.TOKEN_PREFIXES``), and a session is not accepted in its place: a
    browser signed into the panel, or anyone at all in open mode, is not
    SenpaiReader.
    """
    scheme, _, presented = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not authenticate(presented.strip()):
        raise HTTPException(status_code=401, detail="Token non valido",
                            headers={"WWW-Authenticate": "Bearer"})


# Read by tests/test_permissions.py: a route under TOKEN_PREFIXES must carry it.
require_token.__bearer_token__ = True
