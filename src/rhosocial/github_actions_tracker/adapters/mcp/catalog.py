# src/rhosocial/github_actions_tracker/adapters/mcp/catalog.py
"""The human-readable half of the permission declaration.

Each scope the service defines is declared once here: what holding it lets a
caller do, who should normally hold it, how much damage a mistake can do, and
which tools enforce it. The enforcement list is derived from the same
``TOOL_SCOPES`` table the tools are registered under, so a new tool cannot
appear without a declaration and a declaration cannot name a nonexistent
scope.

The machine-readable declaration is ``AppManifest.permissions``; this module
adds the sentences that do not fit in a label. The declaration page renders
both, and the guard tests assert they cover the vocabulary exactly.
"""

from __future__ import annotations

from dataclasses import dataclass

from .scopes import SCOPES, TOOL_SCOPES

#: Scopes that are not permissions a person or a role grants. A GitHub webhook
#: delivery is authenticated by its signature, not by a grant, so it is not
#: declared to people.
INTERNAL_SCOPES: frozenset[str] = frozenset({"ghat.webhooks:deliver"})


@dataclass(frozen=True)
class ScopeDeclaration:
    """One declared permission: the sentence behind the scope name."""

    scope: str
    allows: str
    holder: str
    risk: str
    #: Web surfaces that enforce this scope outside the MCP tools (a page
    #: action has no tool mapping, but the scope is still checked there).
    surfaces: tuple[str, ...] = ()

    @property
    def enforced_on(self) -> tuple[str, ...]:
        """The tools this scope gates, in declaration order."""
        return tuple(tool for tool, scope in TOOL_SCOPES.items() if scope == self.scope)


#: Every declared permission, in the vocabulary's order.
_DECLARATIONS: dict[str, ScopeDeclaration] = {
    "ghat.status:read": ScopeDeclaration(
        scope="ghat.status:read",
        allows="Describe the service, its health and what this caller may do.",
        holder="user",
        risk="low",
    ),
    "ghat.repos:read": ScopeDeclaration(
        scope="ghat.repos:read",
        allows="List tracked repositories, their workflows and recent runs.",
        holder="user",
        risk="low",
    ),
    "ghat.repos:write": ScopeDeclaration(
        scope="ghat.repos:write",
        allows="Register or remove this user's access to one repository.",
        holder="user",
        risk="medium",
        surfaces=(
            "/admin/tasks/{uuid} (repository action)",
            "/admin/manage (repository form)",
        ),
    ),
    "ghat.runs:read": ScopeDeclaration(
        scope="ghat.runs:read",
        allows="Read runs and wait for one to finish.",
        holder="user",
        risk="low",
    ),
    "ghat.jobs:read": ScopeDeclaration(
        scope="ghat.jobs:read",
        allows="Read one job and wait for it to finish.",
        holder="user",
        risk="low",
    ),
    "ghat.logs:read": ScopeDeclaration(
        scope="ghat.logs:read",
        allows="Read and search stored job and step logs.",
        holder="user",
        risk="low",
    ),
    "ghat.runs:write": ScopeDeclaration(
        scope="ghat.runs:write",
        allows="Trigger, cancel and re-run workflows. Spends CI minutes and may deploy.",
        holder="operator",
        risk="high",
    ),
    "ghat.credentials:write": ScopeDeclaration(
        scope="ghat.credentials:write",
        allows=(
            "Bind or rotate a stored GitHub token through a task page, and register "
            "or remove the repository's webhook."
        ),
        holder="user",
        risk="high",
    ),
    "ghat.tasks:write": ScopeDeclaration(
        scope="ghat.tasks:write",
        allows=(
            "Ask a person to perform one bounded action in their own session. It "
            "grants no action and carries no secret."
        ),
        holder="agent",
        risk="medium",
    ),
    "ghat.tasks:read": ScopeDeclaration(
        scope="ghat.tasks:read",
        allows="Read one task's state and wait for its outcome.",
        holder="user",
        risk="low",
    ),
    "ghat.admin:admin": ScopeDeclaration(
        scope="ghat.admin:admin",
        allows="Use the operator surfaces: the capture console and queue controls.",
        holder="operator",
        risk="high",
        surfaces=(
            "/admin/capture",
            "/admin/manage",
            "/admin/permissions",
        ),
    ),
}


def declared_scopes() -> tuple[str, ...]:
    """The scopes a person may hold, in the vocabulary's order."""
    return tuple(scope for scope in SCOPES if scope not in INTERNAL_SCOPES)


def declarations() -> tuple[ScopeDeclaration, ...]:
    """Every declaration, in the vocabulary's order.

    A scope with no declaration is a programming error: the guard test fails
    rather than rendering a page that silently omits a permission.
    """
    return tuple(_DECLARATIONS[scope] for scope in declared_scopes())


def declaration(scope: str) -> ScopeDeclaration | None:
    """One scope's declaration, or ``None`` for an internal or unknown scope."""
    return _DECLARATIONS.get(scope)


__all__ = [
    "INTERNAL_SCOPES",
    "ScopeDeclaration",
    "declaration",
    "declarations",
    "declared_scopes",
]
