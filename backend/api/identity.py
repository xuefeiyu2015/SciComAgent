"""Who is asking: the signed-in user and their role.

Roles (see docs/superpowers/specs/2026-11-09-database-and-accounts-design.md):

- ``admin``   the owner; reads everything, no quota.
- ``member``  an invited colleague; own runs only, daily quota.
- ``demo``    an anonymous guest from "Try the demo"; own runs + samples, small lifetime quota.
- ``pending`` signed in but never invited; may do nothing that costs money.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Role(str, Enum):
    admin = "admin"
    member = "member"
    demo = "demo"
    pending = "pending"


@dataclass(frozen=True)
class User:
    id: str
    email: str
    role: Role
    is_anonymous: bool = False

    @property
    def is_admin(self) -> bool:
        return self.role is Role.admin


__all__ = ["Role", "User"]
