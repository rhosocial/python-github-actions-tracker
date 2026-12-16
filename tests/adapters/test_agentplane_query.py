# tests/adapters/test_agentplane_query.py
"""A1.3 slice 9: the query tool group forwards identically on both paths.

The legacy thin tool and the agentplane Action both delegate to
``QueryReporter``. Faking that one seam (instead of every tracker service)
proves the wiring: same method, same arguments, no business logic in the shell.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from agentplane_support import register_tools
from rhosocial.agentplane import ActionContext, Principal

from rhosocial.github_actions_tracker.adapters.mcp.tools.query import QueryReporter
from rhosocial.github_actions_tracker.agentplane_app import build_application


class _Recorder:
    def __init__(self) -> None:
        self.registered: dict[str, object] = {}

    def tool(self, *, name: str, **_: object):
        def decorate(function):
            self.registered[name] = function
            return function

        return decorate


CASES = (
    ("find_runs", {"repository": "acme/demo", "limit": 5}),
    ("recent_runs", {"repositories": ["acme/demo"], "limit": 2}),
    ("get_run", {"run_id": 7, "include_jobs": False}),
    ("get_job", {"job_id": 8}),
    ("get_job_log", {"job_id": 8, "tail": 10}),
    ("search_job_log", {"repository": "acme/demo", "job_id": 8, "query": "boom"}),
    ("get_run_failed_logs", {"run_id": 7, "tail": 5}),
    ("wait_for_run", {"repository": "acme/demo", "run_id": 7, "timeout_seconds": 1.0}),
    ("wait_for_job", {"run_id": 7, "job_name_prefix": "test"}),
)


@pytest.mark.parametrize("method, values", CASES)
def test_both_paths_forward_the_same_arguments(monkeypatch, method, values) -> None:
    calls: list[dict] = []

    async def fake(self, **kwargs):  # noqa: ANN001, ANN202
        calls.append(kwargs)
        return {"ok": True}

    monkeypatch.setattr(QueryReporter, method, fake)

    container = SimpleNamespace()
    recorder = _Recorder()
    register_tools(recorder, container)  # type: ignore[arg-type]
    asyncio.run(recorder.registered[method](**values))  # type: ignore[operator]

    spec = next(s for s in _query_specs(container) if s.id == method)
    ctx = ActionContext(
        identity=Principal("alice", spec.scopes),
        input=spec.input(**values),
    )

    async def run() -> None:
        await build_application(container).dispatch(method, ctx)

    asyncio.run(run())
    assert len(calls) == 2
    assert calls[0] == calls[1]
    for name in values:
        assert calls[0][name] == values[name]


def _query_specs(container):
    from rhosocial.github_actions_tracker.agentplane_app import query_tool_specs

    return query_tool_specs(container)


def test_query_specs_are_read_only_and_scoped() -> None:
    container = SimpleNamespace()
    specs = _query_specs(container)
    assert {spec.id for spec in specs} == {name for name, _ in CASES}
    for spec in specs:
        assert spec.effect == "read"
        assert spec.mcp is not None and spec.mcp.read_only_hint is True
        assert spec.scopes
