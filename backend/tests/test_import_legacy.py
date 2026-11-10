"""scripts/import_legacy_runs.py — moving the old JSON history into the store."""

from __future__ import annotations

import os

import pytest

from api.schema import AgentInput, AgentOutput, Claim, Platform, PlatformOutput, SourceType, Status
from api.store import get_store
from scripts import import_legacy_runs as imp
from tests.conftest import ADMIN


def _drafted(title="T") -> AgentOutput:
    return AgentOutput(
        status=Status.needs_review,
        platform_outputs=[PlatformOutput(platform=Platform.news, title_options=[title], body="b")],
        claim_ledger=[Claim(claim="c", source_evidence="e", qualifier="q")],
    )


@pytest.fixture
def legacy(tmp_path):
    """An old outputs/ tree: two real runs (one with request, card and image), one failed."""
    jobs = tmp_path / "outputs" / "jobs"
    (jobs / "requests").mkdir(parents=True)
    (jobs / "cards").mkdir()
    (jobs / "j_old_1.json").write_text(_drafted("first").model_dump_json(), encoding="utf-8")
    (jobs / "j_old_2.json").write_text(_drafted("second").model_dump_json(), encoding="utf-8")
    (jobs / "j_old_3.json").write_text(AgentOutput(status=Status.failed).model_dump_json(), encoding="utf-8")
    (jobs / "requests" / "j_old_1.json").write_text(
        AgentInput(source="https://arxiv.org/abs/1706.03762", source_type=SourceType.url).model_dump_json(),
        encoding="utf-8",
    )
    (jobs / "cards" / "j_old_1.json").write_text('{"title": "Attention"}', encoding="utf-8")
    os.utime(jobs / "j_old_1.json", (1_700_000_000, 1_700_000_000))
    img = tmp_path / "outputs" / "images" / "j_old_1"
    img.mkdir(parents=True)
    (img / "cover.png").write_bytes(b"png")
    return tmp_path / "outputs"


def test_import_reports_without_apply(legacy):
    report = imp.import_runs(get_store(), legacy, ADMIN.id, apply=False)
    assert (report.found, report.imported, report.skipped) == (3, 2, 1)
    assert get_store().get_run("j_old_1") is None, "a report writes nothing"


def test_import_writes_runs_with_request_card_and_images(legacy):
    report = imp.import_runs(get_store(), legacy, ADMIN.id, apply=True)
    assert report.imported == 2 and report.images == 1
    rec = get_store().get_run("j_old_1")
    assert rec.user_id == ADMIN.id
    assert rec.source == "https://arxiv.org/abs/1706.03762"
    assert rec.card == {"title": "Attention"}
    assert rec.title == "first"
    assert rec.created_at == 1_700_000_000
    assert get_store().get_object("images", f"{ADMIN.id}/j_old_1/cover.png") == b"png"


def test_import_is_idempotent(legacy):
    imp.import_runs(get_store(), legacy, ADMIN.id, apply=True)
    again = imp.import_runs(get_store(), legacy, ADMIN.id, apply=True)
    assert again.imported == 0 and again.already == 2


def test_import_skips_runs_without_draft(legacy):
    imp.import_runs(get_store(), legacy, ADMIN.id, apply=True)
    assert get_store().get_run("j_old_3") is None


def test_import_refuses_target_mismatch(monkeypatch, legacy, capsys):
    monkeypatch.setenv("SCICOM_ENV", "dev")
    code = imp.main(["--target", "prod", "--admin-email", ADMIN.email, "--source", str(legacy)])
    assert code == 2
    assert "SCICOM_ENV" in capsys.readouterr().err


def test_import_main_resolves_admin_by_email(monkeypatch, legacy, capsys):
    monkeypatch.setenv("SCICOM_ENV", "dev")
    code = imp.main(["--target", "dev", "--admin-email", ADMIN.email, "--source", str(legacy), "--apply"])
    assert code == 0
    assert get_store().get_run("j_old_2").user_id == ADMIN.id


def test_import_main_unknown_admin_email(monkeypatch, legacy, capsys):
    monkeypatch.setenv("SCICOM_ENV", "dev")
    assert imp.main(["--target", "dev", "--admin-email", "nobody@x.org", "--source", str(legacy)]) == 2
