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
from datetime import datetime
from typing import Any, Literal

from pydantic import Field, SecretStr
from rhosocial.agentplane import (
    AccessConfig,
    ActionContext,
    ActionSpec,
    AgentplaneError,
    AsyncApplication,
    AsyncMountedAction,
    CliBinding,
    DuplicateObject,
    FieldSpec,
    LoggingConfig,
    McpBinding,
    McpResourceBinding,
    NotFound,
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
    ValidationError,
    mapping_input,
)
from rhosocial.agentplane.action.async_ import AsyncAction
from rhosocial.agentplane.core.container.async_ import AsyncContainer
from rhosocial.agentplane.core.storage.async_ import AsyncStorageModule
from rhosocial.agentplane.extras.pydantic import PydanticInput
from rhosocial.agentplane.surfaces.async_ import acommand_surface, arest_surface

from .adapters.cli.commands.status import status_payload
from .adapters.cli.formatters import RunStatusView, format_run_status
from .adapters.mcp.descriptions import TOOL_DESCRIPTIONS
from .adapters.mcp.scopes import (
    CREDENTIAL_SCOPE,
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
from .authorization.identity import identity_key
from .authorization.snapshot import WebhookDecision
from .config import StepUpSettings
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
    task_store: Any | None = None,
) -> AsyncApplication:
    """Assemble the parallel agentplane application for this slice.

    ``anonymous_principal`` is the development-only identity of deployments
    with no credential at all; production leaves it ``None``.

    ``task_store`` adds the three task tools. It is optional because the store
    is shared with the web pages that complete the task: a caller that serves
    only MCP has no reason to create one, and a caller that serves both passes
    the same object to both shells.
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
    task_store: Any | None = None,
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
    build_application(container, task_store=task_store).mount_mcp(server)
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
    # ``Container.settings`` and ``Settings.auth`` are declared, and the auth
    # block carries both limits; the defaults live in the config class, so no
    # second copy of "25 MiB unless configured" belongs here.
    settings = container.settings
    auth_settings = settings.auth
    limit = max_body_bytes if max_body_bytes is not None else auth_settings.webhook_max_body_bytes
    timeout = (
        read_timeout if read_timeout is not None else auth_settings.webhook_read_timeout_seconds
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

    async def run(self, ctx: ActionContext) -> RunStatusView:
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
            # The shell hands the renderer the rendered payload, which is a
            # mapping: validating it back into the view is the one place the
            # dictionary boundary exists, and the formatter reads attributes.
            render=lambda payload: format_run_status(RunStatusView.model_validate(payload), "text"),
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
            raise PermissionDenied("the task does not belong to the caller")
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
            raise PermissionDenied("the task does not belong to the caller")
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
            raise PermissionDenied("the task does not belong to the caller")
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

#: What ``row`` answers about the repository one window operation touched.
WINDOW_ROW_KEYS = ("operation", "repository", "registered", "changed")
