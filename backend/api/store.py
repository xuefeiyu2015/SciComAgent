"""Durable storage for runs, reviews, conversations, usage and files.

One `Store` protocol, two implementations:

- `api.store_memory.MemoryStore`  — in-process; the test suite and a local run
  without Supabase credentials use it.
- `api.store_supabase.SupabaseStore` — Supabase Postgres + Storage, used hosted
  and for local debugging against the `dev` project.

The store knows nothing about who may see what: it answers questions about
rows. Ownership rules live in `api.ownership`, quotas in `api.quota`. Every
user-owned row carries `user_id`, so one database serves every user.

Any failure to reach the backing service is raised as `StoreUnavailable`, so
callers can fail loudly (pre-flight) or fall back to the outbox (after a run)
without knowing which implementation is behind the protocol.
"""

from __future__ import annotations

import logging
import os
from enum import Enum
from typing import Literal, Protocol

from pydantic import BaseModel, Field

from api.identity import Role
from api.schema import JobKind

_log = logging.getLogger(__name__)


class StoreUnavailable(Exception):
    """The backing store could not be reached or refused the operation."""


class UsageKind(str, Enum):
    run = "run"      # a first run or a redraft
    image = "image"  # one generated image
    call = "call"    # any other paid model call (converse, revise, recheck, ...)


class RunRecord(BaseModel):
    """One run as stored: what was asked, what came back, and who owns it."""

    session_id: str
    user_id: str
    kind: JobKind = JobKind.run
    parent_session_id: str | None = None
    status: str = "running"
    title: str = ""
    source: str = ""
    language: str = ""
    platforms: list[str] = Field(default_factory=list)
    request: dict | None = None
    output: dict | None = None
    card: dict | None = None
    progress: list[dict] = Field(
        default_factory=list, description="[{stage, message, t}] — t is seconds since start."
    )
    channel: Literal["board", "mcp"] = "board"
    is_sample: bool = False
    created_at: float = 0.0
    finished_at: float | None = None


class Profile(BaseModel):
    """A user's role and limit overrides. A None limit means the role's default."""

    id: str
    email: str = ""
    role: Role = Role.pending
    is_anonymous: bool = False
    daily_runs: int | None = None
    daily_images: int | None = None
    daily_calls: int | None = None
    created_at: float = 0.0


class ReviewRecord(BaseModel):
    """The human's decisions on one platform's draft."""

    session_id: str
    user_id: str
    platform: str
    decisions: dict = Field(default_factory=dict)
    text: str = ""
    updated_at: float = 0.0


class Store(Protocol):
    def ping(self) -> None: ...

    # runs
    def save_run(self, rec: RunRecord) -> None: ...
    def get_run(self, session_id: str) -> RunRecord | None: ...
    def list_runs(self, user_id: str | None, limit: int, samples: bool = False) -> list[RunRecord]: ...
    def set_sample(self, session_id: str, is_sample: bool) -> None: ...

    # human work
    def save_review(self, rec: ReviewRecord) -> None: ...
    def get_reviews(self, session_id: str) -> list[ReviewRecord]: ...
    def save_conversation(self, session_id: str, user_id: str, messages: list[dict]) -> None: ...
    def get_conversation(self, session_id: str) -> list[dict] | None: ...
    def save_feedback(self, session_id: str, user_id: str, payload: dict) -> None: ...

    # usage
    def try_charge(
        self,
        user_id: str,
        kind: UsageKind,
        n: int,
        limit: int | None,
        since: float,
        session_id: str | None,
        demo_cap: int | None = None,
        cap_since: float | None = None,
    ) -> bool: ...
    def usage_since(
        self, user_id: str | None, since: float, demo_only: bool = False
    ) -> dict[UsageKind, int]: ...

    # profiles and settings
    def get_profile(self, user_id: str) -> Profile | None: ...
    def list_profiles(self) -> list[Profile]: ...
    def update_profile(self, user_id: str, **fields) -> Profile: ...
    def read_app_settings(self) -> dict: ...
    def write_app_settings(self, values: dict) -> None: ...

    # files
    def put_object(self, bucket: str, path: str, data: bytes, content_type: str) -> None: ...
    def get_object(self, bucket: str, path: str) -> bytes | None: ...
    def signed_url(self, bucket: str, path: str, ttl_s: int) -> str: ...

    # housekeeping
    def stale_guests(self, older_than: float) -> list[str]: ...
    def delete_user(self, user_id: str) -> None: ...


_STORE: Store | None = None


def _from_env() -> Store:
    kind = os.environ.get("SCICOM_STORE", "").strip().lower()
    url = os.environ.get("SUPABASE_URL", "").strip()
    if kind == "supabase" or (not kind and url):
        from api.store_supabase import SupabaseStore

        return SupabaseStore(url, os.environ.get("SUPABASE_SERVICE_ROLE_KEY", ""))
    from api.store_memory import MemoryStore

    _log.warning(
        "no Supabase configured (SUPABASE_URL unset) — using the in-memory store; "
        "nothing will survive a restart"
    )
    return MemoryStore()


def get_store() -> Store:
    """The process-wide store, built from the environment on first use."""
    global _STORE
    if _STORE is None:
        _STORE = _from_env()
    return _STORE


def set_store(store: Store | None) -> None:
    """Install a store (tests, scripts). None resets to build-from-env."""
    global _STORE
    _STORE = store


__all__ = [
    "Profile", "ReviewRecord", "RunRecord", "Store", "StoreUnavailable", "UsageKind",
    "get_store", "set_store",
]
