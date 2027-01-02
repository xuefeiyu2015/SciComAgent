"""The migrations must grant table access themselves.

Older Supabase projects granted every new public table to anon, authenticated
and service_role by default; newer projects do not (a fresh project answered
42501 "permission denied" on every table). So the schema states its own grants:
the backend's service role gets everything, signed-in browsers get SELECT
(row-level security then limits the rows), signed-out visitors get nothing.
"""

from __future__ import annotations

import re
from pathlib import Path

_MIGRATIONS = Path(__file__).resolve().parents[1] / "supabase" / "migrations"
_TABLES = ["profiles", "runs", "reviews", "conversations", "feedback", "usage_events", "app_settings"]


def _sql() -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(_MIGRATIONS.glob("*.sql"))).lower()


def _granted(privilege: str, role: str) -> set[str]:
    out: set[str] = set()
    for m in re.finditer(rf"grant\s+{privilege}\s+on\s+(?:table\s+)?([\w.,\s]+?)\s+to\s+([\w,\s]+);", _sql()):
        if role in [r.strip() for r in m.group(2).split(",")]:
            out |= {t.strip().removeprefix("public.") for t in m.group(1).split(",")}
    return out


def test_service_role_gets_every_table():
    assert set(_TABLES) <= _granted("all", "service_role")


def test_signed_in_browsers_may_only_select():
    assert set(_TABLES) <= _granted("select", "authenticated")
    for verb in ("insert", "update", "delete", "all"):
        assert not _granted(verb, "authenticated"), verb


def test_signed_out_visitors_get_no_table():
    for verb in ("select", "insert", "update", "delete", "all"):
        assert not _granted(verb, "anon"), verb


def test_identity_sequences_are_usable_by_the_backend():
    assert re.search(r"grant\s+usage\s*,\s*select\s+on\s+all\s+sequences\s+in\s+schema\s+public\s+to\s+service_role", _sql())


def test_policy_helper_is_callable_when_signed_in():
    assert re.search(r"grant\s+execute\s+on\s+function\s+public\.is_admin\(\)\s+to\s+authenticated", _sql())
