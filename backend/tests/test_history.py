"""Tests for api.history — listing past runs from the store. No models, no network.

What is pinned: newest first, per user, runs that produced nothing are not
offered, one unreadable row never takes the list down, samples are listed for
everyone, and admin can list everyone's runs with the owner's email.
"""

from __future__ import annotations

import pytest

from api import history
from api.schema import (
    AgentOutput,
    Claim,
    ConfidenceLevel,
    OverreachFlag,
    Platform,
    PlatformOutput,
    Status,
)
from api.store import StoreUnavailable, get_store
from tests.conftest import ADMIN, DEMO, MEMBER, OTHER
from tests.store_contract import make_run


def _drafted(title: str = "一篇稿子") -> AgentOutput:
    return AgentOutput(
        status=Status.needs_review,
        platform_outputs=[
            PlatformOutput(platform=Platform.news, title_options=[title], body="正文 (c1)。")
        ],
        claim_ledger=[
            Claim(id="c1", claim="c", source_evidence="e", qualifier="q",
                  confidence=ConfidenceLevel.medium)
        ],
        overreach_flags=[OverreachFlag(text="正文", reason="r", platform=Platform.news)],
    )


def _save(session_id: str, out: AgentOutput | None, *, owner=MEMBER, **fields) -> None:
    fields.setdefault("output", out.model_dump(mode="json") if out is not None else None)
    get_store().save_run(make_run(session_id, owner.id, 0.0, **fields))


def _fix_created(session_id: str, when: float) -> None:
    rec = get_store().get_run(session_id)
    rec.created_at = when
    get_store().save_run(rec)


# --- listing -------------------------------------------------------------------

def test_lists_runs_newest_first():
    _save("j_a_1", _drafted("older"))
    _save("j_a_2", _drafted("newer"))
    _fix_created("j_a_1", 1_000)
    _fix_created("j_a_2", 2_000)

    assert [run.title for run in history.list_runs(MEMBER)] == ["newer", "older"]


def test_history_lists_only_own_runs():
    _save("j_mine", _drafted("mine"))
    _save("j_theirs", _drafted("theirs"), owner=OTHER)

    assert [r.session_id for r in history.list_runs(MEMBER)] == ["j_mine"]
    assert [r.session_id for r in history.list_runs(MEMBER, everyone=True)] == ["j_mine"], (
        "everyone is honoured for admin only"
    )


def test_admin_history_everyone_includes_owner_email():
    _save("j_mine", _drafted("mine"))
    _save("j_theirs", _drafted("theirs"), owner=OTHER)

    runs = {r.session_id: r for r in history.list_runs(ADMIN, everyone=True)}

    assert set(runs) == {"j_mine", "j_theirs"}
    assert runs["j_theirs"].owner_email == OTHER.email
    assert history.list_runs(ADMIN) == [], "without everyone, admin sees their own runs"


def test_list_samples():
    _save("j_s", _drafted("sample"), owner=OTHER, is_sample=True)
    _save("j_plain", _drafted("plain"), owner=OTHER)

    samples = history.list_samples()

    assert [r.session_id for r in samples] == ["j_s"]
    assert samples[0].is_sample is True
    assert samples[0].owner_email == "", "a sample never reveals who ran it"
    assert [r.session_id for r in history.list_samples()] == [
        r.session_id for r in history.list_samples(limit=5)
    ]
    assert history.list_runs(DEMO) == []


def test_a_run_that_produced_no_draft_is_not_offered():
    _save("j_a_1", _drafted("real"))
    _save("j_a_2", AgentOutput(status=Status.failed))
    _save("j_a_3", None, status="running")

    assert [r.session_id for r in history.list_runs(MEMBER)] == ["j_a_1"]


def test_an_entry_carries_what_the_rail_shows():
    _save("j_a_1", _drafted("标题"), source="https://arxiv.org/abs/1706.03762", language="zh")

    run = history.list_runs(MEMBER)[0]

    assert run.session_id == "j_a_1"
    assert run.title == "标题"
    assert run.platforms == ["news"]
    assert run.status == "needs_review"
    assert run.claims == 1 and run.flags == 1
    assert run.created_at > 0
    assert run.source == "https://arxiv.org/abs/1706.03762"
    assert run.language == "zh"
    assert run.is_sample is False


def test_a_titleless_run_falls_back_to_something_nameable():
    out = _drafted()
    out.platform_outputs[0].title_options = []
    _save("j_a_1", out, source="https://example.org/p")

    assert history.list_runs(MEMBER)[0].title == "https://example.org/p"


def test_one_corrupt_row_does_not_sink_the_list():
    _save("j_a_1", _drafted("good"))
    _save("j_a_2", None, output={"platform_outputs": "not a list"})

    assert [r.title for r in history.list_runs(MEMBER)] == ["good"]


def test_the_limit_is_honoured():
    for i in range(5):
        _save(f"j_a_{i}", _drafted(f"t{i}"))

    assert len(history.list_runs(MEMBER, limit=2)) == 2


def test_an_empty_history_is_not_an_error():
    assert history.list_runs(MEMBER) == []


def test_a_draft_with_an_empty_ledger_is_not_a_real_run():
    """The pipeline returns no_claims before drafting, so this shape can only
    come from a stub — listing it would bury the runs that matter."""
    out = _drafted("stub")
    out.claim_ledger = []
    _save("j_a_1", out)

    assert history.list_runs(MEMBER) == []


def test_store_outage_is_raised_not_hidden(memory_store):
    """An empty list would read as "you have no runs" — say the database is down."""
    _save("j_a_1", _drafted("good"))
    memory_store.down = True

    with pytest.raises(StoreUnavailable):
        history.list_runs(MEMBER)
