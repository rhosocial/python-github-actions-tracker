# tests/adapters/test_agentplane_user_deletion.py
"""Erasing a user: their access and credentials go, the tombstone stays.

The directory is the only writer here, so these tests write real rows in the
PostgreSQL fixture and read them back with the real models:

* deletion removes the user row, the user's repository *access* rows and their
  credentials -- but not the repositories themselves, which are global and may
  still be registered (and tracked) for somebody else;
* the tombstone is a one-way fingerprint, not the subject;
* the next ``resolve`` for the same pair is refused instead of recreating the
  user -- the whole reason the tombstone exists;
* a retry is idempotent, and the admin Action is the same flow.
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from rhosocial.agentplane import ActionContext

from rhosocial.github_actions_tracker.agentplane_app import DeleteUser, DeleteUserInput
from rhosocial.github_actions_tracker.controllers.directory import (
    UserDeletionResult,
    UserDirectoryController,
)
from rhosocial.github_actions_tracker.core.exceptions import IdentityTombstonedError
from rhosocial.github_actions_tracker.models import (
    AsyncGhatUser,
    AsyncGhatUserTombstone,
    AsyncPatCredential,
    AsyncRepository,
    AsyncUserRepository,
)
from rhosocial.github_actions_tracker.models.user import identity_fingerprint

ISSUER = "https://auth.example/realms/main"


async def _user(subject: str):  # noqa: ANN202 - the directory's row type
    return await UserDirectoryController().resolve(ISSUER, subject)


async def _repository(full_name: str, github_id: int) -> AsyncRepository:
    owner, _, name = full_name.partition("/")
    repo = AsyncRepository(
        github_repo_id=github_id,
        full_name=full_name,
        owner=owner,
        name=name,
    )
    await repo.save()
    return repo


async def _credential(name: str, user_id: int) -> AsyncPatCredential:
    row = AsyncPatCredential(name=name, token=f"token-{name}", user_id=user_id)
    await row.save()
    return row


async def test_deletion_removes_access_and_credentials_but_keeps_repositories(bound) -> None:
    """The repository is global: erasing Alice must not erase what Bob uses."""
    alice = await _user("alice")
    bob = await _user("bob")
    alice_repo = await _repository("alice/one", 1)
    bob_repo = await _repository("bob/two", 2)
    await AsyncUserRepository.register(alice.id, alice_repo.id or 0)
    await AsyncUserRepository.register(bob.id, bob_repo.id or 0)
    alice_cred = await _credential("alice-pat", alice.id)
    bob_cred = await _credential("bob-pat", bob.id)

    result = await UserDirectoryController().delete(ISSUER, "alice")

    assert result == UserDeletionResult(
        tombstoned=True,
        user_removed=True,
        registrations_removed=1,
        credentials_removed=1,
    )
    assert await AsyncGhatUser.find_one(alice.id) is None
    assert await AsyncPatCredential.find_one(alice_cred.id) is None
    # Alice's access is gone, but the repository she registered remains: it is
    # global, and its webhooks keep being processed.
    assert await AsyncUserRepository.is_registered(alice.id, alice_repo.id or 0) is False
    assert await AsyncRepository.find_one(alice_repo.id) is not None
    # The other user keeps every row.
    assert await AsyncGhatUser.find_one(bob.id) is not None
    assert await AsyncUserRepository.is_registered(bob.id, bob_repo.id or 0) is True
    assert await AsyncRepository.find_one(bob_repo.id) is not None
    assert await AsyncPatCredential.find_one(bob_cred.id) is not None


async def test_a_later_resolve_is_refused(bound) -> None:
    await _user("alice")
    await UserDirectoryController().delete(ISSUER, "alice")

    with pytest.raises(IdentityTombstonedError):
        await UserDirectoryController().resolve(ISSUER, "alice")

    assert await AsyncGhatUser.query().count() == 0


async def test_another_user_still_resolves(bound) -> None:
    await _user("alice")
    await _user("bob")
    directory = UserDirectoryController()

    await directory.delete(ISSUER, "alice")

    bob = await directory.resolve(ISSUER, "bob")
    assert bob.subject == "bob"
    assert bob.id is not None


async def test_the_tombstone_is_a_one_way_fingerprint(bound) -> None:
    await _user("alice")
    await UserDirectoryController().delete(ISSUER, "alice")

    rows = await AsyncGhatUserTombstone.query().all()
    assert len(rows) == 1
    assert rows[0].identity_hash == identity_fingerprint(ISSUER, "alice")
    assert "alice" not in rows[0].identity_hash


async def test_deletion_is_idempotent(bound) -> None:
    await _user("alice")
    directory = UserDirectoryController()

    first = await directory.delete(ISSUER, "alice")
    second = await directory.delete(ISSUER, "alice")

    assert first.user_removed is True
    assert second == UserDeletionResult(tombstoned=True, user_removed=False)
    assert await AsyncGhatUserTombstone.query().count() == 1


async def test_deleting_an_unknown_identity_only_tombstones(bound) -> None:
    """The request can arrive before the first login; the answer is the same."""
    result = await UserDirectoryController().delete(ISSUER, "never-seen")

    assert result == UserDeletionResult(tombstoned=True, user_removed=False)
    with pytest.raises(IdentityTombstonedError):
        await UserDirectoryController().resolve(ISSUER, "never-seen")


async def test_the_admin_action_runs_the_same_flow(bound) -> None:
    alice = await _user("alice")
    container = SimpleNamespace(directory=UserDirectoryController())

    payload = await DeleteUser(container.directory).run(
        ActionContext(input=DeleteUserInput(issuer=ISSUER, subject="alice"))
    )

    assert payload["tombstoned"] is True
    assert payload["user_removed"] is True
    assert await AsyncGhatUser.find_one(alice.id) is None
