"""MemoryStore against the shared store contract, plus its outage switch."""

from __future__ import annotations

import pytest

from api.store import StoreUnavailable
from api.store_memory import MemoryStore
from tests.store_contract import *  # noqa: F403 — the contract's test functions
from tests.store_contract import make_run


NAMES = ["alice", "bob", "g1", "g2", "g_old", "g_new", "m_old", "nobody"]


@pytest.fixture
def store():
    return MemoryStore()


@pytest.fixture
def ids():
    return {n: n for n in NAMES}


def test_unavailable_store_raises():
    down = MemoryStore(down=True)
    with pytest.raises(StoreUnavailable):
        down.save_run(make_run("j1", "alice", 1.0))
    with pytest.raises(StoreUnavailable):
        down.ping()
