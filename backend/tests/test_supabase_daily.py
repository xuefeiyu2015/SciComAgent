"""scripts/supabase_daily.py — keep the project awake and clear out old guests."""

from __future__ import annotations

from api.identity import Role
from api.store import get_store
from scripts import supabase_daily as daily
from tests.conftest import MEMBER
from tests.store_contract import make_run

DAY = 86_400


def _guest(user_id: str, created_at: float) -> None:
    get_store().update_profile(user_id, role=Role.demo, is_anonymous=True, created_at=created_at)


def test_cleanup_deletes_old_guests_only():
    now = 100 * DAY
    _guest("g_old", now - 8 * DAY)
    _guest("g_new", now - 1 * DAY)
    removed = daily.cleanup(get_store(), now=now, days=7)
    assert removed == 2, "g_old and the suite's seeded demo guest (created at t=1)"
    assert get_store().get_profile("g_old") is None
    assert get_store().get_profile("g_new") is not None
    assert get_store().get_profile(MEMBER.id) is not None


def test_cleanup_keeps_sample_runs_of_deleted_guest():
    now = 100 * DAY
    _guest("g_old", now - 8 * DAY)
    get_store().save_run(make_run("j_kept", "g_old", 0.0, is_sample=True))
    get_store().save_run(make_run("j_gone", "g_old", 0.0))
    daily.cleanup(get_store(), now=now, days=7)
    assert get_store().get_run("j_kept") is not None
    assert get_store().get_run("j_gone") is None


def test_main_pings_and_cleans(capsys):
    assert daily.main(["--days", "7"]) == 0
    assert "ok" in capsys.readouterr().out


def test_main_fails_when_the_store_is_down(memory_store):
    memory_store.down = True
    assert daily.main([]) == 1
