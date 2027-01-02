"""Spending limits, checked before any paid work starts.

Every model call spends the owner's API budget, so every account has limits:

- member: per UTC day — 20 runs, 10 images, 200 other calls (defaults).
- demo guest: in total, for the life of the guest — 2 runs, 2 images, 30 calls;
  and all guests together share a daily demo cap (20 / 10 / 300 by default,
  `app_settings["demo_cap"]`).
- admin: no limit. pending: nothing at all.

A profile's own `daily_*` value overrides its role's default. The check and the
charge are one store call (`try_charge`), so two requests racing for the last
unit cannot both win.

A refusal carries the featured sample run (if one is set and still a sample)
so the board can show a finished example instead of a dead end.
"""

from __future__ import annotations

import time
from dataclasses import dataclass

from api.identity import Role, User
from api.store import UsageKind, get_store

_DAY_S = 86_400

DEFAULTS: dict[Role, dict[UsageKind, int | None]] = {
    Role.member: {UsageKind.run: 20, UsageKind.image: 10, UsageKind.call: 200},
    Role.demo: {UsageKind.run: 2, UsageKind.image: 2, UsageKind.call: 30},
    Role.admin: {UsageKind.run: None, UsageKind.image: None, UsageKind.call: None},
    Role.pending: {UsageKind.run: 0, UsageKind.image: 0, UsageKind.call: 0},
}

DEMO_CAP_DEFAULT: dict[UsageKind, int] = {UsageKind.run: 20, UsageKind.image: 10, UsageKind.call: 300}

_PROFILE_FIELD = {UsageKind.run: "daily_runs", UsageKind.image: "daily_images", UsageKind.call: "daily_calls"}

# (en, zh) wording per refusal reason. The run messages point at the sample,
# because that is what the board opens next.
_MESSAGES: dict[str, tuple[str, str]] = {
    "run": (
        "You've used today's runs. Here's a finished example while you wait.",
        "今天的生成次数已用完。先看看这个已完成的示例吧。",
    ),
    "image": ("You've used today's images.", "今天的配图次数已用完。"),
    "call": ("You've used today's requests to the assistant.", "今天的助手请求次数已用完。"),
    "guest": (
        "You've used this demo's runs. Here's a finished example to explore.",
        "这个演示的生成次数已用完。看看这个已完成的示例吧。",
    ),
    "demo_cap": (
        "Today's demo runs are used up. Here's a finished example while you wait.",
        "今天的演示次数已用完。先看看这个已完成的示例吧。",
    ),
    "pending": (
        "Your account has not been invited yet — ask the admin for access.",
        "你的账号还没有被邀请，请联系管理员开通。",
    ),
}


@dataclass
class QuotaRefusal(Exception):
    kind: UsageKind
    message_en: str
    message_zh: str
    featured_sample: str | None = None

    def __str__(self) -> str:
        return self.message_en


def _today_start() -> float:
    now = time.time()
    return now - (now % _DAY_S)


def limits_for(user: User) -> dict[UsageKind, int | None]:
    """The user's limits: profile overrides, else the role's defaults."""
    limits = dict(DEFAULTS[user.role])
    if user.role in (Role.admin, Role.pending):
        return limits
    profile = get_store().get_profile(user.id)
    if profile is not None:
        for kind, name in _PROFILE_FIELD.items():
            value = getattr(profile, name)
            if value is not None:
                limits[kind] = value
    return limits


def demo_cap() -> dict[UsageKind, int]:
    """The daily budget all demo guests share, with admin overrides applied."""
    cap = dict(DEMO_CAP_DEFAULT)
    stored = get_store().read_app_settings().get("demo_cap") or {}
    for key, value in stored.items():
        try:
            cap[UsageKind(key)] = int(value)
        except (ValueError, TypeError):
            continue
    return cap


def _window(user: User) -> float:
    """Guests count from the beginning of time; everyone else from today 00:00 UTC."""
    return 0.0 if user.role is Role.demo else _today_start()


def usage_today(user: User) -> dict[UsageKind, int]:
    """Usage inside the user's window (all-time for guests)."""
    return get_store().usage_since(user.id, _window(user))


def runs_left(user: User) -> int | None:
    """How many more runs `user` may start now; None = no limit.

    For a guest this is the smaller of their own remaining runs and what is
    left of today's shared demo budget — the board uses it to open the featured
    sample straight away when a guest arrives with nothing left.
    """
    limit = limits_for(user)[UsageKind.run]
    if limit is None:
        return None
    left = max(0, limit - usage_today(user)[UsageKind.run])
    if user.role is Role.demo:
        demo_used = get_store().usage_since(None, _today_start(), demo_only=True)[UsageKind.run]
        left = min(left, max(0, demo_cap()[UsageKind.run] - demo_used))
    return left


def featured_sample() -> str | None:
    """The featured sample's session id, only if it still exists and is a sample."""
    store = get_store()
    session_id = store.read_app_settings().get("featured_sample_session_id")
    if not session_id:
        return None
    rec = store.get_run(str(session_id))
    return rec.session_id if rec is not None and rec.is_sample else None


def _refusal(kind: UsageKind, reason: str) -> QuotaRefusal:
    en, zh = _MESSAGES[reason]
    return QuotaRefusal(kind=kind, message_en=en, message_zh=zh, featured_sample=featured_sample())


def charge(user: User, kind: UsageKind, n: int = 1, session_id: str | None = None) -> None:
    """Record `n` units of `kind` for `user`, or refuse without recording anything.

    Raises:
        QuotaRefusal: the user's own limit, or the shared demo cap, is reached.
        StoreUnavailable: the database could not be reached (nothing charged).
    """
    if n <= 0:
        return
    if user.role is Role.pending:
        raise _refusal(kind, "pending")

    limit = limits_for(user)[kind]
    store = get_store()
    if user.role is Role.demo:
        # One atomic call checks the guest's own (lifetime) limit AND the
        # shared daily demo cap, so concurrent guests cannot overshoot either.
        if store.try_charge(
            user.id, kind, n, limit, _window(user), session_id,
            demo_cap=demo_cap()[kind], cap_since=_today_start(),
        ):
            return
        own_used = store.usage_since(user.id, _window(user))[kind]
        own_full = limit is not None and own_used + n > limit
        if kind is UsageKind.run:
            raise _refusal(kind, "guest" if own_full else "demo_cap")
        raise _refusal(kind, kind.value)

    if not store.try_charge(user.id, kind, n, limit, _window(user), session_id):
        raise _refusal(kind, kind.value)


__all__ = [
    "DEFAULTS", "DEMO_CAP_DEFAULT", "QuotaRefusal", "charge", "demo_cap",
    "featured_sample", "limits_for", "runs_left", "usage_today",
]
