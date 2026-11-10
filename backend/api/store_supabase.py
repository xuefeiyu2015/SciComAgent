"""`Store` on Supabase: Postgres tables (migrations in ../supabase) and Storage.

Uses the service-role key, so row-level security does not apply here; the
backend enforces ownership itself (api/ownership.py). Every failure to talk to
Supabase is re-raised as `StoreUnavailable` — callers fail loudly or fall back
to the outbox, they never see a supabase-py exception type.
"""

from __future__ import annotations

import functools
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, TypeVar

from api.identity import Role
from api.store import Profile, ReviewRecord, RunRecord, StoreUnavailable, UsageKind

_log = logging.getLogger(__name__)

T = TypeVar("T")

_EPOCH_ISO = "1970-01-01T00:00:00+00:00"


def _iso(ts: float | None) -> str | None:
    return None if ts is None else datetime.fromtimestamp(ts, UTC).isoformat()


def _ts(value: str | None) -> float | None:
    return None if not value else datetime.fromisoformat(value).timestamp()


def _guard(fn: Callable[..., T]) -> Callable[..., T]:
    """Turn any client/network failure into StoreUnavailable, logged once."""

    @functools.wraps(fn)
    def wrapped(self, *args, **kwargs):
        try:
            return fn(self, *args, **kwargs)
        except StoreUnavailable:
            raise
        except Exception as err:
            _log.warning("supabase %s failed: %s", fn.__name__, err)
            raise StoreUnavailable(f"database unreachable ({fn.__name__}): {err}") from err

    return wrapped


