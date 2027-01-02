"""The board's routes per user: ownership, limits, saved human work, images."""

from __future__ import annotations

import pytest
from starlette.testclient import TestClient

from api import jobs
from api.schema import (
    AgentOutput, Claim, ImageAsset, ImageKind, Platform, PlatformOutput, Status,
)
from api.store import StoreUnavailable, UsageKind, get_store
from tests.conftest import ADMIN, MEMBER, OTHER, auth_headers
from tests.store_contract import make_run
from webui import app as webui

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
    monkeypatch.setattr(webui.uploads, "UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(webui, "_IMAGES_DIR", tmp_path / "images")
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


def _stored(session_id: str, owner, **fields) -> None:
    fields.setdefault("output", _finished().model_dump(mode="json"))
    get_store().save_run(make_run(session_id, owner.id, 0.0, **fields))


def _generate(client: TestClient) -> str:
    sid = client.post("/api/generate", json=_GENERATE).json()["session_id"]
    assert jobs.wait(sid, 5)
    return sid


# --- runs -------------------------------------------------------------------------

def test_generate_records_owner_and_charges_a_run():
    sid = _generate(_as("member"))
    assert get_store().get_run(sid).user_id == MEMBER.id
    assert get_store().usage_since(MEMBER.id, 0.0)[UsageKind.run] == 1


def test_other_members_result_is_404():
    sid = _generate(_as("member"))
    other = _as("other")
    assert other.get(f"/api/job/{sid}/result").status_code == 404
    assert other.get(f"/api/job/{sid}/status").status_code == 404
    assert _as("member").get(f"/api/job/{sid}/result").status_code == 200


def test_admin_can_read_but_redraft_is_404():
    sid = _generate(_as("member"))
    admin = _as("admin")
    assert admin.get(f"/api/job/{sid}/result").status_code == 200
    resp = admin.post("/api/redraft", json={"session_id": sid, "changes": {"language": "en"}})
    assert resp.status_code == 404


def test_owner_can_redraft():
    member = _as("member")
    sid = _generate(member)
    resp = member.post("/api/redraft", json={"session_id": sid, "changes": {"language": "en"}})
    assert resp.status_code == 200
    new = resp.json()["session_id"]
    jobs.wait(new, 5)
    assert get_store().get_run(new).parent_session_id == sid


def test_quota_refusal_is_429_with_featured_sample():
    _stored("j_feat", ADMIN, is_sample=True)
    get_store().write_app_settings({"featured_sample_session_id": "j_feat"})
    demo = _as("demo")
    _generate(demo)
    _generate(demo)
    resp = demo.post("/api/generate", json=_GENERATE)
    assert resp.status_code == 429
    body = resp.json()
    assert body["code"] == "quota_exceeded"
    assert body["featured_sample"] == "j_feat"
    assert body["message_en"] and body["message_zh"]


def test_store_down_preflight_is_503_and_nothing_charged(memory_store, monkeypatch):
    def refuse(rec):
        raise StoreUnavailable("down")

    monkeypatch.setattr(memory_store, "save_run", refuse)
    resp = _as("member").post("/api/generate", json=_GENERATE)
    assert resp.status_code == 503
    assert resp.json()["code"] == "store_unavailable"
    assert memory_store.usage_since(MEMBER.id, 0.0)[UsageKind.run] == 0


def test_paid_calls_are_charged(monkeypatch):
    monkeypatch.setattr(webui, "revise_sentence", lambda *a, **k: "new")
    resp = _as("member").post("/api/revise", json={
        "instruction": "softer", "sentence": "s", "platform": "news", "ledger": [],
    })
    assert resp.status_code == 200
    assert get_store().usage_since(MEMBER.id, 0.0)[UsageKind.call] == 1


def test_pending_user_cannot_spend():
    assert _as("pending").post("/api/generate", json=_GENERATE).status_code == 429


# --- history -----------------------------------------------------------------------

def test_history_is_per_user_and_includes_samples():
    _stored("j_mine", MEMBER)
    _stored("j_theirs", OTHER)
    _stored("j_sample", OTHER, is_sample=True)
    body = _as("member").get("/api/history").json()
    assert [r["session_id"] for r in body["runs"]] == ["j_mine"]
    assert [r["session_id"] for r in body["samples"]] == ["j_sample"]


def test_sample_is_readable_by_a_guest():
    _stored("j_sample", OTHER, is_sample=True)
    assert _as("demo").get("/api/job/j_sample/result").status_code == 200


def test_history_store_down_is_503(memory_store):
    _stored("j_mine", MEMBER)
    client = _as("member")
    original = memory_store.list_runs

    def down(*a, **k):
        raise StoreUnavailable("down")

    memory_store.list_runs = down
    try:
        assert client.get("/api/history").status_code == 503
    finally:
        memory_store.list_runs = original


# --- reviews and conversations ---------------------------------------------------------

def test_save_review_roundtrip():
    _stored("j_mine", MEMBER)
    member = _as("member")
    resp = member.post("/api/save", json={
        "session_id": "j_mine",
        "result": _finished().model_dump(mode="json"),
        "decisions": {"news": {"f1": "accepted"}},
    })
    assert resp.status_code == 200
    assert "b" in resp.json()["texts"]["news"]
    reviews = member.get("/api/run/j_mine/review").json()["reviews"]
    assert reviews[0]["platform"] == "news"
    assert reviews[0]["decisions"] == {"f1": "accepted"}
    assert _as("other").get("/api/run/j_mine/review").status_code == 404


def test_save_on_someone_elses_run_is_404():
    _stored("j_theirs", OTHER)
    resp = _as("member").post("/api/save", json={
        "session_id": "j_theirs", "result": _finished().model_dump(mode="json"),
    })
    assert resp.status_code == 404


def test_conversation_roundtrip():
    _stored("j_mine", MEMBER)
    member = _as("member")
    msgs = [{"role": "you", "text": "make it shorter"}, {"role": "agent", "text": "ok"}]
    assert member.post("/api/conversation", json={"session_id": "j_mine", "messages": msgs}).status_code == 200
    assert member.get("/api/run/j_mine/conversation").json()["messages"] == msgs
    assert _as("other").post(
        "/api/conversation", json={"session_id": "j_mine", "messages": msgs}
    ).status_code == 404


def test_conversation_save_store_down_is_503(memory_store, monkeypatch):
    _stored("j_mine", MEMBER)

    def refuse(*a, **k):
        raise StoreUnavailable("down")

    monkeypatch.setattr(memory_store, "save_conversation", refuse)
    resp = _as("member").post("/api/conversation", json={"session_id": "j_mine", "messages": []})
    assert resp.status_code == 503
    assert resp.json()["code"] == "store_unavailable"


def test_progress_route_returns_recorded_steps():
    sid = _generate(_as("member"))
    steps = _as("member").get(f"/api/run/{sid}/progress").json()["progress"]
    assert steps[0]["stage"] == "fetch" and steps[-1]["stage"] == "done"
    assert _as("other").get(f"/api/run/{sid}/progress").status_code == 404


def test_feedback_on_someone_elses_run_is_404():
    _stored("j_theirs", OTHER)
    resp = _as("member").post("/api/feedback", json={"session_id": "j_theirs", "thumb": "up"})
    assert resp.status_code == 404


# --- images --------------------------------------------------------------------------

def test_image_of_other_user_is_404(tmp_path):
    _stored("j_theirs", OTHER)
    (tmp_path / "images" / "j_theirs").mkdir(parents=True)
    (tmp_path / "images" / "j_theirs" / "cover.png").write_bytes(b"png")
    assert _as("member").get("/images/j_theirs/cover.png").status_code == 404
    assert _as("other").get("/images/j_theirs/cover.png").content == b"png"


def test_image_falls_back_to_signed_url():
    _stored("j_mine", MEMBER)
    get_store().put_object("images", f"{MEMBER.id}/j_mine/cover.png", b"png", "image/png")
    resp = _as("member").get("/images/j_mine/cover.png", follow_redirects=False)
    assert resp.status_code == 307
    assert resp.headers["location"].startswith("memory://images/u-member/j_mine/cover.png")


def test_missing_image_is_404():
    _stored("j_mine", MEMBER)
    assert _as("member").get("/images/j_mine/gone.png").status_code == 404


def test_finished_images_are_uploaded_to_storage(monkeypatch, tmp_path):
    from api import assets

    def fake_illustrate(out, session_id, mode, card, language, liveliness, force=False):
        folder = assets.image_dir(session_id)
        (folder / "cover.png").write_bytes(b"png")
        new = out.model_copy(deep=True)
        new.images = [ImageAsset(kind=ImageKind.cover, path=assets.repo_relative(folder / "cover.png"))]
        return new

    monkeypatch.setattr(jobs, "illustrate", fake_illustrate)
    member = _as("member")
    sid = member.post("/api/generate", json={**_GENERATE, "images": "cover"}).json()["session_id"]
    jobs.wait(sid, 5)
    assert get_store().get_object("images", f"{MEMBER.id}/{sid}/cover.png") == b"png"
    assert get_store().usage_since(MEMBER.id, 0.0)[UsageKind.image] == 1


def test_image_quota_refusal_keeps_draft(monkeypatch):
    called = []
    monkeypatch.setattr(jobs, "illustrate", lambda *a, **k: called.append(1) or a[0])
    get_store().update_profile(MEMBER.id, daily_images=0)
    member = _as("member")
    sid = member.post("/api/generate", json={**_GENERATE, "images": "cover"}).json()["session_id"]
    jobs.wait(sid, 5)
    out = jobs.result(sid)
    assert called == []
    assert out.platform_outputs[0].body == "b"
    assert any(n.code.value == "image_error" for n in out.notices)


# --- uploads ---------------------------------------------------------------------------

def test_upload_is_stored_under_the_user():
    resp = _as("member").post(
        "/api/upload", content=b"%PDF-1.7\n" + b"x" * 50, headers={"X-Filename": "paper.pdf"}
    )
    assert resp.status_code == 200
    name = resp.json()["source"].rsplit("/", 1)[-1]
    assert get_store().get_object("uploads", f"{MEMBER.id}/{name}").startswith(b"%PDF-")


def test_ensure_local_downloads_a_missing_upload(tmp_path):
    from api import uploads

    get_store().put_object("uploads", f"{MEMBER.id}/abc-paper.pdf", b"%PDF-x", "application/pdf")
    gone = tmp_path / "uploads" / "abc-paper.pdf"
    restored = uploads.ensure_local(str(gone), MEMBER.id)
    assert restored == str(gone)
    assert gone.read_bytes() == b"%PDF-x"


# --- me and settings ---------------------------------------------------------------------

def test_me_reports_usage():
    _generate(_as("member"))
    body = _as("member").get("/api/me").json()
    assert body["id"] == MEMBER.id and body["role"] == "member"
    assert body["limits"]["run"] == 20
    assert body["usage_today"]["run"] == 1
    assert body["featured_sample"] is None


def test_settings_write_is_admin_only():
    assert _as("member").post("/api/settings/sources", json={"sources": []}).status_code == 404
    assert _as("member").post("/api/settings/verify", json={}).status_code == 404
    assert _as("member").post("/api/settings/models", json={"models": {}}).status_code == 404
    assert _as("member").get("/api/settings").status_code == 200


# --- outbox sync ------------------------------------------------------------------------

def test_startup_flushes_the_outbox(monkeypatch):
    calls = []
    monkeypatch.setattr(webui.outbox, "flush", lambda store: calls.append(store) or 0)
    monkeypatch.setattr(webui, "_OUTBOX_SYNC_S", 3600)
    with TestClient(webui.app):
        pass
    assert calls and calls[0] is get_store()


def test_me_reports_runs_left():
    assert _as("demo").get("/api/me").json()["runs_left"] == 2
    assert _as("admin").get("/api/me").json()["runs_left"] is None
