"""webui/auth.py + api/identity.py — signing in with a Supabase token."""

from __future__ import annotations

import logging
import time

import jwt
import pytest
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from api import identity
from api.identity import Role
from webui import auth

FRONTEND = "https://scicom-app.apps.turingplanet.ai"


async def _whoami(request):
    user = auth.current_user(request)
    return JSONResponse({"id": user.id, "role": user.role.value})


def _client() -> TestClient:
    app = Starlette(
        routes=[
            *auth.routes,
            Route("/api/whoami", _whoami),
            Route("/api/strings", lambda r: JSONResponse({"ok": True})),
            Route("/images/x.png", _whoami),
            Route("/board", lambda r: JSONResponse({"page": True})),
        ],
        middleware=auth.middleware(),
    )
    return TestClient(app, base_url="https://testserver")


def test_api_without_token_is_401():
    resp = _client().get("/api/whoami")
    assert resp.status_code == 401
    assert resp.json()["error"] == "signed_out"


def test_bad_token_is_401():
    resp = _client().get("/api/whoami", headers={"Authorization": "Bearer nonsense"})
    assert resp.status_code == 401


def test_bearer_token_sets_user():
    resp = _client().get("/api/whoami", headers={"Authorization": "Bearer tok-member"})
    assert resp.json() == {"id": "u-member", "role": "member"}


def test_unknown_profile_reads_as_pending(memory_store):
    identity.set_verifier(lambda tok: {"sub": "u-new", "email": "n@x.org", "exp": time.time() + 60})
    try:
        resp = _client().get("/api/whoami", headers={"Authorization": "Bearer anything"})
    finally:
        identity.set_verifier(None)
    assert resp.json() == {"id": "u-new", "role": "pending"}


def test_session_cookie_authenticates_images():
    c = _client()
    resp = c.post("/api/auth/session", headers={"Authorization": "Bearer tok-member"})
    assert resp.status_code == 200
    assert c.get("/images/x.png").json()["id"] == "u-member"


def test_cookie_is_httponly_and_expires_with_token():
    resp = _client().post("/api/auth/session", headers={"Authorization": "Bearer tok-member"})
    cookie = resp.headers["set-cookie"]
    assert "scicom_session=" in cookie
    assert "HttpOnly" in cookie and "Secure" in cookie and "SameSite=lax" in cookie
    max_age = int(cookie.split("Max-Age=")[1].split(";")[0])
    assert 3000 < max_age <= 3600


def test_session_without_a_valid_token_is_401():
    assert _client().post("/api/auth/session").status_code == 401


def test_logout_clears_the_cookie():
    c = _client()
    c.post("/api/auth/session", headers={"Authorization": "Bearer tok-member"})
    c.post("/api/auth/logout")
    assert c.get("/images/x.png").status_code == 401


def test_open_paths_need_no_token():
    c = _client()
    assert c.get("/api/strings").status_code == 200
    assert c.get("/board").status_code == 200


def test_token_never_logged(caplog):
    caplog.set_level(logging.DEBUG)
    c = _client()
    c.get("/api/whoami", headers={"Authorization": "Bearer tok-bad-secret"})
    c.get("/api/whoami", headers={"Authorization": "Bearer tok-member"})
    assert "tok-" not in caplog.text


def test_cors_allows_authorization_header():
    resp = _client().options(
        "/api/whoami",
        headers={
            "Origin": FRONTEND,
            "Access-Control-Request-Method": "GET",
            "Access-Control-Request-Headers": "authorization",
        },
    )
    assert resp.status_code == 200
    assert "authorization" in resp.headers["access-control-allow-headers"].lower()


def test_verify_token_hs256_with_secret(monkeypatch):
    identity.set_verifier(None)
    monkeypatch.setenv("SUPABASE_JWT_SECRET", "s3cret")
    good = jwt.encode(
        {"sub": "u1", "aud": "authenticated", "exp": int(time.time()) + 60}, "s3cret", algorithm="HS256"
    )
    assert identity.verify_token(good)["sub"] == "u1"
    wrong_aud = jwt.encode({"sub": "u1", "aud": "anon", "exp": int(time.time()) + 60}, "s3cret", algorithm="HS256")
    with pytest.raises(identity.InvalidToken):
        identity.verify_token(wrong_aud)
    expired = jwt.encode({"sub": "u1", "aud": "authenticated", "exp": 1}, "s3cret", algorithm="HS256")
    with pytest.raises(identity.InvalidToken):
        identity.verify_token(expired)


def test_user_from_token_uses_profile_role():
    user = identity.user_from_token("tok-admin")
    assert user.role is Role.admin and user.id == "u-admin"


# --- the real app ------------------------------------------------------------------

def test_the_board_api_needs_sign_in():
    from webui import app as webui

    with TestClient(webui.app) as c:
        assert c.get("/api/history").status_code == 401
        assert c.get("/api/history", headers={"Authorization": "Bearer tok-member"}).status_code == 200


def test_local_config_js_has_public_keys_only(monkeypatch):
    from webui import app as webui

    if not webui._FRONTEND_DIR.is_dir():
        pytest.skip("frontend not checked out next to backend")
    monkeypatch.setenv("SUPABASE_URL", "https://abc.supabase.co")
    monkeypatch.setenv("SUPABASE_ANON_KEY", "anon-public")
    monkeypatch.setenv("SUPABASE_SERVICE_ROLE_KEY", "service-SECRET")
    monkeypatch.setenv("TURNSTILE_SITE_KEY", "site-key")
    with TestClient(webui.app) as c:
        body = c.get("/static/config.js").text
    assert 'globalThis.SCICOM_SUPABASE_URL = "https://abc.supabase.co";' in body
    assert "anon-public" in body and "site-key" in body
    assert "service-SECRET" not in body


def test_the_public_overview_needs_no_sign_in():
    """The landing page renders the tool list from /api/agent before anyone signs in."""
    from webui import app as webui

    with TestClient(webui.app) as c:
        assert c.get("/api/agent").status_code == 200
        assert c.get("/api/strings").status_code == 200
