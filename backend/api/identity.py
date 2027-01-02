"""Who is asking: the signed-in user and their role.

Roles (see docs/superpowers/specs/2026-11-09-database-and-accounts-design.md):

- ``admin``   the owner; reads everything, no quota.
- ``member``  an invited colleague; own runs only, daily quota.
- ``demo``    an anonymous guest from "Try the demo"; own runs + samples, small lifetime quota.
- ``pending`` signed in but never invited; may do nothing that costs money.
"""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from enum import Enum
from functools import lru_cache

_log = logging.getLogger(__name__)


class Role(str, Enum):
    admin = "admin"
    member = "member"
    demo = "demo"
    pending = "pending"


@dataclass(frozen=True)
class User:
    id: str
    email: str
    role: Role
    is_anonymous: bool = False

    @property
    def is_admin(self) -> bool:
        return self.role is Role.admin


class InvalidToken(Exception):
    """The token is missing, malformed, expired, or not signed by our project."""


# --- verifying Supabase access tokens ----------------------------------------------
# New Supabase projects sign access tokens with an asymmetric key published at
# /auth/v1/.well-known/jwks.json; older ones use a shared HS256 secret
# (SUPABASE_JWT_SECRET). Both are accepted; the audience must be
# "authenticated" (anonymous guests get that audience too).

_Verifier = Callable[[str], dict]
_override: _Verifier | None = None


def set_verifier(fn: _Verifier | None) -> None:
    """Replace token verification (tests). None restores the real one."""
    global _override
    _override = fn


@lru_cache(maxsize=4)
def _jwks_client(url: str):
    import jwt

    return jwt.PyJWKClient(f"{url.rstrip('/')}/auth/v1/.well-known/jwks.json", cache_keys=True)


def verify_token(token: str) -> dict:
    """The claims of a valid Supabase access token.

    Raises:
        InvalidToken: for any problem with the token. The token itself never
            appears in the message or the logs.
    """
    if _override is not None:
        return _override(token)
    import jwt

    if not token:
        raise InvalidToken("no token")
    try:
        header = jwt.get_unverified_header(token)
        secret = os.environ.get("SUPABASE_JWT_SECRET", "")
        if header.get("alg") == "HS256":
            if not secret:
                raise InvalidToken("HS256 token but SUPABASE_JWT_SECRET is not set")
            return jwt.decode(token, secret, algorithms=["HS256"], audience="authenticated")
        url = os.environ.get("SUPABASE_URL", "")
        if not url:
            raise InvalidToken("SUPABASE_URL is not set")
        key = _jwks_client(url).get_signing_key_from_jwt(token)
        return jwt.decode(token, key.key, algorithms=["ES256", "RS256"], audience="authenticated")
    except InvalidToken:
        raise
    except Exception as err:
        raise InvalidToken(type(err).__name__) from None


def user_from_token(token: str) -> User:
    """The signed-in user: identity from the token, role from their profile.

    A user with no profile row yet is `pending` — never more than that.
    """
    from api.store import get_store

    claims = verify_token(token)
    user_id = str(claims.get("sub") or "")
    if not user_id:
        raise InvalidToken("token has no subject")
    profile = get_store().get_profile(user_id)
    return User(
        id=user_id,
        email=str(claims.get("email") or (profile.email if profile else "")),
        role=profile.role if profile is not None else Role.pending,
        is_anonymous=bool(claims.get("is_anonymous", profile.is_anonymous if profile else False)),
    )


__all__ = ["InvalidToken", "Role", "User", "set_verifier", "user_from_token", "verify_token"]
