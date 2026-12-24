# tests/adapters/test_web_session_identity.py
"""The web session adapter: which credential a browser request carries.

No database is involved -- the adapter only extracts a credential and hands it
to the injected resolver, so the resolver is a recorder here and the request is
the two mappings the adapter reads.

The cookie name is the one the identity block supplies, exactly as the
composition root passes it; this file never spells the name itself.
"""

from __future__ import annotations

from rhosocial.agentplane.security.base import Principal

from rhosocial.github_actions_tracker.adapters.web.session import WebSessionIdentity
from rhosocial.github_actions_tracker.config import IdentitySettings


class _Request:
    """The request surface the adapter reads."""

    def __init__(
        self, headers: dict[str, str] | None = None, cookies: dict[str, str] | None = None
    ):
        self.headers = headers or {}
        self.cookies = cookies or {}


class _Resolver:
    """Records every credential and verifies exactly one."""

    def __init__(self) -> None:
        self.seen: list[str | None] = []

    async def resolve(self, credential: str | None) -> Principal | None:
        self.seen.append(credential)
        if credential == "good":
            return Principal("alice", frozenset({"profile"}))
        return None


def _identity(resolver: _Resolver) -> WebSessionIdentity:
    """A session identity wired the way the container wires it."""
    return WebSessionIdentity(resolver, cookie_name=IdentitySettings().access_cookie)


async def test_the_session_cookie_is_the_credential() -> None:
    resolver = _Resolver()
    identity = _identity(resolver)

    principal = await identity(_Request(cookies={identity.cookie_name: "good"}))

    assert principal is not None
    assert principal.subject == "alice"
    assert resolver.seen == ["good"]


async def test_a_bearer_header_wins_over_the_cookie() -> None:
    """An explicit bearer is a deliberate act; the cookie is incidental."""
    resolver = _Resolver()
    identity = WebSessionIdentity(resolver, cookie_name="app_session")

    await identity(
        _Request(headers={"authorization": "Bearer good"}, cookies={"app_session": "stale"})
    )

    assert resolver.seen == ["good"]


async def test_no_credential_resolves_nobody() -> None:
    resolver = _Resolver()
    identity = _identity(resolver)

    assert await identity(_Request()) is None
    assert resolver.seen == [None]


async def test_a_non_bearer_authorization_is_ignored() -> None:
    resolver = _Resolver()
    identity = _identity(resolver)

    await identity(_Request(headers={"authorization": "Basic dXNlcjpwYXNz"}))

    assert resolver.seen == [None]


async def test_a_rejected_credential_is_anonymous() -> None:
    resolver = _Resolver()
    identity = _identity(resolver)

    principal = await identity(_Request(cookies={identity.cookie_name: "expired"}))

    assert principal is None
