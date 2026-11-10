"""api.jobs persisting through the store: owner, progress, outbox."""

from __future__ import annotations

import threading

import pytest

from api import jobs, outbox
from api.schema import (
    AgentInput, AgentOutput, Claim, JobState, NoticeCode, Platform, PlatformOutput,
    ProgressEvent, SourceType, Status,
)
from api.store import StoreUnavailable
from tests.conftest import MEMBER, OTHER


def _input() -> AgentInput:
    return AgentInput(source="http://paper", source_type=SourceType.url, platforms=[Platform.news])


def _finished() -> AgentOutput:
    return AgentOutput(
        status=Status.needs_review,
        platform_outputs=[PlatformOutput(platform=Platform.news, body="b", title_options=["T"])],
        claim_ledger=[Claim(claim="c", source_evidence="e", qualifier="q")],
    )


@pytest.fixture(autouse=True)
def _clean():
    with jobs._LOCK:
        jobs._JOBS.clear()
    yield
    with jobs._LOCK:
        jobs._JOBS.clear()


def test_start_saves_running_record_with_owner(monkeypatch, memory_store):
    release = threading.Event()
    monkeypatch.setattr(jobs, "run", lambda inp, on_event=None: (release.wait(5), _finished())[1])
    sid = jobs.start(_input(), owner=MEMBER)
    try:
        rec = memory_store.get_run(sid)
        assert rec.user_id == MEMBER.id
        assert rec.status == "running"
        assert rec.request["source"] == "http://paper"
        assert rec.channel == "board"
    finally:
        release.set()
        jobs.wait(sid, 5)


def test_finished_run_saved_with_output_card_and_progress(monkeypatch, memory_store):
    def emitting(inp, on_event=None):
        on_event(ProgressEvent(stage="ledger", message="ledger built", ledger=[], card={"k": 1}))
        on_event(ProgressEvent(stage="draft:news", message="drafted"))
        return _finished()

    monkeypatch.setattr(jobs, "run", emitting)
    sid = jobs.start(_input(), owner=MEMBER)
    assert jobs.wait(sid, 5)

    rec = memory_store.get_run(sid)
    assert rec.status == "needs_review"
    assert rec.output["platform_outputs"][0]["body"] == "b"
    assert rec.card == {"k": 1}
    assert rec.title == "T"
    assert rec.finished_at is not None
    stages = [p["stage"] for p in rec.progress]
    assert stages[:3] == ["fetch", "ledger", "draft:news"]
    times = [p["t"] for p in rec.progress]
    assert times == sorted(times) and times[0] >= 0
    assert jobs.progress_of(sid) == rec.progress


def test_result_falls_back_to_store_after_registry_eviction(monkeypatch):
    monkeypatch.setattr(jobs, "run", lambda inp, on_event=None: _finished())
    sid = jobs.start(_input(), owner=MEMBER)
    jobs.wait(sid, 5)
    with jobs._LOCK:
        jobs._JOBS.clear()
    assert jobs.result(sid).platform_outputs[0].body == "b"
    assert jobs.status(sid).state is JobState.done
    meta = jobs.run_meta(sid)
    assert meta.owner_id == MEMBER.id and meta.is_sample is False


def test_owner_is_captured_at_submit(monkeypatch, memory_store):
    """The job finishes long after the request that started it; the owner stays."""
    release = threading.Event()
    monkeypatch.setattr(jobs, "run", lambda inp, on_event=None: (release.wait(5), _finished())[1])
    sid = jobs.start(_input(), owner=OTHER)
    assert jobs.run_meta(sid).owner_id == OTHER.id
    release.set()
    jobs.wait(sid, 5)
    assert memory_store.get_run(sid).user_id == OTHER.id


def test_store_down_at_start_refuses_the_run(monkeypatch, memory_store):
    called = []
    monkeypatch.setattr(jobs, "run", lambda inp, on_event=None: called.append(1) or _finished())
    memory_store.down = True
    with pytest.raises(StoreUnavailable):
        jobs.start(_input(), owner=MEMBER)
    assert called == []


def test_store_down_at_finish_writes_outbox_and_adds_saved_locally_notice(monkeypatch, memory_store):
    def run_then_outage(inp, on_event=None):
        memory_store.down = True
        return _finished()

    monkeypatch.setattr(jobs, "run", run_then_outage)
    sid = jobs.start(_input(), owner=MEMBER)
    jobs.wait(sid, 5)

    out = jobs.result(sid)
    assert out.platform_outputs[0].body == "b"
    assert any(n.code is NoticeCode.saved_locally for n in out.notices)
    files = list(outbox.outbox_dir().glob("*.json"))
    assert [f.stem for f in files] == [sid]

    memory_store.down = False
    assert outbox.flush(memory_store) == 1
    assert memory_store.get_run(sid).user_id == MEMBER.id
    assert list(outbox.outbox_dir().glob("*.json")) == []


def test_flush_keeps_file_when_store_still_down(memory_store):
    from tests.store_contract import make_run

    outbox.write(make_run("j_x_1", MEMBER.id, 1.0))
    memory_store.down = True
    assert outbox.flush(memory_store) == 0
    assert len(list(outbox.outbox_dir().glob("*.json"))) == 1


def test_flush_is_idempotent(memory_store, monkeypatch):
    """A crash between the write and the delete must not duplicate the run."""
    from tests.store_contract import make_run

    outbox.write(make_run("j_x_1", MEMBER.id, 1.0))
    real_unlink = outbox.Path.unlink
    monkeypatch.setattr(outbox.Path, "unlink", lambda self, **k: (_ for _ in ()).throw(OSError("crash")))
    assert outbox.flush(memory_store) == 1  # written, but the file could not be removed
    monkeypatch.setattr(outbox.Path, "unlink", real_unlink)
    assert outbox.flush(memory_store) == 1
    assert len(memory_store.list_runs(MEMBER.id, limit=10)) == 1
    assert list(outbox.outbox_dir().glob("*.json")) == []
