# src/rhosocial/github_actions_tracker/agentplane_scopes.py
"""Agentplane scope vocabulary and the legacy-to-new mapping.

The tracker's issued-token vocabulary is flat (``ghat:read`` / ``ghat:write`` /
``ghat:admin``, see ``adapters/mcp/scopes.py``). agentplane requires
``<service>.<resource>:<action>``. During the migration both exist:

* ``AGENTPLANE_TOOL_SCOPES`` is the target vocabulary, one entry per MCP tool;
* ``LEGACY_TO_AGENTPLANE`` is **derived** from that table plus the existing
  ``TOOL_SCOPES``, so the two vocabularies cannot drift apart by hand;
* ``map_scopes`` translates at the Principal boundary, which keeps already
  issued tokens working until the cutover renames them in Keycloak.

This module is removed once the cutover is complete.
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

from mcp.server.auth.provider import AccessToken

from .adapters.mcp.scopes import TOOL_SCOPES

#: Operator-only scope; the management surface is not exposed over MCP.
ADMIN_SCOPE = "ghat.admin:admin"

#: Granted to a verified GitHub webhook delivery.
WEBHOOK_SCOPE = "ghat.webhooks:deliver"

#: Target vocabulary: one scope per MCP tool, grouped by resource.
AGENTPLANE_TOOL_SCOPES: dict[str, str] = {
    "ci_status": "ghat.status:read",
    "list_repos": "ghat.repos:read",
    "find_runs": "ghat.runs:read",
    "recent_runs": "ghat.runs:read",
    "get_run": "ghat.runs:read",
    "wait_for_run": "ghat.runs:read",
    "get_job": "ghat.jobs:read",
    "get_job_log": "ghat.logs:read",
    "search_job_log": "ghat.logs:read",
    "get_run_failed_logs": "ghat.logs:read",
    "trigger_workflow": "ghat.runs:write",
    "cancel_run": "ghat.runs:write",
    "rerun_run": "ghat.runs:write",
}

#: Every scope the migrated surface may ask for.
AGENTPLANE_SCOPES: frozenset[str] = frozenset(AGENTPLANE_TOOL_SCOPES.values()) | {
    ADMIN_SCOPE,
    WEBHOOK_SCOPE,
}


def _derive_legacy_mapping() -> dict[str, frozenset[str]]:
    """Legacy scope -> the target scopes of every tool that carried it."""
    if set(TOOL_SCOPES) != set(AGENTPLANE_TOOL_SCOPES):
        missing = sorted(set(TOOL_SCOPES) ^ set(AGENTPLANE_TOOL_SCOPES))
        raise RuntimeError(f"tool scope tables disagree on: {missing}")
    grouped: dict[str, set[str]] = {}
    for tool, legacy in TOOL_SCOPES.items():
        grouped.setdefault(legacy, set()).add(AGENTPLANE_TOOL_SCOPES[tool])
    grouped["ghat:admin"] = {ADMIN_SCOPE}
    return {legacy: frozenset(values) for legacy, values in grouped.items()}


#: Translation applied to tokens issued with the legacy vocabulary.
LEGACY_TO_AGENTPLANE: dict[str, frozenset[str]] = _derive_legacy_mapping()


def map_scopes(scopes: Iterable[str]) -> frozenset[str]:
    """Translate one token's scopes.

    Legacy scopes expand to their target set; already-target scopes pass
    through; anything else is dropped (least privilege, never a silent grant).
    """
    mapped: set[str] = set()
    for scope in scopes:
        if scope in LEGACY_TO_AGENTPLANE:
            mapped |= LEGACY_TO_AGENTPLANE[scope]
        elif scope in AGENTPLANE_SCOPES:
            mapped.add(scope)
    return frozenset(mapped)


class MappedScopeTokenVerifier:
    """Keep the tracker's single credential comparison, translate its scopes.

    ``inner`` is the tracker's existing SDK verifier (e.g.
    ``StaticBearerCredentialSource``); this wrapper adds no second comparison.
    """

    def __init__(self, inner: Any) -> None:
        self._inner = inner

    async def verify_token(self, token: str) -> AccessToken | None:
        access: AccessToken | None = await self._inner.verify_token(token)
        if access is None:
            return None
        return access.model_copy(update={"scopes": sorted(map_scopes(access.scopes))})
