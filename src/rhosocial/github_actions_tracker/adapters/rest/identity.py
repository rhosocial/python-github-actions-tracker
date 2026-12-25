# src/rhosocial/github_actions_tracker/adapters/rest/identity.py
"""What this REST request proved, and how it reaches a controller.

The authentication middleware resolves the credential once and leaves the
principal on ``request.state.principal`` -- the same seam the browser adapter
publishes, so there is one answer to "who is this" per request and no surface
re-verifies a token another one already checked.

A route that acts *for a person* reads the principal from there and resolves the
local user through the container's directory (the controller the MCP actions
use as well), then hands the **user id** to the controller. The identity object
itself never travels into a controller call: a controller answers "which rows
may I serve", not "who is this", and a value passed as an argument is a value a
later route can forget to pass.

A credential that names no issuer is not a person: :func:`identity_key`
refuses it, and the route keeps the unscoped path for a caller with no local
user.
"""

from __future__ import annotations

from typing import Any

from fastapi import Request

from ...authorization.identity import IdentityKey, identity_key
from ..common.errors import PermissionDeniedError

__all__ = ["RequestIdentity", "current_identity"]


class RequestIdentity:
    """The identity published for this request, in the shape a route consumes."""

    def __init__(self, request: Any) -> None:
        self._request = request

    @property
    def principal(self) -> Any | None:
        """The verified principal, or ``None`` for an anonymous caller."""
        return getattr(self._request.state, "principal", None)

    @property
    def key(self) -> IdentityKey | None:
        """The stable ``(issuer, subject)`` pair, or ``None`` without one."""
        return identity_key(self.principal)

    async def user_id(self) -> int | None:
        """The local user this request acts for, or ``None`` for the operator.

        Resolving through the directory is what turns a verified token into the
        row the user-owned tables are keyed on. A locally disabled identity is
        refused rather than silently scoped to its rows.
        """
        key = self.key
        if key is None:
            return None
        container = getattr(self._request.app.state, "container", None)
        directory = getattr(container, "directory", None)
        if directory is None:
            return None
        user = await directory.resolve(key.issuer, key.subject)
        if user.is_disabled:
            raise PermissionDeniedError("this identity is disabled")
        identifier = user.id
        # A persisted row always has one; an unpersisted double may not, and
        # "no row to scope to" is the operator path rather than an empty answer.
        return int(identifier) if identifier is not None else None


def current_identity(request: Request) -> RequestIdentity:
    """Dependency: the principal the middleware resolved for this request."""
    return RequestIdentity(request)
