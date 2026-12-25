# src/rhosocial/github_actions_tracker/agentplane_app.py
"""Agentplane migration slices: the ``ci_status`` MCP tool and ``latest-run`` REST.

This is the parallel adapter of the A1.3 migration, not the production
entrypoint yet. It proves the target shape on real use cases:

* the business payload still comes from the tracker's own objects
  (``CiStatusReporter``, ``QueryController``, the REST response projection), so
  nothing is re-implemented;
* each action is declared once by an ``ActionSpec`` (id, input, scope, effect,
  protocol bindings) and the shell only translates;
* the surface carries the access check, so the action's scope is enforced by
  the same Feature on every protocol.

The tracker is async end to end, so these slices use the async track only.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field, SecretStr
from rhosocial.agentplane import (
    AccessConfig,
    ActionContext,
    ActionSpec,
    AgentplaneError,
    AsyncApplication,
    AsyncMountedAction,
    CliBinding,
    DelegatedIssueInput,
    DuplicateObject,
    FieldSpec,
    LoggingConfig,
    McpBinding,
    McpResourceBinding,
    NotFound,
    Page,
    PermissionDenied,
    Principal,
    RateLimited,
    ReauthenticationRequired,
    RestBinding,
    SchemaState,
    ServiceUnavailable,
    StateConflict,
    TablePrefix,
    TracingConfig,
    Unauthenticated,
    UsageEntry,
    ValidationError,
    mapping_input,
)
from rhosocial.agentplane.action.async_ import AsyncAction
from rhosocial.agentplane.core.container.async_ import AsyncContainer
from rhosocial.agentplane.core.storage.async_ import AsyncStorageModule
from rhosocial.agentplane.extras.pydantic import PydanticInput
from rhosocial.agentplane.registry import AppManifest
from rhosocial.agentplane.security.csrf.base import check, cookie_header
from rhosocial.agentplane.security.delegated.actions.async_ import (
    async_delegated_mcp_specs,
    request_elicitation,
)
from rhosocial.agentplane.security.delegated.base import (
    EXACTLY_ONE,
    MODE_SESSION_WINDOW,
    ONE_OR_MORE,
    ReasonCode,
    ReasonPolicy,
    actor_requester,
)
from rhosocial.agentplane.security.delegated.store.async_ import (
    AsyncDelegatedLinkStore,
    AsyncInMemoryDelegatedLinkStore,
)
from rhosocial.agentplane.shell.rest.errors import status_for
from rhosocial.agentplane.shell.web.assets import AgentplaneAssets
from rhosocial.agentplane.shell.web.base import (
    TEMPLATES_DIR,
    error_page,
    json_page,
    render_page,
)
from rhosocial.agentplane.shell.web.delegated_json import (
    refused_payload,
    step_up_payload,
    wants_json,
)
from rhosocial.agentplane.shell.web.pages.async_ import AsyncDelegatedPages
from rhosocial.agentplane.surfaces.async_ import acommand_surface, arest_surface
from rhosocial.webui import WebUIAssets

from . import __version__
from .adapters.cli.commands.status import status_payload
from .adapters.cli.formatters import format_run_status
from .adapters.mcp.descriptions import TOOL_DESCRIPTIONS
from .adapters.mcp.scopes import (
    CREDENTIAL_SCOPE,
    DELEGATED_SCOPE,
    REPOSITORY_WRITE_SCOPE,
    TOOL_SCOPES,
    WEBHOOK_SCOPE,
)
from .adapters.mcp.tools.query import QueryReporter
from .adapters.mcp.tools.repository import ListReposReporter
from .adapters.mcp.tools.status import CiStatusReporter
from .adapters.mcp.tools.trigger import TriggerReporter
from .adapters.rest.routes.jobs import job_response, logs_response
from .adapters.rest.routes.repositories import repository_response, resolve_credential_ref
from .adapters.rest.routes.runs import (
    refresh_response,
    rerun_response,
    run_failures_response,
    run_response,
)
from .adapters.rest.routes.tokens import token_meta
from .adapters.rest.routes.workflows import trigger_response, workflow_response
from .adapters.web.manifest import TrackerManifest
from .adapters.web.security import SecurityHeaders
from .authorization.identity import identity_key
from .authorization.snapshot import WebhookDecision
from .build import build_info
from .config import StepUpSettings, get_settings
from .controllers.delegated import DatabaseDelegatedLinkStore
from .views import CAPTURE_STATE_NAMES

log = logging.getLogger("rhosocial.github_actions_tracker")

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


async def _resolve_active_user(directory: Any, issuer: str, subject: str) -> Any:
    """Resolve an identity and refuse a locally disabled row."""
    user = await directory.resolve(issuer, subject)
    if getattr(user, "is_disabled", False):
        raise Unauthenticated("this identity is disabled")
    return user


class CiStatus(AsyncAction):
    """The ``ci_status`` use case as a standalone Action."""

    def __init__(self, container: Any) -> None:
        self._reporter = CiStatusReporter(container)
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: CiStatusInput = ctx.input
        # Only a verified identity that names both halves is a person. A
        # credential without an issuer adds nothing here -- the payload stays
        # unscoped.
        identity = identity_key(ctx.identity)
        # Read at call time: the MCP shell installs the real container only once
        # a request is served, so asking for an optional service during the
        # build would hit its "not installed yet" guard.
        directory = getattr(self._container, "directory", None) if identity else None
        user_id: int | None = None
        if identity is not None and directory is not None:
            user = await _resolve_active_user(directory, identity.issuer, identity.subject)
            user_id = user.id
        # A resolved user scopes the listings to their rows; no identity keeps
        # the operator path, which also sees the unowned legacy rows.
        payload = await self._reporter.report(
            repository=data.repository,
            include_repositories=data.include_repositories,
            user_id=user_id,
        )
        if user_id is not None:
            payload["user_id"] = user_id
        return payload


def ci_status_spec(container: Any) -> ActionSpec:
    """Declare the action once; every shell reads this.

    The scope is the shared vocabulary (``ghat.status:read``): the same name an
    OAuth grant, a local token and the webhook receiver use.
    """
    return ActionSpec(
        id="ci_status",
        action=CiStatus(container),
        track="async",
        summary="Describe this service, what the caller may do and its health.",
        input=CiStatusInput,
        scopes=frozenset({TOOL_SCOPES[TOOL_NAME]}),
        effect="read",
        credential="required",
        surfaces=frozenset({"mcp"}),
        mcp=McpBinding(
            tool=TOOL_NAME, description=TOOL_DESCRIPTIONS[TOOL_NAME], read_only_hint=True
        ),
    )


class CaptureStatusInput:
    """Input of the ``capture_status`` action: a filter and a page."""

    __slots__ = ("limit", "offset", "state")

    def __init__(
        self,
        state: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> None:
        self.state = state
        self.limit = limit
        self.offset = offset

    @classmethod
    def from_protocol_data(cls, raw: Mapping[str, Any]) -> CaptureStatusInput:
        unknown = set(raw) - {"state", "limit", "offset"}
        if unknown:
            raise ValidationError(
                f"unknown fields: {sorted(unknown)}",
                details={"fields": sorted(unknown)},
            )
        state = raw.get("state")
        if state is not None and state not in CAPTURE_STATE_NAMES:
            raise ValidationError(
                f"state must be one of: {', '.join(CAPTURE_STATE_NAMES)}",
                details={"field": "state"},
            )
        try:
            limit = int(raw.get("limit", 50))
            offset = int(raw.get("offset", 0))
        except (TypeError, ValueError) as exc:
            raise ValidationError("limit and offset must be integers") from exc
        if not 1 <= limit <= 200:
            raise ValidationError("limit must be between 1 and 200")
        if offset < 0:
            raise ValidationError("offset cannot be negative")
        return cls(state=state, limit=limit, offset=offset)

    @classmethod
    def protocol_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "state": {
                    "type": "string",
                    "enum": list(CAPTURE_STATE_NAMES),
                    "description": "Only rows in this state.",
                },
                "limit": {"type": "integer", "default": 50, "description": "Page size (max 200)."},
                "offset": {"type": "integer", "default": 0, "description": "Rows to skip."},
            },
        }


class CaptureStatus(AsyncAction):
    """The ``capture_status`` use case: the queue's summary and one page."""

    def __init__(self, container: Any) -> None:
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: CaptureStatusInput = ctx.input
        queue = getattr(self._container, "capture_queue", None)
        if queue is None:
            raise ServiceUnavailable("the capture queue is not configured")
        summary = await queue.summary()
        page = await queue.page(state=data.state, limit=data.limit, offset=data.offset)
        hint = None
        if summary.dropped:
            hint = (
                "dropped rows exhausted their attempts: call get_job(refresh_logs=true) "
                "on the affected job to retry, or confirm GitHub's archive window has closed."
            )
        elif summary.expired_leases:
            hint = (
                "expired leases are claimable again; a number that stays high means "
                "workers die before their heartbeat."
            )
        return {
            "summary": summary.model_dump(mode="json"),
            "jobs": page.model_dump(mode="json"),
            "hint": hint,
        }


def capture_status_spec(container: Any) -> ActionSpec:
    """Declare the read-only queue tool once (MCP only; REST has its own forms)."""
    return ActionSpec(
        id="capture_status",
        action=CaptureStatus(container),
        track="async",
        summary="Report the capture queue's counts and one page of its rows.",
        input=CaptureStatusInput,
        scopes=frozenset({TOOL_SCOPES["capture_status"]}),
        effect="read",
        credential="required",
        surfaces=frozenset({"mcp"}),
        mcp=McpBinding(
            tool="capture_status",
            description=TOOL_DESCRIPTIONS["capture_status"],
            read_only_hint=True,
        ),
    )


class ListReposInput:
    """Input of the ``list_repos`` action."""

    __slots__ = ("limit", "offset", "refresh", "repository")

    def __init__(
        self,
        repository: str | None = None,
        limit: int = 50,
        offset: int = 0,
        refresh: bool = False,
    ) -> None:
        self.repository = repository
        self.limit = limit
        self.offset = offset
        self.refresh = refresh

    @classmethod
    def from_protocol_data(cls, raw: Mapping[str, Any]) -> ListReposInput:
        unknown = set(raw) - {"repository", "limit", "offset", "refresh"}
        if unknown:
            raise ValidationError(
                f"unknown fields: {sorted(unknown)}",
                details={"fields": sorted(unknown)},
            )
        repository = raw.get("repository")
        if repository is not None and not isinstance(repository, str):
            raise ValidationError("repository must be a string")
        try:
            limit = int(raw.get("limit", 50))
            offset = int(raw.get("offset", 0))
        except (TypeError, ValueError) as exc:
            raise ValidationError("limit and offset must be integers") from exc
        refresh = raw.get("refresh", False)
        if not isinstance(refresh, bool):
            raise ValidationError("refresh must be a boolean")
        return cls(repository=repository, limit=limit, offset=offset, refresh=refresh)

    @classmethod
    def protocol_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "repository": {
                    "type": "string",
                    "description": "owner/repo; omit to list every subscription.",
                },
                "limit": {"type": "integer", "default": 50, "description": "Page size (max 50)."},
                "offset": {"type": "integer", "default": 0, "description": "Rows to skip."},
                "refresh": {
                    "type": "boolean",
                    "default": False,
                    "description": "Re-read the workflow list from GitHub.",
                },
            },
        }


class ListRepos(AsyncAction):
    """The ``list_repos`` use case as a standalone Action.

    A verified identity scopes the answer to that user's registrations. No
    identity keeps the operator path. The repository row itself is global, so a
    user who registered nothing gets an empty list, not "nothing is tracked".
    """

    def __init__(self, container: Any) -> None:
        self._reporter = ListReposReporter(container)
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: ListReposInput = ctx.input
        identity = identity_key(ctx.identity)
        directory = getattr(self._container, "directory", None) if identity else None
        user_id: int | None = None
        if identity is not None and directory is not None:
            user = await _resolve_active_user(directory, identity.issuer, identity.subject)
            user_id = user.id
        return await self._reporter.report(
            repository=data.repository,
            limit=data.limit,
            offset=data.offset,
            refresh=data.refresh,
            user_id=user_id,
        )


def list_repos_spec(container: Any) -> ActionSpec:
    """Declare the repository listing action once."""
    return ActionSpec(
        id="list_repos",
        action=ListRepos(container),
        track="async",
        summary="List the repositories this service tracks, or describe one.",
        input=ListReposInput,
        scopes=frozenset({TOOL_SCOPES["list_repos"]}),
        effect="read",
        credential="required",
        surfaces=frozenset({"mcp"}),
        mcp=McpBinding(
            tool="list_repos",
            description=TOOL_DESCRIPTIONS["list_repos"],
            read_only_hint=True,
        ),
    )


def _reject_unknown(raw: Mapping[str, Any], allowed: set[str]) -> None:
    unknown = set(raw) - allowed
    if unknown:
        raise ValidationError(
            f"unknown fields: {sorted(unknown)}",
            details={"fields": sorted(unknown)},
        )


def _required_str(raw: Mapping[str, Any], name: str) -> str:
    value = raw.get(name)
    if not isinstance(value, str) or not value:
        raise ValidationError(f"{name} is required", details={"field": name})
    return value


def _required_int(raw: Mapping[str, Any], name: str) -> int:
    value = raw.get(name)
    if value is None:
        raise ValidationError(f"{name} is required", details={"field": name})
    try:
        return int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError(f"{name} must be an integer") from exc


class TriggerWorkflowInput:
    """Input of the ``trigger_workflow`` action."""

    __slots__ = ("commit_sha", "if_absent", "inputs", "ref", "repository", "workflow")

    def __init__(
        self,
        repository: str,
        workflow: str,
        ref: str,
        inputs: dict[str, str] | None = None,
        if_absent: bool = False,
        commit_sha: str | None = None,
    ) -> None:
        self.repository = repository
        self.workflow = workflow
        self.ref = ref
        self.inputs = inputs
        self.if_absent = if_absent
        self.commit_sha = commit_sha

    @classmethod
    def from_protocol_data(cls, raw: Mapping[str, Any]) -> TriggerWorkflowInput:
        _reject_unknown(raw, {"repository", "workflow", "ref", "inputs", "if_absent", "commit_sha"})
        inputs = raw.get("inputs")
        if inputs is not None:
            if not isinstance(inputs, Mapping):
                raise ValidationError("inputs must be an object of strings")
            inputs = {str(key): str(value) for key, value in inputs.items()}
        if_absent = raw.get("if_absent", False)
        if not isinstance(if_absent, bool):
            raise ValidationError("if_absent must be a boolean")
        commit_sha = raw.get("commit_sha")
        if commit_sha is not None and not isinstance(commit_sha, str):
            raise ValidationError("commit_sha must be a string")
        return cls(
            repository=_required_str(raw, "repository"),
            workflow=_required_str(raw, "workflow"),
            ref=_required_str(raw, "ref"),
            inputs=inputs,
            if_absent=if_absent,
            commit_sha=commit_sha,
        )

    @classmethod
    def protocol_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["repository", "workflow", "ref"],
            "properties": {
                "repository": {"type": "string", "description": "owner/repo"},
                "workflow": {"type": "string", "description": "Workflow path, file name or id"},
                "ref": {"type": "string", "description": "Branch or tag to run on"},
                "inputs": {
                    "type": "object",
                    "additionalProperties": {"type": "string"},
                    "description": "workflow_dispatch inputs",
                },
                "if_absent": {
                    "type": "boolean",
                    "default": False,
                    "description": (
                        "Return the existing run for the ref's head instead of dispatching"
                    ),
                },
                "commit_sha": {
                    "type": "string",
                    "description": "Commit if_absent checks (default: the ref's head)",
                },
            },
        }


