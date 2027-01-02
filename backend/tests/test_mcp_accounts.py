"""MCP runs belong to one service user and can only see that user's runs."""

from __future__ import annotations

import pytest

from api import jobs
from api.identity import Role
from api.schema import (
    AgentOutput, Claim, ImageMode, JobState, NoticeCode, Platform, PlatformOutput, SourceType, Status,
)
from api.store import UsageKind, get_store
from mcp_server import server
from tests.conftest import MEMBER
from tests.store_contract import make_run

MCP_ID = "u-mcp-service"


def _finished() -> AgentOutput:
    return AgentOutput(
        status=Status.needs_review,
        platform_outputs=[PlatformOutput(platform=Platform.news, body="b")],
        claim_ledger=[Claim(claim="c", source_evidence="e", qualifier="q")],
    )


@pytest.fixture(autouse=True)
def _service_user(monkeypatch):
    monkeypatch.setenv("SCICOM_MCP_USER_ID", MCP_ID)
    get_store().update_profile(MCP_ID, email="mcp@example.org", role=Role.member)
    monkeypatch.setattr(jobs, "run", lambda inp, on_event=None: _finished())
    with jobs._LOCK:
        jobs._JOBS.clear()
    yield
    for record in list(jobs._JOBS.values()):
        if record.future is not None:
            record.future.result(timeout=10)
    with jobs._LOCK:
        jobs._JOBS.clear()


def test_mcp_generate_owned_by_service_user():
    out = server.generate(source="http://paper", source_type=SourceType.url, wait_seconds=5)
    rec = get_store().get_run(out.session_id)
    assert rec.user_id == MCP_ID and rec.channel == "mcp"
    assert get_store().usage_since(MCP_ID, 0.0)[UsageKind.run] == 1


def test_mcp_cannot_read_board_users_run():
    get_store().save_run(make_run("j_board", MEMBER.id, 0.0, output=_finished().model_dump(mode="json")))
    assert server.job_result("j_board").notices[0].code is NoticeCode.unknown_session
    assert server.job_status("j_board").state is JobState.lost
    redrafted = server.redraft(session_id="j_board", language="en")
    assert redrafted.status is Status.failed
    assert redrafted.notices[0].code is NoticeCode.unknown_session
    illustrated = server.illustrate("j_board", ImageMode.cover)
    assert illustrated.notices[0].code is NoticeCode.unknown_session


def test_mcp_reads_its_own_run():
    out = server.generate(source="http://paper", source_type=SourceType.url, wait_seconds=5)
    assert server.job_result(out.session_id).platform_outputs[0].body == "b"


def test_mcp_quota_refusal_is_a_notice():
    get_store().update_profile(MCP_ID, daily_runs=0)
    out = server.generate(source="http://paper", source_type=SourceType.url, wait_seconds=5)
    assert out.status is Status.failed
    assert out.notices[0].code is NoticeCode.quota_exceeded


def test_mcp_without_service_user_fails_politely(monkeypatch):
    monkeypatch.delenv("SCICOM_MCP_USER_ID")
    out = server.generate(source="http://paper", source_type=SourceType.url, wait_seconds=5)
    assert out.status is Status.failed
    assert "SCICOM_MCP_USER_ID" in out.notices[0].message


def test_mcp_paid_tools_charge_a_call(monkeypatch):
    monkeypatch.setattr(server, "check_faithfulness", lambda *a, **k: [])
    server.check_draft(draft=PlatformOutput(platform=Platform.news, body="b"), ledger=[])
    assert get_store().usage_since(MCP_ID, 0.0)[UsageKind.call] == 1


def test_mcp_check_draft_refusal_is_not_an_empty_audit(monkeypatch):
    monkeypatch.setattr(server, "check_faithfulness", lambda *a, **k: [])
    get_store().update_profile(MCP_ID, daily_calls=0)
    flags = server.check_draft(draft=PlatformOutput(platform=Platform.news, body="b"), ledger=[])
    assert len(flags) == 1
    assert "limit" in flags[0].issue.lower()
