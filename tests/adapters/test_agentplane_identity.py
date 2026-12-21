# tests/adapters/test_agentplane_identity.py
"""The stable identity key and the local directory behind it.

Two layers, one claim:

* **mapping** -- a verified principal or token becomes ``(iss, sub)``, never the
  token string, the email or the session id;
* **resolving** -- that pair becomes one stable ``ghat_users`` row: created on
  the first sight, returned afterwards even when the token was revoked and
  re-issued, and created exactly once when two callers race on the first sight.

The directory is part of the agentplane ``ci_status`` read path, so the last
two tests pin that wiring: a verified identity adds ``user_id``, and no
identity (or one without an issuer, like the static operator key) leaves the
payload exactly as it was.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from mcp.server.auth.provider import AccessToken
from rhosocial.agentplane import ActionContext, Principal
from rhosocial.agentplane.security import Principal as AgentplanePrincipal

from rhosocial.github_actions_tracker.agentplane_app import CiStatus, CiStatusInput
from rhosocial.github_actions_tracker.authorization.identity import (
    IdentityKey,
    identity_key,
)
from rhosocial.github_actions_tracker.controllers.directory import UserDirectoryController
from rhosocial.github_actions_tracker.models import AsyncGhatUser
from rhosocial.github_actions_tracker.views import BindingSummary, StatusSnapshot

ISSUER = "https://auth.example/realms/main"


def _access_token(token: str, *, issuer: str = ISSUER, subject: str = "user-1") -> AccessToken:
    """A verified token in the SDK's shape, as the MCP shell publishes it."""
    return AccessToken(
        token=token,
        client_id="client",
        scopes=[],
        subject=subject,
        claims={"iss": issuer, "sub": subject},
    )


def _key(source) -> IdentityKey:  # noqa: ANN001 - any principal shape
    key = identity_key(source)
    assert key is not None
    return key


def _pair(source) -> tuple[str, str]:  # noqa: ANN001 - any principal shape
    key = _key(source)
    return key.issuer, key.subject


class _FabricatedPrincipal:
    """The fields of a verified principal the identity projection reads.

    Built by hand rather than imported: the projection is deliberately
    duck-typed, and an installed framework may predate ``kind``.
    """

    def __init__(self, *, subject: str, client_id: str, kind: str = "user") -> None:
        self.subject = subject
        self.central_user_id = subject
        self.client_id = client_id
        self.kind = kind
        self.issuer = ISSUER
        self.claims = {"iss": ISSUER, "sub": subject}
        self.scopes = frozenset()

    @property
    def effective_subject(self) -> str:
        """The identity the principal acts as, as the framework projects it."""
        return self.client_id if self.kind == "service" else self.subject


# --- mapping ------------------------------------------------------------------


def test_two_token_strings_for_one_identity_have_the_same_key() -> None:
    """A re-issued token is a new string, not a new person."""
    assert (
        _key(_access_token("first-token"))
        == _key(_access_token("second-token"))
        == (IdentityKey(ISSUER, "user-1"))
    )


def test_agentplane_principal_maps_from_its_claims() -> None:
    principal = Principal(
        "user-1", frozenset({"ghat.status:read"}), claims={"iss": ISSUER, "sub": "user-1"}
    )
    assert _key(principal) == IdentityKey(ISSUER, "user-1")


def test_agentplane_principal_maps_from_its_own_fields() -> None:
    principal = AgentplanePrincipal(central_user_id="user-1", client_id="client", issuer=ISSUER)
    assert _key(principal) == IdentityKey(ISSUER, "user-1")


def test_a_service_principal_is_keyed_by_its_client_id() -> None:
    """A service acts as its client, not as the service-account user."""
    service = _FabricatedPrincipal(
        subject="service-account-svc", client_id="svc-client", kind="service"
    )

    assert _key(service) == IdentityKey(ISSUER, "svc-client", "service")


def test_a_user_principal_keeps_its_subject_and_user_kind() -> None:
    """An ordinary user token is projected exactly as before."""
    key = _key(_FabricatedPrincipal(subject="user-1", client_id="web-app"))

    assert key == IdentityKey(ISSUER, "user-1")
    assert key.kind == "user"


def test_a_static_key_or_missing_identity_has_no_key() -> None:
    """The operator key has no issuer, so it is not a person to key on."""
    assert identity_key(Principal("operator", frozenset())) is None
    assert identity_key(None) is None
    assert identity_key({"sub": "user-1"}) is None


# --- the directory ------------------------------------------------------------


async def test_reauthorization_resolves_to_the_same_user(bound) -> None:
    """Two token strings, one pair: same row, no duplicate."""
    directory = UserDirectoryController()
    first = await directory.resolve(*_pair(_access_token("first-token")))
    second = await directory.resolve(*_pair(_access_token("second-token")))

    assert first.id is not None
    assert second.id == first.id
    assert await AsyncGhatUser.query().count() == 1


async def test_a_different_subject_is_a_different_user(bound) -> None:
    directory = UserDirectoryController()
    alice = await directory.resolve(ISSUER, "alice")
    bob = await directory.resolve(ISSUER, "bob")

    assert alice.id != bob.id
    assert await AsyncGhatUser.query().count() == 2


