# tests/adapters/test_cli_formatters.py
"""The text formatter keeps one record's fields together.

Regression: a dictionary whose value is a list of dictionaries was rendered by
embedding the inner multi-line text after the bullet, so the second and later
fields of every item started at column 0. A reader then could not tell whether
``private`` belonged to the repository above it or was a top-level key.
"""

from __future__ import annotations

import json

from rhosocial.github_actions_tracker.adapters.cli.formatters import (
    RunStatusJobView,
    RunStatusView,
    TriggeredJobView,
    TriggerResultView,
    format_run_status,
    format_text,
    format_trigger_result,
)


def test_list_items_indent_continuation_lines() -> None:
    data = {
        "repositories": [
            {"full_name": "owner/one", "private": False, "default_branch": "main"},
            {"full_name": "owner/two", "private": True, "default_branch": "trunk"},
        ]
    }

    rendered = format_text(data)

    assert rendered.splitlines() == [
        "repositories:",
        "  - full_name: owner/one",
        "    private: False",
        "    default_branch: main",
        "  - full_name: owner/two",
        "    private: True",
        "    default_branch: trunk",
    ]


def test_nested_dictionary_indents_its_keys() -> None:
    data = {"config": {"content_type": "json", "insecure_ssl": 0}}

    rendered = format_text(data)

    assert rendered.splitlines() == [
        "config:",
        "  content_type: json",
        "  insecure_ssl: 0",
    ]


def test_trigger_result_is_rendered_from_typed_fields() -> None:
    """The formatter reads declared attributes, not dictionary keys."""
    result = TriggerResultView(
        run_id=42,
        status="queued",
        message="Dispatched.",
        html_url="https://github.example/acme/demo/actions/runs/42",
        reran_jobs=[TriggeredJobView(name="build", conclusion="failure")],
    )

    assert format_trigger_result(result).splitlines() == [
        "Run ID: 42",
        "Status: queued",
        "Message: Dispatched.",
        "URL: https://github.example/acme/demo/actions/runs/42",
        "Re-running: build (failure)",
    ]


def test_trigger_result_json_is_only_the_fields_that_were_projected() -> None:
    """``exclude_unset`` keeps a trigger and a re-run answer to their own shapes."""
    trigger = TriggerResultView(run_id=1, status="queued", message="Dispatched.")
    rerun = TriggerResultView(
        run_id=1,
        status="queued",
        message="Re-run requested.",
        reran_jobs=[TriggeredJobView(name="build", conclusion="failure")],
    )

    trigger_payload = json.loads(format_trigger_result(trigger, "json"))
    rerun_payload = json.loads(format_trigger_result(rerun, "json"))

    assert trigger_payload == {"run_id": 1, "status": "queued", "message": "Dispatched."}
    assert rerun_payload["reran_jobs"] == [{"name": "build", "conclusion": "failure"}]
    assert "html_url" not in trigger_payload
    assert "reran_jobs" not in trigger_payload


def test_run_status_is_rendered_from_typed_fields() -> None:
    status = RunStatusView(
        run_id=7,
        status="completed",
        conclusion="success",
        branch="main",
        duration_seconds=12.5,
        jobs=[
            RunStatusJobView(name="test", status="completed", conclusion="success"),
            RunStatusJobView(name="lint", status="completed", conclusion=None),
        ],
    )

    assert format_run_status(status).splitlines() == [
        "Run ID: 7",
        "Status: completed",
        "Conclusion: success",
        "Branch: main",
        "Duration: 12.5s",
        "",
        "Jobs:",
        "  - test: completed (success)",
        # A job GitHub has not concluded yet says so rather than printing None.
        "  - lint: completed (N/A)",
    ]


def test_run_status_json_matches_its_wire_form() -> None:
    status = RunStatusView(run_id=7, status="completed", jobs=[])

    assert json.loads(format_run_status(status, "json")) == status.as_dict()
