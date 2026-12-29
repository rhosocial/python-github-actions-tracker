# src/rhosocial/github_actions_tracker/adapters/cli/commands/status.py
"""rhosocial-github-actions-tracker status command."""

from __future__ import annotations

import argparse
from typing import Any

from ....views import RunRecord
from ..formatters import RunStatusJobView, RunStatusView, RunTimingsView, format_run_status


def status_payload(status: RunRecord) -> RunStatusView:
    """Project a run-status object onto the CLI's typed status view.

    Shared by the legacy command and the agentplane action so the migration
    moves the shell, not the projection: one declared shape, and no dictionary
    for a formatter to read by key.
    """
    return RunStatusView(
        run_id=status.run_id,
        status=status.status,
        conclusion=status.conclusion,
        branch=status.branch,
        commit_sha=status.commit_sha,
        commit_message=status.commit_message,
        actor=status.actor,
        started_at=status.started_at.isoformat() if status.started_at else None,
        completed_at=status.completed_at.isoformat() if status.completed_at else None,
        duration_seconds=status.duration_seconds,
        timings=RunTimingsView(**status.timings.as_dict()),
        jobs=[
            RunStatusJobView(name=job.name, status=job.status, conclusion=job.conclusion)
            for job in status.jobs
        ],
    )


async def run(args: argparse.Namespace, container: Any) -> None:
    """Execute the status command.

    Args:
        args: Parsed command-line arguments
        container: The controllers this process built.
    """

    service = container.query
    status = await service.get_run_status(
        repository=args.repo,
        run_id=args.run_id,
    )
    print(format_run_status(status_payload(status), args.format))
