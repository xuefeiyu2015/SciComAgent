"""Who may see a run, and who may act on it.

- Read (open its draft, ledger, images, progress): the owner; the admin, for
  debugging; and every signed-in user for a run the admin marked as a sample.
- Act (redraft, converse, revise, review, illustrate): the owner only. The
  admin reads other people's work but never changes it.
- A `pending` user (signed in, never invited) may do neither.
- An unknown run (`meta is None`) is unreadable — routes answer 404, so ids
  cannot be probed.

The backend talks to the database with the service-role key, so these two
functions are what keeps one user's runs from another; the database's RLS
policies are the second wall.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from api.identity import Role, User

if TYPE_CHECKING:
    from api.jobs import RunMeta


def can_read(user: User, meta: RunMeta | None) -> bool:
    if meta is None or user.role is Role.pending:
        return False
    return meta.owner_id == user.id or user.is_admin or meta.is_sample


def can_act(user: User, meta: RunMeta | None) -> bool:
    if meta is None or user.role is Role.pending:
        return False
    return meta.owner_id == user.id


__all__ = ["can_act", "can_read"]
