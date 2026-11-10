"""One behavioural contract every `api.store.Store` implementation must obey.

Test modules import these functions and provide a `store` fixture (plus, for
the demo-cap test, a way to create profiles), so MemoryStore and SupabaseStore
are held to exactly the same rules.
"""

from __future__ import annotations

import time

from api.identity import Role
from api.schema import JobKind
from api.store import Profile, ReviewRecord, RunRecord, UsageKind


def make_run(session_id: str, user_id: str, created_at: float, **fields) -> RunRecord:
    """A finished-looking run with sensible defaults; override any field."""
    base = dict(
        session_id=session_id,
        user_id=user_id,
        kind=JobKind.run,
        parent_session_id=None,
        status="ok",
        title=f"title {session_id}",
        source="https://arxiv.org/abs/1706.03762",
        language="en",
        platforms=["news"],
        request={"source": "https://arxiv.org/abs/1706.03762"},
        output={"session_id": session_id},
        card={"title": "Attention"},
        progress=[{"stage": "fetch", "message": "fetching", "t": 0.0}],
        channel="board",
        is_sample=False,
        created_at=created_at,
        finished_at=created_at + 60,
    )
    base.update(fields)
    return RunRecord(**base)


def make_profile(user_id: str, role: Role, **fields) -> Profile:
    base = dict(
        id=user_id,
        email=f"{user_id}@example.org",
        role=role,
        is_anonymous=role is Role.demo,
        created_at=time.time(),
    )
    base.update(fields)
    return Profile(**base)


def test_save_and_get_run_roundtrip(store):
    rec = make_run("j_a_1", "alice", 100.0)
    store.save_run(rec)
    assert store.get_run("j_a_1") == rec
    assert store.get_run("j_missing") is None


def test_save_run_upserts(store):
    store.save_run(make_run("j_a_1", "alice", 100.0, status="running", output=None))
    store.save_run(make_run("j_a_1", "alice", 100.0, status="ok"))
    got = store.get_run("j_a_1")
    assert got.status == "ok"
    assert got.output == {"session_id": "j_a_1"}


def test_list_runs_filters_by_user_and_orders_newest_first(store):
    store.save_run(make_run("j_a_old", "alice", 100.0))
    store.save_run(make_run("j_a_new", "alice", 200.0))
    store.save_run(make_run("j_b_1", "bob", 150.0))
    assert [r.session_id for r in store.list_runs("alice", limit=10)] == ["j_a_new", "j_a_old"]
    assert [r.session_id for r in store.list_runs(None, limit=10)] == ["j_a_new", "j_b_1", "j_a_old"]
    assert [r.session_id for r in store.list_runs(None, limit=1)] == ["j_a_new"]


def test_list_runs_samples_only(store):
    store.save_run(make_run("j_a_1", "alice", 100.0))
    store.save_run(make_run("j_b_1", "bob", 150.0))
    store.set_sample("j_b_1", True)
    assert [r.session_id for r in store.list_runs(None, limit=10, samples=True)] == ["j_b_1"]
    assert store.get_run("j_b_1").is_sample is True


def test_review_and_conversation_roundtrip(store):
    store.save_run(make_run("j_a_1", "alice", 100.0))
    review = ReviewRecord(
        session_id="j_a_1", user_id="alice", platform="news",
        decisions={"f1": "accepted"}, text="edited", updated_at=1.0,
    )
    store.save_review(review)
    store.save_review(review.model_copy(update={"text": "edited again"}))
    assert [r.text for r in store.get_reviews("j_a_1")] == ["edited again"]

    assert store.get_conversation("j_a_1") is None
    store.save_conversation("j_a_1", "alice", [{"role": "user", "text": "hi"}])
    assert store.get_conversation("j_a_1") == [{"role": "user", "text": "hi"}]


def test_try_charge_refuses_past_limit_and_records_nothing(store):
    assert store.try_charge("alice", UsageKind.run, 1, limit=2, since=0.0, session_id="j1") is True
    assert store.try_charge("alice", UsageKind.run, 2, limit=2, since=0.0, session_id="j2") is False
    assert store.usage_since("alice", 0.0)[UsageKind.run] == 1
    # no limit = always allowed
    assert store.try_charge("alice", UsageKind.run, 5, limit=None, since=0.0, session_id=None) is True
    assert store.usage_since("alice", 0.0)[UsageKind.run] == 6


def test_try_charge_respects_window(store):
    assert store.try_charge("alice", UsageKind.call, 1, limit=1, since=0.0, session_id=None) is True
    # a window that starts in the future sees no earlier usage
    assert store.try_charge("alice", UsageKind.call, 1, limit=1, since=time.time() + 60, session_id=None) is True


def test_try_charge_demo_cap_counts_all_demo_users(store):
    store.update_profile("g1", **make_profile("g1", Role.demo).model_dump())
    store.update_profile("g2", **make_profile("g2", Role.demo).model_dump())
    assert store.try_charge("g1", UsageKind.run, 1, limit=2, since=0.0, session_id=None,
                            demo_cap=2, cap_since=0.0) is True
    assert store.try_charge("g2", UsageKind.run, 1, limit=2, since=0.0, session_id=None,
                            demo_cap=2, cap_since=0.0) is True
    # g2 is under its own limit, but the demo account as a whole is at its cap
    assert store.try_charge("g2", UsageKind.run, 1, limit=2, since=0.0, session_id=None,
                            demo_cap=2, cap_since=0.0) is False
    assert store.usage_since(None, 0.0, demo_only=True)[UsageKind.run] == 2


def test_profiles_and_settings(store):
    store.update_profile("alice", **make_profile("alice", Role.member).model_dump())
    got = store.update_profile("alice", daily_runs=5)
    assert got.daily_runs == 5 and got.role is Role.member
    assert store.get_profile("alice").daily_runs == 5
    assert store.get_profile("nobody") is None
    assert [p.id for p in store.list_profiles()] == ["alice"]

    assert store.read_app_settings() == {}
    store.write_app_settings({"a": 1})
    store.write_app_settings({"b": 2})
    assert store.read_app_settings() == {"a": 1, "b": 2}


def test_objects_roundtrip(store):
    store.put_object("images", "alice/j1/cover.png", b"png", "image/png")
    assert store.get_object("images", "alice/j1/cover.png") == b"png"
    assert store.get_object("images", "alice/j1/nope.png") is None
    assert store.signed_url("images", "alice/j1/cover.png", 300)


def test_delete_user_keeps_sample_runs(store):
    store.update_profile("g1", **make_profile("g1", Role.demo).model_dump())
    store.save_run(make_run("j_g_1", "g1", 100.0))
    store.save_run(make_run("j_g_2", "g1", 110.0))
    store.set_sample("j_g_2", True)
    store.put_object("images", "g1/j_g_1/cover.png", b"x", "image/png")
    store.delete_user("g1")
    assert store.get_run("j_g_1") is None
    assert store.get_run("j_g_2") is not None
    assert store.get_object("images", "g1/j_g_1/cover.png") is None
    assert store.get_profile("g1") is None


def test_stale_guests(store):
    old = make_profile("g_old", Role.demo, created_at=100.0)
    new = make_profile("g_new", Role.demo, created_at=time.time())
    member = make_profile("m_old", Role.member, created_at=100.0)
    for p in (old, new, member):
        store.update_profile(p.id, **p.model_dump())
    assert store.stale_guests(older_than=1000.0) == ["g_old"]
