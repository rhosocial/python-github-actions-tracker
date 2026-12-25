# src/rhosocial/github_actions_tracker/authorization/identity.py
"""The stable identity key, re-exported from the framework's identity module.

``(issuer, subject)`` is the pair a person is keyed on: both halves outlive a
token and survive a re-authorization, so the directory row is not orphaned by a
rotation. The implementation lives in ``rhosocial.agentplane.security.providers``
because it is the same fact for every application; this module keeps the
project's import path stable.
"""

from __future__ import annotations

from rhosocial.agentplane.security.providers import IdentityKey, identity_key

__all__ = ["IdentityKey", "identity_key"]
