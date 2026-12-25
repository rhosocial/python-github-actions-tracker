# src/rhosocial/github_actions_tracker/identity/__init__.py
"""Identity providers: the twocomplete implementations of one interface."""

from __future__ import annotations

from .provider import IdentityProvider, build_identity_provider

__all__ = ["IdentityProvider", "build_identity_provider"]