class RerunRunInput:
    """Input of the ``rerun_run`` action."""

    __slots__ = ("failed_only", "repository", "run_id")

    def __init__(self, repository: str, run_id: int, failed_only: bool = False) -> None:
        self.repository = repository
        self.run_id = run_id
        self.failed_only = failed_only

    @classmethod
    def from_protocol_data(cls, raw: Mapping[str, Any]) -> RerunRunInput:
        _reject_unknown(raw, {"repository", "run_id", "failed_only"})
        failed_only = raw.get("failed_only", False)
        if not isinstance(failed_only, bool):
            raise ValidationError("failed_only must be a boolean")
        return cls(
            repository=_required_str(raw, "repository"),
            run_id=_required_int(raw, "run_id"),
            failed_only=failed_only,
        )

    @classmethod
    def protocol_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["repository", "run_id"],
            "properties": {
                "repository": {"type": "string", "description": "owner/repo"},
                "run_id": {"type": "integer", "description": "GitHub run id"},
                "failed_only": {
                    "type": "boolean",
                    "default": False,
                    "description": "Re-run only the failed jobs of the latest attempt",
                },
            },
        }


class CancelRunInput:
    """Input of the ``cancel_run`` action."""

    __slots__ = ("repository", "run_id")

    def __init__(self, repository: str, run_id: int) -> None:
        self.repository = repository
        self.run_id = run_id

    @classmethod
    def from_protocol_data(cls, raw: Mapping[str, Any]) -> CancelRunInput:
        _reject_unknown(raw, {"repository", "run_id"})
        return cls(
            repository=_required_str(raw, "repository"),
            run_id=_required_int(raw, "run_id"),
        )

    @classmethod
    def protocol_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["repository", "run_id"],
            "properties": {
                "repository": {"type": "string", "description": "owner/repo"},
                "run_id": {"type": "integer", "description": "GitHub run id"},
            },
        }


class TriggerWorkflow(AsyncAction):
    """The ``trigger_workflow`` use case as a standalone Action."""

    def __init__(self, container: Any) -> None:
        self._reporter = TriggerReporter(container)

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: TriggerWorkflowInput = ctx.input
        return await self._reporter.trigger_workflow(
            repository=data.repository,
            workflow=data.workflow,
            ref=data.ref,
            inputs=data.inputs,
            if_absent=data.if_absent,
            commit_sha=data.commit_sha,
        )


class RerunRun(AsyncAction):
    """The ``rerun_run`` use case as a standalone Action."""

    def __init__(self, container: Any) -> None:
        self._reporter = TriggerReporter(container)

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: RerunRunInput = ctx.input
        return await self._reporter.rerun_run(
            repository=data.repository,
            run_id=data.run_id,
            failed_only=data.failed_only,
        )


class CancelRun(AsyncAction):
    """The ``cancel_run`` use case as a standalone Action."""

    def __init__(self, container: Any) -> None:
        self._reporter = TriggerReporter(container)

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: CancelRunInput = ctx.input
        return await self._reporter.cancel_run(
            repository=data.repository,
            run_id=data.run_id,
        )


class WebhookActionInput(PydanticInput):
    """Input of the explicit webhook registration tools."""

    repository: str = Field(description="Repository as owner/repo")


class WebhookRegister(AsyncAction):
    """Register or update this service's hook for one repository."""

    def __init__(self, container: Any) -> None:
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: WebhookActionInput = ctx.input
        results = await self._container.repository.reconcile_webhooks(data.repository)
        if not results:
            raise NotFound(f"repository {data.repository}")
        return results[0]


class WebhookUnregister(AsyncAction):
    """Remove the hooks this service owns for one repository."""

    def __init__(self, container: Any) -> None:
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: WebhookActionInput = ctx.input
        deleted = await self._container.webhook.delete_webhook(data.repository)
        return {"repository": data.repository, "deleted": deleted}


def webhook_tool_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the user's explicit webhook choices once.

    Registering or removing a hook changes what GitHub sends to this service; it
    is a decision for the person, so it is an action they invoke, never a side
    effect of a health check.
    """
    return (
        ActionSpec(
            id="webhook_register",
            action=WebhookRegister(container),
            track="async",
            summary="Register or update this service's GitHub hook for a repository.",
            input=WebhookActionInput,
            scopes=frozenset({CREDENTIAL_SCOPE}),
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp=McpBinding(
                tool="webhook_register",
                description=(
                    "Create or update this service's GitHub hook for a repository, "
                    "using its stored secret and GHAT_WEBHOOK_URL. Does not change "
                    "the subscription; a refusal (no Administration write) leaves "
                    "the secret for the operator."
                ),
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=True,
            ),
        ),
        ActionSpec(
            id="webhook_unregister",
            action=WebhookUnregister(container),
            track="async",
            summary="Remove this service's GitHub hooks for a repository.",
            input=WebhookActionInput,
            scopes=frozenset({CREDENTIAL_SCOPE}),
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp=McpBinding(
                tool="webhook_unregister",
                description=(
                    "Delete every hook of this service on a repository. The "
                    "repository stays tracked; GitHub simply stops pushing events "
                    "for it until someone registers a hook again."
                ),
                read_only_hint=False,
                destructive_hint=True,
                idempotent_hint=True,
                open_world_hint=True,
            ),
        ),
    )


def trigger_tool_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the three write tools once; they are the CI-spending surface."""
    return (
        ActionSpec(
            id="trigger_workflow",
            action=TriggerWorkflow(container),
            track="async",
            summary="Dispatch a workflow and register the run it creates.",
            input=TriggerWorkflowInput,
            scopes=frozenset({TOOL_SCOPES["trigger_workflow"]}),
            effect="external",
            idempotent=False,
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp=McpBinding(
                tool="trigger_workflow",
                description=TOOL_DESCRIPTIONS["trigger_workflow"],
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=True,
            ),
        ),
        ActionSpec(
            id="rerun_run",
            action=RerunRun(container),
            track="async",
            summary="Re-run a run, whole or only its failed jobs.",
            input=RerunRunInput,
            scopes=frozenset({TOOL_SCOPES["rerun_run"]}),
            effect="external",
            idempotent=False,
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp=McpBinding(
                tool="rerun_run",
                description=TOOL_DESCRIPTIONS["rerun_run"],
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=False,
                open_world_hint=True,
            ),
        ),
        ActionSpec(
            id="cancel_run",
            action=CancelRun(container),
            track="async",
            summary="Cancel a queued or in-progress run.",
            input=CancelRunInput,
            scopes=frozenset({TOOL_SCOPES["cancel_run"]}),
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp=McpBinding(
                tool="cancel_run",
                description=TOOL_DESCRIPTIONS["cancel_run"],
                read_only_hint=False,
                destructive_hint=False,
                idempotent_hint=True,
                open_world_hint=False,
            ),
        ),
    )


# --- query tools --------------------------------------------------------------

FindRunsInput = mapping_input(
    "FindRunsInput",
    (
        FieldSpec("repository", "string", required=True, description="owner/repo"),
        FieldSpec("commit_sha", "string", description="Only runs of this commit"),
        FieldSpec("pull_request", "integer", description="Only runs attributed to this PR"),
        FieldSpec("branch", "string"),
        FieldSpec("workflow", "string", description="Workflow path, file name or id"),
        FieldSpec("status", "string", description="Status or conclusion filter"),
        FieldSpec("latest", "boolean", default=False),
        FieldSpec("include_jobs", "string", default="none", description="none | failed"),
        FieldSpec("limit", "integer", default=10),
        FieldSpec("offset", "integer", default=0),
    ),
)

RecentRunsInput = mapping_input(
    "RecentRunsInput",
    (
        FieldSpec("repositories", "array", required=True, description="owner/repo names"),
        FieldSpec("branch", "string"),
        FieldSpec("workflow", "string"),
        FieldSpec("limit", "integer", default=3, description="Runs per repository (max 10)"),
    ),
)

GetRunInput = mapping_input(
    "GetRunInput",
    (
        FieldSpec("run_id", "integer", required=True),
        FieldSpec("repository", "string", description="Required only for an unseen run"),
        FieldSpec("attempt", "integer"),
        FieldSpec("include_jobs", "boolean", default=True),
    ),
)

GetJobInput = mapping_input(
    "GetJobInput",
    (
        FieldSpec("job_id", "integer", required=True),
        FieldSpec("repository", "string"),
        FieldSpec("refresh_logs", "boolean", default=False),
    ),
)

GetJobLogInput = mapping_input(
    "GetJobLogInput",
    (
        FieldSpec("job_id", "integer", required=True),
        FieldSpec("repository", "string"),
        FieldSpec("tail", "integer"),
        FieldSpec("from_line", "integer"),
        FieldSpec("to_line", "integer"),
        FieldSpec("grep", "string"),
        FieldSpec("context", "integer", default=2),
        FieldSpec("step", "integer"),
        FieldSpec("failed_steps_only", "boolean", default=False),
        FieldSpec("whole_job", "boolean", default=False),
        FieldSpec("ignore_case", "boolean", default=False),
    ),
)

SearchJobLogInput = mapping_input(
    "SearchJobLogInput",
    (
        FieldSpec("repository", "string", required=True),
        FieldSpec("job_id", "integer", required=True),
        FieldSpec("query", "string", required=True),
        FieldSpec("step", "integer"),
        FieldSpec("context", "integer", default=2),
        FieldSpec("max_matches", "integer", default=20),
        FieldSpec("ignore_case", "boolean", default=False),
        FieldSpec("prefer", "string", default="tail"),
    ),
)

GetRunFailedLogsInput = mapping_input(
    "GetRunFailedLogsInput",
    (
        FieldSpec("run_id", "integer", required=True),
        FieldSpec("repository", "string"),
        FieldSpec("tail", "integer", default=60),
    ),
)

WaitForRunInput = mapping_input(
    "WaitForRunInput",
    (
        FieldSpec("repository", "string", required=True),
        FieldSpec("run_id", "integer", required=True),
        FieldSpec("timeout_seconds", "number", default=45.0),
        FieldSpec("poll_interval_seconds", "number", default=5.0),
        FieldSpec("include_jobs", "boolean", default=False),
    ),
)

WaitForJobInput = mapping_input(
    "WaitForJobInput",
    (
        FieldSpec("run_id", "integer", required=True),
        FieldSpec("repository", "string", description="owner/repo; resolved from the run"),
        FieldSpec("job_id", "integer", description="Watch only this job"),
        FieldSpec("job_name_prefix", "string", description="Watch matrix legs by name prefix"),
        FieldSpec("failed_first", "boolean", default=True),
        FieldSpec("timeout_seconds", "number", default=45.0),
        FieldSpec("poll_interval_seconds", "number", default=5.0),
        FieldSpec("from_job_id", "integer", description="Only jobs with a greater id"),
    ),
)

#: Every query tool and its declared input, in the order the model sees them.
_QUERY_TOOLS: tuple[tuple[str, Any], ...] = (
    ("find_runs", FindRunsInput),
    ("recent_runs", RecentRunsInput),
    ("get_run", GetRunInput),
    ("get_job", GetJobInput),
    ("get_job_log", GetJobLogInput),
    ("search_job_log", SearchJobLogInput),
    ("get_run_failed_logs", GetRunFailedLogsInput),
    ("wait_for_run", WaitForRunInput),
    ("wait_for_job", WaitForJobInput),
)


def _query_action(method: str, container: Any) -> AsyncAction:
    """One Action instance per query tool: forward input fields to the reporter."""

    class _Forward(AsyncAction):
        def __init__(self, source: Any) -> None:
            self._reporter = QueryReporter(source)

        async def run(self, ctx: ActionContext) -> Any:
            data = ctx.input
            kwargs = {spec.name: getattr(data, spec.name) for spec in type(data)._fields}
            return await getattr(self._reporter, method)(**kwargs)

    _Forward.__name__ = "".join(part.title() for part in method.split("_")) + "Action"
    _Forward.__qualname__ = _Forward.__name__
    return _Forward(container)


