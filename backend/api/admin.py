"""What the admin can change: roles, limits, sample runs, the demo budget.

Business logic only; `webui` checks that the caller is the admin and marshals.
"""

from __future__ import annotations

from typing import Any

from api import quota
from api.identity import Role, User
from api.store import Profile, UsageKind, get_store

_LIMIT_FIELDS = {UsageKind.run: "daily_runs", UsageKind.image: "daily_images", UsageKind.call: "daily_calls"}


def list_users() -> list[dict[str, Any]]:
    """Every profile with its effective limits and today's usage."""
    rows = []
    for p in get_store().list_profiles():
        user = User(id=p.id, email=p.email, role=p.role, is_anonymous=p.is_anonymous)
        rows.append({
            **p.model_dump(mode="json"),
            "limits": {k.value: v for k, v in quota.limits_for(user).items()},
            "usage_today": {k.value: v for k, v in quota.usage_today(user).items()},
        })
    return rows


def update_user(
    user_id: str, role: Role | None, limits: dict[UsageKind, int | None] | None
) -> Profile:
    """Change a user's role and/or limit overrides (None clears an override).

    Raises:
        LookupError: no such user.
        ValueError: it would leave no admin at all.
    """
    store = get_store()
    current = store.get_profile(user_id)
    if current is None:
        raise LookupError(f"no user {user_id}")
    fields: dict[str, Any] = {}
    if role is not None and role is not current.role:
        if current.role is Role.admin:
            admins = [p for p in store.list_profiles() if p.role is Role.admin]
            if len(admins) <= 1:
                raise ValueError("that is the last admin — make someone else admin first")
        fields["role"] = role
    for kind, value in (limits or {}).items():
        fields[_LIMIT_FIELDS[kind]] = None if value is None else max(0, int(value))
    return store.update_profile(user_id, **fields) if fields else current


def set_sample(session_id: str, sample: bool, featured: bool) -> None:
    """Mark a run as a sample (and optionally THE featured one), or unmark it.

    Raises:
        LookupError: no such run.
    """
    store = get_store()
    if store.get_run(session_id) is None:
        raise LookupError(f"no run {session_id}")
    sample = sample or featured
    store.set_sample(session_id, sample)
    current = store.read_app_settings().get("featured_sample_session_id")
    if featured:
        store.write_app_settings({"featured_sample_session_id": session_id})
    elif current == session_id:
        store.write_app_settings({"featured_sample_session_id": None})


def get_demo_cap() -> dict[UsageKind, int]:
    return quota.demo_cap()


def set_demo_cap(values: dict[UsageKind, int]) -> dict[UsageKind, int]:
    cap = {k.value: v for k, v in quota.demo_cap().items()}
    for kind, value in values.items():
        cap[kind.value] = max(0, int(value))
    get_store().write_app_settings({"demo_cap": cap})
    return quota.demo_cap()


__all__ = ["get_demo_cap", "list_users", "set_demo_cap", "set_sample", "update_user"]
