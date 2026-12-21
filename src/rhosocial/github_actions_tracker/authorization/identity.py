# src/rhosocial/github_actions_tracker/authorization/identity.py
"""The stable identity key: ``(issuer, subject)``, never the token.

A bearer token is a short-lived proof; the person behind it is named by two
claims that outlive it: ``iss`` (the authorization server) and ``sub`` (the
identity at that server). Keying anything on the token string, the email or the
session id would make a re-authorization look like a new person and orphan the
old data -- which is exactly what the user directory exists to prevent.

This module is deliberately duck-typed. The same pair arrives in three shapes
and none of them is worth importing a framework for:

* a claims mapping (``{"iss": ..., "sub": ...}``);
* the MCP SDK's ``AccessToken`` (``.claims`` plus ``.subject``);
* agentplane's ``Principal`` (``.subject`` + ``.claims``);
* the framework's ``Principal`` (``.central_user_id`` + ``.issuer``).

The order below is the rule: the claims of a verified token win, then the
principal's own fields. A value that is missing, empty or not a string is not
an identity -- the helper answers ``None`` rather than inventing one.

One exception: a **service** principal is never keyed by its token's ``sub``.
That subject names the service-account user Keycloak created for the client --
an implementation detail of the client -- while the client itself is the party
that acts. Its key therefore uses the principal's ``effective_subject`` (the
client id), and the key records ``kind="service"`` so a stored row is not read
back as a person. User credentials keep ``sub`` and ``kind="user"`` exactly as
before.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

__all__ = ["IdentityKey", "identity_key"]


@dataclass(frozen=True)
class IdentityKey:
    """The stable halves of an identity, as stored in ``ghat_users``.

    ``kind`` is ``"user"`` for a person and ``"service"`` for a client acting
    on its own. ``subject`` is the verified ``sub`` for a user; for a service
    it is the client id, because the service-account user behind the token is
    owned by that client rather than being the actor.
    """

    issuer: str
    subject: str
    kind: str = "user"


def _text(value: Any) -> str | None:
    """``value`` when it is a non-blank string, ``None`` otherwise."""
    if isinstance(value, str) and value.strip():
        return value
    return None


def identity_key(source: Any) -> IdentityKey | None:
    """Map a verified principal or token to its ``(issuer, subject)`` key.

    Args:
        source: A claims mapping, an MCP ``AccessToken``, or an agentplane /
            framework ``Principal``.

    Returns:
        The key, or ``None`` when either half is absent -- an anonymous or
        static-key principal has no issuer, and a token without ``sub`` does
        not name a person.
    """
    if source is None:
        return None

    claims: Mapping[str, Any] | None = None
    if isinstance(source, Mapping):
        claims = source
    else:
        candidate = getattr(source, "claims", None)
        if isinstance(candidate, Mapping):
            claims = candidate

    issuer = _text(claims.get("iss")) if claims is not None else None
    subject = _text(claims.get("sub")) if claims is not None else None
    if issuer is None:
        issuer = _text(getattr(source, "issuer", None))
    if subject is None:
        subject = _text(getattr(source, "central_user_id", None)) or _text(
            getattr(source, "subject", None)
        )

    kind = _text(getattr(source, "kind", None)) or "user"
    if kind == "service":
        # The token's ``sub`` is the service-account user; the client is the
        # actor. ``effective_subject`` is the framework's answer, with the
        # client id as the fallback for an older principal shape.
        subject = (
            _text(getattr(source, "effective_subject", None))
            or _text(getattr(source, "client_id", None))
            or subject
        )

    if issuer is None or subject is None:
        return None
    return IdentityKey(issuer=issuer, subject=subject, kind=kind)
