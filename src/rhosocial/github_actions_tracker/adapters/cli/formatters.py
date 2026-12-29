# src/rhosocial/github_actions_tracker/adapters/cli/formatters.py
"""Output formatters for CLI."""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, Field


def format_output(data: Any, fmt: str = "text", verbose: bool = False) -> str:
    """Format output data.

    Args:
        data: Data to format
        fmt: Output format ('text' or 'json')
        verbose: Whether to include verbose output

    Returns:
        Formatted string
    """
    if fmt == "json":
        return json.dumps(data, indent=2, default=str, ensure_ascii=False)
    return format_text(data, verbose)


def format_text(data: Any, verbose: bool = False) -> str:
    """Format data as text."""
    if isinstance(data, dict):
        return _format_dict(data, verbose)
    elif isinstance(data, list):
        return _format_list(data, verbose)
    return str(data)


def _format_dict(data: dict[str, Any], verbose: bool) -> str:
    """Format a dictionary."""
    lines = []
    for key, value in data.items():
        if isinstance(value, list) and value and isinstance(value[0], dict):
            lines.append(f"{key}:")
            for item in value:
                # The first line joins the bullet; the rest align under the
                # key so a reader can see which fields belong to one item.
                rendered = format_text(item, verbose).splitlines() or [""]
                lines.append(f"  - {rendered[0]}")
                lines.extend(f"    {line}" for line in rendered[1:])
        elif isinstance(value, dict):
            lines.append(f"{key}:")
            for k, v in value.items():
                lines.append(f"  {k}: {v}")
        else:
            lines.append(f"{key}: {value}")
    return "\n".join(lines)


def _format_list(data: list[Any], verbose: bool) -> str:
    """Format a list."""
    if not data:
        return "(empty)"

    if isinstance(data[0], dict):
        return _format_table(data, verbose)

    return "\n".join(str(item) for item in data)


def _format_table(data: list[dict[str, Any]], verbose: bool) -> str:
    """Format list of dicts as a table."""
    if not data:
        return "(empty)"

    columns = list(data[0].keys())

    widths = {}
    for col in columns:
        widths[col] = max(
            len(str(col)),
            max(len(str(row.get(col, ""))) for row in data),
        )

    header = " | ".join(str(col).ljust(widths[col]) for col in columns)
    separator = "-+-".join("-" * widths[col] for col in columns)

    rows = []
    for row in data:
        rows.append(" | ".join(str(row.get(col, "")).ljust(widths[col]) for col in columns))

    return "\n".join([header, separator] + rows)


class TriggeredJobView(BaseModel):
    """One job a selective re-run selected.

    ``conclusion`` is the conclusion the job had when it was selected, which is
    why it defaults to ``failed``: the field only exists because that job did
    not pass.
    """

    name: str = ""
    conclusion: str = "failed"


class TriggerResultView(BaseModel):
    """A trigger or re-run answer, as the CLI prints it.

    A view rather than a dictionary: the fields are declared once, so the text
    formatter reads attributes and a misspelled name is a construction error
    rather than a missing line of output.
    """

    run_id: int
    status: str = "queued"
    message: str = ""
    html_url: str = ""
    attempt: int | None = None
    #: ``False`` when ``if_absent`` returned a run this service did not start.
    dispatched: bool = True
    #: Only a selective re-run fills this: what this service selected, which is
    #: not the whole set GitHub will start (dependencies are re-run too).
    reran_jobs: list[TriggeredJobView] = Field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """The wire form: the fields this caller filled, and nothing else.

        A trigger and a re-run answer different questions, so their payloads
        differ; ``exclude_unset`` keeps each answer to what it projected instead
        of padding both with the other's defaults.
        """
        return self.model_dump(mode="json", exclude_unset=True)


class RunStatusJobView(BaseModel):
    """One job of a run, as the status and latest commands list it."""

    name: str = ""
    status: str = ""
    conclusion: str | None = None


class RunTimingsView(BaseModel):
    """How long an execution took, as ``Timings.as_dict()`` reports it."""

    job_span_seconds: float | None = None
    queue_seconds: float | None = None
    succeeded_job_span_seconds: float | None = None


class RunStatusView(BaseModel):
    """A run's status, as the CLI prints it.

    Shared by the legacy ``status`` command and the agentplane action, and by
    ``latest``: the same declared shape, so the text and JSON renderings cannot
    drift between the surfaces that answer with it.
    """

    run_id: int
    status: str = "queued"
    run_number: int | None = None
    conclusion: str | None = None
    branch: str = ""
    commit_sha: str = ""
    commit_message: str = ""
    actor: str = ""
    created_at: str | None = None
    started_at: str | None = None
    completed_at: str | None = None
    html_url: str = ""
    duration_seconds: float | None = None
    timings: RunTimingsView = Field(default_factory=RunTimingsView)
    jobs: list[RunStatusJobView] = Field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        """The wire form: the fields this caller filled, and nothing else.

        ``status`` and ``latest`` project different columns of the same run, so
        their payloads differ; ``exclude_unset`` keeps each one's shape to what
        it actually projected instead of padding it with the other's defaults.
        """
        return self.model_dump(mode="json", exclude_unset=True)


def format_trigger_result(result: TriggerResultView, fmt: str = "text") -> str:
    """Format trigger workflow result."""
    if fmt == "json":
        return json.dumps(result.as_dict(), indent=2)

    lines = [
        f"Run ID: {result.run_id}",
        f"Status: {result.status}",
        f"Message: {result.message}",
    ]
    if result.html_url:
        lines.append(f"URL: {result.html_url}")
    # Only a selective re-run fills this: the list is what this service selected,
    # and GitHub also re-runs the jobs those depend on.
    for job in result.reran_jobs:
        lines.append(f"Re-running: {job.name} ({job.conclusion})")
    return "\n".join(lines)


def format_run_status(status: RunStatusView, fmt: str = "text") -> str:
    """Format run status."""
    if fmt == "json":
        return json.dumps(status.as_dict(), indent=2)

    lines = [
        f"Run ID: {status.run_id}",
        f"Status: {status.status}",
    ]
    if status.conclusion:
        lines.append(f"Conclusion: {status.conclusion}")
    if status.branch:
        lines.append(f"Branch: {status.branch}")
    if status.duration_seconds:
        lines.append(f"Duration: {status.duration_seconds}s")
    if status.jobs:
        lines.append("")
        lines.append("Jobs:")
        for job in status.jobs:
            lines.append(f"  - {job.name}: {job.status} ({job.conclusion or 'N/A'})")
    return "\n".join(lines)
