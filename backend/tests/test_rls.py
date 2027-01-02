"""Row-level security on a real (dev) Supabase project — the database's own wall.

The backend uses the service-role key and enforces ownership in api/ownership.py.
These tests check the second wall: what a browser holding one user's token
could read or change directly. Deselected by default; run with

    SUPABASE_TEST_URL=... SUPABASE_TEST_SERVICE_ROLE_KEY=... SUPABASE_TEST_ANON_KEY=... \\
        uv run pytest -q -m supabase tests/test_rls.py

Never against prod: it creates and deletes users.
"""

from __future__ import annotations

import os
import uuid

import pytest

pytestmark = pytest.mark.supabase


def _env() -> tuple[str, str, str]:
    url = os.environ.get("SUPABASE_TEST_URL", "")
    service = os.environ.get("SUPABASE_TEST_SERVICE_ROLE_KEY", "")
    anon = os.environ.get("SUPABASE_TEST_ANON_KEY", "")
    if not (url and service and anon):
        pytest.skip("SUPABASE_TEST_URL / _SERVICE_ROLE_KEY / _ANON_KEY not set")
    return url, service, anon


@pytest.fixture
def project():
    from supabase import create_client

    url, service, anon = _env()
    admin = create_client(url, service)
    made: list[str] = []

    def user(invited: bool = True):
        email = f"rls-{uuid.uuid4().hex[:8]}@example.org"
        if invited:
            # An invite link, not an invite email: same server path (the user is
            # created, then marked invited), without spending the hourly email limit.
            uid = admin.auth.admin.generate_link({"type": "invite", "email": email}).user.id
        else:
            uid = admin.auth.admin.create_user({"email": email, "email_confirm": True}).user.id
        made.append(uid)
        # Sign in by redeeming a one-time link token: password and OTP sign-in
        # are refused without a captcha token once CAPTCHA protection is on.
        link = admin.auth.admin.generate_link({"type": "magiclink", "email": email})
        client = create_client(url, anon)
        client.auth.verify_otp({"token_hash": link.properties.hashed_token, "type": "magiclink"})
        return uid, client

    yield admin, user
    admin.table("runs").delete().like("session_id", "rls_%").execute()
    for uid in made:
        admin.auth.admin.delete_user(uid)


def _run(admin, session_id: str, owner: str, sample: bool = False) -> None:
    admin.table("runs").insert(
        {"session_id": session_id, "user_id": owner, "is_sample": sample, "status": "ok"}
    ).execute()


def test_user_cannot_select_others_runs(project):
    admin, user = project
    alice, alice_c = user()
    bob, _ = user()
    _run(admin, "rls_bob", bob)
    _run(admin, "rls_alice", alice)
    seen = {r["session_id"] for r in alice_c.table("runs").select("session_id").like("session_id", "rls_%").execute().data}
    assert seen == {"rls_alice"}


def test_user_can_select_samples(project):
    admin, user = project
    _, alice_c = user()
    bob, _ = user()
    _run(admin, "rls_sample", bob, sample=True)
    seen = {r["session_id"] for r in alice_c.table("runs").select("session_id").like("session_id", "rls_%").execute().data}
    assert "rls_sample" in seen


def test_user_cannot_update_own_role(project):
    admin, user = project
    alice, alice_c = user()
    # Refused outright (no UPDATE grant) or silently matched no row (no UPDATE
    # policy): either way the role must not change.
    try:
        alice_c.table("profiles").update({"role": "admin"}).eq("id", alice).execute()
    except Exception as err:
        assert "42501" in str(err), err
    row = admin.table("profiles").select("role").eq("id", alice).execute().data[0]
    assert row["role"] == "member"


def test_storage_other_folder_denied(project):
    admin, user = project
    _, alice_c = user()
    bob, _ = user()
    admin.storage.from_("images").upload(f"{bob}/rls_x/cover.png", b"png", {"content-type": "image/png"})
    try:
        with pytest.raises(Exception):
            alice_c.storage.from_("images").download(f"{bob}/rls_x/cover.png")
    finally:
        admin.storage.from_("images").remove([f"{bob}/rls_x/cover.png"])


def test_uninvited_email_user_is_pending(project):
    admin, user = project
    stranger, _ = user(invited=False)
    row = admin.table("profiles").select("role").eq("id", stranger).execute().data[0]
    assert row["role"] == "pending"


def test_invited_user_is_member(project):
    # Supabase inserts the user first and sets invited_at in a later UPDATE, so
    # the role cannot be decided on insert alone.
    admin, user = project
    invited, _ = user()
    row = admin.table("profiles").select("role").eq("id", invited).execute().data[0]
    assert row["role"] == "member"
