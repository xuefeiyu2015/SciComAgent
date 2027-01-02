"""api.ownership — who may read a run, and who may act on it."""

from __future__ import annotations

from api.jobs import RunMeta
from api.ownership import can_act, can_read
from api.schema import JobKind
from tests.conftest import ADMIN, DEMO, MEMBER, OTHER, PENDING


def _meta(owner, sample=False) -> RunMeta:
    return RunMeta(owner_id=owner.id, is_sample=sample, kind=JobKind.run)


def test_owner_reads_and_acts():
    assert can_read(MEMBER, _meta(MEMBER)) and can_act(MEMBER, _meta(MEMBER))


def test_member_cannot_read_others_run():
    assert not can_read(MEMBER, _meta(OTHER))
    assert not can_act(MEMBER, _meta(OTHER))


def test_admin_reads_but_cannot_act_on_others_run():
    assert can_read(ADMIN, _meta(OTHER))
    assert not can_act(ADMIN, _meta(OTHER))
    assert can_act(ADMIN, _meta(ADMIN))


def test_everyone_reads_samples_nobody_else_acts():
    sample = _meta(OTHER, sample=True)
    for user in (MEMBER, DEMO, ADMIN):
        assert can_read(user, sample)
        assert not can_act(user, sample)
    assert can_act(OTHER, sample), "the owner still owns their sample"


def test_unknown_session_is_unreadable():
    for user in (MEMBER, ADMIN, DEMO):
        assert not can_read(user, None)
        assert not can_act(user, None)


def test_pending_user_cannot_act():
    assert not can_act(PENDING, _meta(PENDING))
    assert can_read(PENDING, _meta(OTHER, sample=True)) is False
