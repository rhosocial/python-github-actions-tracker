# src/rhosocial/github_actions_tracker/user_task_tools.py
"""The MCP face of HITL tasks: request one, wait for it, read its state.

A task is how an agent asks a person to do exactly one thing in the person's
own session. These tools never perform the action and never see a secret:
``task_request`` creates the row and returns its URL, the person submits the
page, and ``task_wait`` / ``task_status`` read the terminal state back.

The scope split carries the same idea: ``ghat.tasks:write`` is permission to
*ask*, and ``ghat.tasks:read`` is permission to *observe*. Neither is
permission to act -- the page enforces the action's own scope and evidence.
"""

from __future__ import annotations

import re
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import Field, model_validator
from rhosocial.agentplane import ActionContext
from rhosocial.agentplane.action.async_ import AsyncAction
from rhosocial.agentplane.actions import ActionSpec, McpBinding
from rhosocial.agentplane.errors import Unauthenticated
from rhosocial.agentplane.extras.pydantic import PydanticInput

from .adapters.mcp.descriptions import TOOL_DESCRIPTIONS
from .adapters.mcp.scopes import TASK_READ_SCOPE, TASK_WRITE_SCOPE
from .authorization.identity import identity_key
from .controllers.user_task import AsyncUserTaskStore, TaskView

#: The actions a task may ask a person to perform. Webhook register/unregister
#: is absent on purpose: it carries no secret and needs no human step.
TASK_ACTIONS: tuple[str, ...] = (
    "pat_add",
    "pat_update",
    "repo_register",
    "repo_unregister",
)
_REPOSITORY = re.compile(r"^[^/\s]+/[^/\s]+$")
#: A single wait call never blocks longer than this, whatever the client asks.
TASK_WAIT_MAX_SECONDS = 300.0


def _origin(url: str) -> str:
    """Scheme and host of a URL, the part a client must show the person."""
    parts = urlsplit(url)
    if not parts.scheme or not parts.netloc:
        return ""
    return f"{parts.scheme}://{parts.netloc}"


def _projection(view: TaskView) -> dict[str, Any]:
    """The public shape of one task, shared by all three tools."""
    return {
        "uuid": view.uuid,
        "url": view.url,
        "display_origin": _origin(view.url),
        "action": view.action_id,
        "target": dict(view.target),
        "intent": view.intent,
        "state": view.state,
        "source": view.source,
        "outcome": dict(view.outcome) if view.outcome else None,
        "expires_at": view.expires_at.isoformat() if view.expires_at else None,
        "created_at": view.created_at.isoformat() if view.created_at else None,
    }


class TaskRequestInput(PydanticInput):
    """Input of ``task_request``: one action, one read-only target, one reason."""

    action: Literal["pat_add", "pat_update", "repo_register", "repo_unregister"] = Field(
        description="the one action the person is asked to perform",
    )
    target: dict[str, Any] = Field(
        description=(
            "the target shown read-only on the page: "
            "{'repository': 'owner/repo'} for repository tasks, "
            "{'credential_name': 'alias'} for PAT tasks"
        ),
    )
    intent: str = Field(
        min_length=1,
        max_length=512,
        description=(
            "why the agent is asking, in one short sentence; shown to the person "
            "verbatim and labelled as the agent's own statement"
        ),
    )

    @model_validator(mode="after")
    def _target_matches_action(self) -> TaskRequestInput:
        """The target's fields are the action's, not free text."""
        if self.action in ("repo_register", "repo_unregister"):
            allowed = {"repository"}
            repository = str(self.target.get("repository") or "").strip()
            if not _REPOSITORY.match(repository):
                raise ValueError("target.repository must be owner/repo for this action")
        else:
            allowed = {"credential_name"}
            alias = str(self.target.get("credential_name") or "").strip()
            if not alias or len(alias) > 100:
                raise ValueError("target.credential_name must be a 1-100 character alias")
        extra = set(self.target) - allowed
        if extra:
            raise ValueError(f"unexpected target fields: {', '.join(sorted(extra))}")
        return self


class TaskRequest(AsyncAction):
    """Create the task bound to the authenticated caller and return its URL."""

    def __init__(self, store: AsyncUserTaskStore) -> None:
        self._store = store

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: TaskRequestInput = ctx.input
        if ctx.identity is None:
            raise Unauthenticated("requesting a task requires an identity")
        issue = await self._store.create(
            action_id=data.action,
            target=data.target,
            intent=data.intent,
            subject=str(ctx.identity.subject),
        )
        projection = _projection(issue.task)
        projection["reused"] = issue.reused
        return projection


