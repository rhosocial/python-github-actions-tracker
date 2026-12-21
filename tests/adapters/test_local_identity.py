# tests/adapters/test_local_identity.py
"""The local identity adapter, against a real identity schema (SQLite).

``GHAT_IDENTITY_MODE=local`` means the bundled rhosocial-user application owns
the identity tables. The adapter reads them through that application's own
helpers, so these tests seed rows with the same public functions the user app
uses and assert only the projection this service builds: the canonical subject,
the ``(issuer, subject)`` claims and the scopes of an access token.

No PostgreSQL server is involved -- the identity schema runs on SQLite here,
the way the library's own application tests exercise it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any

import pytest_asyncio

from rhosocial.github_actions_tracker.authorization.local_identity import (
    ELEVATED_UNTIL_CLAIM,
    LOCAL_ISSUER,
    LocalIdentity,
    LocalSessionResolver,
    LocalTokenSource,
)


def _all_models() -> tuple[Any, ...]:
    from rhosocial.user.app.local.bootstrap import ASYNC_MODELS

    return ASYNC_MODELS


@asynccontextmanager
async def _connection(backend: Any) -> AsyncIterator[Any]:
    """The connection factory the adapter is given in a test."""
    yield backend


@pytest_asyncio.fixture
async def identity_backend(tmp_path: Any) -> AsyncIterator[Any]:
    """A SQLite database carrying the identity schema, all models bound."""
    from rhosocial.activerecord.backend.impl.sqlite.backend import AsyncSQLiteBackend
    from rhosocial.activerecord.backend.impl.sqlite.config import SQLiteConnectionConfig
    from rhosocial.user.identity.models import AsyncUser
    from rhosocial.user.schema import create_all_async, drop_all_async

    config = SQLiteConnectionConfig(database=str(tmp_path / "identity.db"))
    await AsyncUser.configure(config, AsyncSQLiteBackend)
    backend = AsyncUser.backend()
    models = _all_models()
    for model in models:
        model.__backend__ = backend
    await create_all_async(backend)
    try:
        yield backend
    finally:
        await drop_all_async(backend)
        for model in models:
            model.__backend__ = None
        await backend.disconnect()


async def _user(name: str = "alice") -> Any:
    from rhosocial.user.app.local.profile import create_user_async

    return await create_user_async(name, f"{name}@example.io")


async def test_the_session_cookie_resolves_to_the_local_user(identity_backend: Any) -> None:
    from rhosocial.user.app.local.auth import create_session_async

    user = await _user()
    issued = await create_session_async(user)
    identity = LocalIdentity(lambda: _connection(identity_backend))

    principal = await identity.session_principal(issued.raw_token)

    assert principal is not None
    # The canonical subject is a string: the identity application's user id.
    assert principal.subject == str(user.id)
    assert principal.claims["iss"] == LOCAL_ISSUER
    assert principal.claims["sub"] == str(user.id)
    assert ELEVATED_UNTIL_CLAIM not in principal.claims
    # A browser session is not a token with grants.
    assert principal.scopes == frozenset()


async def test_an_elevated_session_carries_its_step_up_deadline(identity_backend: Any) -> None:
    from rhosocial.user.app.local.auth import create_session_async

    user = await _user()
    issued = await create_session_async(user)
    deadline = datetime.now(timezone.utc) + timedelta(minutes=5)
    issued.session.elevated_until = deadline
    await issued.session.save()
    identity = LocalIdentity(lambda: _connection(identity_backend))

    principal = await identity.session_principal(issued.raw_token)

    assert principal is not None
    assert principal.claims[ELEVATED_UNTIL_CLAIM] == int(deadline.timestamp())


async def test_a_revoked_session_is_anonymous(identity_backend: Any) -> None:
    from rhosocial.user.app.local.auth import create_session_async, revoke_session_async

    user = await _user()
    issued = await create_session_async(user)
    await revoke_session_async(issued.raw_token)
    identity = LocalIdentity(lambda: _connection(identity_backend))

    assert await identity.session_principal(issued.raw_token) is None


async def test_a_disabled_account_is_anonymous(identity_backend: Any) -> None:
    from rhosocial.user.app.local.auth import create_session_async
    from rhosocial.user.app.local.profile import user_info_async

    user = await _user()
    issued = await create_session_async(user)
    info = await user_info_async(user)
    info.status = "disabled"
    await info.save()
    identity = LocalIdentity(lambda: _connection(identity_backend))

    assert await identity.session_principal(issued.raw_token) is None


async def test_the_access_token_carries_its_scopes(identity_backend: Any) -> None:
    from rhosocial.user.app.local.auth import create_access_token_async

    user = await _user()
    issued = await create_access_token_async(
        user, "machine", scopes=("ghat.runs:read", "ghat.logs:read")
    )
    identity = LocalIdentity(lambda: _connection(identity_backend))

    principal = await identity.access_token_principal(issued.raw_token)

    assert principal is not None
    assert principal.subject == str(user.id)
    assert principal.scopes == frozenset({"ghat.runs:read", "ghat.logs:read"})
    assert principal.token_id == str(issued.token.id)
    assert principal.claims["iss"] == LOCAL_ISSUER


async def test_an_expired_access_token_is_anonymous(identity_backend: Any) -> None:
    from rhosocial.user.app.local.auth import create_access_token_async

    user = await _user()
    issued = await create_access_token_async(user, "machine", expires_in_seconds=1)
    issued.token.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
    await issued.token.save()
    identity = LocalIdentity(lambda: _connection(identity_backend))

    assert await identity.access_token_principal(issued.raw_token) is None


async def test_the_token_source_answers_both_interfaces(identity_backend: Any) -> None:
    from rhosocial.user.app.local.auth import create_access_token_async

    user = await _user()
    issued = await create_access_token_async(user, "machine", scopes=("ghat.runs:read",))
    source = LocalTokenSource(LocalIdentity(lambda: _connection(identity_backend)))

    principal = await source.verify(issued.raw_token)
    sdk_token = await source.verify_token(issued.raw_token)

    assert principal is not None
    assert sdk_token is not None
    assert sdk_token.subject == str(user.id)
    assert sdk_token.scopes == ["ghat.runs:read"]
    assert source.metadata() is None
    assert await source.verify_token("rs_t_unknown") is None


async def test_the_session_resolver_reads_the_cookie_credential(identity_backend: Any) -> None:
    from rhosocial.user.app.local.auth import create_session_async

    user = await _user()
    issued = await create_session_async(user)
    resolver = LocalSessionResolver(LocalIdentity(lambda: _connection(identity_backend)))

    principal = await resolver.resolve(issued.raw_token)

    assert principal is not None
    assert principal.subject == str(user.id)
    assert await resolver.resolve(None) is None


def test_only_the_needed_identity_models_are_bound() -> None:
    """Accounts, profile status, sessions and access tokens -- nothing else."""
    from rhosocial.user.app.local.auth import AsyncUserAccessToken, AsyncUserSession
    from rhosocial.user.app.local.profile import AsyncUserInfo
    from rhosocial.user.identity.models import AsyncUser

    assert set(LocalIdentity.models()) == {
        AsyncUser,
        AsyncUserInfo,
        AsyncUserSession,
        AsyncUserAccessToken,
    }
