"""Regression tests for the whole-branch review's findings (feat/database)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from api import admin, jobs, outbox, uploads
from api.schema import AgentOutput, Claim, ImageAsset, ImageKind, ImageMode, Platform, PlatformOutput, Status
from api.store import ReviewRecord, get_store
from tests.conftest import ADMIN, MEMBER, OTHER, auth_headers
from tests.store_contract import make_run
from webui import app as webui

_ROOT = Path(__file__).resolve().parents[2]
_GENERATE = {"source": "https://arxiv.org/abs/1706.03762", "source_type": "url"}


def _finished() -> AgentOutput:
    return AgentOutput(
        status=Status.needs_review,
        platform_outputs=[PlatformOutput(platform=Platform.news, body="b", title_options=["T"])],
        claim_ledger=[Claim(claim="c", source_evidence="e", qualifier="q")],
    )


@pytest.fixture(autouse=True)
def _quiet(monkeypatch, tmp_path):
    monkeypatch.setattr(webui.settings, "drafter_reviewer_distinct", lambda: True)
    monkeypatch.setattr(jobs, "run", lambda inp, on_event=None: _finished())
    monkeypatch.setattr(uploads, "UPLOAD_DIR", tmp_path / "uploads")
    with jobs._LOCK:
        jobs._JOBS.clear()
    yield
    for record in list(jobs._JOBS.values()):
        if record.future is not None:
            record.future.result(timeout=10)
    with jobs._LOCK:
        jobs._JOBS.clear()


def _as(role: str) -> TestClient:
    return TestClient(webui.app, headers=auth_headers(role))


# 1. A live job marked as the featured sample is readable by guests.
def test_a_live_job_marked_featured_replays_for_a_guest():
    sid = _as("admin").post("/api/generate", json=_GENERATE).json()["session_id"]
    assert jobs.wait(sid, 5)
    admin.set_sample(sid, sample=True, featured=True)
    guest = _as("demo")
    assert guest.get(f"/api/run/{sid}/progress").status_code == 200
    assert guest.get(f"/api/job/{sid}/result").status_code == 200


# 2. Browsers may only READ tables; nothing writes through RLS but the backend.
def test_migration_grants_browsers_no_write_policies():
    sql = (_ROOT / "backend/supabase/migrations/20261109000000_accounts.sql").read_text(encoding="utf-8")
    policies = re.findall(r"create policy \w+ on [\w.]+\s+for (\w+)", sql)
    assert policies and set(policies) == {"select"}, policies


def test_reviews_of_a_run_come_only_from_its_owner():
    get_store().save_run(make_run("j_s", OTHER.id, 0.0, is_sample=True, output=_finished().model_dump(mode="json")))
    get_store().save_review(ReviewRecord(session_id="j_s", user_id=OTHER.id, platform="news", text="real"))
    get_store().save_review(ReviewRecord(session_id="j_s", user_id=MEMBER.id, platform="xhs", text="injected"))
    reviews = _as("member").get("/api/run/j_s/review").json()["reviews"]
    assert [r["text"] for r in reviews] == ["real"]


# 3. A pdf source must be one of the caller's own uploads.
def test_pdf_source_outside_uploads_is_refused(tmp_path):
    secret = tmp_path / "elsewhere" / "secret.pdf"
    secret.parent.mkdir()
    secret.write_bytes(b"%PDF-secret")
    resp = _as("member").post("/api/generate", json={"source": str(secret), "source_type": "pdf"})
    assert resp.status_code == 400


def test_pdf_source_from_another_users_upload_is_refused():
    other_client = _as("other")
    up = other_client.post("/api/upload", content=b"%PDF-1.7\n" + b"x" * 20, headers={"X-Filename": "p.pdf"}).json()
    resp = _as("member").post("/api/generate", json={"source": up["source"], "source_type": "pdf"})
    assert resp.status_code == 400


def test_own_upload_is_accepted():
    member = _as("member")
    up = member.post("/api/upload", content=b"%PDF-1.7\n" + b"x" * 20, headers={"X-Filename": "p.pdf"}).json()
    resp = member.post("/api/generate", json={"source": up["source"], "source_type": "pdf"})
    assert resp.status_code == 200
    jobs.wait(resp.json()["session_id"], 5)


def test_pdf_url_is_still_fine():
    resp = _as("member").post("/api/generate", json={"source": "https://x.org/p.pdf", "source_type": "pdf"})
    assert resp.status_code == 200
    jobs.wait(resp.json()["session_id"], 5)


# 4. The daily workflow's first step must not depend on a checkout.
def test_daily_workflow_skip_step_runs_before_checkout_safely():
    wf = yaml.safe_load((_ROOT / ".github/workflows/supabase-daily.yml").read_text(encoding="utf-8"))
    job = wf["jobs"]["housekeeping"]
    first = job["steps"][0]
    default_dir = job.get("defaults", {}).get("run", {}).get("working-directory")
    assert "run" in first
    assert first.get("working-directory", default_dir) in (None, ".")


# 5. The cookie is only a credential for image loads.
def test_cookie_alone_cannot_call_the_api():
    c = TestClient(webui.app)
    c.post("/api/auth/session", headers=auth_headers("member"))
    assert c.post("/api/generate", json=_GENERATE).status_code == 401
    assert c.get("/api/history").status_code == 401


def test_cookie_still_loads_images(tmp_path, monkeypatch):
    monkeypatch.setattr(webui, "_IMAGES_DIR", tmp_path / "images")
    get_store().save_run(make_run("j_mine", MEMBER.id, 0.0))
    (tmp_path / "images" / "j_mine").mkdir(parents=True)
    (tmp_path / "images" / "j_mine" / "cover.png").write_bytes(b"png")
    c = TestClient(webui.app)
    c.post("/api/auth/session", headers=auth_headers("member"))
    assert c.get("/images/j_mine/cover.png").content == b"png"


# 6. A stale outbox copy never overwrites a newer stored run.
def test_outbox_flush_does_not_regress_a_newer_row(memory_store, monkeypatch):
    def run_then_outage(inp, on_event=None):
        memory_store.down = True
        return _finished()

    monkeypatch.setattr(jobs, "run", run_then_outage)
    sid = jobs.start(_input := __import__("api.schema", fromlist=["AgentInput"]).AgentInput(
        source="http://paper", source_type="url"), owner=ADMIN)
    jobs.wait(sid, 5)
    memory_store.down = False

    def fake_illustrate(out, session_id, mode, card, language, liveliness, force=False):
        new = out.model_copy(deep=True)
        new.images = [ImageAsset(kind=ImageKind.cover, path="outputs/images/x/cover.png")]
        return new

    monkeypatch.setattr(jobs, "illustrate", fake_illustrate)
    jobs.illustrate_session(sid, ImageMode.cover, owner=ADMIN)
    assert memory_store.get_run(sid).output["images"]

    outbox.flush(memory_store)
    assert memory_store.get_run(sid).output["images"], "the older outbox copy must not win"
    assert list(outbox.outbox_dir().glob("*.json")) == []
