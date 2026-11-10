"""In-process `Store`: the test suite's store, and a local run's without Supabase.

One lock guards everything, which is what makes `try_charge` atomic here (the
Supabase store gets the same guarantee from a Postgres function). Set
`down = True` to simulate an outage: every call then raises `StoreUnavailable`.
"""

from __future__ import annotations

import threading
import time

from api.identity import Role
from api.store import Profile, ReviewRecord, RunRecord, StoreUnavailable, UsageKind


class MemoryStore:
    def __init__(self, down: bool = False) -> None:
        self.down = down
        self._lock = threading.Lock()
        self._runs: dict[str, RunRecord] = {}
        self._reviews: dict[tuple[str, str], ReviewRecord] = {}
        self._conversations: dict[str, list[dict]] = {}
        self._feedback: list[dict] = []
        self._usage: list[dict] = []  # {user_id, kind, n, session_id, is_demo, at}
        self._profiles: dict[str, Profile] = {}
        self._settings: dict = {}
        self._objects: dict[tuple[str, str], bytes] = {}

    def _check(self) -> None:
        if self.down:
            raise StoreUnavailable("the store is down (simulated)")

    def ping(self) -> None:
        self._check()

    # --- runs ---------------------------------------------------------------

    def save_run(self, rec: RunRecord) -> None:
        self._check()
        with self._lock:
            self._runs[rec.session_id] = rec.model_copy(deep=True)

    def get_run(self, session_id: str) -> RunRecord | None:
        self._check()
        with self._lock:
            rec = self._runs.get(session_id)
            return rec.model_copy(deep=True) if rec else None

    def list_runs(self, user_id: str | None, limit: int, samples: bool = False) -> list[RunRecord]:
        self._check()
        with self._lock:
            rows = [
                r for r in self._runs.values()
                if (user_id is None or r.user_id == user_id) and (not samples or r.is_sample)
            ]
        rows.sort(key=lambda r: r.created_at, reverse=True)
        return [r.model_copy(deep=True) for r in rows[:limit]]

    def set_sample(self, session_id: str, is_sample: bool) -> None:
        self._check()
        with self._lock:
            if session_id in self._runs:
                self._runs[session_id].is_sample = is_sample

    # --- human work ---------------------------------------------------------

    def save_review(self, rec: ReviewRecord) -> None:
        self._check()
        with self._lock:
            self._reviews[(rec.session_id, rec.platform)] = rec.model_copy(deep=True)

    def get_reviews(self, session_id: str) -> list[ReviewRecord]:
        self._check()
        with self._lock:
            return [r.model_copy(deep=True) for (sid, _), r in self._reviews.items() if sid == session_id]

    def save_conversation(self, session_id: str, user_id: str, messages: list[dict]) -> None:
        self._check()
        with self._lock:
            self._conversations[session_id] = [dict(m) for m in messages]

    def get_conversation(self, session_id: str) -> list[dict] | None:
        self._check()
        with self._lock:
            msgs = self._conversations.get(session_id)
            return [dict(m) for m in msgs] if msgs is not None else None

    def save_feedback(self, session_id: str, user_id: str, payload: dict) -> None:
        self._check()
        with self._lock:
            self._feedback.append({"session_id": session_id, "user_id": user_id, **payload})

    # --- usage --------------------------------------------------------------

    def _is_demo(self, user_id: str) -> bool:
        p = self._profiles.get(user_id)
        return bool(p and p.role is Role.demo)

    def _count(self, kind: UsageKind, since: float, user_id: str | None, demo_only: bool) -> int:
        return sum(
            e["n"] for e in self._usage
            if e["kind"] is kind and e["at"] >= since
            and (user_id is None or e["user_id"] == user_id)
            and (not demo_only or e["is_demo"])
        )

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
    ) -> bool:
        self._check()
        with self._lock:
            if limit is not None and self._count(kind, since, user_id, False) + n > limit:
                return False
            if demo_cap is not None:
                window = since if cap_since is None else cap_since
                if self._count(kind, window, None, True) + n > demo_cap:
                    return False
            self._usage.append({
                "user_id": user_id, "kind": kind, "n": n, "session_id": session_id,
                "is_demo": self._is_demo(user_id), "at": time.time(),
            })
            return True

    def usage_since(self, user_id: str | None, since: float, demo_only: bool = False) -> dict[UsageKind, int]:
        self._check()
        with self._lock:
            return {k: self._count(k, since, user_id, demo_only) for k in UsageKind}

    # --- profiles and settings ----------------------------------------------

    def get_profile(self, user_id: str) -> Profile | None:
        self._check()
        with self._lock:
            p = self._profiles.get(user_id)
            return p.model_copy() if p else None

    def list_profiles(self) -> list[Profile]:
        self._check()
        with self._lock:
            return sorted((p.model_copy() for p in self._profiles.values()), key=lambda p: p.created_at)

    def update_profile(self, user_id: str, **fields) -> Profile:
        self._check()
        fields.pop("id", None)
        with self._lock:
            current = self._profiles.get(user_id) or Profile(id=user_id, created_at=time.time())
            updated = Profile.model_validate({**current.model_dump(), **fields, "id": user_id})
            self._profiles[user_id] = updated
            return updated.model_copy()

    def read_app_settings(self) -> dict:
        self._check()
        with self._lock:
            return dict(self._settings)

    def write_app_settings(self, values: dict) -> None:
        self._check()
        with self._lock:
            self._settings.update(values)

    # --- files --------------------------------------------------------------

    def put_object(self, bucket: str, path: str, data: bytes, content_type: str) -> None:
        self._check()
        with self._lock:
            self._objects[(bucket, path)] = bytes(data)

    def get_object(self, bucket: str, path: str) -> bytes | None:
        self._check()
        with self._lock:
            return self._objects.get((bucket, path))

    def signed_url(self, bucket: str, path: str, ttl_s: int) -> str:
        self._check()
        with self._lock:
            if (bucket, path) not in self._objects:
                raise StoreUnavailable(f"no object {bucket}/{path}")  # as Supabase refuses to sign it
        return f"memory://{bucket}/{path}?ttl={ttl_s}"

    # --- housekeeping -------------------------------------------------------

    def stale_guests(self, older_than: float) -> list[str]:
        self._check()
        with self._lock:
            return [
                p.id for p in self._profiles.values()
                if p.role is Role.demo and p.created_at < older_than
            ]

    def delete_user(self, user_id: str) -> None:
        self._check()
        with self._lock:
            for sid in [s for s, r in self._runs.items() if r.user_id == user_id and not r.is_sample]:
                del self._runs[sid]
                self._conversations.pop(sid, None)
            for key in [k for k, r in self._reviews.items() if r.user_id == user_id]:
                del self._reviews[key]
            self._feedback = [f for f in self._feedback if f["user_id"] != user_id]
            self._usage = [e for e in self._usage if e["user_id"] != user_id]
            kept = {s for s, r in self._runs.items() if r.user_id == user_id}  # samples survive
            for key in [
                k for k in self._objects
                if k[1].startswith(f"{user_id}/") and k[1].split("/")[1] not in kept
            ]:
                del self._objects[key]
            self._profiles.pop(user_id, None)


__all__ = ["MemoryStore"]
