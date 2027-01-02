"""Who is calling the board's routes: Supabase sign-in, checked on every request.

Transport only, like the rest of /webui — verifying a token and loading the
user's role is `api.identity`'s job.

- Every /api and /images request needs a valid Supabase access token, either as
  `Authorization: Bearer <token>` (fetch calls) or in the `scicom_session`
  cookie (image loads, which cannot send a header). The cookie is set by
  POST /api/auth/session after sign-in and on every token refresh; it is
  HttpOnly and expires with the token, so the token never sits in a URL.
- Pages and static files stay open; the page itself shows the sign-in dialog.
- Local runs sign in too: one code path everywhere.
- CORS allows the one frontend origin, with credentials and the Authorization
  header.
"""

from __future__ import annotations

import os
import time

from starlette.middleware import Middleware
from starlette.middleware.cors import CORSMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from api.identity import InvalidToken, User, user_from_token, verify_token
from api.store import StoreUnavailable

COOKIE = "scicom_session"
DEFAULT_FRONTEND_ORIGINS = "https://scicom-app.apps.turingplanet.ai"

# Reachable without a token: the pages need their strings and the public
# overview its tool list (the agent's manifest) before anyone signs in, and
# signing in/out is how you get or drop the cookie.
_OPEN_PATHS = {"/api/strings", "/api/agent", "/api/auth/session", "/api/auth/logout"}


def _token_from(request: Request) -> str:
    header = request.headers.get("authorization", "")
    if header.lower().startswith("bearer "):
        return header[7:].strip()
    # The cookie exists for <img> loads only. Accepting it on /api would let a
    # page on any sibling *.turingplanet.ai site (same-site, so SameSite=Lax
    # does not stop it) spend the user's quota with a simple form POST.
    if request.method == "GET" and request.url.path.startswith("/images/"):
        return request.cookies.get(COOKIE, "")
    return ""


def _guarded(path: str) -> bool:
    return (path.startswith("/api/") or path.startswith("/images/")) and path not in _OPEN_PATHS


class _Auth:
    """Pure ASGI so streaming and uploads pass through untouched."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and _guarded(scope["path"]) and scope.get("method") != "OPTIONS":
            request = Request(scope)
            try:
                scope["user"] = user_from_token(_token_from(request))
            except InvalidToken:
                await JSONResponse({"error": "signed_out"}, status_code=401)(scope, receive, send)
                return
            except StoreUnavailable:
                await JSONResponse(
                    {"error": "The database is unreachable. Try again in a minute.", "code": "store_unavailable"},
                    status_code=503,
                )(scope, receive, send)
                return
        await self.app(scope, receive, send)


def current_user(request: Request) -> User:
    """The signed-in user. Every guarded route has one; the middleware saw to it."""
    user = request.scope.get("user")
    if not isinstance(user, User):
        raise RuntimeError("current_user() on a route the auth middleware does not guard")
    return user


def _secure(request: Request) -> bool:
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


async def session(request: Request) -> JSONResponse:
    """Swap the bearer token for an HttpOnly cookie that images can use."""
    header = request.headers.get("authorization", "")
    token = header[7:].strip() if header.lower().startswith("bearer ") else ""
    try:
        claims = verify_token(token)
    except InvalidToken:
        return JSONResponse({"error": "signed_out"}, status_code=401)
    max_age = max(0, int(float(claims.get("exp", 0)) - time.time()))
    response = JSONResponse({"ok": True})
    response.set_cookie(
        COOKIE, token, max_age=max_age, httponly=True, samesite="lax", secure=_secure(request), path="/"
    )
    return response


async def logout(request: Request) -> JSONResponse:
    response = JSONResponse({"ok": True})
    response.delete_cookie(COOKIE, path="/", samesite="lax", secure=_secure(request), httponly=True)
    return response


routes = [
    Route("/api/auth/session", session, methods=["POST"]),
    Route("/api/auth/logout", logout, methods=["POST"]),
]


def middleware() -> list[Middleware]:
    """CORS outermost, so even a 401 carries the headers the browser needs to read it."""
    origins = [
        o.strip()
        for o in os.environ.get("SCICOM_FRONTEND_ORIGINS", DEFAULT_FRONTEND_ORIGINS).split(",")
        if o.strip()
    ]
    return [
        Middleware(
            CORSMiddleware,
            allow_origins=origins,
            allow_credentials=True,
            allow_methods=["GET", "POST", "OPTIONS"],
            allow_headers=["Content-Type", "Authorization", "X-Filename"],
        ),
        Middleware(_Auth),
    ]
