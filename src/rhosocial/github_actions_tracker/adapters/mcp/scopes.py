# src/rhosocial/github_actions_tracker/adapters/mcp/scopes.py
"""Scope definitions for GitHub Actions Tracker.

One vocabulary for every surface, in the agentplane shape
``<service>.<resource>:<action>``: an OAuth grant, a local token and the
webhook receiver all speak these names. Scopes map onto the read/write split
the tools already honour, so an OAuth grant can express the same limit the tools
enforce. Keeping the write scope small matters more here than elsewhere:
``ghat.runs:write`` is the permission to spend CI minutes and possibly deploy.
"""

from __future__ import annotations

#: Operator-only scope (credentials, repository subscriptions).
ADMIN_SCOPE = "ghat.admin:admin"
#: Asking a person to perform one task (PAT binding/rotation, repository
#: registration). It grants the *request*, never the action: the person acts in
#: their own session and the page enforces the action's own rules.
TASK_WRITE_SCOPE = "ghat.tasks:write"
#: Reading one task's state: ``task_wait`` and ``task_status``.
TASK_READ_SCOPE = "ghat.tasks:read"
#: Rotating one's own stored PAT through a delegated confirmation link.
CREDENTIAL_SCOPE = "ghat.credentials:write"
#: Registering/unregistering one's own access to a tracked repository through a
#: delegated confirmation link.
REPOSITORY_WRITE_SCOPE = "ghat.repos:write"
#: Observing the public state of a delegated link (the neutral ``wait`` scope:
#: a user who may only register repositories must still be able to wait).
DELEGATED_SCOPE = "ghat.delegated:read"
#: Granted to a verified GitHub webhook delivery.
WEBHOOK_SCOPE = "ghat.webhooks:deliver"

#: Scope vocabulary.
SCOPES: list[str] = [
    # Reading the service's own status and the tracked repositories.
    "ghat.status:read",
    "ghat.repos:read",
    # Managing one's own access to a repository (through a delegated link).
    REPOSITORY_WRITE_SCOPE,
    # Reading runs, jobs and logs.
    "ghat.runs:read",
    "ghat.jobs:read",
    "ghat.logs:read",
    # Triggering and re-running workflows -- spends CI minutes.
    "ghat.runs:write",
    ADMIN_SCOPE,
    CREDENTIAL_SCOPE,
    TASK_WRITE_SCOPE,
    TASK_READ_SCOPE,
    DELEGATED_SCOPE,
    WEBHOOK_SCOPE,
]

#: Tool to scope mapping. Every registered tool must appear here; a tool missing
#: from this table would be reachable without a scope check.
TOOL_SCOPES: dict[str, str] = {
    # Read-only surface.
    "ci_status": "ghat.status:read",
    "capture_status": "ghat.status:read",
    "list_repos": "ghat.repos:read",
    "find_runs": "ghat.runs:read",
    "recent_runs": "ghat.runs:read",
    "get_run": "ghat.runs:read",
    "get_job": "ghat.jobs:read",
    "get_job_log": "ghat.logs:read",
    "search_job_log": "ghat.logs:read",
    "get_run_failed_logs": "ghat.logs:read",
    "wait_for_run": "ghat.runs:read",
    # A job wait is a job read: it never needs the run-write permission.
    "wait_for_job": "ghat.jobs:read",
    # Delegated-link surface: issuing a link is a credential operation; the
    # catalogue, status and wait are the same read scope the pages use.
    "delegated_request": CREDENTIAL_SCOPE,
    "delegated_wait": DELEGATED_SCOPE,
    "delegated_purposes": DELEGATED_SCOPE,
    "delegated_status": DELEGATED_SCOPE,
    "request_repo_management": REPOSITORY_WRITE_SCOPE,
    # HITL task surface: asking is ``tasks:write``; observing is ``tasks:read``.
    "task_request": TASK_WRITE_SCOPE,
    "task_wait": TASK_READ_SCOPE,
    "task_status": TASK_READ_SCOPE,
    # Write surface.
    "trigger_workflow": "ghat.runs:write",
    "cancel_run": "ghat.runs:write",
    "rerun_run": "ghat.runs:write",
    # The user's explicit webhook choices. Registering or removing a hook is a
    # credential operation; the health check in a trigger only reports.
    "webhook_register": CREDENTIAL_SCOPE,
    "webhook_unregister": CREDENTIAL_SCOPE,
}

#: Credential and subscription management stay out of MCP entirely; they live in
#: the CLI and the REST API. This tuple documents that decision for readers who
#: expect to find them here.
OPERATOR_ONLY: tuple[str, ...] = (
    "credentials",
    "repository_subscriptions",
)
