# src/rhosocial/github_actions_tracker/authorization/local.py
"""The standalone identity a ``local`` deployment signs people in with.

A deployment that runs without Keycloak still needs to name people, revoke a
credential without editing the environment, and present a login page.  This
module binds the tracker to the shared standalone identity of
``rhosocial-user``:

* ``users`` / ``user_infos`` / ``password_auths`` / ``local_tokens`` are the
  tables (provisioned by :mod:`models.impl.postgres.identity` through the
  library's own named queries);
* a username and password sign a browser in, and the signed cookie is the
  session (``rhosocial.user.identity.session``);
* an opaque local token is what REST and MCP accept (``identity.token``);
* every check re-reads the account row, so a disabled profile or a bumped
  ``session_epoch`` refuses an already-issued cookie or token.

**One object, one verifier.**  The facade is built once, by the composition root,
and handed to every surface.  REST and MCP verify with *the same*
``AsyncLocalTokenVerifier`` instance, so a token revoked in ``local_tokens`` is
refused by both in the same request, and there is no second comparison that can
drift from the first.

**The library stays optional at import time.**  This module imports it
dynamically and names itself in the error when it is missing: importing the
tracker, or running its CLI, must not require the extra.  A ``local``
deployment that did not install the library cannot serve a request, and is told
so in one line when assembly asks for the identity.

**There is one credential per surface, and no fallback.**  Browser sessions and
opaque local tokens are the only things ``local`` mode accepts.  The endpoint
is never open, and no in-memory operator key stands beside the identity: a
caller that holds no credential is refused.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any

from ..config import ConfigurationError, LocalIdentitySettings, Settings

logger = logging.getLogger(__name__)

#: The issuer a standalone credential names itself with.  Not a URL: there is no
#: authorization server here.  Mirrors ``rhosocial.user.models.identity.token.LOCAL_ISSUER``
#: so this deployment's identity key (``(local, <user id>)``) is the same pair
#: the library's own principal carries.
LOCAL_ISSUER = "local"

#: The library modules this facade needs.  Imported through ``importlib`` so no
#: literal ``from rhosocial.user`` statement appears in this package: the
#: dependency is optional and the guard test can see that it is dynamic.
LIBRARY_MODULES: tuple[str, ...] = (
    "rhosocial.user.models.identity.profile",
    "rhosocial.user.models.identity.password",
    "rhosocial.user.identity.session",
    "rhosocial.user.models.identity.token",
)


class LocalIdentity:
    """The standalone identity of one process: accounts, sessions and tokens.

    Args:
        settings: The process settings; the identity block decides whether the
            mode is ``local`` and the local block owns the session secret.
        database: The connection seam the identity queries borrow.  ``None``
            when the object was built before the pool exists (``serve mcp``);
            :meth:`bind` supplies it before the first request is served.  An
            unbound facade refuses every credential rather than guessing.
    """

    def __init__(
        self,
        *,
        settings: Settings,
        verifier: Any,
        sessions: Any,
        accounts: Any,
        database: Any = None,
    ) -> None:
        self._settings = settings
        self._verifier = verifier
        self._sessions = sessions
        self._accounts = accounts
        self._database = database

    @classmethod
    def from_settings(cls, settings: Settings, database: Any = None) -> LocalIdentity | None:
        """Build the facade for this deployment, or ``None`` under ``agentplane``.

        ``None`` is the honest answer for the console deployment: its tokens are
        Keycloak's, and there is no local identity store to read.

        Raises:
            ConfigurationError: ``local`` mode named no session secret, or the
                optional identity library is not installed.  A local deployment
                has exactly one way to authenticate, so a missing half of it is
                a deployment that cannot exist.
        """
        # ``IdentitySettings.uses_local_identity`` is a declared property of the
        # identity block: ask it directly rather than probing for an attribute
        # the config class owns.
        if not settings.identity.uses_local_identity:
            return None
        if not settings.local_identity.configured:
            raise ConfigurationError(
                f"{settings.identity.SYSTEM_ENV}={settings.identity.system.value} "
                f"needs {LocalIdentitySettings.SESSION_SECRET_ENV}: the standalone "
                "identity signs browser sessions with it, and there is no static "
                "key or open endpoint to fall back to."
            )

        try:
            modules = {name: importlib.import_module(name) for name in LIBRARY_MODULES}
            profile = modules["rhosocial.user.models.identity.profile"]
            session = modules["rhosocial.user.identity.session"]
            token = modules["rhosocial.user.models.identity.token"]
        except ImportError as exc:
            raise ConfigurationError(
                "local mode runs the standalone identity, but the optional "
                f"rhosocial-user library is not installed ({exc}). Install it "
                "before serving requests."
            ) from exc

        accounts = session.AsyncUserAccountSource(status_model=profile.AsyncUserInfo)
        verifier = token.AsyncLocalTokenVerifier(
            accounts,
            resource=settings.identity.surface_resource,
        )
        sessions = session.AsyncLocalSessionVerifier(
            settings.local_identity.session_secret, accounts
        )
        return cls(
            settings=settings,
            verifier=verifier,
            sessions=sessions,
            accounts=accounts,
            database=database,
        )

    # -- what the surfaces read ------------------------------------------------

    @property
    def verifier(self) -> Any:
        """The one ``AsyncLocalTokenVerifier`` REST and MCP share."""
        return self._verifier

    @property
    def accounts(self) -> Any:
        """The account-state source the login surface re-reads."""
        return self._accounts

    @property
    def session_secret(self) -> str:
        """The HMAC secret of the signed browser session."""
        return self._settings.local_identity.session_secret

    def bind(self, database: Any) -> None:
        """Attach the connection seam once the process has a pool."""
        self._database = database

    # -- the credential protocols ---------------------------------------------

    async def verify(self, token: str) -> Any | None:
        """The principal a local token names, or ``None``.

        The same shape the console verifier answers (``subject`` / ``scopes`` /
        ``has_scope``), so the adapters do not branch on which identity system
        produced it.
        """
        return await self.within_connection(self._verifier.verify, token)

    async def verify_token(self, token: str) -> Any | None:
        """The SDK-shaped view of :meth:`verify` (MCP's ``TokenVerifier``)."""
        return await self.within_connection(self._verifier.verify_token, token)

    def metadata(self) -> Any:
        """No authorization server to advertise: the PRM document is a 404."""
        return self._verifier.metadata()

    async def verify_session(self, cookie: str) -> Any | None:
        """The signed session the cookie carries, re-checked against its account."""
        return await self.within_connection(self._sessions.verify, cookie)

    async def load(self, subject: str) -> Any | None:
        """The account state of one local user id (the login surface's source)."""
        return await self.within_connection(self._accounts.load, subject)

    async def within_connection(self, call: Any, *args: Any) -> Any:
        """Run one identity query inside the process's database scope.

        Every identity answer is a row read, so it needs a connection exactly
        like a controller does -- one borrow per operation, released when the
        answer exists.  A missing pool, or a database that cannot answer, is a
        refused credential: authentication fails closed, and the cause goes to
        the log rather than to the caller.
        """
        if self._database is None:
            logger.warning("standalone identity is unbound; refusing the credential")
            return None
        try:
            async with self._database.connection():
                return await call(*args)
        except Exception as exc:  # noqa: BLE001 - a failed identity read is a refusal
            logger.warning("standalone identity lookup failed: %s: %s", type(exc).__name__, exc)
            return None


__all__ = ["LOCAL_ISSUER", "LocalIdentity"]
