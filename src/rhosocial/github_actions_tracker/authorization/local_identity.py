# src/rhosocial/github_actions_tracker/authorization/local_identity.py
"""The optional adapter over the bundled rhosocial-user identity application.

One deployment selects one identity system (``GHAT_IDENTITY_MODE``). In
``local`` mode the credential is issued by the user application: a browser
carries its opaque session in ``RHOSOCIAL_SESSION``, a machine client an opaque
access token as ``Authorization: Bearer``. Both are verified by the identity
application's own public helpers against its tables -- this service stores no
credential and keeps no second user system.

The canonical subject is a string: the identity application's user id. The
``(issuer, subject)`` projection the tracker already keeps for its directory
rows stays, with :data:`LOCAL_ISSUER` as the fixed issuer half.

This is the only module in ``src`` allowed to import ``rhosocial.user``, and it
does so lazily, inside methods: the package is an optional extra, so importing
the tracker -- or running in ``static`` / ``agentplane`` mode -- must not
require it.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any

from mcp.server.auth.provider import AccessToken
from rhosocial.agentplane.security import SELF_ISSUED, Principal

__all__ = [
    "ELEVATED_UNTIL_CLAIM",
    "LOCAL_ISSUER",
    "LazyIdentityConnection",
    "LocalIdentity",
    "LocalSessionResolver",
    "LocalTokenSource",
]

#: The fixed issuer half of a local identity's ``(issuer, subject)`` key. The
#: subject is the string form of the identity application's user id.
LOCAL_ISSUER = "rhosocial-user"

#: Claim carrying a browser session's step-up deadline (POSIX seconds). It is
#: not a JWT claim: in local mode the step-up check reads this instead of
#: ``auth_time`` / ``acr``, which only a token can answer.
ELEVATED_UNTIL_CLAIM = "elevated_until"


def _epoch(value: Any) -> int | None:
    """A datetime as POSIX seconds, treating a naive value as UTC."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return int(value.timestamp())


class LazyIdentityConnection:
    """A connection provider bound when the process database is finally opened.

    ``serve mcp`` builds its controllers -- and therefore this adapter -- on the
    first request, while the database only exists inside the wrapper that
    serves that request. Binding it here keeps the adapter from holding a
    half-built database, and keeps the "no database, no identity" failure
    explicit.
    """

    __slots__ = ("_database",)

    def __init__(self) -> None:
        self._database: Any = None

    def bind(self, database: Any) -> None:
        """Attach the database once it exists."""
        self._database = database

    @property
    def bound(self) -> bool:
        """Whether a database has been attached yet."""
        return self._database is not None

    def __call__(self) -> Any:
        if self._database is None:
            raise RuntimeError(
                "the local identity connection was used before the database was opened"
            )
        return self._database.identity_connection()


