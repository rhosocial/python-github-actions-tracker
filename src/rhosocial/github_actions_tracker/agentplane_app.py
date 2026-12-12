# src/rhosocial/github_actions_tracker/agentplane_app.py
"""First agentplane migration slice: the ``ci_status`` MCP tool.

This is the parallel adapter of the A1.3 migration, not the production
entrypoint yet. It proves the target shape on one real use case:

* the business payload still comes from ``CiStatusReporter`` -- the same object
  the legacy MCP adapter calls, so nothing is re-implemented;
* the action is declared once by an ``ActionSpec`` (id, input, scope, effect,
  MCP tool name) and the shell only translates;
* the surface carries the access check, so the tool's scope is enforced by the
  same Feature the REST and delegated paths use.

The tracker is async end to end, so this slice uses the async track only.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from rhosocial.agentplane import (
    AccessConfig,
    ActionContext,
    ActionSpec,
    AsyncApplication,
    AsyncMountedAction,
    LoggingConfig,
    McpBinding,
    ValidationError,
)
from rhosocial.agentplane.action.async_ import AsyncAction
from rhosocial.agentplane.core.container.async_ import AsyncContainer
from rhosocial.agentplane.surfaces.async_ import arest_surface

from .adapters.mcp.tools.status import CiStatusReporter

TOOL_NAME = "ci_status"


class CiStatusInput:
    """Protocol-neutral input of the ``ci_status`` action."""

    __slots__ = ("include_repositories", "repository")

    def __init__(
        self,
        repository: str | None = None,
        include_repositories: bool = True,
    ) -> None:
        self.repository = repository
        self.include_repositories = include_repositories

    @classmethod
    def from_protocol_data(cls, raw: Mapping[str, Any]) -> CiStatusInput:
        unknown = set(raw) - {"repository", "include_repositories"}
        if unknown:
            raise ValidationError(
                f"unknown fields: {sorted(unknown)}",
                details={"fields": sorted(unknown)},
            )
        repository = raw.get("repository")
        include = raw.get("include_repositories", True)
        if repository is not None and not isinstance(repository, str):
            raise ValidationError("repository must be a string")
        if not isinstance(include, bool):
            raise ValidationError("include_repositories must be a boolean")
        return cls(repository=repository, include_repositories=include)

    @classmethod
    def protocol_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "repository": {
                    "type": "string",
                    "description": "Optional owner/repo to report capabilities for.",
                },
                "include_repositories": {
                    "type": "boolean",
                    "default": True,
                    "description": "List tracked repositories in the answer.",
                },
            },
        }


class CiStatus(AsyncAction):
    """The ``ci_status`` use case as a standalone Action."""

    def __init__(self, container: Any) -> None:
        self._reporter = CiStatusReporter(container)

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: CiStatusInput = ctx.input
        return await self._reporter.report(
            repository=data.repository,
            include_repositories=data.include_repositories,
        )


def ci_status_spec(container: Any) -> ActionSpec:
    """Declare the action once; every shell reads this.

    ``scopes`` is empty on purpose: the tracker's MCP vocabulary is flat
    (``ghat:read``) while agentplane scopes are
    ``<service>.<resource>:<action>``. Reconciling the two is an open migration
    item; until then the SDK transport keeps enforcing the legacy scope and
    this spec only enforces that a verified identity is present.
    """
    return ActionSpec(
        id="ci_status",
        action=CiStatus(container),
        track="async",
        summary="Describe this service, what the caller may do and its health.",
        input=CiStatusInput,
        effect="read",
        credential="required",
        surfaces=frozenset({"mcp"}),
        mcp=McpBinding(tool=TOOL_NAME, read_only_hint=True),
    )


def build_application(container: Any) -> AsyncApplication:
    """Assemble the parallel agentplane application for this slice."""
    return AsyncApplication(
        title="GitHub Actions Tracker",
        settings=None,
        container=AsyncContainer(),
        actions=(AsyncMountedAction(spec=ci_status_spec(container), surface="mcp"),),
        surfaces={
            "mcp": arest_surface(
                access=AccessConfig(credential="bearer"),
                logging=LoggingConfig(),
            )
        },
    )