def query_tool_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the nine read tools once."""
    return tuple(
        ActionSpec(
            id=name,
            action=_query_action(name, container),
            track="async",
            input=input_type,
            scopes=frozenset({TOOL_SCOPES[name]}),
            effect="read",
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp=McpBinding(tool=name, description=TOOL_DESCRIPTIONS[name], read_only_hint=True),
        )
        for name, input_type in _QUERY_TOOLS
    )


# --- workflows REST slice -----------------------------------------------------

ListWorkflowsInput = mapping_input(
    "ListWorkflowsInput",
    (FieldSpec("repository", "string", required=True, description="owner/repo"),),
)

GetWorkflowInput = mapping_input(
    "GetWorkflowInput",
    (
        FieldSpec("repository", "string", required=True),
        FieldSpec("workflow_id", "integer", required=True),
    ),
)

TriggerWorkflowRouteInput = mapping_input(
    "TriggerWorkflowRouteInput",
    (
        FieldSpec("workflow_id", "integer", required=True),
        FieldSpec("repository", "string", required=True),
        FieldSpec("ref", "string", required=True),
        FieldSpec("inputs", "object"),
        FieldSpec("if_absent", "boolean", default=False),
        FieldSpec("commit_sha", "string"),
    ),
)


class ListWorkflows(AsyncAction):
    """``GET /api/v1/workflows`` as an Action."""

    def __init__(self, workflow: Any) -> None:
        self._workflow = workflow

    async def run(self, ctx: ActionContext) -> list[dict[str, Any]]:
        data = ctx.input
        workflows = await self._workflow.list_workflows(repository=data.repository)
        return [workflow_response(wf).model_dump(mode="json") for wf in workflows]


class GetWorkflow(AsyncAction):
    """``GET /api/v1/workflows/{workflow_id}`` as an Action."""

    def __init__(self, workflow: Any) -> None:
        self._workflow = workflow

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            workflow = await self._workflow.get_workflow(
                repository=data.repository, workflow=str(data.workflow_id)
            )
        except Exception as exc:  # noqa: BLE001 - the adapter's 404, made semantic
            raise NotFound(
                f"workflow {data.workflow_id}",
                details={"workflow_id": data.workflow_id, "repository": data.repository},
            ) from exc
        return workflow_response(workflow).model_dump(mode="json")


class TriggerWorkflowRoute(AsyncAction):
    """``POST /api/v1/workflows/{workflow_id}/trigger`` as an Action."""

    def __init__(self, workflow: Any) -> None:
        self._workflow = workflow

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        result = await self._workflow.trigger_workflow(
            repository=data.repository,
            workflow=str(data.workflow_id),
            ref=data.ref,
            inputs=data.inputs,
            if_absent=data.if_absent,
            commit_sha=data.commit_sha,
        )
        return trigger_response(result).model_dump(mode="json")


def workflow_route_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the workflows REST group once."""
    return (
        ActionSpec(
            id="workflows.list",
            action=ListWorkflows(container.workflow),
            track="async",
            input=ListWorkflowsInput,
            scopes=frozenset({"ghat.repos:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/workflows", method="GET"),
        ),
        ActionSpec(
            id="workflows.get",
            action=GetWorkflow(container.workflow),
            track="async",
            input=GetWorkflowInput,
            scopes=frozenset({"ghat.repos:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/workflows/{workflow_id}", method="GET"),
        ),
        ActionSpec(
            id="workflows.trigger",
            action=TriggerWorkflowRoute(container.workflow),
            track="async",
            input=TriggerWorkflowRouteInput,
            scopes=frozenset({"ghat.runs:write"}),
            effect="external",
            idempotent=False,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(
                path="/api/v1/workflows/{workflow_id}/trigger",
                method="POST",
                status=202,
            ),
        ),
    )


# --- tokens REST slice --------------------------------------------------------

TokenNameInput = mapping_input(
    "TokenNameInput",
    (FieldSpec("name", "string", required=True, description="Token alias"),),
)

AddTokenInput = mapping_input(
    "AddTokenInput",
    (
        FieldSpec("name", "string", required=True),
        FieldSpec("token", "string", required=True, description="fine-grained PAT"),
        FieldSpec("repos", "array", description="Accepted by the route, not stored here"),
        FieldSpec("expires_at", "string"),
    ),
)

RotateTokenInput = mapping_input(
    "RotateTokenInput",
    (
        FieldSpec("name", "string", required=True),
        FieldSpec("token", "string", required=True),
        FieldSpec("expires_at", "string"),
    ),
)


def _token_error(name: str, exc: Exception) -> AgentplaneError:
    """Map a core token error onto the framework's semantic vocabulary."""
    from .core import exceptions as core_errors

    if isinstance(exc, core_errors.TokenNotFoundError):
        return NotFound(f"token {name}")
    if isinstance(exc, core_errors.TokenAlreadyExistsError):
        return DuplicateObject(f"token {name} already exists")
    if isinstance(exc, core_errors.TokenInUseError):
        return StateConflict(str(exc), details={"token_name": name})
    if isinstance(exc, core_errors.TokenInvalidError):
        return Unauthenticated(str(exc))
    if isinstance(exc, core_errors.RateLimitError):
        return RateLimited(str(exc))
    if isinstance(exc, core_errors.ValidationError):
        return ValidationError(str(exc))
    if isinstance(exc, core_errors.GithubAPIError):
        return ServiceUnavailable(str(exc))
    return AgentplaneError(f"token operation for {name!r} failed: {exc}")


def _expiry(value: str | None) -> Any:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValidationError("expires_at must be ISO-8601") from exc


class ListTokens(AsyncAction):
    """``GET /api/v1/tokens`` as an Action."""

    def __init__(self, token: Any) -> None:
        self._token = token

    async def run(self, ctx: ActionContext) -> list[dict[str, Any]]:
        items = await self._token.list_tokens()
        return [token_meta(item).model_dump(mode="json") for item in items]


class AddToken(AsyncAction):
    """``POST /api/v1/tokens`` as an Action."""

    def __init__(self, token: Any) -> None:
        self._token = token

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            record = await self._token.add_token(name=data.name, token=data.token)
        except Exception as exc:  # noqa: BLE001 - the adapter's mapping, made semantic
            raise _token_error(data.name, exc) from exc
        return token_meta(record).model_dump(mode="json")


class VerifyToken(AsyncAction):
    """``POST /api/v1/tokens/{name}/verify`` as an Action."""

    def __init__(self, token: Any) -> None:
        self._token = token

    async def run(self, ctx: ActionContext) -> Any:
        name = ctx.input.name
        try:
            return await self._token.verify_token(name=name)
        except Exception as exc:  # noqa: BLE001
            raise _token_error(name, exc) from exc


class RotateToken(AsyncAction):
    """``PATCH /api/v1/tokens/{name}`` as an Action."""

    def __init__(self, token: Any) -> None:
        self._token = token

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            record = await self._token.rotate_token(
                name=data.name, token=data.token, expires_at=_expiry(data.expires_at)
            )
        except AgentplaneError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _token_error(data.name, exc) from exc
        return token_meta(record).model_dump(mode="json")


class DeleteToken(AsyncAction):
    """``DELETE /api/v1/tokens/{name}`` as an Action."""

    def __init__(self, token: Any) -> None:
        self._token = token

    async def run(self, ctx: ActionContext) -> None:
        name = ctx.input.name
        try:
            await self._token.delete_token(name=name)
        except Exception as exc:  # noqa: BLE001
            raise _token_error(name, exc) from exc


def token_route_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the tokens REST group once (operator-only surface)."""
    admin = frozenset({"ghat.admin:admin"})
    return (
        ActionSpec(
            id="tokens.list",
            action=ListTokens(container.token),
            track="async",
            input=None,
            scopes=admin,
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/tokens", method="GET"),
        ),
        ActionSpec(
            id="tokens.add",
            action=AddToken(container.token),
            track="async",
            input=AddTokenInput,
            scopes=admin,
            effect="write",
            idempotent=False,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/tokens", method="POST", status=201),
        ),
        ActionSpec(
            id="tokens.verify",
            action=VerifyToken(container.token),
            track="async",
            input=TokenNameInput,
            scopes=admin,
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/tokens/{name}/verify", method="POST"),
        ),
        ActionSpec(
            id="tokens.rotate",
            action=RotateToken(container.token),
            track="async",
            input=RotateTokenInput,
            scopes=admin,
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/tokens/{name}", method="PATCH"),
        ),
        ActionSpec(
            id="tokens.delete",
            action=DeleteToken(container.token),
            track="async",
            input=TokenNameInput,
            scopes=admin,
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/tokens/{name}", method="DELETE", status=204),
        ),
    )


# --- user directory admin slice ----------------------------------------------

DeleteUserInput = mapping_input(
    "DeleteUserInput",
    (
        FieldSpec("issuer", "string", required=True),
        FieldSpec("subject", "string", required=True),
        FieldSpec("reason", "string"),
    ),
)


class DeleteUser(AsyncAction):
    """Erase one user's access and credentials, and refuse their identity after.

    The tombstone is written by the directory before anything is removed, so
    this action is idempotent: a retry after a partial failure finishes the
    erasure and reports what it found. Repository rows stay -- they are global.
    """

    def __init__(self, directory: Any) -> None:
        self._directory = directory

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        result = await self._directory.delete(data.issuer, data.subject, reason=data.reason)
        return {
            "tombstoned": result.tombstoned,
            "user_removed": result.user_removed,
            "registrations_removed": result.registrations_removed,
            "credentials_removed": result.credentials_removed,
        }


def user_route_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the user-erasure admin surface once.

    ``directory`` is optional on the container (a test or script may build one
    without it), so its absence mounts no user route rather than failing the
    whole REST surface.
    """
    directory = getattr(container, "directory", None)
    if directory is None:
        return ()
    return (
        ActionSpec(
            id="user.delete",
            action=DeleteUser(directory),
            track="async",
            summary="Erase a user's owned data and refuse their identity ever after.",
            input=DeleteUserInput,
            scopes=frozenset({"ghat.admin:admin"}),
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/users/delete", method="POST"),
        ),
    )


# --- jobs REST slice ----------------------------------------------------------

RunJobsInput = mapping_input(
    "RunJobsInput",
    (
        FieldSpec("run_id", "integer", required=True),
        FieldSpec("repository", "string", required=True),
    ),
)

JobDetailInput = mapping_input(
    "JobDetailInput",
    (
        FieldSpec("job_id", "integer", required=True),
        FieldSpec("repository", "string", required=True),
    ),
)

JobLogsInput = mapping_input(
    "JobLogsInput",
    (
        FieldSpec("job_id", "integer", required=True),
        FieldSpec("repository", "string", required=True),
        FieldSpec("tail", "integer"),
        FieldSpec("step", "integer"),
        FieldSpec("failed_steps_only", "boolean", default=False),
    ),
)


class GetRunJobs(AsyncAction):
    """``GET /api/v1/runs/{run_id}/jobs`` as an Action."""

    def __init__(self, query: Any) -> None:
        self._query = query

    async def run(self, ctx: ActionContext) -> list[dict[str, Any]]:
        data = ctx.input
        jobs = await self._query.get_run_jobs(
            repository=data.repository,
            run_id=data.run_id,
        )
        return [job_response(job).model_dump(mode="json") for job in jobs]


class GetJobDetail(AsyncAction):
    """``GET /api/v1/jobs/{job_id}`` as an Action."""

    def __init__(self, query: Any) -> None:
        self._query = query

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            job = await self._query.get_job_detail(
                repository=data.repository,
                job_id=data.job_id,
            )
        except Exception as exc:  # noqa: BLE001 - the adapter's 404, made semantic
            raise NotFound(
                f"job {data.job_id}",
                details={"job_id": data.job_id, "repository": data.repository},
            ) from exc
        return job_response(job).model_dump(mode="json")


class GetJobLogs(AsyncAction):
    """``GET /api/v1/jobs/{job_id}/logs`` as an Action."""

    def __init__(self, query: Any) -> None:
        self._query = query

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            logs = await self._query.get_job_logs(
                repository=data.repository,
                job_id=data.job_id,
                tail=data.tail,
                step=data.step,
                failed_steps_only=data.failed_steps_only,
            )
        except Exception as exc:  # noqa: BLE001
            raise NotFound(
                f"job {data.job_id}",
                details={"job_id": data.job_id, "repository": data.repository},
            ) from exc
        return logs_response(logs).model_dump(mode="json")


def job_route_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the jobs REST group once."""
    return (
        ActionSpec(
            id="jobs.run",
            action=GetRunJobs(container.query),
            track="async",
            input=RunJobsInput,
            scopes=frozenset({"ghat.jobs:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/runs/{run_id}/jobs", method="GET"),
        ),
        ActionSpec(
            id="jobs.detail",
            action=GetJobDetail(container.query),
            track="async",
            input=JobDetailInput,
            scopes=frozenset({"ghat.jobs:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/jobs/{job_id}", method="GET"),
        ),
        ActionSpec(
            id="jobs.logs",
            action=GetJobLogs(container.query),
            track="async",
            input=JobLogsInput,
            scopes=frozenset({"ghat.logs:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/jobs/{job_id}/logs", method="GET"),
        ),
    )


# --- repositories REST slice --------------------------------------------------

SubscribeRepositoryInput = mapping_input(
    "SubscribeRepositoryInput",
    (
        FieldSpec("full_name", "string", required=True, description="owner/repo"),
        FieldSpec("token_name", "string", required=True, description="Credential alias"),
    ),
)

RepositoryIdInput = mapping_input(
    "RepositoryIdInput",
    (FieldSpec("repo_id", "integer", required=True),),
)


class ListRepositories(AsyncAction):
    """``GET /api/v1/repositories`` as an Action."""

    def __init__(self, repository: Any) -> None:
        self._repository = repository

    async def run(self, ctx: ActionContext) -> list[dict[str, Any]]:
        repos = await self._repository.list_repositories()
        return [repository_response(repo).model_dump(mode="json") for repo in repos]


class SubscribeRepository(AsyncAction):
    """``POST /api/v1/repositories`` as an Action."""

    def __init__(self, repository: Any, tokens: Any) -> None:
        self._repository = repository
        self._tokens = tokens

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            token_id = await resolve_credential_ref(data.token_name, self._tokens)
        except Exception as exc:  # noqa: BLE001 - the adapter's 404, made semantic
            raise NotFound(
                f"token {data.token_name}", details={"token_name": data.token_name}
            ) from exc
        try:
            repo = await self._repository.subscribe_repository(
                full_name=data.full_name,
                token_id=token_id,
                create_webhook=True,
            )
        except Exception as exc:  # noqa: BLE001 - the adapter's 409, made semantic
            raise DuplicateObject(
                f"repository {data.full_name}", details={"full_name": data.full_name}
            ) from exc
        return repository_response(repo).model_dump(mode="json")


class UnsubscribeRepository(AsyncAction):
    """``DELETE /api/v1/repositories/{repo_id}`` as an Action."""

    def __init__(self, repository: Any) -> None:
        self._repository = repository

    async def run(self, ctx: ActionContext) -> None:
        repo_id = ctx.input.repo_id
        try:
            await self._repository.unsubscribe_repository(repo_id=repo_id)
        except Exception as exc:  # noqa: BLE001
            raise NotFound(f"repository {repo_id}", details={"repo_id": repo_id}) from exc


def repository_route_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the repositories REST group once."""
    return (
        ActionSpec(
            id="repositories.list",
            action=ListRepositories(container.repository),
            track="async",
            scopes=frozenset({"ghat.repos:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/repositories", method="GET"),
        ),
        ActionSpec(
            id="repositories.subscribe",
            action=SubscribeRepository(container.repository, container.token),
            track="async",
            input=SubscribeRepositoryInput,
            scopes=frozenset({"ghat.admin:admin"}),
            effect="write",
            idempotent=False,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/repositories", method="POST", status=201),
        ),
        ActionSpec(
            id="repositories.unsubscribe",
            action=UnsubscribeRepository(container.repository),
            track="async",
            input=RepositoryIdInput,
            scopes=frozenset({"ghat.admin:admin"}),
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/repositories/{repo_id}", method="DELETE", status=204),
        ),
    )


# --- runs REST slice ----------------------------------------------------------

ListRunsInput = mapping_input(
    "ListRunsInput",
    (
        FieldSpec("repository", "string", required=True),
        FieldSpec("workflow", "string"),
        FieldSpec("branch", "string"),
        FieldSpec("status", "string"),
        FieldSpec("per_page", "integer", default=30),
        FieldSpec("page", "integer", default=1),
    ),
)

RunStatusInput = mapping_input(
    "RunStatusInput",
    (
        FieldSpec("run_id", "integer", required=True),
        FieldSpec("repository", "string", required=True),
        FieldSpec("attempt", "integer"),
    ),
)

RunFailedLogsInput = mapping_input(
    "RunFailedLogsInput",
    (
        FieldSpec("run_id", "integer", required=True),
        FieldSpec("repository", "string", required=True),
    ),
)

RerunRunRouteInput = mapping_input(
    "RerunRunRouteInput",
    (
        FieldSpec("run_id", "integer", required=True),
        FieldSpec("repository", "string", required=True),
        FieldSpec("failed_only", "boolean", default=False),
    ),
)

RefreshRunInput = mapping_input(
    "RefreshRunInput",
    (
        FieldSpec("run_id", "integer", required=True),
        FieldSpec("repository", "string", required=True),
    ),
)

PullRequestRunsInput = mapping_input(
    "PullRequestRunsInput",
    (
        FieldSpec("repository", "string", required=True),
        FieldSpec("number", "integer", required=True),
    ),
)


def _core_error(exc: Exception) -> AgentplaneError:
    """Reuse the tracker's own core-exception classification."""
    from .adapters.common.errors import from_core_exception

    mapped = from_core_exception(exc)
    status = int(getattr(mapped, "status_code", 500))
    message = str(mapped)
    if status == 404:
        return NotFound(message)
    if status == 403:
        return PermissionDenied(message)
    if status == 401:
        return Unauthenticated(message)
    if status == 409:
        return StateConflict(message)
    if status == 429:
        return RateLimited(message)
    if status >= 500:
        return ServiceUnavailable(message)
    return ValidationError(message)


class ListRuns(AsyncAction):
    """``GET /api/v1/runs`` as an Action."""

    def __init__(self, query: Any) -> None:
        self._query = query

    async def run(self, ctx: ActionContext) -> list[dict[str, Any]]:
        data = ctx.input
        try:
            runs = await self._query.list_runs(
                repository=data.repository,
                workflow=data.workflow,
                branch=data.branch,
                status=data.status,
                per_page=data.per_page,
                page=data.page,
            )
        except Exception as exc:  # noqa: BLE001 - the adapter's mapping, made semantic
            raise _core_error(exc) from exc
        return [run_response(run).model_dump(mode="json") for run in runs]


class GetRunStatus(AsyncAction):
    """``GET /api/v1/runs/{run_id}`` as an Action."""

    def __init__(self, query: Any) -> None:
        self._query = query

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            run = await self._query.get_run_status(
                repository=data.repository,
                run_id=data.run_id,
                attempt=data.attempt,
            )
        except Exception as exc:  # noqa: BLE001
            raise _core_error(exc) from exc
        return run_response(run).model_dump(mode="json")


class GetRunFailedLogs(AsyncAction):
    """``GET /api/v1/runs/{run_id}/failed-logs`` as an Action."""

    def __init__(self, query: Any) -> None:
        self._query = query

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            view = await self._query.get_run_failed_logs(
                repository=data.repository, run_id=data.run_id
            )
        except Exception as exc:  # noqa: BLE001
            raise _core_error(exc) from exc
        return run_failures_response(view).model_dump(mode="json")


class RerunRunRoute(AsyncAction):
    """``POST /api/v1/runs/{run_id}/rerun`` as an Action."""

    def __init__(self, trigger: Any) -> None:
        self._trigger = trigger

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            result = await self._trigger.rerun_workflow(
                repository=data.repository,
                run_id=data.run_id,
                failed_only=data.failed_only,
            )
        except Exception as exc:  # noqa: BLE001
            raise _core_error(exc) from exc
        return rerun_response(result, data.repository).model_dump(mode="json")


class RefreshRun(AsyncAction):
    """``POST /api/v1/runs/{run_id}/refresh`` as an Action."""

    def __init__(self, query: Any) -> None:
        self._query = query

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        try:
            result = await self._query.refresh_run(
                repository=data.repository,
                run_id=data.run_id,
            )
        except Exception as exc:  # noqa: BLE001 - the adapter's 404, made semantic
            raise NotFound(f"run {data.run_id}", details={"run_id": data.run_id}) from exc
        return refresh_response(result).model_dump(mode="json")


class PullRequestRuns(AsyncAction):
    """``GET /api/v1/pull-request-runs`` as an Action."""

    def __init__(self, repository: Any) -> None:
        self._repository = repository

    async def run(self, ctx: ActionContext) -> list[dict[str, Any]]:
        data = ctx.input
        try:
            runs = await self._repository.pull_request_runs(
                repository=data.repository, number=data.number
            )
        except Exception as exc:  # noqa: BLE001
            raise _core_error(exc) from exc
        return [run_response(run).model_dump(mode="json") for run in runs]


def run_route_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the run REST group once (``latest-run`` has its own spec)."""
    return (
        ActionSpec(
            id="runs.list",
            action=ListRuns(container.query),
            track="async",
            input=ListRunsInput,
            scopes=frozenset({"ghat.runs:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/runs", method="GET"),
        ),
        ActionSpec(
            id="runs.get",
            action=GetRunStatus(container.query),
            track="async",
            input=RunStatusInput,
            scopes=frozenset({"ghat.runs:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/runs/{run_id}", method="GET"),
        ),
        ActionSpec(
            id="runs.failed_logs",
            action=GetRunFailedLogs(container.query),
            track="async",
            input=RunFailedLogsInput,
            scopes=frozenset({"ghat.logs:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/runs/{run_id}/failed-logs", method="GET"),
        ),
        ActionSpec(
            id="runs.rerun",
            action=RerunRunRoute(container.trigger),
            track="async",
            input=RerunRunRouteInput,
            scopes=frozenset({"ghat.runs:write"}),
            effect="external",
            idempotent=False,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/runs/{run_id}/rerun", method="POST", status=202),
        ),
        ActionSpec(
            id="runs.refresh",
            action=RefreshRun(container.query),
            track="async",
            input=RefreshRunInput,
            scopes=frozenset({"ghat.runs:read"}),
            effect="external",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/runs/{run_id}/refresh", method="POST"),
        ),
        ActionSpec(
            id="runs.pull_request",
            action=PullRequestRuns(container.repository),
            track="async",
            input=PullRequestRunsInput,
            scopes=frozenset({"ghat.runs:read"}),
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/pull-request-runs", method="GET"),
        ),
    )


# --- capture queue REST slice -------------------------------------------------


CaptureJobIdInput = mapping_input(
    "CaptureJobIdInput",
    (FieldSpec("job_id", "integer", required=True),),
)


class _CaptureAction(AsyncAction):
    """Shared resolution of the optional queue on the container."""

    def __init__(self, container: Any) -> None:
        self._container = container

    def queue(self) -> Any:
        queue = getattr(self._container, "capture_queue", None)
        if queue is None:
            raise ServiceUnavailable("the capture queue is not configured")
        return queue


class ListCaptureQueue(_CaptureAction):
    """``GET /api/v1/capture/queue`` as an Action."""

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data = ctx.input
        page = await self.queue().page(state=data.state, limit=data.limit, offset=data.offset)
        return page.model_dump(mode="json")


class RequeueCapture(_CaptureAction):
    """``POST /api/v1/capture/queue/{job_id}/requeue`` as an Action."""

    async def run(self, ctx: ActionContext) -> None:
        if not await self.queue().requeue(ctx.input.job_id):
            raise NotFound(f"capture job {ctx.input.job_id}")


class DropCapture(_CaptureAction):
    """``POST /api/v1/capture/queue/{job_id}/drop`` as an Action."""

    async def run(self, ctx: ActionContext) -> None:
        if not await self.queue().drop(ctx.input.job_id):
            raise NotFound(f"capture job {ctx.input.job_id}")


def capture_route_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the capture-queue REST group once (operator surface)."""
    admin = frozenset({"ghat.admin:admin"})
    return (
        ActionSpec(
            id="capture.list",
            action=ListCaptureQueue(container),
            track="async",
            input=CaptureStatusInput,
            scopes=admin,
            effect="read",
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/capture/queue", method="GET"),
        ),
        ActionSpec(
            id="capture.requeue",
            action=RequeueCapture(container),
            track="async",
            input=CaptureJobIdInput,
            scopes=admin,
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(
                path="/api/v1/capture/queue/{job_id}/requeue", method="POST", status=204
            ),
        ),
        ActionSpec(
            id="capture.drop",
            action=DropCapture(container),
            track="async",
            input=CaptureJobIdInput,
            scopes=admin,
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"rest"}),
            rest=RestBinding(path="/api/v1/capture/queue/{job_id}/drop", method="POST", status=204),
        ),
    )


# --- MCP resources ------------------------------------------------------------


RunStatusResourceInput = mapping_input(
    "RunStatusResourceInput",
    (FieldSpec("run_id", "string", required=True, description="GitHub run id"),),
)

RepositoryRunsResourceInput = mapping_input(
    "RepositoryRunsResourceInput",
    (FieldSpec("repo_full_name", "string", required=True, description="owner/repo"),),
)


class ReadRunStatusResource(AsyncAction):
    """``tracker://runs/{run_id}/status``: the stored status of one run."""

    def __init__(self, container: Any) -> None:
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        raw = ctx.input.run_id
        try:
            run = await self._container.query.get_run_status_by_id(int(raw))
        except Exception as exc:  # noqa: BLE001 - resources report, never raise
            return {"run_id": raw, "error": f"{exc.__class__.__name__}: {exc}"}
        return {
            "run_id": run.run_id,
            "status": run.status,
            "conclusion": run.conclusion,
            "branch": run.branch,
            "commit_sha": run.commit_sha,
            "completed_at": run.completed_at.isoformat() if run.completed_at else None,
            "hint": (
                "Read from GitHub. Call get_run for the job roster, then get_job "
                "for the steps of the job that failed."
            ),
        }


class ReadRepositoryRunsResource(AsyncAction):
    """``tracker://repositories/{repo_full_name}/runs``: recent stored runs."""

    def __init__(self, container: Any) -> None:
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        repository = ctx.input.repo_full_name
        try:
            runs = await self._container.query.list_runs(repository, per_page=10)
        except Exception as exc:  # noqa: BLE001 - resources report, never raise
            return {"repository": repository, "error": f"{exc.__class__.__name__}: {exc}"}
        return {
            "repository": repository,
            "runs": [
                {
                    "run_id": run.run_id,
                    "run_number": run.run_number,
                    "status": run.status,
                    "conclusion": run.conclusion,
                    "branch": run.branch,
                    "created_at": run.created_at.isoformat() if run.created_at else None,
                }
                for run in runs
            ],
        }


def mcp_resource_specs(container: Any) -> tuple[ActionSpec, ...]:
    """Declare the MCP resources once (read-only, local-only reads)."""
    return (
        ActionSpec(
            id="resources.run_status",
            action=ReadRunStatusResource(container),
            track="async",
            input=RunStatusResourceInput,
            scopes=frozenset({"ghat.runs:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp_resource=McpResourceBinding(
                uri="tracker://runs/{run_id}/status",
                name="run-status",
                description="A run's stored status, read locally.",
            ),
        ),
        ActionSpec(
            id="resources.repository_runs",
            action=ReadRepositoryRunsResource(container),
            track="async",
            input=RepositoryRunsResourceInput,
            scopes=frozenset({"ghat.runs:read"}),
            effect="read",
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp_resource=McpResourceBinding(
                uri="tracker://repositories/{repo_full_name}/runs",
                name="repository-runs",
                description="The most recent stored runs of a repository.",
            ),
        ),
    )


def build_application(
    container: Any,
    *,
    anonymous_principal: Any = None,
    delegated_store: AsyncDelegatedLinkStore | None = None,
    task_store: Any | None = None,
) -> AsyncApplication:
    """Assemble the parallel agentplane application for this slice.

    ``anonymous_principal`` is the development-only identity of deployments
    with no credential at all; production leaves it ``None``.

    ``delegated_store`` adds the delegated-link tools (request / wait). It is
    optional because the store is shared with the web page that redeems the
    links: a caller that serves only MCP has no reason to create one, and a
    caller that serves both passes the same object to both shells.
    """
    actions = [
        AsyncMountedAction(spec=ci_status_spec(container), surface="mcp"),
        AsyncMountedAction(spec=capture_status_spec(container), surface="mcp"),
        AsyncMountedAction(spec=list_repos_spec(container), surface="mcp"),
        *(AsyncMountedAction(spec=spec, surface="mcp") for spec in query_tool_specs(container)),
        *(AsyncMountedAction(spec=spec, surface="mcp") for spec in trigger_tool_specs(container)),
        *(AsyncMountedAction(spec=spec, surface="mcp") for spec in webhook_tool_specs(container)),
        *(AsyncMountedAction(spec=spec, surface="mcp") for spec in mcp_resource_specs(container)),
    ]
    if delegated_store is not None:
        actions.extend(
            AsyncMountedAction(spec=spec, surface="mcp")
            for spec in delegated_link_specs(delegated_store)
        )
    if task_store is not None:
        from .user_task_tools import task_tool_specs

        actions.extend(
            AsyncMountedAction(spec=spec, surface="mcp")
            for spec in task_tool_specs(task_store, container)
        )
    return AsyncApplication(
        title="GitHub Actions Tracker",
        settings=None,
        container=AsyncContainer(),
        actions=tuple(actions),
        surfaces={
            "mcp": arest_surface(
                access=AccessConfig(credential="bearer", anonymous_principal=anonymous_principal),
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
    delegated_store: AsyncDelegatedLinkStore | None = None,
) -> Any:
    """Mount the slice on a real ``MCPServer``.

    ``credential_source`` is any object with the SDK's
    ``verify_token(token) -> AccessToken | None`` shape -- the standalone
    identity facade (:class:`~...authorization.local.LocalIdentity`) is one, so
    this adapter adds no second comparison and no second vocabulary.
    """
    from mcp.server.mcpserver import MCPServer

    kwargs: dict[str, Any] = {"name": "GitHub Actions Tracker"}
    if instructions:
        kwargs["instructions"] = instructions
    if auth is not None:
        kwargs["auth"] = auth
    if credential_source is not None:
        kwargs["token_verifier"] = credential_source
    server = MCPServer(**kwargs)
    build_application(container, delegated_store=delegated_store).mount_mcp(server)
    return server


# --- REST slice ---------------------------------------------------------------


class LatestRunInput:
    """Input of ``GET /api/v1/latest-run``."""

    __slots__ = ("branch", "repository", "workflow")

    def __init__(
        self,
        repository: str,
        branch: str | None = None,
        workflow: str | None = None,
    ) -> None:
        self.repository = repository
        self.branch = branch
        self.workflow = workflow

    @classmethod
    def from_protocol_data(cls, raw: Mapping[str, Any]) -> LatestRunInput:
        unknown = set(raw) - {"repository", "branch", "workflow"}
        if unknown:
            raise ValidationError(
                f"unknown fields: {sorted(unknown)}",
                details={"fields": sorted(unknown)},
            )
        repository = raw.get("repository")
        if not repository:
            raise ValidationError("repository is required", details={"field": "repository"})
        return cls(
            repository=str(repository),
            branch=raw.get("branch"),
            workflow=raw.get("workflow"),
        )

    @classmethod
    def protocol_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["repository"],
            "properties": {
                "repository": {"type": "string", "description": "owner/repo"},
                "branch": {"type": "string", "description": "Narrow to one branch."},
                "workflow": {"type": "string", "description": "Narrow to one workflow."},
            },
        }


class GetLatestRun(AsyncAction):
    """The ``latest-run`` use case; it calls the existing QueryController."""

    def __init__(self, query: Any) -> None:
        self._query = query

    async def run(self, ctx: ActionContext) -> Any:
        data: LatestRunInput = ctx.input
        run = await self._query.get_latest_run(
            repository=data.repository,
            branch=data.branch,
            workflow=data.workflow,
        )
        if run is None:
            return None
        # The same projection the legacy route returns, already JSON-shaped:
        # V is plain data and the shell must not guess pydantic serialization.
        return run_response(run).model_dump(mode="json")


def latest_run_spec(container: Any) -> ActionSpec:
    """Declare the latest-run REST action once."""
    return ActionSpec(
        id="runs.latest",
        action=GetLatestRun(container.query),
        track="async",
        summary="The newest run of a repository (optionally per branch/workflow).",
        input=LatestRunInput,
        scopes=frozenset({"ghat.runs:read"}),
        effect="read",
        credential="required",
        surfaces=frozenset({"rest"}),
        rest=RestBinding(path="/api/v1/latest-run", method="GET"),
    )


class LocalTokenResolver:
    """Adapt the standalone identity to agentplane's PrincipalResolver.

    The credential is the opaque local token. The identity facade answers the
    principal (subject, scopes, expiry) after re-reading its row and the account;
    this adapter only renames the two vocabularies, so the migration slice and
    the real REST listener admit exactly the same tokens.
    """

    def __init__(self, local: Any) -> None:
        self._local = local

    async def resolve(self, credential: str | None) -> Principal | None:
        if not credential or self._local is None:
            return None
        principal = await self._local.verify(credential)
        if principal is None:
            return None
        return Principal(
            subject=principal.central_user_id,
            scopes=principal.scopes,
            client_id=principal.client_id,
            issuer=principal.issuer,
            resource=principal.resource,
            expires_at=principal.expires_at,
            token_id=principal.token_id,
        )


def build_rest_application(
    container: Any,
    *,
    scopes: Any,
    local_identity: Any = None,
) -> AsyncApplication:
    """Assemble the REST slice over the standalone identity.

    ``local_identity`` overrides the container's facade for a test that does not
    carry a database; the production listener has one and passes nothing.
    """
    local = local_identity if local_identity is not None else container.local_identity
    return AsyncApplication(
        title="GitHub Actions Tracker",
        settings=None,
        container=AsyncContainer(),
        actions=(
            AsyncMountedAction(spec=latest_run_spec(container), surface="rest"),
            *(
                AsyncMountedAction(spec=spec, surface="rest")
                for spec in workflow_route_specs(container)
            ),
            *(
                AsyncMountedAction(spec=spec, surface="rest")
                for spec in token_route_specs(container)
            ),
            *(
                AsyncMountedAction(spec=spec, surface="rest")
                for spec in user_route_specs(container)
            ),
            *(AsyncMountedAction(spec=spec, surface="rest") for spec in job_route_specs(container)),
            *(
                AsyncMountedAction(spec=spec, surface="rest")
                for spec in repository_route_specs(container)
            ),
            *(AsyncMountedAction(spec=spec, surface="rest") for spec in run_route_specs(container)),
            *(
                AsyncMountedAction(spec=spec, surface="rest")
                for spec in capture_route_specs(container)
            ),
        ),
        surfaces={
            "rest": arest_surface(
                access=AccessConfig(
                    credential="bearer",
                    resolver=LocalTokenResolver(local),
                ),
                logging=LoggingConfig(),
                tracing=TracingConfig(),
            )
        },
    )


# --- webhook slice ------------------------------------------------------------


def repository_full_name(payload: bytes) -> str:
    """The ``owner/repo`` a delivery names, or ``""`` when unreadable.

    Read only to choose which secret verifies the body; nothing else from this
    parse is trusted.
    """
    try:
        parsed = json.loads(payload)
    except (ValueError, TypeError):
        return ""
    if not isinstance(parsed, dict):
        return ""
    repository = parsed.get("repository")
    if not isinstance(repository, dict):
        return ""
    name = repository.get("full_name")
    return name.strip() if isinstance(name, str) else ""


def signature_matches(payload: bytes, signature: str, secret: str) -> bool:
    """GitHub's HMAC, compared without leaking the expected value."""
    if not signature.startswith("sha256="):
        return False
    expected = hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, signature[7:])


class TrackerWebhookVerifier:
    """Adapt the tracker's snapshot verification to agentplane's HMAC seam.

    The framework does not know GitHub's signing scheme: it hands the raw body,
    the signature header and the headers to this object. The repository is read
    from the body only to choose the secret, exactly as the legacy route does,
    and the authorization service makes the decision.

    When the authorization cache is disabled (the documented rollback switch)
    the snapshot cannot answer, so this falls back to the legacy per-request
    lookup -- including the ledger rows the old route wrote for a missing
    secret or a bad signature. Without a webhook service the fallback refuses
    instead of accepting.
    """

    def __init__(
        self,
        authorization: Any,
        *,
        webhook: Any = None,
        database: Any = None,
    ) -> None:
        self._authorization = authorization
        self._webhook = webhook
        self._database = database

    async def verify(
        self,
        *,
        payload: bytes,
        signature: str,
        headers: Mapping[str, str],
    ) -> Principal | None:
        repository = repository_full_name(payload)
        if self._authorization is None:
            return None
        if getattr(self._authorization, "cache_enabled", True) is False:
            return await self._verify_by_lookup(repository, payload, signature, headers)
        verdict = await self._authorization.verify_webhook(repository, payload, signature)
        if verdict.decision is WebhookDecision.UNAVAILABLE:
            # The process cannot read its snapshot: it cannot tell a real
            # delivery from a forged one. Blame the service, not the caller.
            raise ServiceUnavailable("webhook verification is unavailable")
        if not verdict.ok:
            return None
        return Principal(
            f"webhook:{verdict.repository}",
            frozenset({WEBHOOK_SCOPE}),
        )

    async def _verify_by_lookup(
        self,
        repository: str,
        payload: bytes,
        signature: str,
        headers: Mapping[str, str],
    ) -> Principal | None:
        """The pre-cache path, kept working as the rollback switch."""
        if self._webhook is None:
            return None
        if self._database is not None:
            async with self._database.connection():
                resolved = await self._webhook.resolve_secret(repository)
        else:
            resolved = await self._webhook.resolve_secret(repository)

        event_type = headers.get("x-github-event", "") or "unknown"
        delivery_id = headers.get("x-github-delivery", "")
        if resolved is None:
            await self._webhook.record_missing_secret(event_type, delivery_id, repository)
            return None
        secret, name = resolved
        if not signature_matches(payload, signature, secret):
            await self._webhook.record_signature_failure(event_type, delivery_id)
            return None
        return Principal(f"webhook:{name}", frozenset({WEBHOOK_SCOPE}))


class ProcessWebhook(AsyncAction):
    """Hand one verified delivery to the existing webhook controller."""

    def __init__(self, webhook: Any) -> None:
        self._webhook = webhook

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        http = ctx.transport.get("http", {})
        headers = http.get("headers", {})
        event_type = headers.get("x-github-event", "")
        repository = (
            ctx.identity.subject.removeprefix("webhook:") if ctx.identity is not None else ""
        )
        payload = ctx.input if isinstance(ctx.input, bytes) else http.get("raw_body", b"")
        result = await self._webhook.process_webhook(
            event_type=event_type,
            payload=payload,
            delivery_id=headers.get("x-github-delivery", ""),
            repository_full_name=repository,
        )
        return {"status": "processed", "event": event_type, **result}


def webhook_deliver_spec(
    container: Any,
    *,
    max_body_bytes: int | None = None,
    read_timeout: float | None = None,
) -> ActionSpec:
    """Declare the GitHub webhook receiver once."""
    return ActionSpec(
        id="webhook.deliver",
        action=ProcessWebhook(container.webhook),
        track="async",
        summary="Receive a GitHub webhook delivery.",
        scopes=frozenset({WEBHOOK_SCOPE}),
        effect="write",
        idempotent=False,
        credential="required",
        surfaces=frozenset({"rest"}),
        rest=RestBinding(
            path="/webhooks/github",
            method="POST",
            raw_body=True,
            body_limit_bytes=max_body_bytes,
            body_timeout_seconds=read_timeout,
        ),
    )


def build_webhook_application(
    container: Any,
    *,
    authorization: Any = None,
    webhook: Any = None,
    database: Any = None,
    max_body_bytes: int | None = None,
    read_timeout: float | None = None,
) -> AsyncApplication:
    """Assemble the webhook receiver with the tracker's snapshot verification."""
    auth = authorization if authorization is not None else container.authorization
    hook = webhook if webhook is not None else getattr(container, "webhook", None)
    store = database if database is not None else getattr(container, "database", None)
    settings = getattr(container, "settings", None)
    auth_settings = getattr(settings, "auth", None)
    limit = (
        max_body_bytes
        if max_body_bytes is not None
        else getattr(auth_settings, "webhook_max_body_bytes", None)
    )
    timeout = (
        read_timeout
        if read_timeout is not None
        else getattr(auth_settings, "webhook_read_timeout_seconds", None)
    )
    return AsyncApplication(
        title="GitHub Actions Tracker",
        settings=settings,
        container=AsyncContainer(),
        actions=(
            AsyncMountedAction(
                spec=webhook_deliver_spec(container, max_body_bytes=limit, read_timeout=timeout),
                surface="webhook",
            ),
        ),
        surfaces={
            "webhook": arest_surface(
                access=AccessConfig(
                    credential="hmac",
                    hmac_verifier=TrackerWebhookVerifier(auth, webhook=hook, database=store),
                ),
                logging=LoggingConfig(),
                tracing=TracingConfig(),
                name="webhook",
            )
        },
    )


# --- CLI slice ----------------------------------------------------------------


class StatusInput:
    """Input of the ``status`` CLI command."""

    __slots__ = ("repo", "run_id")

    def __init__(self, repo: str, run_id: int) -> None:
        self.repo = repo
        self.run_id = run_id

    @classmethod
    def from_protocol_data(cls, raw: Mapping[str, Any]) -> StatusInput:
        unknown = set(raw) - {"repo", "run_id"}
        if unknown:
            raise ValidationError(
                f"unknown fields: {sorted(unknown)}",
                details={"fields": sorted(unknown)},
            )
        repo = raw.get("repo")
        if not repo:
            raise ValidationError("repo is required", details={"field": "repo"})
        raw_run_id = raw.get("run_id")
        if raw_run_id is None:
            raise ValidationError("run_id is required", details={"field": "run_id"})
        try:
            run_id = int(raw_run_id)
        except (TypeError, ValueError) as exc:
            raise ValidationError("run_id must be an integer") from exc
        return cls(str(repo), run_id)

    @classmethod
    def protocol_schema(cls) -> dict[str, Any]:
        return {
            "type": "object",
            "required": ["repo", "run_id"],
            "properties": {
                "repo": {"type": "string", "description": "owner/repo"},
                "run_id": {"type": "integer", "description": "GitHub run id"},
            },
        }


class ShowRunStatus(AsyncAction):
    """The ``status`` use case; it calls the existing QueryController."""

    def __init__(self, query: Any) -> None:
        self._query = query

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: StatusInput = ctx.input
        status = await self._query.get_run_status(
            repository=data.repo,
            run_id=data.run_id,
        )
        return status_payload(status)


def status_spec(container: Any) -> ActionSpec:
    """Declare the ``status`` command once, with its human renderer."""
    return ActionSpec(
        id="runs.status",
        action=ShowRunStatus(container.query),
        track="async",
        summary="Get run status",
        input=StatusInput,
        effect="read",
        credential="none",
        surfaces=frozenset({"cli"}),
        cli=CliBinding(
            command=("status",),
            help="Get run status",
            render=lambda payload: format_run_status(payload, "text"),
        ),
    )


def build_cli_application(container: Any) -> AsyncApplication:
    """Assemble the CLI slice (local operator commands need no credential)."""
    return AsyncApplication(
        title="GitHub Actions Tracker",
        settings=None,
        container=AsyncContainer(),
        actions=(AsyncMountedAction(spec=status_spec(container), surface="command"),),
        surfaces={
            "command": acommand_surface(
                logging=LoggingConfig(),
            )
        },
    )


# --- delegated action links ---------------------------------------------------
#
# A delegated link is a one-time, purpose-bound browser confirmation: the MCP
# tool issues it, the model only ever sees uuid/url/expires_at, and whatever the
# browser types (a new PAT, a repository to register) reaches the target action
# through the page, never through the link record. Three purposes are registered:
# adding a first PAT, rotating a stored PAT, and managing repository access.

#: Purpose name registered in the delegated store.
UPDATE_PAT_PURPOSE = "update_pat"

#: Action a redeemed link forwards into.
UPDATE_PAT_TARGET = "pat.update"

#: Purpose for adding a PAT the caller does not have yet.
ADD_PAT_PURPOSE = "add_pat"

#: Action a redeemed add-PAT link forwards into.
ADD_PAT_TARGET = "pat.add"

#: Purpose for registering/unregistering a user's repository access.
MANAGE_REPOS_PURPOSE = "manage_repos"

#: Action a redeemed repository-management link forwards into.
MANAGE_REPOS_TARGET = "repo.manage"

#: Where the confirmation page lives (and the store's URL endpoint).
DELEGATED_PREFIX = "/auth/delegated"


def _reason(
    code: str,
    labels: dict[str, str],
    risk: str = "info",
) -> ReasonCode:
    """One reason the deployment owns; the model can only name its code.

    ``labels`` must cover the six interface languages; a missing one would
    silently fall back to English on that page.
    """
    missing = {"en", "zh_CN", "ar", "fr", "ru", "es"} - set(labels)
    if missing:
        raise ValueError(f"reason {code!r} is missing labels: {sorted(missing)}")
    return ReasonCode(code=code, labels=dict(labels), risk=risk)


#: Why a stored PAT needs replacing. Version 1; rotating the catalogue means a
#: new version, and old links keep the labels they were issued with.
UPDATE_PAT_REASONS = ReasonPolicy(
    codes={
        "pat_expired": _reason(
            "pat_expired",
            {
                "en": "The stored token expired",
                "zh_CN": "存储的令牌已过期",
                "ar": "انتهت صلاحية الرمز المخزَّن",
                "fr": "Le jeton enregistré a expiré",
                "ru": "Срок действия сохранённого токена истёк",
                "es": "El token almacenado ha caducado",
            },
        ),
        "pat_compromised": _reason(
            "pat_compromised",
            {
                "en": "The token may have leaked",
                "zh_CN": "令牌可能已泄露",
                "ar": "قد يكون الرمز قد تسرَّب",
                "fr": "Le jeton a peut-être fuité",
                "ru": "Возможна утечка токена",
                "es": "Es posible que el token se haya filtrado",
            },
            risk="sensitive",
        ),
        "scope_changed": _reason(
            "scope_changed",
            {
                "en": "The token needs different permissions",
                "zh_CN": "令牌权限需要调整",
                "ar": "يحتاج الرمز إلى أذونات مختلفة",
                "fr": "Le jeton nécessite des autorisations différentes",
                "ru": "Токену нужны другие разрешения",
                "es": "El token necesita permisos distintos",
            },
            risk="consent",
        ),
    },
    cardinality=EXACTLY_ONE,
    version=1,
)


#: Why a PAT needs to be added. A new user has no alias to rotate, so the
#: vocabulary is about the first binding, not a replacement.
ADD_PAT_REASONS = ReasonPolicy(
    codes={
        "pat_missing": _reason(
            "pat_missing",
            {
                "en": "No stored token exists yet",
                "zh_CN": "尚未保存令牌",
                "ar": "لا يوجد رمز مخزَّن بعد",
                "fr": "Aucun jeton enregistré pour le moment",
                "ru": "Сохранённого токена ещё нет",
                "es": "Todavía no hay ningún token guardado",
            },
        ),
        "scope_updated": _reason(
            "scope_updated",
            {
                "en": "The required GitHub permissions changed",
                "zh_CN": "所需的 GitHub 权限发生变化",
                "ar": "تغيَّرت أذونات GitHub المطلوبة",
                "fr": "Les autorisations GitHub requises ont changé",
                "ru": "Требуемые разрешения GitHub изменились",
                "es": "Los permisos de GitHub necesarios han cambiado",
            },
            risk="consent",
        ),
        "pat_expired": _reason(
            "pat_expired",
            {
                "en": "The previous token expired",
                "zh_CN": "之前的令牌已过期",
                "ar": "انتهت صلاحية الرمز السابق",
                "fr": "Le jeton précédent a expiré",
                "ru": "Срок действия предыдущего токена истёк",
                "es": "El token anterior ha caducado",
            },
        ),
    },
    cardinality=EXACTLY_ONE,
    version=1,
)


#: Why repository access needs to be changed. A link may carry more than one
#: reason (registering a missing repository and changing access, for example).
MANAGE_REPOS_REASONS = ReasonPolicy(
    codes={
        "repository_not_registered": _reason(
            "repository_not_registered",
            {
                "en": "This repository is not registered yet",
                "zh_CN": "该仓库尚未登记",
                "ar": "لم يتم تسجيل هذا المستودع بعد",
                "fr": "Ce dépôt n'est pas encore enregistré",
                "ru": "Этот репозиторий ещё не зарегистрирован",
                "es": "Este repositorio aún no está registrado",
            },
        ),
        "access_change": _reason(
            "access_change",
            {
                "en": "Repository access needs to change",
                "zh_CN": "仓库访问权限需要调整",
                "ar": "يلزم تغيير الوصول إلى المستودع",
                "fr": "L'accès au dépôt doit être modifié",
                "ru": "Нужно изменить доступ к репозиторию",
                "es": "Es necesario cambiar el acceso al repositorio",
            },
            risk="consent",
        ),
        "repository_retired": _reason(
            "repository_retired",
            {
                "en": "The repository is no longer used",
                "zh_CN": "仓库不再使用",
                "ar": "لم يعد المستودع مستخدَمًا",
                "fr": "Le dépôt n'est plus utilisé",
                "ru": "Репозиторий больше не используется",
                "es": "El repositorio ya no se utiliza",
            },
        ),
    },
    cardinality=ONE_OR_MORE,
    max_selected=3,
    version=1,
)


#: The registered use of a PAT-rotation link. ``subject_binding`` makes
#: redemption require the same subject the link was issued to; the mapping hands
#: the target the caller's subject and the credential alias carried by the link.
UPDATE_PAT_USAGE = UsageEntry(
    purpose=UPDATE_PAT_PURPOSE,
    # A human has to sign in and paste a token; five minutes was too tight
    # once the page also waits for step-up. Fifteen minutes leaves room without
    # making a leaked link useful for long.
    ttl_seconds=900,
    target=UPDATE_PAT_TARGET,
    param_mapping={"user": "user", "name": "credential_name"},
    subject_binding=True,
    reasons=UPDATE_PAT_REASONS,
    label="Rotate a stored GitHub token",
)

#: The registered use of a first PAT binding. The alias may be prefilled by the
#: link (`credential_name`) or typed on the page; the token is always typed.
ADD_PAT_USAGE = UsageEntry(
    purpose=ADD_PAT_PURPOSE,
    ttl_seconds=900,
    target=ADD_PAT_TARGET,
    param_mapping={"user": "user", "name": "credential_name"},
    subject_binding=True,
    reasons=ADD_PAT_REASONS,
    label="Add a GitHub token",
)

#: The registered use of a repository-management link. Same binding and same
#: one identity parameter; the operation and repository come from the form.
#: The link is a session window: the page lists the registered repositories and
#: lets the holder register or remove more than one before it expires.
MANAGE_REPOS_USAGE = UsageEntry(
    purpose=MANAGE_REPOS_PURPOSE,
    ttl_seconds=300,
    target=MANAGE_REPOS_TARGET,
    param_mapping={"user": "user", "operation": "operation", "repository": "repository"},
    subject_binding=True,
    mode=MODE_SESSION_WINDOW,
    reasons=MANAGE_REPOS_REASONS,
    label="Manage repository access",
)

#: Every delegated purpose this service registers, by purpose name.
DELEGATED_PURPOSES: dict[str, UsageEntry] = {
    UPDATE_PAT_USAGE.purpose: UPDATE_PAT_USAGE,
    ADD_PAT_USAGE.purpose: ADD_PAT_USAGE,
    MANAGE_REPOS_USAGE.purpose: MANAGE_REPOS_USAGE,
}

#: The tracker's own delegated templates; the framework's remain the fallback.
WEB_TEMPLATES_DIR = Path(__file__).resolve().parent / "adapters" / "web" / "templates"
WEB_STATIC_DIR = Path(__file__).resolve().parent / "adapters" / "web" / "static"
#: Where the shared webui stylesheets are served inside the web application.
WEBUI_PREFIX = "/static/webui"


def build_delegated_store(
    *,
    database: Any = None,
    base_url: str = "",
    endpoint: str = DELEGATED_PREFIX,
) -> AsyncDelegatedLinkStore:
    """The delegated-link store, with this service's purposes registered.

    With a ``database`` the store is persisted in the tracker's own table: the
    MCP process issues a link and the Web process redeems it, and only shared
    storage lets the second see the first. Without one the store is
    process-local -- for tests that have no database to bind, never for a
    deployment.
    """
    if database is None:
        return AsyncInMemoryDelegatedLinkStore(
            base_url=base_url,
            endpoint=endpoint,
            usages=DELEGATED_PURPOSES.values(),
        )
    return DatabaseDelegatedLinkStore(
        database=database,
        base_url=base_url,
        endpoint=endpoint,
        usages=DELEGATED_PURPOSES.values(),
    )


class RequestDelegatedLink(AsyncAction):
    """Issue a delegated link bound to the authenticated caller.

    The framework's issue action forwards the fields the model sent, including
    ``subject`` if it names one. A link that rotates a credential must be bound
    to the person who asked for it, so the subject comes from the context and a
    model-supplied one is dropped. The answer is the public projection only: the
    link's private fields never cross the MCP channel.
    """

    def __init__(self, store: AsyncDelegatedLinkStore) -> None:
        self._store = store

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: DelegatedIssueInput = ctx.input
        if ctx.identity is None:
            raise Unauthenticated("requesting a delegated link requires an identity")
        fields = {key: value for key, value in data.fields.items() if key != "subject"}
        link = await self._store.issue(
            purpose=data.purpose,
            subject=ctx.identity.subject,
            requester=actor_requester(ctx),
            reason_codes=data.reason_codes,
            **fields,
        )
        body = _link_projection(link, await self._store.get_usage(data.purpose))
        elicitation = await _elicit_link(self._store, ctx, link, body["purpose_label"])
        if elicitation is not None:
            body["elicitation"] = elicitation
        return body


class RequestRepoManagementInput(PydanticInput):
    """Input of ``request_repo_management``: one operation on one repository.

    Both travel in the link. The page the person opens exists for that one
    operation and that one repository, so it cannot be talked into touching
    another one: what the browser submits is a decision, never a destination.
    """

    operation: Literal["register", "unregister"] = Field(
        description="whether the person gains or loses access",
    )
    repository: str = Field(
        pattern=r"^[^/\s]+/[^/\s]+$",
        description="the one repository this link is about (owner/repo)",
    )
    reason_codes: list[str] = Field(
        min_length=1,
        description=(
            "why repository access needs to change, from this service's closed "
            "vocabulary; free text is rejected"
        ),
    )


class RequestRepoManagement(AsyncAction):
    """Issue a repository-management link bound to the authenticated caller.

    Same public projection as every delegated request (uuid/url/expires_at) and
    the same subject rule: the subject comes from the context, so the link
    cannot be aimed at somebody else.
    """

    def __init__(self, store: AsyncDelegatedLinkStore) -> None:
        self._store = store

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: RequestRepoManagementInput = ctx.input
        if ctx.identity is None:
            raise Unauthenticated("requesting a delegated link requires an identity")
        link = await self._store.issue(
            purpose=MANAGE_REPOS_PURPOSE,
            subject=ctx.identity.subject,
            requester=actor_requester(ctx),
            reason_codes=data.reason_codes,
            operation=data.operation,
            repository=data.repository,
        )
        body = _link_projection(link, await self._store.get_usage(MANAGE_REPOS_PURPOSE))
        elicitation = await _elicit_link(self._store, ctx, link, body["purpose_label"])
        if elicitation is not None:
            body["elicitation"] = elicitation
        return body


def repo_management_request_spec(store: AsyncDelegatedLinkStore) -> ActionSpec:
    """Declare the repository-management request tool once."""
    return ActionSpec(
        id="repo.manage.request",
        action=RequestRepoManagement(store),
        track="async",
        summary="Request a one-time link to register or unregister repository access.",
        input=RequestRepoManagementInput,
        scopes=frozenset({REPOSITORY_WRITE_SCOPE}),
        effect="write",
        idempotent=False,
        credential="required",
        surfaces=frozenset({"mcp"}),
        mcp=McpBinding(
            tool="request_repo_management",
            description=(
                "Request a one-time browser link where the user registers or "
                "unregisters their own access to one repository. Name the "
                "operation and the repository: the page that opens is for that "
                "one operation only, so it cannot be aimed at another "
                "repository. Returns only uuid, url and expires_at: show the "
                "url to the user, then call delegated_wait and, when it "
                "completes, call list_repos again."
            ),
            read_only_hint=False,
            destructive_hint=False,
            idempotent_hint=False,
            open_world_hint=False,
        ),
    )


def _link_projection(link: Any, usage: UsageEntry | None) -> dict[str, Any]:
    """What the model may show: the link, its origin, and a short label."""
    parts = urlsplit(link.url)
    label = (usage.label or usage.purpose) if usage is not None else ""
    return {
        "uuid": link.uuid,
        "url": link.url,
        "display_origin": f"{parts.scheme}://{parts.netloc}" if parts.netloc else "",
        "purpose_label": label,
        # One representation on the wire, whatever zone the value carried.
        "expires_at": link.expires_at.astimezone(timezone.utc).isoformat(),
    }


async def _elicit_link(
    store: AsyncDelegatedLinkStore,
    ctx: ActionContext,
    link: Any,
    label: str,
) -> dict[str, Any] | None:
    """Ask a URL-elicitation client to present the link, when it can.

    The framework owns the exchange (and records which conversation was
    actually asked, so only that one is told when the interaction ends); this
    function owns the wording and the fallback boundary. A client that cannot
    present a URL gets the link in the tool answer instead, and nothing about
    the decision or its audit changes either way.
    """
    origin = _link_projection(link, None)["display_origin"]
    action = await request_elicitation(
        store,
        ctx,
        message=(
            f"Approve {label} at {origin}. Open only that address; the token "
            "is typed there, never in chat."
        ),
        url=link.url,
        elicitation_id=link.uuid,
    )
    if action is None:
        return None
    return {"action": action}


def delegated_link_specs(
    store: AsyncDelegatedLinkStore,
    *,
    issue_scope: str = CREDENTIAL_SCOPE,
    wait_scope: str = DELEGATED_SCOPE,
) -> tuple[ActionSpec, ...]:
    """The MCP tools of the delegated channel, with this service's scopes.

    The framework declares the tools (request / wait) and their public
    payloads; the tracker supplies the scope each needs, the subject binding of
    the requests, and the second request tool (repository management) that
    shares the same store and the same wait.
    """
    request, wait, purposes, status = async_delegated_mcp_specs(store)
    return (
        replace(
            request,
            action=RequestDelegatedLink(store),
            scopes=frozenset({issue_scope}),
        ),
        replace(wait, scopes=frozenset({wait_scope})),
        replace(purposes, scopes=frozenset({wait_scope})),
        replace(status, scopes=frozenset({wait_scope})),
        repo_management_request_spec(store),
    )


class UpdatePatInput(PydanticInput):
    """Input of ``pat.update``: who, which stored PAT, and the new value.

    ``token`` is a ``SecretStr`` *and* excluded from the model's repr: the
    logging Feature renders ``str(ctx.input)``, so both halves are needed before
    a log line can be trusted not to carry the secret.
    """

    user: str = Field(description="Subject the link was issued to")
    name: str = Field(description="Stored credential alias")
    token: SecretStr = Field(repr=False, description="The new PAT value")
    expires_at: datetime | None = None


class UpdatePat(AsyncAction):
    """Rotate a stored PAT owned by the authenticated subject.

    Reached only through a redeemed link: the browser page is where the value is
    typed, and this action is the only writer. Ownership is checked here -- the
    alias of another user answers exactly like a missing one -- and the rotation
    itself is the token controller's existing flow.
    """

    def __init__(self, container: Any) -> None:
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: UpdatePatInput = ctx.input
        key = identity_key(ctx.identity)
        if key is None:
            raise Unauthenticated("rotating a PAT requires a verified user identity")
        directory = getattr(self._container, "directory", None)
        if directory is None:
            raise ServiceUnavailable("the user directory is not configured")
        user = await _resolve_active_user(directory, key.issuer, key.subject)
        if user.id is None or data.user != key.subject:
            raise PermissionDenied("the delegated link does not belong to the caller")
        try:
            record = await self._container.token.rotate_token_for_user(
                name=data.name,
                token=data.token.get_secret_value(),
                user_id=user.id,
                expires_at=data.expires_at,
            )
        except Exception as exc:  # noqa: BLE001 - the adapter's mapping, made semantic
            raise _core_error(exc) from exc
        return {"credential": f"pat/{record.name}", "rotated": True}


def update_pat_spec(container: Any) -> ActionSpec:
    """Declare the target of the ``update_pat`` link once."""
    return ActionSpec(
        id=UPDATE_PAT_TARGET,
        action=UpdatePat(container),
        track="async",
        summary="Rotate a stored PAT after a delegated confirmation.",
        input=UpdatePatInput,
        scopes=frozenset(),
        effect="write",
        idempotent=False,
        credential="required",
        # A target reached through a forwarder, never through a shell.
        surfaces=frozenset(),
    )


class AddPatInput(PydanticInput):
    """Input of ``pat.add``: who, the alias to create, and the token.

    ``token`` is a ``SecretStr`` excluded from repr, exactly like the rotation
    input: the value is typed on the page and never becomes a link field.
    """

    user: str = Field(description="Subject the link was issued to")
    name: str = Field(description="New credential alias")
    token: SecretStr = Field(repr=False, description="The PAT value")
    expires_at: datetime | None = None


class AddPat(AsyncAction):
    """Create a PAT owned by the authenticated subject.

    Reached only through a redeemed link. An alias that already exists is a
    conflict, not a silent overwrite: the caller must choose ``update_pat`` for
    a credential they own, or a different alias for a new one.
    """

    def __init__(self, container: Any) -> None:
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: AddPatInput = ctx.input
        key = identity_key(ctx.identity)
        if key is None:
            raise Unauthenticated("adding a PAT requires a verified user identity")
        directory = getattr(self._container, "directory", None)
        if directory is None:
            raise ServiceUnavailable("the user directory is not configured")
        user = await _resolve_active_user(directory, key.issuer, key.subject)
        if user.id is None or data.user != key.subject:
            raise PermissionDenied("the delegated link does not belong to the caller")
        try:
            record = await self._container.token.add_token_for_user(
                user_id=user.id,
                name=data.name,
                token=data.token.get_secret_value(),
                expires_at=data.expires_at,
            )
        except Exception as exc:  # noqa: BLE001 - the adapter's mapping, made semantic
            if type(exc).__name__ == "TokenAlreadyExistsError":
                raise StateConflict(
                    "This credential cannot be added: the alias or token value is "
                    "already stored. Use update_pat when the credential belongs to "
                    "you, or choose a different alias/token.",
                    details={"token_name": data.name},
                ) from exc
            raise _core_error(exc) from exc
        # The page names no repository, so the user-owned path adds the
        # credential without a capability probe. Measure it against one
        # repository the user already registered; a failed probe leaves the
        # credential in place and its capability unknown -- never assume write.
        repositories = await self._container.repository.list_repositories_for_user(user.id)
        if repositories:
            try:
                await self._container.token.capabilities(
                    record.name, probe_repo=repositories[0].full_name
                )
            except Exception as exc:  # noqa: BLE001 - the add itself succeeded
                log.warning(
                    "could not probe the new credential %s against %s: %s",
                    record.name,
                    repositories[0].full_name,
                    exc,
                )
        return {"credential": f"pat/{record.name}", "added": True}


def add_pat_spec(container: Any) -> ActionSpec:
    """Declare the target of the ``add_pat`` link once."""
    return ActionSpec(
        id=ADD_PAT_TARGET,
        action=AddPat(container),
        track="async",
        summary="Add a PAT after a delegated confirmation.",
        input=AddPatInput,
        scopes=frozenset(),
        effect="write",
        idempotent=False,
        credential="required",
        # A target reached through a forwarder, never through a shell.
        surfaces=frozenset(),
    )


class ManageRepositoriesInput(PydanticInput):
    """Input of ``repo.manage``: one operation on one repository.

    All three come from the link: ``user`` is the subject it was issued to,
    ``operation`` and ``repository`` are the destination it named. The page
    submits a decision (and, for a removal, its confirmation), never a
    destination -- Pydantic is still the only validator.
    """

    user: str = Field(description="Subject the link was issued to")
    operation: Literal["register", "unregister"] = Field(
        description="Add or remove this user's access"
    )
    repository: str = Field(
        pattern=r"^[^/\s]+/[^/\s]+$",
        description="Repository full name (owner/repo)",
    )


class ManageRepositories(AsyncAction):
    """Register or unregister the caller's access to one repository.

    Reached only through a redeemed link. The subject is resolved to the local
    user here, and ownership is checked: a link issued to somebody else answers
    as a denial, never as a silent write. The repository itself is global, so
    unregistering removes one access row and registering twice is one row.
    """

    def __init__(self, container: Any) -> None:
        self._container = container

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: ManageRepositoriesInput = ctx.input
        key = identity_key(ctx.identity)
        if key is None:
            raise Unauthenticated("managing repositories requires a verified user identity")
        directory = getattr(self._container, "directory", None)
        if directory is None:
            raise ServiceUnavailable("the user directory is not configured")
        user = await _resolve_active_user(directory, key.issuer, key.subject)
        if user.id is None or data.user != key.subject:
            raise PermissionDenied("the delegated link does not belong to the caller")
        try:
            result = (
                await directory.register(user.id, data.repository)
                if data.operation == "register"
                else await directory.unregister(user.id, data.repository)
            )
        except Exception as exc:  # noqa: BLE001 - the adapter's mapping, made semantic
            raise _core_error(exc) from exc
        # Bounded summary: the operation, its state, and one count -- never the
        # user's repository list.
        return {
            "operation": result.operation,
            "repository": result.repository,
            "registered": result.registered,
            "changed": result.changed,
            "registered_repositories": result.registered_repositories,
        }


def manage_repositories_spec(container: Any) -> ActionSpec:
    """Declare the target of the ``manage_repos`` link once."""
    return ActionSpec(
        id=MANAGE_REPOS_TARGET,
        action=ManageRepositories(container),
        track="async",
        summary="Register or unregister a repository after a delegated confirmation.",
        input=ManageRepositoriesInput,
        scopes=frozenset(),
        effect="write",
        idempotent=True,
        credential="required",
        # A target reached through a forwarder, never through a shell.
        surfaces=frozenset(),
    )


class TrackerLinkForwarder:
    """Forward a redeemed link into its target with the browser's input.

    The framework forwards only the mapped identity and link fields. Whatever
    the browser typed (a new PAT value, an operation and a repository) is read
    from the submitted form here and validated into the target's Pydantic input
    before dispatch: the target receives a model, and the value never becomes
    part of a link record.
    """

    def __init__(self, application: AsyncApplication) -> None:
        self._application = application

    async def forward(self, target: str, ctx: ActionContext, params: Mapping[str, Any]) -> Any:
        form = dict(ctx.transport.get("web_form") or {})
        raw = dict(params)
        if target == MANAGE_REPOS_TARGET:
            # The operation and the repository travel in the link, mapped into
            # ``params``. The form is not consulted for them: a page that could
            # name a destination would be the ambiguity this link removes.
            payload: Any = ManageRepositoriesInput.from_protocol_data(raw)
        elif target == ADD_PAT_TARGET:
            for name in ("credential_name", "token", "expires_at"):
                if name in form:
                    raw[name] = form[name] or None
            if form.get("credential_name"):
                raw["name"] = form["credential_name"]
            raw.pop("credential_name", None)
            payload = AddPatInput.from_protocol_data(raw)
        else:
            for name in ("token", "expires_at"):
                if name in form:
                    raw[name] = form[name] or None
            payload = UpdatePatInput.from_protocol_data(raw)
        target_ctx = ActionContext(
            identity=ctx.identity,
            input=payload,
            trace_id=ctx.trace_id,
            resources=dict(ctx.resources),
            transport=dict(ctx.transport),
        )
        return await self._application.dispatch(target, target_ctx)


async def no_step_up(ctx: ActionContext) -> None:
    """Allow everything: the hook exists, the deployment supplies the policy."""
    return None


def require_step_up(
    *,
    step_up: StepUpSettings,
    login_url: str = "",
    max_age_seconds: int | None = None,
    required_acr: str | None = None,
    step_up_url: str = "",
) -> Callable[[ActionContext], Awaitable[None]]:
    """Build the step-up check the delegated pages run before deciding.

    The evidence is carried by the access token the resource server already
    verifies: ``auth_time`` says when the person actually authenticated, and
    ``acr`` says which authentication context the issuer used. The local session
    cookie does not answer either question, so a stale token cannot approve.

    ``step_up`` is the deployment's block of those coordinates
    (``GHAT_DELEGATED_STEP_UP_MAX_AGE``, ``GHAT_DELEGATED_STEP_UP_ACR``,
    ``GHAT_STEP_UP_URL``); the explicit arguments are for a page that needs a
    different policy than the rest of the deployment, and without them the
    settings win. This factory never reads the environment itself.
    """
    max_age = step_up.max_age_seconds if max_age_seconds is None else max_age_seconds
    acr = step_up.required_acr if required_acr is None else required_acr
    target = (
        step_up_url
        or step_up.url
        or (login_url.replace("/auth/continue", "/auth/step-up") if login_url else "")
    )

    async def check(ctx: ActionContext) -> None:
        claims = dict(getattr(ctx.identity, "claims", None) or {})
        auth_time = claims.get("auth_time")
        now = int(time.time())
        if not isinstance(auth_time, (int, float)) or now - int(auth_time) > max_age:
            raise ReauthenticationRequired(
                "this action needs a recent sign-in", redirect_url=target
            )
        if acr and str(claims.get("acr") or "") != acr:
            raise ReauthenticationRequired(
                f"this action needs the {acr} authentication level",
                redirect_url=target,
            )

    return check


#: The form field a removal has to carry, and the value that confirms it. HTML
#: ``required`` only helps a browser that runs the page script: the same
#: requirement is enforced here, before the link's use is claimed.
CONFIRM_FIELD = "confirm"
CONFIRM_VALUE = "yes"

#: The operations a repository-management link may name. The link carries one
#: of them, and the page it opens exists for that one only.
MANAGE_REPOS_OPERATIONS = frozenset({"register", "unregister"})

#: Operations that destroy something and therefore need the confirmation. A
#: registration is additive and does not ask for one.
CONFIRM_REQUIRED_OPERATIONS = frozenset({"unregister"})

#: Shown when a removal arrives without its confirmation. Source copy: the
#: catalogs carry the translation.
CONFIRMATION_MESSAGE = "Tick the confirmation box before removing access."

#: The sentence above web_error.html, which sits on top of the same message.
CONFIRMATION_TITLE = "Confirmation required"

#: The error code a client reads to know why the removal was refused.
CONFIRMATION_ERROR_CODE = "delegation.confirmation_required"

#: What ``row`` answers about the repository one window operation touched.
WINDOW_ROW_KEYS = ("operation", "repository", "registered", "changed")


def confirmation_missing(form: Mapping[str, str], *, operation: str) -> bool:
    """Whether a removal arrived without its confirmation box ticked.

    The operation is the link's, not the form's: a page cannot talk itself out
    of the confirmation by claiming to be a registration. Pure predicate over
    the submitted form, so the page, the JSON answer and the tests all ask the
    same question of the same fields.
    """
    if operation not in CONFIRM_REQUIRED_OPERATIONS:
        return False
    return str(form.get(CONFIRM_FIELD) or "").strip().lower() != CONFIRM_VALUE


def window_answer_payload(
    payload: dict[str, Any],
    registered: list[str],
) -> dict[str, Any]:
    """Add the post-operation state a reusable page has to redraw.

    A session-window page is never navigated away from, so the list on screen is
    only as fresh as this answer says it is: ``row`` reports the repository the
    operation touched, ``repositories`` the caller's registered names after it.
    A one-time answer (no managed repository row) is returned untouched, so the
    ``once`` pages keep their terminal behaviour.
    """
    result = payload.get("result")
    if not isinstance(result, dict) or "operation" not in result:
        return payload
    answer = dict(payload)
    answer["row"] = {key: result.get(key) for key in WINDOW_ROW_KEYS}
    answer["repositories"] = list(registered)
    return answer


class TrackerDelegatedPages(AsyncDelegatedPages):
    """The framework pages, with the viewer's subject carried into the GET.

    ``AsyncDelegatedPages.view`` asks the store to check the link without a
    subject; a subject-bound purpose must refuse that, so the confirmation page
    could never be opened even by the person the link belongs to. The browser
    that opens it is the one that will decide it, so the subject is known here.
    Redemption is unchanged: ``submit`` still makes the store's atomic decision.

    The repository-management purpose gets its own template: it lists the
    repositories the viewer already registered (one unregister form each) and a
    field to register another. The list is a read -- :meth:`find`, not
    :meth:`resolve` -- because a page view must not create a user row.
    """

    def __init__(
        self,
        *args: Any,
        container: Any = None,
        webui_base: str = WEBUI_PREFIX,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self._webui_base = webui_base.rstrip("/")
        self._env = _web_environment()
        self._env.globals["webui_base"] = self._webui_base
        self._environments: dict[str, Any] = {"en": self._env}
        self._container = container

    def _environment_for(self, locale: str) -> Any:
        environment = self._environments.get(locale)
        if environment is None:
            environment = _web_environment(locale)
            environment.globals["webui_base"] = self._webui_base
            self._environments[locale] = environment
        return environment

    async def view(
        self,
        token: str,
        *,
        csrf_cookie: str | None = None,
        subject: str | None = None,
        identity: Any = None,
        locale: str = "en",
        next_path: str = "/",
    ) -> Page:
        environment = self._environment_for(locale)
        delegation = await self.store.check(token, subject=subject)
        if delegation is None:
            return render_page(
                environment,
                "delegated_invalid.html",
                status=410,
                message="This link is invalid, expired or already used.",
                error_code="delegated.invalid",
                locale=locale,
                next_path=next_path,
            )
        csrf_token = csrf_cookie or self.csrf.issue()
        headers = {} if csrf_cookie else {"Set-Cookie": cookie_header(self.csrf, csrf_token)}
        expires = delegation.expires_at
        reasons = delegation.reasons
        common = {
            "headers": headers,
            "purpose": delegation.purpose,
            "expires_at": expires,
            # The service-owned labels, in the viewer's language. A model's own
            # wording never reaches this page.
            "reason_labels": reasons.label(locale) if reasons is not None else (),
            "form_path": f"{self.url_prefix}/{token}",
            "csrf_field": self.csrf.form_field,
            "csrf_token": csrf_token,
            "locale": locale,
            "next_path": next_path,
        }
        if delegation.purpose == MANAGE_REPOS_PURPOSE:
            return await self._manage_view(
                token,
                delegation,
                identity=identity,
                environment=environment,
                common=common,
            )
        if delegation.usage is not None and delegation.usage.mode == MODE_SESSION_WINDOW:
            remaining = (
                None
                if delegation.max_uses is None
                else max(0, delegation.max_uses - delegation.uses)
            )
            return render_page(
                environment,
                "delegated_window.html",
                fields=dict(delegation.fields),
                remaining=remaining,
                uses=delegation.uses,
                max_uses=delegation.max_uses,
                **common,
            )
        return render_page(
            environment,
            "delegated_view.html",
            fields=dict(delegation.fields),
            **common,
        )

    async def _manage_view(
        self,
        token: str,
        delegation: Any,
        *,
        identity: Any,
        environment: Any,
        common: Mapping[str, Any],
    ) -> Page:
        """Open the page for the one operation this link is about.

        The link carries the operation and the repository, so the browser is
        never offered the other operation or another repository: a registration
        page has no removal form, a removal page has no registration form, and
        neither has a field naming a destination. The list is context, not
        control -- the only actionable element is the one the link named.
        """
        fields = dict(delegation.fields)
        operation = str(fields.get("operation") or "")
        repository = str(fields.get("repository") or "")
        if operation not in MANAGE_REPOS_OPERATIONS or not repository:
            from .adapters.web.i18n import translations

            locale = str(common.get("locale") or "en")
            messages = translations(locale)
            return render_page(
                environment,
                "web_error.html",
                status=400,
                title=messages.gettext("Incomplete link"),
                message=messages.gettext(
                    "This link does not name a repository and an operation. Ask for a new one."
                ),
                error_code="delegation.link_incomplete",
                locale=locale,
                next_path=common.get("next_path", "/"),
            )
        registered = await self._registered_for(identity)
        remaining = (
            None if delegation.max_uses is None else max(0, delegation.max_uses - delegation.uses)
        )
        note = None if remaining is None else f"{remaining} uses left"
        window_mode = delegation.usage is not None and delegation.usage.mode == MODE_SESSION_WINDOW
        context = {
            **dict(common),
            "target": repository,
            "registered": registered,
            "window_mode": window_mode,
            "note": note,
        }
        if operation == "register":
            return render_page(
                environment,
                "manage_repos_register.html",
                already_registered=repository in registered,
                **context,
            )
        return render_page(
            environment,
            "manage_repos_unregister.html",
            target_registered=repository in registered,
            **context,
        )

    async def decide(
        self,
        token: str,
        *,
        form: Mapping[str, str],
        csrf_cookie: str | None,
        ctx: ActionContext | None = None,
        locale: str = "en",
        json_mode: bool = False,
    ) -> Page:
        """Answer one submission, refusing an unconfirmed removal first.

        The confirmation box is a safety catch, not an authorization check, but
        a form that is required in HTML and ignored here would be a bug: a
        request that skips the browser's validation would still remove access.
        The CSRF token is asked first, so a forged removal is refused as such
        rather than as a missing tick. Both checks happen before
        ``super().decide`` claims a use, so a refused submission spends nothing.
        """
        operation = await self._link_operation(token, ctx)
        if (
            operation
            and confirmation_missing(form, operation=operation)
            and check(self.csrf, method="POST", cookie=csrf_cookie, form=form)
        ):
            return self._confirmation_required(locale=locale, json_mode=json_mode)
        page = await super().decide(
            token,
            form=form,
            csrf_cookie=csrf_cookie,
            ctx=ctx,
            locale=locale,
            json_mode=json_mode,
        )
        return await self._with_window_state(page, ctx=ctx, json_mode=json_mode)

    def _confirmation_required(self, *, locale: str, json_mode: bool) -> Page:
        """The removal was refused: the link is untouched and still usable."""
        from .adapters.web.i18n import translations

        message = translations(locale).gettext(CONFIRMATION_MESSAGE)
        if json_mode:
            return json_page(
                refused_payload(
                    state="failed",
                    error_code=CONFIRMATION_ERROR_CODE,
                    error_message=message,
                ),
                status=400,
            )
        return render_page(
            self._environment_for(locale),
            "web_error.html",
            status=400,
            title=CONFIRMATION_TITLE,
            message=CONFIRMATION_MESSAGE,
            error_code=CONFIRMATION_ERROR_CODE,
            locale=locale,
            next_path="/",
        )

    async def _link_operation(self, token: str, ctx: ActionContext | None) -> str:
        """The operation the link names, or ``""`` when it names none.

        The page already loaded the link to render itself; a submission asks
        the same question again because the answer decides whether a removal
        needs its confirmation. Reading it from the form instead would let the
        form choose, which is the ambiguity this page exists to remove.
        """
        subject = getattr(getattr(ctx, "identity", None), "subject", None)
        delegation = await self.store.check(token, subject=subject)
        if delegation is None:
            return ""
        return str(dict(delegation.fields).get("operation") or "")

    async def _with_window_state(
        self,
        page: Page,
        *,
        ctx: ActionContext | None,
        json_mode: bool,
    ) -> Page:
        """Add the redrawn list to a window answer; leave every other answer be."""
        if not json_mode or page.content_type != "application/json":
            return page
        payload = json.loads(page.body)
        if not isinstance(payload, dict):
            return page
        identity = getattr(ctx, "identity", None)
        enriched = window_answer_payload(payload, await self._registered_for(identity))
        if enriched is payload:
            return page
        return json_page(enriched, status=page.status, headers=page.headers)

    async def _registered_for(self, identity: Any) -> list[str]:
        """The viewer's registered repository names, or none when unknown."""
        container = self._container
        if identity is None or container is None:
            return []
        key = identity_key(identity)
        if key is None:
            return []
        directory = getattr(container, "directory", None)
        repository = getattr(container, "repository", None)
        if directory is None or repository is None:
            return []
        user = await directory.find(key.issuer, key.subject)
        if user is None or user.id is None:
            return []
        return [repo.full_name for repo in await repository.list_repositories_for_user(user.id)]


def _web_environment(locale: str = "en") -> Any:
    """Jinja environment: the tracker's templates first, the framework's next."""
    from jinja2 import Environment, FileSystemLoader, select_autoescape

    from .adapters.web.format import install_filters
    from .adapters.web.i18n import translations

    environment = Environment(
        loader=FileSystemLoader([str(WEB_TEMPLATES_DIR), str(TEMPLATES_DIR)]),
        autoescape=select_autoescape(["html"]),
    )
    environment.add_extension("jinja2.ext.i18n")
    environment.install_gettext_translations(translations(locale), newstyle=True)
    install_filters(environment)
    return environment


def _step_up_redirect(exc: Any, request: Any) -> Any:
    """Send the browser to re-authenticate, returning to the same page."""
    target = str((getattr(exc, "details", None) or {}).get("redirect_url") or "")
    if not target:
        return None
    separator = "&" if "?" in target else "?"
    return RedirectResponse(
        f"{target}{separator}next={quote(str(request.url), safe='')}",
        status_code=303,
    )


def _step_up_answer(exc: Any, request: Any, *, json_mode: bool) -> Response | None:
    """The step-up destination, as a redirect (no JS) or as a URL to assign.

    An in-place submission must not follow a 303: ``fetch`` would land the
    browser on the very one-time URL the page is trying to stay on. The answer
    therefore carries the destination, and the page navigates explicitly.
    """
    if not json_mode:
        return _step_up_redirect(exc, request)
    payload = step_up_payload(exc, next_url=str(request.url))
    if not payload.get("redirect"):
        return None
    return _page_response(json_page(payload, status=status_for(exc)))


def _refusal(exc: AgentplaneError, *, json_mode: bool) -> Response:
    """A semantic error, in the media type the submission asked for."""
    if json_mode:
        return _page_response(
            json_page(
                refused_payload(
                    state="failed",
                    error_code=str(exc.code),
                    error_message=str(exc),
                ),
                status=status_for(exc),
            )
        )
    return _page_response(error_page(exc, status=status_for(exc)))


def build_delegated_web_app(
    container: Any,
    *,
    store: AsyncDelegatedLinkStore,
    manifest: AppManifest | None = None,
    step_up: Callable[[ActionContext], Awaitable[None]] | None = no_step_up,
    identity_resolver: Callable[[Any], Awaitable[Principal | None]] | None = None,
    login_url: str = "",
    directory_sync_token: str = "",
    asset_base_url: str = "",
    login_surface: Any | None = None,
) -> FastAPI:
    """Assemble the FastAPI confirmation page and the application behind it.

    The target runs through its own Surface (an ``AsyncApplication`` mounted on a
    ``target`` surface), exactly as the framework's pages expect: the page never
    calls the action directly. ``identity_resolver`` turns a request into the
    browser's principal; this project has no web login yet, so the default
    resolves nobody and a deployment (or a test) supplies one.

    ``manifest`` is the document published at ``/.well-known/agent-app.json``.
    It is built from the process settings when not supplied, once per
    application rather than per request: the document only changes when those
    settings do.

    ``asset_base_url`` is where the shared webui stylesheets are linked from
    (``GHAT_WEB_ASSET_BASE_URL``). Empty links them from this application's own
    ``/static/webui`` mount, so a deployment with no network still renders.

    ``login_surface`` is a mountable sign-in router this deployment serves on
    the same origin -- the library's standalone login form in ``local`` mode.
    Its two paths are public by construction (a login page behind a login
    redirect is a loop); everything else stays behind the resolved principal.
    ``None`` means another application owns the sign-in (``agentplane`` mode).
    """
    target_application = AsyncApplication(
        title="GitHub Actions Tracker delegated targets",
        settings=None,
        container=AsyncContainer(),
        actions=(
            AsyncMountedAction(spec=update_pat_spec(container), surface="target"),
            AsyncMountedAction(spec=add_pat_spec(container), surface="target"),
            AsyncMountedAction(spec=manage_repositories_spec(container), surface="target"),
        ),
        surfaces={"target": arest_surface(access=AccessConfig(credential="bearer"))},
    )
    pages = TrackerDelegatedPages(
        store,
        TrackerLinkForwarder(target_application),
        url_prefix=DELEGATED_PREFIX,
        step_up=step_up,
        container=container,
        webui_base=(asset_base_url or WEBUI_PREFIX).rstrip("/"),
    )
    resolve = identity_resolver or _no_identity
    #: Assembled once: the document is a function of the process settings, and
    #: a per-request build would repeat the same work for the same answer.
    document = manifest if manifest is not None else TrackerManifest().build()
    #: The build stamp the probes report: the container's settings when it
    #: carries them, the process settings otherwise. Either way this layer
    #: reads no environment variable of its own.
    stamp = getattr(getattr(container, "settings", None), "build", None) or get_settings().build
    from .adapters.web.i18n import (
        DEFAULT_LOCALE,
        LOCALE_COOKIE,
        normalize_locale,
        resolve_locale,
    )

    web = FastAPI(title="GitHub Actions Tracker Web")
    # The shared design system is served by this process by default (the
    # offline-first deployment), so the files are always mounted; only the
    # prefix the templates link from is configurable. Both asset mounts come
    # before the broader /static mount: Starlette matches routes in order, so
    # /static would otherwise swallow /static/webui and /static/agentplane.
    web.mount(
        WEBUI_PREFIX,
        StaticFiles(directory=str(WebUIAssets.static_directory())),
        name="webui",
    )
    # The framework ships the one delegated-page script; the application only
    # decides where it is served. The directory must exist: a framework too old
    # to ship it is a deployment error, and a missing script would otherwise
    # fail silently in the browser rather than at startup.
    web.mount(
        AgentplaneAssets.PREFIX,
        StaticFiles(directory=str(AgentplaneAssets.DIRECTORY)),
    )
    web.mount("/static", StaticFiles(directory=str(WEB_STATIC_DIR)), name="static")
    if login_surface is not None:
        # The library skips a path this process already serves, so a host that
        # mounted the design system itself is left alone.
        login_surface.mount_assets(web)

    @web.middleware("http")
    async def attach_locale(request: Request, call_next):
        request.state.locale = resolve_locale(
            request.cookies.get(LOCALE_COOKIE), request.headers.get("accept-language")
        )
        return await call_next(request)

    #: Probes are unauthenticated and must not resolve a session: an orchestrator
    #: holds no cookie, and a liveness check must not depend on a JWKS lookup.
    #: The application manifest is equally anonymous -- the management plane
    #: holds no session for this application -- and the ``login_url`` rule below
    #: must not turn it into a redirect.
    public_paths = frozenset({"/livez", "/readyz", "/health", "/healthz", TrackerManifest.PATH})
    if login_surface is not None:
        public_paths = public_paths | {
            login_surface.login_path,
            login_surface.logout_path,
        }
    directory_sync_path = "/internal/users/status"

    @web.middleware("http")
    async def attach_principal(request: Request, call_next):
        """Resolve the browser's principal once per request.

        The delegated pages and the admin console both need it; resolving it
        here keeps one credential read and lets a synchronous ``authorize``
        callback read ``request.state.principal`` instead of re-verifying.
        """
        if request.url.path not in public_paths and request.url.path != directory_sync_path:
            principal = await resolve(request)
            if principal is not None:
                key = identity_key(principal)
                directory = getattr(container, "directory", None)
                if key is not None and directory is not None:
                    try:
                        user = await _resolve_active_user(directory, key.issuer, key.subject)
                        if user.is_disabled:
                            principal = None
                    except Exception:  # noqa: BLE001 - fail closed on a status lookup
                        principal = None
            request.state.principal = principal
            if (
                login_url
                and request.state.principal is None
                and not request.url.path.startswith("/static")
            ):
                from urllib.parse import quote

                # A relative login URL is this process's own form, whose
                # ``next`` must stay a path on this origin (an absolute URL
                # would be an open redirect the surface refuses). The user
                # app's ``/auth/continue`` accepts the absolute one.
                if login_url.startswith("/"):
                    target = str(request.url.path)
                    if request.url.query:
                        target = f"{target}?{request.url.query}"
                else:
                    target = str(request.url)
                separator = "&" if "?" in login_url else "?"
                return RedirectResponse(
                    f"{login_url}{separator}next={quote(target, safe='')}",
                    status_code=303,
                )
        return await call_next(request)

    @web.get("/livez")
    async def livez() -> dict:
        """Liveness: the process is running; no I/O at all."""
        return {
            "status": "alive",
            "version": __version__,
            "build": build_info(stamp).as_dict(),
        }

    @web.get("/readyz")
    @web.get("/health")
    @web.get("/healthz")
    async def readyz() -> JSONResponse:
        """Readiness: this web listener can answer -- today, the database."""
        report = await container.readiness(surface="web")
        ready = bool(report["ready"])
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "status": "ready" if ready else "not_ready",
                "version": __version__,
                "build": build_info(stamp).as_dict(),
                "checks": report["checks"],
            },
        )

    @web.get(TrackerManifest.PATH, include_in_schema=False)
    async def agent_app_manifest() -> JSONResponse:
        """What the management plane may know about this application.

        Unauthenticated by design, and answered from the document assembled at
        startup: no session, no database, and nothing here is a secret.
        """
        return JSONResponse(document.to_mapping())

    @web.post(directory_sync_path, include_in_schema=False)
    async def sync_local_user_status(request: Request) -> Response:
        """Receive a local enable/disable change from the user application."""
        import hmac

        if not directory_sync_token:
            return JSONResponse(
                status_code=503, content={"error": "directory sync is not configured"}
            )
        provided = request.headers.get("x-directory-token", "")
        if not hmac.compare_digest(provided, directory_sync_token):
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            return JSONResponse(status_code=400, content={"error": "invalid JSON"})
        issuer = body.get("issuer") if isinstance(body, dict) else None
        subject = body.get("subject") if isinstance(body, dict) else None
        disabled = body.get("disabled") if isinstance(body, dict) else None
        reason = body.get("reason") if isinstance(body, dict) else None
        if (
            not isinstance(issuer, str)
            or not issuer
            or not isinstance(subject, str)
            or not subject
            or not isinstance(disabled, bool)
        ):
            return JSONResponse(status_code=400, content={"error": "invalid payload"})
        directory = getattr(container, "directory", None)
        if directory is None:
            return JSONResponse(status_code=503, content={"error": "directory is not configured"})
        user = await directory.set_disabled(
            issuer,
            subject,
            disabled=disabled,
            reason=reason if isinstance(reason, str) else None,
        )
        return {"id": user.id, "disabled": user.is_disabled}

    @web.get("/locale/{lang}", include_in_schema=False)
    async def switch_locale(request: Request, lang: str, next: str = "/") -> Response:
        locale = normalize_locale(lang)
        if locale is None:
            page = render_page(
                _web_environment("en"),
                "web_error.html",
                status=400,
                title="Unsupported language",
                message="unsupported language",
                locale="en",
                next_path="/",
            )
            return _page_response(page)
        target = next if next.startswith("/") and not next.startswith("//") else "/"
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            LOCALE_COOKIE,
            locale,
            max_age=365 * 24 * 3600,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="lax",
            path="/",
        )
        return response

    @web.get(f"{DELEGATED_PREFIX}/{{token}}", include_in_schema=False)
    async def delegated_view(token: str, request: Request) -> Response:
        identity = request.state.principal
        cookie = request.cookies.get(pages.csrf.cookie_name)
        page = await pages.view(
            token,
            csrf_cookie=cookie,
            subject=identity.subject if identity is not None else None,
            identity=identity,
            locale=getattr(request.state, "locale", DEFAULT_LOCALE),
            next_path=request.url.path,
        )
        return _page_response(page)

    def _deciding_context(request: Request, form: Mapping[str, str]) -> ActionContext:
        ctx = ActionContext(identity=request.state.principal)
        # The framework forwards only mapped fields; the forwarder reads the
        # browser's input from here, so it never becomes part of the link.
        ctx.transport["web_form"] = dict(form)
        return ctx

    @web.post(f"{DELEGATED_PREFIX}/{{token}}", include_in_schema=False)
    async def delegated_submit(token: str, request: Request) -> Response:
        cookie = request.cookies.get(pages.csrf.cookie_name)
        form = {key: str(value) for key, value in (await request.form()).items()}
        json_mode = wants_json(request.headers)
        try:
            page = await pages.decide(
                token,
                form=form,
                csrf_cookie=cookie,
                ctx=_deciding_context(request, form),
                locale=getattr(request.state, "locale", DEFAULT_LOCALE),
                json_mode=json_mode,
            )
        except ReauthenticationRequired as exc:
            answer = _step_up_answer(exc, request, json_mode=json_mode)
            if answer is not None:
                return answer
            page = error_page(exc, status=status_for(exc))
        except AgentplaneError as exc:
            return _refusal(exc, json_mode=json_mode)
        return _page_response(page)

    @web.post(f"{DELEGATED_PREFIX}/{{token}}/execute", include_in_schema=False)
    async def delegated_execute(token: str, request: Request) -> Response:
        cookie = request.cookies.get(pages.csrf.cookie_name)
        form = {key: str(value) for key, value in (await request.form()).items()}
        json_mode = wants_json(request.headers)
        try:
            page = await pages.execute(
                token,
                form=form,
                csrf_cookie=cookie,
                ctx=_deciding_context(request, form),
                locale=getattr(request.state, "locale", DEFAULT_LOCALE),
                json_mode=json_mode,
            )
        except ReauthenticationRequired as exc:
            answer = _step_up_answer(exc, request, json_mode=json_mode)
            if answer is not None:
                return answer
            page = error_page(exc, status=status_for(exc))
        except AgentplaneError as exc:
            return _refusal(exc, json_mode=json_mode)
        return _page_response(page)

    @web.get(f"{DELEGATED_PREFIX}/{{token}}/result", include_in_schema=False)
    async def delegated_result(token: str, request: Request) -> Response:
        page = await pages.result(
            token,
            ctx=ActionContext(identity=request.state.principal),
            locale=getattr(request.state, "locale", DEFAULT_LOCALE),
            json_mode=wants_json(request.headers),
        )
        return _page_response(page)

    # The sign-in routes, when this deployment serves its own login. Included
    # before the outermost policy middleware so their redirects carry it too.
    if login_surface is not None:
        web.include_router(login_surface.router())

    # Outermost: a redirect another middleware short-circuits with must still
    # carry the policy. Registered last because add_middleware prepends.
    web.add_middleware(SecurityHeaders, asset_base=asset_base_url)
    return web


async def _no_identity(request: Any) -> Principal | None:
    """Default web identity: nobody. Deployments plug their own resolver."""
    return None


def _page_response(page: Page) -> Response:
    """Render the framework's Page envelope as a FastAPI response."""
    return Response(
        content=page.body,
        status_code=page.status,
        headers=dict(page.headers),
        media_type=page.content_type,
    )