async def test_a_disabled_user_is_still_resolved_and_reports_disabled(bound) -> None:
    """Disabling is an event on the row; the lookup still answers with it."""
    directory = UserDirectoryController()
    user = await directory.resolve(ISSUER, "gone")
    user.disabled_at = datetime.now(timezone.utc)
    await user.save()

    again = await directory.resolve(ISSUER, "gone")

    assert again.id == user.id
    assert again.is_disabled is True
    assert again.disabled_at is not None


async def test_concurrent_first_sight_creates_exactly_one_row(
    bound, pg_database, monkeypatch
) -> None:
    """The UNIQUE key is the referee: losers recover by re-reading, not by inserting."""
    from rhosocial.github_actions_tracker.database import Database

    for key, name in (
        ("GHAT_DB_HOST", "host"),
        ("GHAT_DB_PORT", "port"),
        ("GHAT_DB_USER", "username"),
        ("GHAT_DB_PASSWORD", "password"),
        ("GHAT_DB_NAME", "database"),
    ):
        monkeypatch.setenv(key, str(pg_database[name]))
    # The suite may run from a verify-full scenario; this test is about rows,
    # not TLS verification (same choice as the other pooled-controller test).
    monkeypatch.setenv("GHAT_DB_SSLMODE", "prefer")

    database = await Database.create()
    try:
        directory = UserDirectoryController(database=database)
        users = await asyncio.gather(*(directory.resolve(ISSUER, "racer") for _ in range(8)))
    finally:
        await database.close()

    assert len({user.id for user in users}) == 1
    assert await AsyncGhatUser.query().count() == 1


# --- the ci_status read path --------------------------------------------------


class _Tokens:
    def __init__(self) -> None:
        #: The user id each listing was scoped to; ``None`` is the operator path.
        self.calls: list[int | None] = []

    async def list_tokens(self, limit=100, offset=0):  # noqa: ANN001, ANN202
        self.calls.append(None)
        return []

    async def list_tokens_for_user(self, user_id, limit=100, offset=0):  # noqa: ANN001, ANN202
        self.calls.append(user_id)
        return []


class _Repositories:
    def __init__(self) -> None:
        #: The user ids the scoped listing was called with.
        self.scoped: list[int] = []

    async def list_repositories(self, filter=None):  # noqa: ANN001, ANN202
        return []

    async def list_repositories_for_user(self, user_id):  # noqa: ANN001, ANN202
        self.scoped.append(user_id)
        return []

    async def binding_summary(self):  # noqa: ANN202
        return BindingSummary(bound=0, anonymous=0)

    async def workflows_of(self, names):  # noqa: ANN001, ANN202
        return {}


class _Status:
    async def snapshot(self):  # noqa: ANN202
        return StatusSnapshot(
            repository_count=0,
            runs_tracked=0,
            streams={},
            push_channel="unknown",
        )


def _container(directory) -> SimpleNamespace:  # noqa: ANN001
    return SimpleNamespace(
        token=_Tokens(),
        repository=_Repositories(),
        status=_Status(),
        directory=directory,
    )


async def test_ci_status_reports_the_user_id_of_a_verified_identity(bound) -> None:
    container = _container(UserDirectoryController())
    identity = Principal(
        "user-1", frozenset({"ghat.status:read"}), claims={"iss": ISSUER, "sub": "user-1"}
    )
    ctx = ActionContext(identity=identity, input=CiStatusInput(include_repositories=False))

    payload = await CiStatus(container).run(ctx)

    stored = await AsyncGhatUser.find_by_identity(ISSUER, "user-1")
    assert stored is not None
    assert payload["user_id"] == stored.id
    # The resolved user scopes both listings; the operator path is not used.
    assert container.token.calls == [stored.id]
    assert container.repository.scoped == [stored.id]


async def test_ci_status_leaves_the_payload_alone_without_an_identity(bound) -> None:
    class _SpyDirectory:
        def __init__(self) -> None:
            self.calls: list[tuple[str, str]] = []

        async def resolve(self, issuer: str, subject: str):
            self.calls.append((issuer, subject))
            return SimpleNamespace(id=1)

    spy = _SpyDirectory()
    container = _container(spy)
    ctx = ActionContext(input=CiStatusInput(include_repositories=False))

    payload = await CiStatus(container).run(ctx)

    assert "user_id" not in payload
    assert spy.calls == []
    # No identity keeps the operator path: the unscoped listings run.
    assert container.token.calls == [None]
    assert container.repository.scoped == []

    # A principal without an issuer (the static operator key) is not keyed
    # either: there is no identity to create a row for.
    operator = ActionContext(
        identity=Principal("operator", frozenset()),
        input=CiStatusInput(include_repositories=False),
    )
    assert "user_id" not in await CiStatus(container).run(operator)
    assert spy.calls == []
    assert container.token.calls == [None, None]
    assert container.repository.scoped == []


async def test_an_operator_can_disable_and_enable_a_local_user(bound) -> None:
    directory = UserDirectoryController()

    disabled = await directory.set_disabled(ISSUER, "operator-target", disabled=True)
    assert disabled.is_disabled is True
    assert await directory.resolve(ISSUER, "operator-target") is not None

    enabled = await directory.set_disabled(ISSUER, "operator-target", disabled=False)
    assert enabled.is_disabled is False
