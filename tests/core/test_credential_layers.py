# tests/core/test_credential_layers.py
"""The two credential layers, pinned where each can actually be observed.

The rule (from the credential-model design):

* a **user-initiated** operation answers with that user's credential -- the
  operator's unowned rows are not another user's, and one user cannot rotate
  another's;
* a **webhook/background** delivery answers with the repository-level binding
  only. It never reads ``ghat_user_repositories`` or ``ghat_pat_credentials``:
  no user is on the other end of a delivery, and a repository must keep being
  updated when its registrant is offline, expired or gone;
* a repository binding belongs to the repository, not to whoever registered it,
  so unregistering -- or erasing -- a user leaves it alone.

The webhook test counts model reads rather than asserting on a return value: a
delivery could still be handled correctly after consulting a user row, and the
rule is about the consult, not the outcome.
"""

from __future__ import annotations

import pytest
from conftest import make_token_service, make_webhook_service

from rhosocial.github_actions_tracker.controllers.directory import UserDirectoryController
from rhosocial.github_actions_tracker.core.exceptions import TokenNotFoundError
from rhosocial.github_actions_tracker.credentials import (
    AsyncPatCredential,
    IUserOwnedCredentialProvider,
    default_provider,
    default_provider_kind,
    pat_provider,
    provider_kinds,
)
from rhosocial.github_actions_tracker.credentials.resolver import resolve_for_repository
from rhosocial.github_actions_tracker.models import (
    AsyncRepository,
    AsyncUserRepository,
    AsyncWorkflow,
    AsyncWorkflowRun,
)
from rhosocial.github_actions_tracker.models.binding import AsyncRepositoryBinding

ISSUER = "https://auth.example/realms/main"
REPO = "acme/demo"
RUN_ID = 4242


# --- helpers ------------------------------------------------------------------


async def _repository(full_name: str = REPO, github_id: int = 99) -> AsyncRepository:
    owner, _, name = full_name.partition("/")
    repo = AsyncRepository(github_repo_id=github_id, full_name=full_name, owner=owner, name=name)
    await repo.save()
    return repo


async def _credential(name: str, user_id: int | None) -> AsyncPatCredential:
    row = AsyncPatCredential(name=name, token=f"token-{name}", user_id=user_id)
    await row.save()
    return row


async def _user(subject: str):  # noqa: ANN202 - the directory's row type
    return await UserDirectoryController().resolve(ISSUER, subject)


async def _seed_run() -> tuple[AsyncRepository, AsyncWorkflowRun]:
    """A subscribed repository with one stored run, for a delivery to update."""
    repo = await _repository()
    workflow = AsyncWorkflow(
        repository_id=repo.id or 0,
        workflow_id=7,
        name="CI",
        path=".github/workflows/test.yml",
    )
    await workflow.save()
    run = AsyncWorkflowRun(
        workflow_id=workflow.id or 0,
        github_run_id=RUN_ID,
        run_number=1,
        run_attempt=1,
        status="in_progress",
        branch="main",
        commit_sha="0" * 40,
        event="workflow_dispatch",
    )
    await run.save()
    return repo, run


def _delivery_payload() -> dict:
    return {
        "action": "completed",
        "repository": {"id": 99, "full_name": REPO},
        "workflow_run": {
            "id": RUN_ID,
            "run_number": 1,
            "run_attempt": 1,
            "status": "completed",
            "conclusion": "success",
            "head_branch": "main",
            "head_sha": "0" * 40,
            "event": "workflow_dispatch",
        },
    }


# --- the seam -----------------------------------------------------------------


def test_pat_is_one_registered_provider_and_owns_the_default_slot() -> None:
    """Consumers ask the registry; the kind string lives with the provider."""
    assert pat_provider.kind in provider_kinds()
    assert default_provider() is pat_provider
    assert default_provider_kind() == pat_provider.kind


def test_user_ownership_is_an_optional_provider_capability() -> None:
    """Purging user rows is a capability, not every provider's obligation."""

    class _RepositoryOnlyProvider:
        kind = "repository-only"

    assert isinstance(pat_provider, IUserOwnedCredentialProvider)
    assert not isinstance(_RepositoryOnlyProvider(), IUserOwnedCredentialProvider)


# --- the webhook layer --------------------------------------------------------


