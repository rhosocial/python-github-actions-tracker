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
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

__all__ = ["STATIC_SUBJECT", "IdentityKey", "identity_key"]

#: The identity a static operator key acts as. Not a user id: the key belongs to
#: the operator, and every call authenticated by it is attributed to that one
#: principal. It deliberately has no issuer, so :func:`identity_key` refuses it.
STATIC_SUBJECT = "operator"


@dataclass(frozen=True)
class IdentityKey:
    """The two stable halves of an identity, as stored in ``ghat_users``."""

    issuer: str
    subject: str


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

    if issuer is None or subject is None:
        return None
    return IdentityKey(issuer=issuer, subject=subject)
