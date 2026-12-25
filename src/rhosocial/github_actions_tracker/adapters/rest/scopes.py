# src/rhosocial/github_actions_tracker/adapters/rest/scopes.py
"""Which scope each REST route needs, in the one vocabulary every surface uses.

A console deployment grants scopes, so a surface that accepts its JWT has to say
what each route costs. The names here are taken from
:mod:`rhosocial.github_actions_tracker.adapters.mcp.scopes` instead of being
spelled out: the route that lists runs needs ``ghat.runs:read`` because the tool
answering the same question does, and a change to that vocabulary must not
leave a second one behind.

Matching is by method and full path template -- the same shapes FastAPI
registers -- so a request is looked up by what it asked for, not by which
handler happened to be first. A path no rule matches is a path this listener
does not serve, and the router answers it. Every API route the listener
registers is asserted to have a rule when the application is assembled, so a
new route cannot quietly become reachable without a permission check.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, ClassVar

from starlette.routing import compile_path

from ..mcp.scopes import ADMIN_SCOPE, TOOL_SCOPES

__all__ = ["RESTRule", "RESTScopes"]

READ_RUNS = TOOL_SCOPES["find_runs"]
READ_RUN = TOOL_SCOPES["get_run"]
READ_JOB = TOOL_SCOPES["get_job"]
READ_LOGS = TOOL_SCOPES["get_job_log"]
READ_RUN_LOGS = TOOL_SCOPES["get_run_failed_logs"]
READ_REPOS = TOOL_SCOPES["list_repos"]
WRITE_RUNS = TOOL_SCOPES["trigger_workflow"]
RERUN = TOOL_SCOPES["rerun_run"]


@dataclass(frozen=True)
class RESTRule:
    """One route's permission: the method, the template, and the scope it needs."""

    method: str
    path: str
    scope: str
    pattern: re.Pattern[str]

    def matches(self, method: str, path: str) -> bool:
        """Whether this rule covers *method* on *path*.

        ``HEAD`` is answered by the GET route (Starlette registers it that way
        and never lists it separately), so a HEAD read needs the GET scope.
        """
        grants_method = method == self.method or (self.method == "GET" and method == "HEAD")
        return grants_method and self.pattern.match(path) is not None


class RESTScopes:
    """The REST listener's route table, keyed by the scope vocabulary."""

    #: ``(method, route template) -> required scope``. The templates are the
    #: ones the routers register under ``/api/v1``.
    DECLARED: ClassVar[dict[tuple[str, str], str]] = {
        # Runs: reading them and asking GitHub for a fresh copy.
        ("GET", "/api/v1/latest-run"): READ_RUNS,
        ("GET", "/api/v1/runs"): READ_RUNS,
        ("GET", "/api/v1/runs/{run_id}"): READ_RUN,
        ("GET", "/api/v1/pull-request-runs"): READ_RUNS,
        ("POST", "/api/v1/runs/{run_id}/refresh"): READ_RUNS,
        # Runs: spending CI minutes.
        ("POST", "/api/v1/runs/{run_id}/rerun"): RERUN,
        # Jobs and their logs: a log read never needs the run-write permission.
        ("GET", "/api/v1/runs/{run_id}/jobs"): READ_JOB,
        ("GET", "/api/v1/jobs/{job_id}"): READ_JOB,
        ("GET", "/api/v1/jobs/{job_id}/logs"): READ_LOGS,
        ("GET", "/api/v1/runs/{run_id}/failed-logs"): READ_RUN_LOGS,
        # Workflows and the subscriptions behind them.
        ("GET", "/api/v1/workflows"): READ_REPOS,
        ("GET", "/api/v1/workflows/{workflow_id}"): READ_REPOS,
        ("POST", "/api/v1/workflows/{workflow_id}/trigger"): WRITE_RUNS,
        ("GET", "/api/v1/repositories"): READ_REPOS,
        # Operator surface: credentials, subscriptions and the capture queue are
        # deployment administration, not a per-user operation.
        ("POST", "/api/v1/repositories"): ADMIN_SCOPE,
        ("DELETE", "/api/v1/repositories/{repo_id}"): ADMIN_SCOPE,
        ("GET", "/api/v1/tokens"): ADMIN_SCOPE,
        ("POST", "/api/v1/tokens"): ADMIN_SCOPE,
        ("POST", "/api/v1/tokens/{name}/verify"): ADMIN_SCOPE,
        ("PATCH", "/api/v1/tokens/{name}"): ADMIN_SCOPE,
        ("DELETE", "/api/v1/tokens/{name}"): ADMIN_SCOPE,
        ("GET", "/api/v1/capture/queue"): ADMIN_SCOPE,
        ("POST", "/api/v1/capture/queue/{job_id}/requeue"): ADMIN_SCOPE,
        ("POST", "/api/v1/capture/queue/{job_id}/drop"): ADMIN_SCOPE,
    }

    #: The same table, compiled once: a template is matched against the request
    #: path exactly as it is spelled. A parameter's declared type (``run_id: int``)
    #: is the route's own validation, so a value the handler would refuse still
    #: resolves to its route's scope first -- it costs the caller a scope check
    #: and then the 404/422 the router produces, never an unanswered request.
    RULES: ClassVar[tuple[RESTRule, ...]] = tuple(
        RESTRule(method, path, scope, compile_path(path)[0])
        for (method, path), scope in DECLARED.items()
    )

    @classmethod
    def required(cls, method: str, path: str) -> str | None:
        """The scope *method* on *path* needs, or ``None`` when it is not ours."""
        for rule in cls.RULES:
            if rule.matches(method, path):
                return rule.scope
        return None

    @classmethod
    def assert_declares(cls, prefix: str, routers: tuple[Any, ...]) -> None:
        """Refuse to assemble a listener with a route whose scope is undeclared.

        Called once, when the REST application registers its routers: a route
        nobody mapped would be reachable without a permission check, and failing
        at assembly is the only moment the fix is still cheap.
        """
        undeclared = [
            (method, prefix + route.path)
            for router in routers
            for route in router.routes
            for method in (getattr(route, "methods", None) or ())
            if method != "HEAD" and (method, prefix + route.path) not in cls.DECLARED
        ]
        if undeclared:
            names = ", ".join(f"{method} {path}" for method, path in undeclared)
            raise ValueError(f"REST routes with no declared scope: {names}")
