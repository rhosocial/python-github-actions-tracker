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

from collections.abc import AsyncIterator, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from rhosocial.agentplane import (
    AccessConfig,
    ActionContext,
    ActionSpec,
    AsyncApplication,
    AsyncMountedAction,
    LoggingConfig,
    McpBinding,
    SchemaState,
    TablePrefix,
    ValidationError,
)
from rhosocial.agentplane.action.async_ import AsyncAction
from rhosocial.agentplane.core.container.async_ import AsyncContainer
from rhosocial.agentplane.core.storage.async_ import AsyncStorageModule
from rhosocial.agentplane.surfaces.async_ import arest_surface

from .adapters.mcp.tools.status import CiStatusReporter
from .agentplane_scopes import AGENTPLANE_TOOL_SCOPES, MappedScopeTokenVerifier

TOOL_NAME = "ci_status"


class TrackerStorage(AsyncStorageModule):
    """Adapt the tracker's ``Database`` to agentplane's storage seam.

    The tracker already owns pooling and a per-operation scope; this adapter
    only translates names (``timeout`` vs keyword-only ``timeout``,
    ``ping(timeout=)`` vs ``ping(timeout_seconds=)``) and the schema-state
    vocabulary (a string on the tracker, a structured value here).
    """

    def __init__(self, database: Any = None, *, schema_state: str = "") -> None:
        self._database = database
        self._schema_state = schema_state
        self.prefix = TablePrefix("ghat_")

    def connection(self, timeout: float = 2.0) -> AbstractAsyncContextManager[Any]:
        if self._database is None:
            return _null_scope()
        scope: AbstractAsyncContextManager[Any] = self._database.connection(timeout=timeout)
        return scope

    async def ping(self, timeout_seconds: float = 2.0) -> bool:
        if self._database is None:
            return True
        try:
            await self._database.ping(timeout=timeout_seconds)
        except Exception:  # noqa: BLE001 - a probe answers, it never raises
            return False
        return True

    def schema_state(self) -> SchemaState:
        text = self._schema_state.strip()
        if text == "ok":
            return SchemaState()
        if text.startswith("missing:"):
            names = tuple(
                part.strip() for part in text[len("missing:") :].split(",") if part.strip()
            )
            return SchemaState(missing_tables=names)
        return SchemaState(not_applicable=True)


@asynccontextmanager
async def _null_scope() -> AsyncIterator[None]:
    yield None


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

    The scope is the agentplane vocabulary (``ghat.status:read``). Tokens issued
    with the legacy ``ghat:read`` are translated by
    :class:`~.agentplane_scopes.MappedScopeTokenVerifier` until the cutover.
    """
    return ActionSpec(
        id="ci_status",
        action=CiStatus(container),
        track="async",
        summary="Describe this service, what the caller may do and its health.",
        input=CiStatusInput,
        scopes=frozenset({AGENTPLANE_TOOL_SCOPES[TOOL_NAME]}),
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


def build_mcp_server(
    container: Any,
    *,
    credential_source: Any = None,
    auth: Any = None,
    instructions: str = "",
) -> Any:
    """Mount the slice on a real ``MCPServer``.

    ``credential_source`` is any object with the SDK's
    ``verify_token(token) -> AccessToken | None`` shape -- the tracker's
    ``StaticBearerCredentialSource`` already is one, so this adapter adds no
    second comparison. Its scopes are translated to the agentplane vocabulary
    by ``MappedScopeTokenVerifier``.
    """
    from mcp.server.mcpserver import MCPServer

    kwargs: dict[str, Any] = {"name": "GitHub Actions Tracker"}
    if instructions:
        kwargs["instructions"] = instructions
    if auth is not None:
        kwargs["auth"] = auth
    if credential_source is not None:
        kwargs["token_verifier"] = MappedScopeTokenVerifier(credential_source)
    server = MCPServer(**kwargs)
    build_application(container).mount_mcp(server)
    return server
