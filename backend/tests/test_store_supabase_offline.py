"""SupabaseStore pieces that need no network: row mapping and error wrapping."""

from __future__ import annotations

import pytest

from api.store import StoreUnavailable
from api.store_supabase import SupabaseStore, _iso, _ts
from tests.store_contract import make_run


def test_iso_and_ts_roundtrip():
    assert _ts(_iso(1_700_000_000.5)) == pytest.approx(1_700_000_000.5)
    assert _iso(None) is None and _ts(None) is None


def test_run_row_roundtrip():
    rec = make_run("ct_1", "00000000-0000-0000-0000-000000000001", 10.0)
    row = SupabaseStore._run_row(rec)
    assert isinstance(row["created_at"], str) and row["kind"] == "run"
    assert SupabaseStore._run(row) == rec


def test_missing_credentials_is_unavailable():
    with pytest.raises(StoreUnavailable):
        SupabaseStore("", "")


def test_client_errors_become_store_unavailable():
    store = SupabaseStore.__new__(SupabaseStore)

    class Boom:
        def table(self, name):
            raise ConnectionError("network down")

    store._client = Boom()
    with pytest.raises(StoreUnavailable, match="network down"):
        store.get_run("ct_1")
