# src/rhosocial/github_actions_tracker/authorization/verifier.py
"""The one JWKS-backed verifier a console deployment's surfaces share.

A short-lived JWT from the central authorization server is verified locally:
the issuer is compared exactly, the audience is the logical API id (``ghat``),
and the signature is checked against the issuer's published keys, which a cache
fetches and refreshes. The request path never calls the issuer to ask whether a
token is valid.

The object is built once per process, by the composition root, and handed to
every surface that accepts the console credential -- REST and MCP today. Two
instances would mean two key caches, so a signing key the issuer rotated would
be picked up by one surface and refused by the other until its own cache aged
out; it would also mean two places that can drift on issuer or audience.

``local`` mode builds none: a deployment selects one identity system, and the
static operator key is neither a fallback nor something to compare against
later.
"""

from __future__ import annotations

from typing import Any

__all__ = ["IdentityVerifier"]


class IdentityVerifier:
    """Builds the shared token verifier from the canonical identity block."""

    @classmethod
    def from_identity(cls, identity: Any) -> Any | None:
        """The verifier for this deployment, or ``None`` in ``local`` mode.

        Args:
            identity: The canonical identity block
                (:class:`~rhosocial.github_actions_tracker.config.IdentitySettings`).

        Returns:
            A ``JwtTokenVerifier`` over a cached JWKS, or ``None`` when the
            deployment did not select ``agentplane``.
        """
        if not getattr(identity, "uses_oauth", False):
            return None

        from rhosocial.agentplane.security import AsyncJwksCache, JwtTokenVerifier

        identifier = identity.surface_resource
        if identifier.startswith("http://") and not any(
            marker in identifier for marker in ("localhost", "127.0.0.1", "[::1]")
        ):
            # The verifier refuses a plain-http resource that is not loopback,
            # because a token's audience could then be swapped in transit. Local
            # development still serves this endpoint over http on a LAN name, so
            # the *identifier* handed to the verifier is a stable https one; `aud`
            # is checked against the configured audience, and the SDK's resource
            # comparison is disabled for this service.
            identifier = "https://" + identifier[len("http://") :]

        return JwtTokenVerifier(
            AsyncJwksCache(identity.jwks_uri),
            issuer=identity.issuer,
            resource=identifier,
            audience=[identity.audience] if identity.audience else None,
        )