async def test_webhook_processing_reads_neither_registrations_nor_credentials(
    bound, monkeypatch
) -> None:
    """A delivery for a registered user's repository never looks that user up.

    The rows exist and are readable; the counting wrappers make any read fail
    the test, whichever method (``query``, ``find_one``, ``for_user``) starts it.
    """
    repo, _run = await _seed_run()
    alice = await _user("alice")
    await AsyncUserRepository.register(alice.id, repo.id or 0)
    await _credential("alice-pat", alice.id)

    reads: list[str] = []
    for model, table in (
        (AsyncUserRepository, "ghat_user_repositories"),
        (AsyncPatCredential, "ghat_pat_credentials"),
    ):
        original = model.query

        def counting(cls, *args, _original=original, _table=table, **kwargs):
            reads.append(_table)
            return _original(*args, **kwargs)

        monkeypatch.setattr(model, "query", classmethod(counting))

    result = await make_webhook_service().process_webhook(
        "workflow_run", _delivery_payload(), delivery_id="d-1"
    )

    assert result["handled"] is True
    assert reads == [], f"the webhook path read identity/credential rows: {reads}"


# --- the user layer -----------------------------------------------------------


async def test_a_user_operation_is_scoped_to_that_users_credential(bound, fake_client) -> None:
    """Listing and rotating see exactly the caller's rows -- not another user's."""
    alice = await _user("alice")
    bob = await _user("bob")
    await _credential("alice-pat", alice.id)
    bob_cred = await _credential("bob-pat", bob.id)
    await _credential("operator-pat", None)

    service = make_token_service(fake_client)

    listed = await service.list_tokens_for_user(alice.id)
    assert [row["name"] for row in listed] == ["alice-pat"]

    # Another user's alias answers exactly like a missing one.
    with pytest.raises(TokenNotFoundError):
        await service.rotate_token_for_user("bob-pat", "ghp_stolen", user_id=alice.id)
    # An unowned (operator) credential is not a user's either.
    with pytest.raises(TokenNotFoundError):
        await service.rotate_token_for_user("operator-pat", "ghp_stolen", user_id=alice.id)

    stored = await AsyncPatCredential.find_one(bob_cred.id)
    assert stored is not None and stored.token == "token-bob-pat"

    rotated = await service.rotate_token_for_user("alice-pat", "ghp_new", user_id=alice.id)
    assert rotated.name == "alice-pat"
    assert (await AsyncPatCredential.find_by_name("alice-pat")).token == "ghp_new"
    assert (await AsyncPatCredential.find_by_name("bob-pat")).token == "token-bob-pat"


# --- the binding belongs to the repository -------------------------------------


async def test_unregistering_a_user_keeps_the_repository_binding(bound) -> None:
    """Access is per user; the credential that answers for the repository is not."""
    repo = await _repository()
    service_credential = await _credential("service", None)
    await AsyncRepositoryBinding.bind(repo.id or 0, pat_provider.kind, service_credential.id or 0)

    directory = UserDirectoryController()
    alice = await _user("alice")
    await directory.register(alice.id, REPO)
    await directory.unregister(alice.id, REPO)

    binding = await AsyncRepositoryBinding.for_repository(repo.id or 0)
    assert binding is not None
    assert (binding.provider_kind, binding.provider_ref) == (
        pat_provider.kind,
        service_credential.id,
    )
    resolved = await resolve_for_repository(repo)
    assert resolved is not None and resolved.token == "token-service"


async def test_erasing_a_user_keeps_a_repository_level_credential(bound) -> None:
    """Deleting a person releases *their* bindings, never a service one.

    The service credential is unowned; the user credential is Alice's. One
    repository is bound to each, so the deletion has to distinguish them rather
    than sweep the binding table.
    """
    service_repo = await _repository("acme/service", 1)
    alice_repo = await _repository("alice/one", 2)
    service_credential = await _credential("service", None)
    alice = await _user("alice")
    alice_credential = await _credential("alice-pat", alice.id)
    await AsyncRepositoryBinding.bind(
        service_repo.id or 0, pat_provider.kind, service_credential.id or 0
    )
    await AsyncRepositoryBinding.bind(
        alice_repo.id or 0, pat_provider.kind, alice_credential.id or 0
    )

    result = await UserDirectoryController().delete(ISSUER, "alice")

    assert result.credentials_removed == 1
    assert await AsyncPatCredential.find_one(service_credential.id) is not None
    assert await AsyncRepositoryBinding.for_repository(service_repo.id or 0) is not None
    # Alice's own credential is gone, so its binding had to go with it.
    assert await AsyncPatCredential.find_one(alice_credential.id) is None
    assert await AsyncRepositoryBinding.for_repository(alice_repo.id or 0) is None
