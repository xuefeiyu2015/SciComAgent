"""Finished runs that could not be saved because the database was unreachable.

Not a second history: nothing reads these files except `flush`, which writes
each one to the store and deletes it only after the write succeeded. Writes are
upserts by `session_id`, so a crash between the write and the delete just means
the next flush writes the same row again.

On Railway this folder is as temporary as the rest of the disk. That is
accepted — an outage and a redeploy rarely coincide — and the run's result is
still returned to the caller who started it.
"""

from __future__ import annotations

import logging
from pathlib import Path

from api.store import RunRecord, Store, StoreUnavailable

_log = logging.getLogger(__name__)

_OUTBOX_DIR = Path(__file__).resolve().parent.parent / "outputs" / "outbox"


def outbox_dir() -> Path:
    return _OUTBOX_DIR


def write(rec: RunRecord) -> Path:
    """Keep a run that could not reach the store. Returns the file written."""
    _OUTBOX_DIR.mkdir(parents=True, exist_ok=True)
    path = _OUTBOX_DIR / f"{rec.session_id}.json"
    path.write_text(rec.model_dump_json(), encoding="utf-8")
    _log.warning("run %s saved to the outbox; it will sync when the database is back", rec.session_id)
    return path


def flush(store: Store) -> int:
    """Write every outboxed run to `store`. Returns how many were written.

    Stops at the first `StoreUnavailable` (the store is still down; try later).
    A file that cannot be parsed is left in place and logged, never deleted.
    """
    if not _OUTBOX_DIR.exists():
        return 0
    written = 0
    for path in sorted(_OUTBOX_DIR.glob("*.json")):
        try:
            rec = RunRecord.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception as err:
            _log.error("outbox file %s is unreadable (%s); leaving it for a human", path.name, err)
            continue
        try:
            stored = store.get_run(rec.session_id)
            newer = (
                stored is not None and stored.output is not None
                and (stored.finished_at or 0) >= (rec.finished_at or 0)
            )
            if not newer:  # a later save (e.g. images added) must not be undone
                store.save_run(rec)
        except StoreUnavailable:
            break
        written += 1
        try:
            path.unlink()
        except OSError as err:
            _log.warning("outbox %s was synced but could not be removed (%s)", path.name, err)
    return written


__all__ = ["flush", "outbox_dir", "write"]
