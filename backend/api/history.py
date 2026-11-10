"""Past runs, read back from the store.

`api.jobs` saves every run through `api.store` with its owner. History is a
view over those rows: a user's own runs, the shared sample runs, and — for the
admin only — everyone's runs with the owner's email for debugging.

Only runs that actually produced a draft are offered. A failed fetch is not
something you return to, and listing it would bury the runs that matter.

No models, no network beyond the store. `/api` owns it because "which runs
exist" is a business question; `webui` only marshals the answer.
"""

from __future__ import annotations

import logging

from pydantic import BaseModel, Field

from api.highlight import locate_hedged
from api.identity import User
from api.schema import AgentOutput
from api.store import RunRecord, get_store

_log = logging.getLogger(__name__)

_DEFAULT_LIMIT = 50

# Runs with no draft are filtered after the query, so fetch a little more than
# asked for; a page of mostly-failed runs then still fills the list.
_OVERFETCH = 3


class HistoryEntry(BaseModel):
    """One past run, in the shape the rail renders."""

    session_id: str
    title: str = Field(description="The run's first title option, else its source, else its id.")
    platforms: list[str] = Field(default_factory=list)
    status: str = ""
    claims: int = 0
    flags: int = 0
    hedged: int = Field(default=0, description="Sentences resting on hedged evidence.")
    created_at: float = Field(default=0.0, description="Unix epoch seconds.")
    source: str = Field(default="", description="The paper, when the request was recorded.")
    language: str = ""
    is_sample: bool = False
    owner_email: str = Field(default="", description="Filled only in an admin's everyone-view.")


def list_runs(user: User, limit: int = _DEFAULT_LIMIT, everyone: bool = False) -> list[HistoryEntry]:
    """Past runs that produced a draft, newest first.

    Args:
        user: whose runs. Only an admin may pass `everyone=True`; for anyone
            else it is ignored and they get their own runs.
        limit: how many to return at most.
        everyone: admin only — every user's runs, each with the owner's email.

    Raises:
        StoreUnavailable: the database could not be read. An empty list would
            read as "you have no runs", which is not what happened.
    """
    all_users = everyone and user.is_admin
    rows = get_store().list_runs(None if all_users else user.id, limit=limit * _OVERFETCH)
    emails = _emails() if all_users else {}
    return _entries(rows, limit, emails)


def list_samples(limit: int = 20) -> list[HistoryEntry]:
    """The runs the admin marked as samples, for every signed-in user."""
    rows = get_store().list_runs(None, limit=limit * _OVERFETCH, samples=True)
    return _entries(rows, limit, {})


def _emails() -> dict[str, str]:
    return {p.id: p.email for p in get_store().list_profiles()}


def _entries(rows: list[RunRecord], limit: int, emails: dict[str, str]) -> list[HistoryEntry]:
    entries: list[HistoryEntry] = []
    for rec in rows:
        entry = _entry(rec, emails.get(rec.user_id, ""))
        if entry is not None:
            entries.append(entry)
        if len(entries) >= limit:
            break
    return entries


# --- one row ---------------------------------------------------------------------

def _entry(rec: RunRecord, owner_email: str) -> HistoryEntry | None:
    """Build one history row, or None when this run is not listable."""
    out = _load(rec)
    if out is None or not _has_draft(out):
        return None
    return HistoryEntry(
        session_id=rec.session_id,
        title=_title(out, rec.source, rec.session_id),
        platforms=[d.platform.value for d in out.platform_outputs],
        status=out.status.value,
        claims=len(out.claim_ledger),
        flags=len(out.overreach_flags),
        hedged=sum(
            len(locate_hedged(draft, out.claim_ledger)) for draft in out.platform_outputs
        ),
        created_at=rec.created_at,
        source=rec.source,
        language=rec.language,
        is_sample=rec.is_sample,
        owner_email=owner_email,
    )


def _load(rec: RunRecord) -> AgentOutput | None:
    if rec.output is None:
        return None
    try:
        return AgentOutput.model_validate(rec.output)
    except Exception as err:  # a corrupt row must not sink the whole list
        _log.debug("history: skipping %s (%s)", rec.session_id, err)
        return None


def _has_draft(out: AgentOutput) -> bool:
    """Whether this run left anything worth reopening.

    Prose AND a ledger, because the pipeline cannot produce one without the
    other: `api.pipeline._fetch_and_build_ledger` returns `no_claims` and never
    reaches the drafter when the ledger comes back empty. A run holding a body
    with no claims therefore did not come from a real run — it is a stub left
    by a test — and listing it would bury the runs that matter.
    """
    if not out.claim_ledger:
        return False
    return any(draft.body.strip() for draft in out.platform_outputs)


def _title(out: AgentOutput, source: str, session_id: str) -> str:
    """What to call this run in a list, in descending order of usefulness."""
    for draft in out.platform_outputs:
        for option in draft.title_options:
            if option.strip():
                return option.strip()
    return source or session_id


__all__ = ["HistoryEntry", "list_runs", "list_samples"]
