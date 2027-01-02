"""SupabaseStore against the shared store contract, on a real (dev) project.

Deselected by default (`-m 'not supabase'` in pyproject). Run with:

    SUPABASE_TEST_URL=... SUPABASE_TEST_SERVICE_ROLE_KEY=... uv run pytest -q -m supabase

Never point it at prod: it creates and deletes users and rows.
"""

from __future__ import annotations

import os
import uuid

import pytest

from tests.store_contract import *  # noqa: F403 — the contract's test functions

pytestmark = pytest.mark.supabase

NAMES = ["alice", "bob", "g1", "g2", "g_old", "g_new", "m_old"]


def _env() -> tuple[str, str]:
    url = os.environ.get("SUPABASE_TEST_URL", "")
    key = os.environ.get("SUPABASE_TEST_SERVICE_ROLE_KEY", "")
    if not url or not key:
        pytest.skip("SUPABASE_TEST_URL / SUPABASE_TEST_SERVICE_ROLE_KEY not set")
    return url, key


@pytest.fixture
def store():
    from api.store_supabase import SupabaseStore

    url, key = _env()
    s = SupabaseStore(url, key)
    # app_settings is one shared row: start the contract from empty and put the
    # project's real settings back afterwards, so a test run leaves no trace.
    settings = s._client.table("app_settings")
    saved = settings.select("values").eq("id", 1).execute().data[0]["values"]
    settings.update({"values": {}}).eq("id", 1).execute()
    yield s
    s._client.table("runs").delete().like("session_id", "ct_%").execute()
    settings.update({"values": saved}).eq("id", 1).execute()


@pytest.fixture
def ids(store):
    """Real auth users for each contract name, deleted afterwards."""
    admin = store._client.auth.admin
    made: dict[str, str] = {}
    for name in NAMES:
        email = f"contract-{name}-{uuid.uuid4().hex[:8]}@example.org"
        made[name] = admin.create_user({"email": email, "email_confirm": True}).user.id
    made["nobody"] = str(uuid.uuid4())
    yield made
    for name, uid in made.items():
        if name == "nobody":
            continue
        store._client.table("usage_events").delete().eq("user_id", uid).execute()
        try:
            store.delete_user(uid)
        except Exception:
            pass
