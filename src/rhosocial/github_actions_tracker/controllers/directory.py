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

**Deletion is the one exception.** Once a user is erased, a tombstone row in
``ghat_user_tombstones`` answers for their pair, and :meth:`resolve` refuses
with :class:`IdentityTombstonedError` instead of inserting a fresh user. That
is the whole point of the tombstone: the next OAuth callback for the same
person must not quietly undo the deletion. Re-registration is not automatic --
an operator removes the tombstone deliberately.

:meth:`UserDirectoryController.delete` is the erasure flow itself. It follows
the project's ActiveRecord semantics rather than a unit of work: the tombstone
is written first (a later failure must never leave the identity recreatable),
then the owned rows are removed one complete write at a time, then the user row
goes. A retry resumes from whatever is left, because the lookup is by identity
and does not consult the tombstone.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..core.exceptions import IdentityTombstonedError
from ..models import (
    AsyncGhatUser,
    AsyncGhatUserTombstone,
    AsyncPatCredential,
    AsyncRepository,
)
from ..models.binding import AsyncRepositoryBinding
from ..models.pat_credential import PROVIDER_KIND
from ..models.user import identity_fingerprint
from .mixins import DatabaseConnectionMixin

logger = logging.getLogger(__name__)

__all__ = ["UserDeletionResult", "UserDirectoryController"]


@dataclass(frozen=True)
class UserDeletionResult:
    """What one erasure removed (a retry reports what it actually found)."""

    tombstoned: bool
    user_removed: bool
    repositories_removed: int = 0
    credentials_removed: int = 0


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

        Raises:
            IdentityTombstonedError: This identity was deleted. Refused rather
                than recreated; an operator must clear the tombstone.
        """
        async with self.connection():
            tombstone = await AsyncGhatUserTombstone.find_by_identity(issuer, subject)
            if tombstone is not None:
                raise IdentityTombstonedError(
                    f"identity '{issuer}/{subject}' was deleted; refusing to "
                    "recreate it. Re-registration requires an operator to "
                    "remove its tombstone"
                )
            user, _created = await AsyncGhatUser.find_one_or_create(issuer=issuer, subject=subject)
        return user

    async def delete(
        self,
        issuer: str,
        subject: str,
        *,
        reason: str | None = None,
    ) -> UserDeletionResult:
        """Erase the user behind ``(issuer, subject)`` and tombstone the pair.

        Removes the user's repository subscriptions (with their cached CI
        history and credential bindings), the user's own credentials, and the
        user row. An identity that never registered is still tombstoned: the
        request may arrive before the first login, and the answer must be the
        same either way.

        Idempotent: running it again finds the tombstone and no user.

        Args:
            issuer: The token's ``iss``.
            subject: The token's ``sub``.
            reason: Operator note, logged only -- the tombstone keeps no link
                back to the erased identity.
        """
        fingerprint = identity_fingerprint(issuer, subject)
        async with self.connection():
            # First write, and it stands alone: if anything below fails, the
            # identity is already un-recreatable and a retry finishes the job.
            await AsyncGhatUserTombstone.find_one_or_create(identity_hash=fingerprint)
            user = await AsyncGhatUser.find_by_identity(issuer, subject)
            if user is None:
                return UserDeletionResult(tombstoned=True, user_removed=False)
            user_id = user.id
            if user_id is None:  # a persisted row always has one
                raise RuntimeError("the resolved user row has no id")

            repositories = await AsyncRepository.for_user(user_id).all()
            for repository in repositories:
                # The model's own cascade: workflows, runs, attempts, jobs,
                # steps, logs, the webhook secret and the binding.
                await repository.unsubscribe()

            credentials = await AsyncPatCredential.for_user(user_id).all()
            for credential in credentials:
                if credential.id is not None:
                    # The token is being erased, not released: a binding that
                    # still pointed at it would be a dangling reference, so it
                    # goes even if it belongs to somebody else's repository.
                    await AsyncRepositoryBinding.release_for_provider(PROVIDER_KIND, credential.id)
                await credential.delete()

            await user.delete()

        logger.info(
            "Erased a user: repositories=%d credentials=%d reason=%s",
            len(repositories),
            len(credentials),
            reason or "-",
        )
        return UserDeletionResult(
            tombstoned=True,
            user_removed=True,
            repositories_removed=len(repositories),
            credentials_removed=len(credentials),
        )
