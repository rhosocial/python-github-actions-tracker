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

The same controller owns **repository registration**, because it is a fact
about a user rather than about a repository: :meth:`register` and
:meth:`unregister` maintain the ``ghat_user_repositories`` access rows, and
:meth:`list_for_user` reads them back. A repository is global -- one row in
``ghat_repositories`` however many users registered it -- so unregistering is
never a delete of the repository, and registering twice is the same row.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from ..core.exceptions import IdentityTombstonedError, RepositoryNotFoundError
from ..credentials import purge_user_credentials
from ..models import (
    AsyncGhatUser,
    AsyncGhatUserTombstone,
    AsyncRepository,
    AsyncUserRepository,
)
from .mixins import DatabaseConnectionMixin

logger = logging.getLogger(__name__)

__all__ = ["RegistrationResult", "UserDeletionResult", "UserDirectoryController"]


@dataclass(frozen=True)
class UserDeletionResult:
    """What one erasure removed (a retry reports what it actually found)."""

    tombstoned: bool
    user_removed: bool
    #: Access rows removed. The repositories themselves stay: they are global
    #: and may still be used (and are still tracked) by somebody else.
    registrations_removed: int = 0
    credentials_removed: int = 0


@dataclass(frozen=True)
class RegistrationResult:
    """What one register/unregister did, bounded to what a caller needs.

    ``changed`` says whether this call wrote (``False`` on a repeat), while
    ``registered`` is the state afterwards -- the two differ exactly on an
    idempotent retry.
    """

    operation: str
    repository: str
    registered: bool
    changed: bool
    registered_repositories: int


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

    async def set_disabled(
        self,
        issuer: str,
        subject: str,
        *,
        disabled: bool = True,
        reason: str | None = None,
    ) -> AsyncGhatUser:
        """Enable or disable a local identity without deleting it.

        The row is created on first use so an operator can pre-emptively disable
        an identity that has not signed in yet. A tombstoned identity is refused;
        a disabled row stays resolvable and is what the web gate checks.
        """
        from datetime import datetime, timezone

        async with self.connection():
            tombstone = await AsyncGhatUserTombstone.find_by_identity(issuer, subject)
            if tombstone is not None:
                raise IdentityTombstonedError(
                    f"identity '{issuer}/{subject}' was deleted; refusing to change it"
                )
            user, _created = await AsyncGhatUser.find_one_or_create(
                issuer=issuer, subject=subject
            )
            user.disabled_at = datetime.now(timezone.utc) if disabled else None
            await user.save()
        logger.info(
            "identity %s/%s %s%s",
            issuer,
            subject,
            "disabled" if disabled else "enabled",
            f": {reason}" if reason else "",
        )
        return user

    async def delete(
        self,
        issuer: str,
        subject: str,
        *,
        reason: str | None = None,
    ) -> UserDeletionResult:
        """Erase the user behind ``(issuer, subject)`` and tombstone the pair.

        Removes the user's repository **access** rows, the user's own
        credentials, and the user row. The repositories themselves stay: they
        are global, other users may have registered them, and their webhooks
        keep being tracked either way. A repository-level service credential
        has no owner and is not removed -- the repository does not stop
        working because a person was erased. An identity that never registered
        is still tombstoned: the request may arrive before the first login, and
        the answer must be the same either way.

        Idempotent: running it again finds the tombstone and no user.

        Args:
            issuer: The token's ``iss``.
            subject: The token's ``sub``.
            reason: Operator note, logged only -- the tombstone keeps no link
                back to the erased identity.
        """
        fingerprint = AsyncGhatUserTombstone.fingerprint(issuer, subject)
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

            # Access, not the repositories: deleting the user must not take a
            # repository another user still uses (nor one nobody registered --
            # it is still tracked). One complete write per row.
            registrations = await AsyncUserRepository.for_user(user_id).all()
            for registration in registrations:
                await registration.delete()

            # Only credentials that belong to this user. A repository-level
            # service credential is unowned, and its binding stays: the
            # repository's webhook and background work do not depend on who
            # registered it (or on that person existing).
            credentials_removed = await purge_user_credentials(user_id)

            await user.delete()

        logger.info(
            "Erased a user: registrations=%d credentials=%d reason=%s",
            len(registrations),
            credentials_removed,
            reason or "-",
        )
        return UserDeletionResult(
            tombstoned=True,
            user_removed=True,
            registrations_removed=len(registrations),
            credentials_removed=credentials_removed,
        )

    # -- repository registration ------------------------------------------------

    async def find(self, issuer: str, subject: str) -> AsyncGhatUser | None:
        """Return the stored user for ``(issuer, subject)``, without creating one.

        Unlike :meth:`resolve`, a lookup on a page view must not write: it
        answers ``None`` for a person the directory has never seen, and the
        caller decides what that means.
        """
        async with self.connection():
            return await AsyncGhatUser.find_by_identity(issuer, subject)

    async def register(self, user_id: int, repository_full_name: str) -> RegistrationResult:
        """Grant ``user_id`` access to a tracked repository, idempotently.

        The repository must already exist globally (subscribing is the
        operator's flow, with a GitHub credential); this only records that the
        user may use it. A second call returns the same row with
        ``changed=False``.

        Raises:
            RepositoryNotFoundError: No repository is tracked under that name.
        """
        async with self.connection():
            repository = await AsyncRepository.find_by_full_name(repository_full_name)
            if repository is None or repository.id is None:
                raise RepositoryNotFoundError(
                    f"Repository '{repository_full_name}' is not tracked; subscribe it first"
                )
            _row, created = await AsyncUserRepository.register(user_id, repository.id)
            count = await AsyncUserRepository.for_user(user_id).count()
        return RegistrationResult(
            operation="register",
            repository=repository.full_name,
            registered=True,
            changed=created,
            registered_repositories=count,
        )

    async def unregister(self, user_id: int, repository_full_name: str) -> RegistrationResult:
        """Revoke ``user_id``'s access to a repository, idempotently.

        Only this user's access row goes: the repository stays, for other users
        and for the webhook channel. An untracked name or a repeat call is a
        no-op with ``changed=False``, not an error -- the caller wanted the
        access gone, and it is.
        """
        async with self.connection():
            repository = await AsyncRepository.find_by_full_name(repository_full_name)
            removed = False
            if repository is not None and repository.id is not None:
                removed = await AsyncUserRepository.unregister(user_id, repository.id)
            count = await AsyncUserRepository.for_user(user_id).count()
        return RegistrationResult(
            operation="unregister",
            repository=repository_full_name,
            registered=False,
            changed=removed,
            registered_repositories=count,
        )

    async def list_for_user(self, user_id: int) -> list[AsyncRepository]:
        """The repositories one user registered, oldest repository first.

        An empty list means the user has access to nothing (or has not
        registered yet), never that no repository exists: the global rows are
        still there and the webhook channel still tracks them.
        """
        async with self.connection():
            repository_ids = await AsyncUserRepository.repository_ids_for(user_id)
            if not repository_ids:
                return []
            return await (
                AsyncRepository.query()
                .where(AsyncRepository.c.id.in_(repository_ids))
                .order_by((AsyncRepository.c.id, "ASC"))
                .all()
            )