class SupabaseStore:
    def __init__(self, url: str, service_key: str, timeout_s: float = 10) -> None:
        if not url or not service_key:
            raise StoreUnavailable("SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY must both be set")
        from supabase import ClientOptions, create_client

        self._client = create_client(
            url,
            service_key,
            options=ClientOptions(
                postgrest_client_timeout=timeout_s,
                storage_client_timeout=int(timeout_s),
                auto_refresh_token=False,
                persist_session=False,
            ),
        )

    # --- row mapping ----------------------------------------------------------

    @staticmethod
    def _run_row(rec: RunRecord) -> dict[str, Any]:
        row = rec.model_dump(mode="json")
        row["created_at"] = _iso(rec.created_at) or _EPOCH_ISO
        row["finished_at"] = _iso(rec.finished_at)
        return row

    @staticmethod
    def _run(row: dict[str, Any]) -> RunRecord:
        return RunRecord.model_validate({
            **row,
            "created_at": _ts(row.get("created_at")) or 0.0,
            "finished_at": _ts(row.get("finished_at")),
            "platforms": row.get("platforms") or [],
            "progress": row.get("progress") or [],
        })

    @staticmethod
    def _profile(row: dict[str, Any]) -> Profile:
        return Profile.model_validate({**row, "created_at": _ts(row.get("created_at")) or 0.0})

    def _table(self, name: str):
        return self._client.table(name)

    # --- health ---------------------------------------------------------------

    @_guard
    def ping(self) -> None:
        self._table("app_settings").select("id").limit(1).execute()

    # --- runs -----------------------------------------------------------------

    @_guard
    def save_run(self, rec: RunRecord) -> None:
        self._table("runs").upsert(self._run_row(rec), on_conflict="session_id").execute()

    @_guard
    def get_run(self, session_id: str) -> RunRecord | None:
        rows = self._table("runs").select("*").eq("session_id", session_id).limit(1).execute().data
        return self._run(rows[0]) if rows else None

    @_guard
    def list_runs(self, user_id: str | None, limit: int, samples: bool = False) -> list[RunRecord]:
        q = self._table("runs").select("*")
        if user_id is not None:
            q = q.eq("user_id", user_id)
        if samples:
            q = q.eq("is_sample", True)
        rows = q.order("created_at", desc=True).limit(limit).execute().data
        return [self._run(r) for r in rows]

    @_guard
    def set_sample(self, session_id: str, is_sample: bool) -> None:
        self._table("runs").update({"is_sample": is_sample}).eq("session_id", session_id).execute()

    # --- human work -----------------------------------------------------------

    @_guard
    def save_review(self, rec: ReviewRecord) -> None:
        row = rec.model_dump(mode="json")
        row["updated_at"] = _iso(rec.updated_at) or _EPOCH_ISO
        self._table("reviews").upsert(row, on_conflict="session_id,platform").execute()

    @_guard
    def get_reviews(self, session_id: str) -> list[ReviewRecord]:
        rows = self._table("reviews").select("*").eq("session_id", session_id).execute().data
        return [
            ReviewRecord.model_validate({**r, "updated_at": _ts(r.get("updated_at")) or 0.0})
            for r in rows
        ]

    @_guard
    def save_conversation(self, session_id: str, user_id: str, messages: list[dict]) -> None:
        self._table("conversations").upsert(
            {
                "session_id": session_id,
                "user_id": user_id,
                "messages": messages,
                "updated_at": _iso(datetime.now(UTC).timestamp()),
            },
            on_conflict="session_id",
        ).execute()

    @_guard
    def get_conversation(self, session_id: str) -> list[dict] | None:
        rows = (
            self._table("conversations").select("messages").eq("session_id", session_id)
            .limit(1).execute().data
        )
        return list(rows[0]["messages"]) if rows else None

    @_guard
    def save_feedback(self, session_id: str, user_id: str, payload: dict) -> None:
        self._table("feedback").insert(
            {"session_id": session_id, "user_id": user_id, "payload": payload}
        ).execute()

    # --- usage ----------------------------------------------------------------

    @_guard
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
        result = self._client.rpc(
            "try_charge",
            {
                "p_user": user_id,
                "p_kind": kind.value,
                "p_n": n,
                "p_limit": limit,
                "p_since": _iso(since),
                "p_session": session_id,
                "p_demo_cap": demo_cap,
                "p_cap_since": _iso(cap_since),
            },
        ).execute()
        return bool(result.data)

    @_guard
    def usage_since(self, user_id: str | None, since: float, demo_only: bool = False) -> dict[UsageKind, int]:
        q = self._table("usage_events").select("kind,n").gte("created_at", _iso(since))
        if user_id is not None:
            q = q.eq("user_id", user_id)
        if demo_only:
            q = q.eq("is_demo", True)
        totals = {k: 0 for k in UsageKind}
        for row in q.execute().data:
            totals[UsageKind(row["kind"])] += int(row["n"])
        return totals

    # --- profiles and settings --------------------------------------------------

    @_guard
    def get_profile(self, user_id: str) -> Profile | None:
        rows = self._table("profiles").select("*").eq("id", user_id).limit(1).execute().data
        return self._profile(rows[0]) if rows else None

    @_guard
    def list_profiles(self) -> list[Profile]:
        rows = self._table("profiles").select("*").order("created_at").execute().data
        return [self._profile(r) for r in rows]

    @_guard
    def update_profile(self, user_id: str, **fields) -> Profile:
        fields.pop("id", None)
        row: dict[str, Any] = {"id": user_id}
        for key, value in fields.items():
            if key == "created_at":
                value = _iso(value)
            elif isinstance(value, Role):
                value = value.value
            row[key] = value
        rows = self._table("profiles").upsert(row, on_conflict="id").execute().data
        return self._profile(rows[0])

    @_guard
    def read_app_settings(self) -> dict:
        rows = self._table("app_settings").select("values").eq("id", 1).limit(1).execute().data
        return dict(rows[0]["values"]) if rows else {}

    @_guard
    def write_app_settings(self, values: dict) -> None:
        merged = {**self.read_app_settings(), **values}
        self._table("app_settings").upsert({"id": 1, "values": merged}, on_conflict="id").execute()

    # --- files ------------------------------------------------------------------

    @_guard
    def put_object(self, bucket: str, path: str, data: bytes, content_type: str) -> None:
        self._client.storage.from_(bucket).upload(
            path, data, {"content-type": content_type, "upsert": "true"}
        )

    @_guard
    def get_object(self, bucket: str, path: str) -> bytes | None:
        from storage3.exceptions import StorageApiError

        try:
            return self._client.storage.from_(bucket).download(path)
        except StorageApiError as err:
            if str(getattr(err, "status", "")) in {"400", "404"} or "not found" in str(err).lower():
                return None
            raise

    @_guard
    def signed_url(self, bucket: str, path: str, ttl_s: int) -> str:
        res = self._client.storage.from_(bucket).create_signed_url(path, ttl_s)
        url = res.get("signedURL") or res.get("signedUrl")
        if not url:
            raise StoreUnavailable(f"no signed URL for {bucket}/{path}")
        return url

    # --- housekeeping -------------------------------------------------------------

    @_guard
    def stale_guests(self, older_than: float) -> list[str]:
        rows = (
            self._table("profiles").select("id").eq("role", Role.demo.value)
            .lt("created_at", _iso(older_than)).execute().data
        )
        return [r["id"] for r in rows]

    def _object_paths(self, bucket: str, user_id: str, keep: set[str]) -> list[str]:
        storage = self._client.storage.from_(bucket)
        paths: list[str] = []
        for folder in storage.list(user_id) or []:
            session_id = folder.get("name", "")
            if not session_id or session_id in keep:
                continue
            prefix = f"{user_id}/{session_id}"
            files = storage.list(prefix) or []
            if not files and "." in session_id:  # a file directly under the user folder
                paths.append(prefix)
            paths.extend(f"{prefix}/{f['name']}" for f in files if f.get("name"))
        return paths

    @_guard
    def delete_user(self, user_id: str) -> None:
        samples = {
            r["session_id"]
            for r in self._table("runs").select("session_id").eq("user_id", user_id)
            .eq("is_sample", True).execute().data
        }
        for bucket in ("images", "uploads"):
            paths = self._object_paths(bucket, user_id, samples)
            if paths:
                self._client.storage.from_(bucket).remove(paths)
        self._table("runs").delete().eq("user_id", user_id).eq("is_sample", False).execute()
        for table in ("reviews", "conversations", "feedback", "usage_events"):
            self._table(table).delete().eq("user_id", user_id).execute()
        try:
            self._client.auth.admin.delete_user(user_id)  # cascades to profiles
        except Exception as err:
            if "not found" not in str(err).lower():
                raise
        self._table("profiles").delete().eq("id", user_id).execute()


__all__ = ["SupabaseStore"]
