"""Daily housekeeping for one Supabase project (run by .github/workflows/supabase-daily.yml).

1. Keep-alive: one small query, so the free tier never pauses the project — a
   recruiter opening a paused demo would see it broken.
2. Guest cleanup: delete anonymous demo guests older than --days (default 7),
   with their runs, reviews, conversations, usage and files. Runs the admin
   marked as samples are kept.

Reads the project from SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY.

    uv run python -m scripts.supabase_daily --days 7
"""

from __future__ import annotations

import argparse
import sys
import time

from api.store import Store, StoreUnavailable, get_store

_DAY_S = 86_400


def cleanup(store: Store, now: float, days: int = 7) -> int:
    """Delete guests created more than `days` ago. Returns how many."""
    stale = store.stale_guests(older_than=now - days * _DAY_S)
    for user_id in stale:
        store.delete_user(user_id)
    return len(stale)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args(argv)
    store = get_store()
    try:
        store.ping()
        removed = cleanup(store, time.time(), args.days)
    except StoreUnavailable as err:
        print(f"database unreachable: {err}", file=sys.stderr)
        return 1
    print(f"ok: project awake, removed {removed} guest(s) older than {args.days} days")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
