# src/rhosocial/github_actions_tracker/agentplane_oauth.py
"""Keycloak-backed credential source for the MCP resource server.

Adapts agentplane's :class:`AsyncKeycloakResolver` to the two interfaces the
MCP path needs:

* ``rhosocial.mcpserver``'s ``CredentialSource`` -- ``metadata()`` (the RFC 9728
  hint that points a client at the issuer) and ``verify()`` (a Principal);
* the MCP SDK's ``TokenVerifier`` -- ``verify_token()``, built from the same
  Principal through the library's ``resolve_for_sdk``.

One resolver, one credential comparison, both interfaces.
"""

from __future__ import annotations

from typing import Any

from mcp.server.auth.provider import AccessToken
from rhosocial.agentplane.security.jwks import AsyncJwksCache
from rhosocial.agentplane.security.keycloak import AsyncKeycloakResolver, KeycloakConfig
from rhosocial.mcpserver import Principal, resolve_for_sdk


class KeycloakCredentialSource:
    """Resolve bearer tokens locally against Keycloak's published JWKS."""

    def __init__(self, resolver: AsyncKeycloakResolver) -> None:
        self._resolver = resolver

    @property
    def resolver(self) -> AsyncKeycloakResolver:
        return self._resolver

    def metadata(self) -> dict[str, Any] | None:
        """Point discovery at the issuer; the resource is added by the caller."""
        return {"authorization_servers": [self._resolver.config.issuer]}

    async def verify(self, token: str) -> Principal | None:
        resolved = await self._resolver.resolve(token)
        if resolved is None:
            return None
        claims = resolved.claims
        audience = claims.get("aud")
        if isinstance(audience, str):
            resource = audience
        else:
            resource = next(iter(audience or ()), "")
        expires = claims.get("exp")
        return Principal(
            central_user_id=resolved.subject,
            client_id=str(claims.get("azp") or claims.get("client_id") or "unknown"),
            scopes=resolved.scopes,
            issuer=str(claims.get("iss") or self._resolver.config.issuer),
            resource=str(resource or ""),
            expires_at=int(expires) if isinstance(expires, (int, float)) else None,
            token_id=claims.get("jti"),
        )

    async def verify_token(self, token: str) -> AccessToken | None:
        """The SDK's view of :meth:`verify`; ``None`` means "answer 401"."""
        resolved: AccessToken | None = await resolve_for_sdk(self, token)
        return resolved

    async def aclose(self) -> None:
        await self._resolver.aclose()


def keycloak_source(
    issuer: str,
    resource: str,
    *,
    jwks_uri: str | None = None,
) -> KeycloakCredentialSource:
    """Build the source from deployment settings (issuer + this resource)."""
    config = KeycloakConfig(issuer=issuer, audience=resource, jwks_uri=jwks_uri)
    resolver = AsyncKeycloakResolver(
        config,
        cache=AsyncJwksCache(config.resolved_jwks_uri),
    )
    return KeycloakCredentialSource(resolver)
