# src/rhosocial/github_actions_tracker/controllers/directory.py
"""The local user directory, as one flow: resolve an identity pair to a row.

Resolution is idempotent by construction. The first sight of ``(issuer,
subject)`` inserts; every later sight -- a rotated token, a re-authorization
after a revocation -- returns the same row, because the pair is the key and the
token is not part of it.

``UNIQUE(issuer, subject)`` is what makes that true under concurrency:
``find_one_or_create`` inserts, and when another caller won the race the
violation is caught and the winner is re-read. Two concurrent first sightings
therefore leave exactly one row, not two and not an error.

A disabled row is resolved, not refused. The directory answers "who is this";
what a disabled user may do is access policy, and that decision belongs to the
caller, not to a lookup.
"""

from __future__ import annotations

from ..models import AsyncGhatUser
from .mixins import DatabaseConnectionMixin

__all__ = ["UserDirectoryController"]


class UserDirectoryController(DatabaseConnectionMixin):
    """Resolve an OAuth identity pair to one stable local user row."""

    async def resolve(self, issuer: str, subject: str) -> AsyncGhatUser:
        """Return the user for ``(issuer, subject)``, inserting on first sight.

        Args:
            issuer: The token's ``iss`` -- the authorization server.
            subject: The token's ``sub`` -- the identity at that server.

        Returns:
            The stored row. Its id is stable across re-authorizations, and
            ``is_disabled`` reports a disabled user without hiding the row.
        """
        async with self.connection():
            user, _created = await AsyncGhatUser.find_one_or_create(issuer=issuer, subject=subject)
        return user
