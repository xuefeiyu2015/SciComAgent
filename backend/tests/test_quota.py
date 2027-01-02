"""api.quota — per-role limits, the global demo cap, and the featured sample."""

from __future__ import annotations

import threading

import pytest

from api import quota
from api.identity import Role, User
from api.store import UsageKind, get_store
from tests.conftest import ADMIN, DEMO, MEMBER, PENDING
from tests.store_contract import make_run


def test_member_refused_after_20_runs():
    for _ in range(20):
        quota.charge(MEMBER, UsageKind.run)
    with pytest.raises(quota.QuotaRefusal) as info:
        quota.charge(MEMBER, UsageKind.run)
    assert info.value.kind is UsageKind.run
    assert "today" in info.value.message_en
    assert quota.usage_today(MEMBER)[UsageKind.run] == 20


def test_defaults_per_role():
    assert quota.limits_for(MEMBER) == {UsageKind.run: 20, UsageKind.image: 10, UsageKind.call: 200}
    assert quota.limits_for(DEMO) == {UsageKind.run: 2, UsageKind.image: 2, UsageKind.call: 30}
    assert quota.limits_for(ADMIN) == {UsageKind.run: None, UsageKind.image: None, UsageKind.call: None}
    assert quota.limits_for(PENDING) == {UsageKind.run: 0, UsageKind.image: 0, UsageKind.call: 0}


def test_admin_never_refused():
    for _ in range(50):
        quota.charge(ADMIN, UsageKind.run)


def test_pending_always_refused():
    with pytest.raises(quota.QuotaRefusal):
        quota.charge(PENDING, UsageKind.call)


def test_charging_zero_is_free_and_never_refused():
    quota.charge(PENDING, UsageKind.image, n=0)


def test_guest_limit_is_lifetime_not_daily(monkeypatch):
    quota.charge(DEMO, UsageKind.run)
    # Next "day": a member's window would reset; a guest's does not.
    monkeypatch.setattr(quota, "_today_start", lambda: 10**12)
    quota.charge(DEMO, UsageKind.run)
    with pytest.raises(quota.QuotaRefusal):
        quota.charge(DEMO, UsageKind.run)


def _guest(i: int) -> User:
    user = User(id=f"u-guest-{i}", email="", role=Role.demo, is_anonymous=True)
    get_store().update_profile(user.id, role=Role.demo, is_anonymous=True)
    return user


def test_global_demo_cap_refuses_fresh_guest():
    get_store().write_app_settings({"demo_cap": {"run": 3}})
    quota.charge(_guest(1), UsageKind.run, n=2)
    quota.charge(_guest(2), UsageKind.run)
    with pytest.raises(quota.QuotaRefusal) as info:
        quota.charge(_guest(3), UsageKind.run)
    assert "demo" in info.value.message_en.lower()


def test_demo_cap_defaults():
    assert quota.demo_cap() == {UsageKind.run: 20, UsageKind.image: 10, UsageKind.call: 300}
    get_store().write_app_settings({"demo_cap": {"image": 4}})
    assert quota.demo_cap()[UsageKind.image] == 4
    assert quota.demo_cap()[UsageKind.run] == 20


def test_refusal_carries_featured_sample():
    get_store().save_run(make_run("j_feat", ADMIN.id, 0.0, is_sample=True))
    get_store().write_app_settings({"featured_sample_session_id": "j_feat"})
    quota.charge(DEMO, UsageKind.run, n=2)
    with pytest.raises(quota.QuotaRefusal) as info:
        quota.charge(DEMO, UsageKind.run)
    assert info.value.featured_sample == "j_feat"
    assert info.value.message_zh


def test_featured_sample_none_when_unset_or_deleted():
    assert quota.featured_sample() is None
    get_store().write_app_settings({"featured_sample_session_id": "j_gone"})
    assert quota.featured_sample() is None
    get_store().save_run(make_run("j_not_sample", ADMIN.id, 0.0))
    get_store().write_app_settings({"featured_sample_session_id": "j_not_sample"})
    assert quota.featured_sample() is None


def test_concurrent_charges_never_exceed_limit():
    get_store().update_profile(MEMBER.id, daily_runs=3)
    wins, errors = [], []

    def attempt():
        try:
            quota.charge(MEMBER, UsageKind.run)
            wins.append(1)
        except quota.QuotaRefusal:
            errors.append(1)

    threads = [threading.Thread(target=attempt) for _ in range(20)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(wins) == 3 and len(errors) == 17


def test_profile_override_beats_default():
    get_store().update_profile(MEMBER.id, daily_images=1)
    assert quota.limits_for(MEMBER)[UsageKind.image] == 1
    quota.charge(MEMBER, UsageKind.image)
    with pytest.raises(quota.QuotaRefusal):
        quota.charge(MEMBER, UsageKind.image)


def test_runs_left():
    assert quota.runs_left(ADMIN) is None
    assert quota.runs_left(MEMBER) == 20
    quota.charge(DEMO, UsageKind.run)
    assert quota.runs_left(DEMO) == 1
    assert quota.runs_left(PENDING) == 0


def test_runs_left_for_a_guest_counts_the_demo_cap():
    get_store().write_app_settings({"demo_cap": {"run": 1}})
    quota.charge(_guest(7), UsageKind.run)
    assert quota.runs_left(DEMO) == 0