class TaskWaitInput(PydanticInput):
    """Input of ``task_wait``: which task, and how long to wait."""

    uuid: str = Field(min_length=8, max_length=64, description="the task's uuid")
    timeout_seconds: float = Field(
        default=120.0,
        ge=0,
        description="how long this one call may block; the server caps it",
    )


class TaskWait(AsyncAction):
    """Wait for the task to reach a terminal state, or for the call to time out."""

    def __init__(self, store: AsyncUserTaskStore, container: Any) -> None:
        self._store = store
        self._container = container

    async def _observe(self, ctx: ActionContext, task: TaskView) -> bool:
        """Has the task's own postcondition already become true elsewhere?"""
        key = identity_key(ctx.identity) if ctx.identity is not None else None
        if key is None:
            return False
        directory = getattr(self._container, "directory", None)
        if directory is None:
            return False
        try:
            user = await directory.resolve(key.issuer, key.subject)
            user_id = getattr(user, "id", None)
            if user_id is None:
                return False
            target = dict(task.target)
            if task.action_id in ("pat_add", "pat_update"):
                name = str(target.get("credential_name") or "")
                rows = await self._container.token.list_tokens_for_user(user_id)
                return any(str(row.get("name") or "") == name for row in rows)
            repository = str(target.get("repository") or "")
            rows = await directory.list_for_user(user_id)
            return any(str(getattr(row, "full_name", row)) == repository for row in rows)
        except Exception:  # noqa: BLE001 - a failed probe is "not observed", not an error
            return False

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: TaskWaitInput = ctx.input
        if ctx.identity is None:
            raise Unauthenticated("reading a task requires an identity")
        subject = str(ctx.identity.subject)
        view = await self._store.load(data.uuid, subject=subject)

        async def observe() -> bool:
            if view is None:
                return False
            return await self._observe(ctx, view)

        result = await self._store.wait(
            data.uuid,
            subject=subject,
            timeout_seconds=min(float(data.timeout_seconds), TASK_WAIT_MAX_SECONDS),
            observe=observe,
        )
        current = await self._store.load(data.uuid, subject=subject)
        answer: dict[str, Any] = {
            "state": result.state,
            "timed_out": result.timed_out,
        }
        if current is not None:
            answer.update(_projection(current))
            answer.pop("url", None)
        return answer


class TaskStatusInput(PydanticInput):
    """Input of ``task_status``: which task."""

    uuid: str = Field(min_length=8, max_length=64, description="the task's uuid")


class TaskStatus(AsyncAction):
    """Read the task's current state without waiting."""

    def __init__(self, store: AsyncUserTaskStore) -> None:
        self._store = store

    async def run(self, ctx: ActionContext) -> dict[str, Any]:
        data: TaskStatusInput = ctx.input
        if ctx.identity is None:
            raise Unauthenticated("reading a task requires an identity")
        view = await self._store.load(data.uuid, subject=str(ctx.identity.subject))
        if view is None:
            return {"uuid": data.uuid, "state": "invalid"}
        return _projection(view)


def task_tool_specs(store: AsyncUserTaskStore, container: Any) -> tuple[ActionSpec, ...]:
    """Declare the three task tools once, with this service's scopes."""
    return (
        ActionSpec(
            id="task.request",
            action=TaskRequest(store),
            track="async",
            summary="Ask a person to perform one bounded action in their own session.",
            input=TaskRequestInput,
            scopes=frozenset({TASK_WRITE_SCOPE}),
            effect="write",
            idempotent=True,
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp=McpBinding(
                tool="task_request",
                description=TOOL_DESCRIPTIONS["task_request"],
                read_only_hint=False,
            ),
        ),
        ActionSpec(
            id="task.wait",
            action=TaskWait(store, container),
            track="async",
            summary="Wait for a task to end, bounded by this deployment's limit.",
            input=TaskWaitInput,
            scopes=frozenset({TASK_READ_SCOPE}),
            effect="read",
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp=McpBinding(
                tool="task_wait",
                description=TOOL_DESCRIPTIONS["task_wait"],
                read_only_hint=True,
            ),
            bounded=True,
        ),
        ActionSpec(
            id="task.status",
            action=TaskStatus(store),
            track="async",
            summary="Read one task's state without waiting.",
            input=TaskStatusInput,
            scopes=frozenset({TASK_READ_SCOPE}),
            effect="read",
            credential="required",
            surfaces=frozenset({"mcp"}),
            mcp=McpBinding(
                tool="task_status",
                description=TOOL_DESCRIPTIONS["task_status"],
                read_only_hint=True,
            ),
        ),
    )


__all__ = [
    "TASK_ACTIONS",
    "TASK_WAIT_MAX_SECONDS",
    "TaskRequest",
    "TaskRequestInput",
    "TaskStatus",
    "TaskStatusInput",
    "TaskWait",
    "TaskWaitInput",
    "task_tool_specs",
]
