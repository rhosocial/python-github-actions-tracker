# tests/adapters/test_agentplane_ownership.py
"""Ownership of the business rows, and the scoped read path that follows it.

Two claims, tested where each can actually be said:

* the row layer keeps **both** listings -- a user-scoped one (exactly that
  user's rows) and the operator's unscoped one (everything, unowned rows
  included). Unowned is not anonymous: it is the legacy operator's;
* the agentplane ``ci_status`` slice picks between them from the resolved
  identity: a person sees their own repositories and credentials, the static
  operator key sees all of them.

The fixtures are the existing PostgreSQL ones: a clean schema per test, every
async model bound to it, so these tests write real rows and read them back with
the real controllers.
"""

from __future__ import annotations

from types import SimpleNamespace

from conftest import make_repository_service, make_token_service
from rhosocial.agentplane import ActionContext, Principal

from rhosocial.github_actions_tracker.agentplane_app import CiStatus, CiStatusInput
from rhosocial.github_actions_tracker.controllers.directory import UserDirectoryController
from rhosocial.github_actions_tracker.controllers.repository import RepositoryData
from rhosocial.github_actions_tracker.models import AsyncPatCredential, AsyncRepository
from rhosocial.github_actions_tracker.views import StatusSnapshot

ISSUER = "https://auth.example/realms/main"


async def _user(subject: str):  # noqa: ANN202 - the directory's row type
    return await UserDirectoryController().resolve(ISSUER, subject)


async def _repository(full_name: str, user_id: int | None, github_id: int) -> AsyncRepository:
    owner, _, name = full_name.partition("/")
    repo = AsyncRepository(
        github_repo_id=github_id,
        full_name=full_name,
        owner=owner,
        name=name,
        user_id=user_id,
    )
    await repo.save()
    return repo


async def _credential(name: str, user_id: int | None) -> AsyncPatCredential:
    row = AsyncPatCredential(name=name, token=f"token-{name}", user_id=user_id)
    await row.save()
    return row


class _Status:
    async def snapshot(self):  # noqa: ANN202
        return StatusSnapshot(
            repository_count=0,
            runs_tracked=0,
            streams={},
            push_channel="unknown",
        )


def _principal(subject: str) -> Principal:
    """A verified person: both identity halves, like an OAuth token."""
    return Principal(
        subject,
        frozenset({"ghat.status:read"}),
        claims={"iss": ISSUER, "sub": subject},
    )


def _container(directory: UserDirectoryController) -> SimpleNamespace:
    """The parts of a Container the ci_status slice reads, as real controllers."""
    return SimpleNamespace(
        repository=make_repository_service(),
        token=make_token_service(),
        status=_Status(),
        directory=directory,
    )


async def _seed() -> tuple[int, int]:
    """Two owners plus one unowned row of each kind; returns (alice, bob) ids."""
    alice = await _user("alice")
    bob = await _user("bob")
    await _repository("alice/one", alice.id, 1)
    await _repository("bob/two", bob.id, 2)
    await _repository("legacy/three", None, 3)
    await _credential("alice-pat", alice.id)
    await _credential("bob-pat", bob.id)
    await _credential("operator-pat", None)
    assert alice.id is not None and bob.id is not None
    return alice.id, bob.id


def _names(payload: dict) -> tuple[list[str], list[str]]:
    """The repository names and credential refs a ci_status payload carries."""
    repositories = [entry["full_name"] for entry in payload["repositories"] or []]
    credentials = [entry["credential"] for entry in payload["identity"]["credentials"]]
    return repositories, credentials


# --- the row layer ------------------------------------------------------------


async def test_the_row_layer_keeps_both_listings(bound) -> None:
    """Scoped is one user's; unscoped is the operator's, unowned included."""
    alice_id, _bob_id = await _seed()
    data = RepositoryData()

    assert [repo.full_name for repo in await data.list_for_user(alice_id)] == ["alice/one"]
    assert [repo.full_name for repo in await data.list_all()] == [
        "alice/one",
        "bob/two",
        "legacy/three",
    ]


# --- the ci_status slice ------------------------------------------------------


async def test_a_user_sees_only_their_own_repositories_and_credentials(bound) -> None:
    alice_id, _bob_id = await _seed()
    container = _container(UserDirectoryController())

    payload = await CiStatus(container).run(
        ActionContext(identity=_principal("alice"), input=CiStatusInput())
    )

    repositories, credentials = _names(payload)
    assert repositories == ["alice/one"]
    assert credentials == ["pat/alice-pat"]
    assert payload["user_id"] == alice_id


async def test_a_repository_owned_by_one_user_is_invisible_to_another(bound) -> None:
    _alice_id, bob_id = await _seed()
    container = _container(UserDirectoryController())

    payload = await CiStatus(container).run(
        ActionContext(identity=_principal("bob"), input=CiStatusInput())
    )

    repositories, credentials = _names(payload)
    assert repositories == ["bob/two"]
    assert "alice/one" not in repositories
    assert credentials == ["pat/bob-pat"]
    assert payload["user_id"] == bob_id


async def test_the_operator_path_sees_everything_including_unowned_rows(bound) -> None:
    """No identity -- the static operator key -- keeps the unscoped listing."""
    await _seed()
    container = _container(UserDirectoryController())

    payload = await CiStatus(container).run(ActionContext(input=CiStatusInput()))

    repositories, credentials = _names(payload)
    assert set(repositories) == {"alice/one", "bob/two", "legacy/three"}
    assert set(credentials) == {"pat/alice-pat", "pat/bob-pat", "pat/operator-pat"}
    assert "user_id" not in payload
