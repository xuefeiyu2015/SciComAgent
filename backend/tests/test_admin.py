"""api.admin + settings in the database + the admin routes."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from api import admin, config_loader, settings
from api.identity import Role
from api.store import UsageKind, get_store
from tests.conftest import ADMIN, MEMBER, OTHER, auth_headers
from tests.store_contract import make_run
from webui import app as webui


@pytest.fixture(autouse=True)
def _clear_overlay():
    config_loader.set_overlay({})
    yield
    config_loader.set_overlay({})


# --- settings live in the database when the store is real -------------------------

def test_overlay_beats_yaml(isolated_config):
    isolated_config.write_text("models:\n  drafter: {provider: openai, model: gpt-a}\n", encoding="utf-8")
    config_loader.reload_config()
    assert config_loader.resolve_role("drafter") == ("openai", "gpt-a")
    config_loader.set_overlay({"models": {"drafter": {"provider": "anthropic", "model": "claude-x"}}})
    assert config_loader.resolve_role("drafter") == ("anthropic", "claude-x")


def test_models_write_goes_to_app_settings(monkeypatch, isolated_config):
    monkeypatch.setattr(settings, "_use_store", lambda: True)
    settings.write_models({"drafter": {"provider": "anthropic", "model": "claude-x"}})
    assert get_store().read_app_settings()["models"]["drafter"] == {"provider": "anthropic", "model": "claude-x"}
    assert not isolated_config.exists(), "no YAML written when settings live in the database"
    assert config_loader.resolve_role("drafter") == ("anthropic", "claude-x")


def test_sources_write_goes_to_app_settings(monkeypatch):
    monkeypatch.setattr(settings, "_use_store", lambda: True)
    settings.write_search_sources(["arxiv"])
    assert get_store().read_app_settings()["search"]["sources"] == ["arxiv"]
    assert settings.read_search_sources() == ["arxiv"]


def test_startup_loads_settings_overlay():
    get_store().write_app_settings({"search": {"sources": ["crossref"]}})
    with TestClient(webui.app):
        assert settings.read_search_sources() == ["crossref"]


# --- users and limits ------------------------------------------------------------------

def test_list_users_includes_usage():
    get_store().try_charge(MEMBER.id, UsageKind.run, 2, None, 0.0, None)
    users = {u["id"]: u for u in admin.list_users()}
    assert users[MEMBER.id]["usage_today"]["run"] == 2
    assert users[MEMBER.id]["limits"]["run"] == 20
    assert users[ADMIN.id]["role"] == "admin"


def test_update_user_role_and_limits():
    p = admin.update_user(OTHER.id, role=Role.demo, limits={UsageKind.run: 7})
    assert p.role is Role.demo and p.daily_runs == 7
    p = admin.update_user(OTHER.id, role=None, limits={UsageKind.run: None})
    assert p.daily_runs is None and p.role is Role.demo


def test_cannot_demote_last_admin():
    with pytest.raises(ValueError):
        admin.update_user(ADMIN.id, role=Role.member, limits=None)


# --- samples and the demo cap ----------------------------------------------------------

def test_featured_implies_sample():
    get_store().save_run(make_run("j_a", MEMBER.id, 0.0))
    admin.set_sample("j_a", sample=False, featured=True)
    assert get_store().get_run("j_a").is_sample
    assert get_store().read_app_settings()["featured_sample_session_id"] == "j_a"


def test_unsample_featured_clears_featured():
    get_store().save_run(make_run("j_a", MEMBER.id, 0.0))
    admin.set_sample("j_a", sample=True, featured=True)
    admin.set_sample("j_a", sample=False, featured=False)
    assert not get_store().get_run("j_a").is_sample
    assert get_store().read_app_settings()["featured_sample_session_id"] is None


def test_set_sample_on_unknown_run_is_an_error():
    with pytest.raises(LookupError):
        admin.set_sample("j_nope", sample=True, featured=False)


def test_demo_cap_roundtrip():
    assert admin.set_demo_cap({UsageKind.run: 5})[UsageKind.run] == 5
    assert admin.get_demo_cap()[UsageKind.image] == 10


# --- routes ------------------------------------------------------------------------------

def _as(role):
    return TestClient(webui.app, headers=auth_headers(role))


def test_admin_routes_404_for_member():
    member = _as("member")
    assert member.get("/api/admin/users").status_code == 404
    assert member.post(f"/api/admin/users/{OTHER.id}", json={"role": "admin"}).status_code == 404
    assert member.post("/api/admin/samples", json={"session_id": "x", "sample": True}).status_code == 404
    assert member.get("/api/admin/demo-cap").status_code == 404
    assert member.post("/api/admin/demo-cap", json={"run": 1}).status_code == 404


def test_admin_routes_work_for_admin():
    a = _as("admin")
    assert any(u["id"] == MEMBER.id for u in a.get("/api/admin/users").json()["users"])
    body = a.post(f"/api/admin/users/{OTHER.id}", json={"limits": {"run": 3}}).json()
    assert body["daily_runs"] == 3
    get_store().save_run(make_run("j_a", MEMBER.id, 0.0))
    assert a.post("/api/admin/samples", json={"session_id": "j_a", "sample": True, "featured": True}).status_code == 200
    assert a.post("/api/admin/demo-cap", json={"run": 9}).json()["run"] == 9
    assert a.get("/api/admin/demo-cap").json()["run"] == 9


def test_demoting_last_admin_over_http_is_400():
    resp = _as("admin").post(f"/api/admin/users/{ADMIN.id}", json={"role": "member"})
    assert resp.status_code == 400