class LocalIdentity:
    """Verify the identity application's credentials, read-only.

    ``connection`` is a callable returning an async context manager over the
    identity database -- ``Database.identity_connection`` in service, a bound
    backend in a test. The identity application's tables belong to it; this
    class only reads them through its public helpers.
    """

    def __init__(self, connection: Callable[[], Any]) -> None:
        if not self.available():
            raise RuntimeError(
                "GHAT_IDENTITY_MODE=local needs the optional 'rhosocial-user' "
                "package; install it with the 'local-identity' extra"
            )
        self._connection = connection

    @staticmethod
    def available() -> bool:
        """Whether the identity application's helpers can be imported."""
        from importlib.util import find_spec

        return find_spec("rhosocial.user.app.local.auth") is not None

    @staticmethod
    def models() -> tuple[Any, ...]:
        """The identity models this adapter binds -- and only these.

        Accounts, their profile status, their browser sessions and their
        personal access tokens: exactly what a credential check reads. Roles
        and permissions are the identity application's authorization concern,
        not this service's.
        """
        from rhosocial.user.app.local.auth import AsyncUserAccessToken, AsyncUserSession
        from rhosocial.user.app.local.profile import AsyncUserInfo
        from rhosocial.user.identity.models import AsyncUser

        return (AsyncUser, AsyncUserInfo, AsyncUserSession, AsyncUserAccessToken)

    @asynccontextmanager
    async def _scope(self) -> AsyncIterator[Any]:
        """Bind only the identity models to one identity connection."""
        async with self._connection() as backend:
            models = self.models()
            previous = [(model, model.__backend__) for model in models]
            for model in models:
                model.__backend__ = backend
            try:
                yield backend
            finally:
                for model, prior in previous:
                    model.__backend__ = prior

    @staticmethod
    def _claims(user: Any, *, elevated_until: Any = None) -> dict[str, Any]:
        """The ``(issuer, subject)`` projection, plus step-up evidence if any."""
        claims: dict[str, Any] = {"iss": LOCAL_ISSUER, "sub": str(user.id)}
        deadline = _epoch(elevated_until)
        if deadline is not None:
            claims[ELEVATED_UNTIL_CLAIM] = deadline
        return claims

    async def session_principal(self, credential: str | None) -> Principal | None:
        """Resolve a browser session cookie to its principal.

        The helper itself refuses an expired or revoked session and a disabled
        account, so a ``None`` here means "no identity", not "unknown error".
        A session carries no scopes: the tracker has no RBAC projection of the
        identity application's roles, so a browser can use the delegated pages
        (which need only an identity) but not the admin console.
        """
        raw = (credential or "").strip()
        if not raw:
            return None
        from rhosocial.user.app.local.auth import authenticate_session_async

        async with self._scope():
            authenticated = await authenticate_session_async(raw)
        if authenticated is None:
            return None
        user = authenticated.user
        return Principal(
            subject=str(user.id),
            scopes=frozenset(),
            claims=self._claims(user, elevated_until=authenticated.session.elevated_until),
            client_id=SELF_ISSUED,
            issuer=LOCAL_ISSUER,
        )

    async def access_token_principal(self, credential: str | None) -> Principal | None:
        """Resolve an opaque personal access token to its principal.

        Scopes come from the token row -- the identity application is the one
        place that decides what a token may do.
        """
        raw = (credential or "").strip()
        if not raw:
            return None
        from rhosocial.user.app.local.auth import (
            authenticate_access_token_async,
            split_scopes,
        )

        async with self._scope():
            authenticated = await authenticate_access_token_async(raw)
        if authenticated is None:
            return None
        token = authenticated.token
        return Principal(
            subject=str(authenticated.user.id),
            scopes=frozenset(split_scopes(token.scopes)),
            claims=self._claims(authenticated.user),
            client_id=SELF_ISSUED,
            issuer=LOCAL_ISSUER,
            expires_at=_epoch(token.expires_at),
            token_id=str(token.id),
        )


class LocalSessionResolver:
    """``request credential -> Principal`` for the web adapter's session cookie."""

    __slots__ = ("_identity",)

    def __init__(self, identity: LocalIdentity) -> None:
        self._identity = identity

    async def resolve(self, credential: str | None) -> Principal | None:
        """Resolve one browser session, or ``None`` when it is not valid."""
        return await self._identity.session_principal(credential)


class LocalTokenSource:
    """The MCP credential source over local access tokens.

    Implements both interfaces the MCP path needs: agentplane's
    ``CredentialSource.verify`` (a :class:`Principal`) and the SDK's
    ``TokenVerifier.verify_token`` (an ``AccessToken``). Both delegate to the
    one check in :class:`LocalIdentity`, so the two cannot drift.
    """

    __slots__ = ("_identity",)

    def __init__(self, identity: LocalIdentity) -> None:
        self._identity = identity

    def metadata(self) -> None:
        """No authorization server to advertise: the identity app is not one."""
        return None

    async def verify(self, token: str) -> Principal | None:
        """The agentplane view of a presented access token."""
        return await self._identity.access_token_principal(token)

    async def verify_token(self, token: str) -> AccessToken | None:
        """The SDK's view; ``None`` means "answer 401"."""
        principal = await self.verify(token)
        if principal is None:
            return None
        return AccessToken(
            token=token,
            client_id=principal.client_id,
            scopes=sorted(principal.scopes),
            expires_at=principal.expires_at,
            subject=principal.subject,
        )
