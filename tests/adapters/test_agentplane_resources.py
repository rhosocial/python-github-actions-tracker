# tests/adapters/test_agentplane_resources.py
"""A1.3 slice 16: MCP resources through the agentplane contract.

The run-status resources used to be registered by an SDK-specific function.
They are now ActionSpecs with an ``mcp_resource`` binding; the assertions are
the URI templates the server publishes and the payload each read returns.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

from mcp.server.mcpserver import MCPServer

from rhosocial.github_actions_tracker.agentplane_app import build_application

NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)


class _Query:
    async def get_run_status_by_id(self, run_id: int):
        assert run_id == 7
        return SimpleNamespace(
            run_id=7,
            status="completed",
            conclusion="success",
            branch="main",
            commit_sha="abc",
            completed_at=NOW,
        )

    async def list_runs(self, repository: str, per_page: int = 30):
        assert repository == "acme/demo"
        assert per_page == 10
        return [
            SimpleNamespace(
                run_id=7,
                run_number=3,
                status="completed",
                conclusion="success",
                branch="main",
                created_at=NOW,
            )
        ]


def _server(query=None) -> MCPServer:
    server = MCPServer("test")
    build_application(SimpleNamespace(query=query or _Query())).mount_mcp(server)
    return server


def _templates() -> dict[str, object]:
    return {
        template.uri_template: template for template in _server()._resource_manager.list_templates()
    }


def _read(template, **params):
    """Read a resource as the operator (the transport does this in service)."""
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
    from mcp.server.auth.provider import AccessToken

    from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES

    access = AccessToken(token="t", client_id="c", scopes=sorted(SCOPES), subject="operator")
    marker = auth_context_var.set(AuthenticatedUser(access))
    try:
        return asyncio.run(template.fn(**params))
    finally:
        auth_context_var.reset(marker)


def test_resources_are_published_from_specs() -> None:
    templates = _templates()
    assert set(templates) == {
        "the tracker://runs/{run_id}/status",
        "the tracker://repositories/{repo_full_name}/runs",
    }
    assert templates["the tracker://runs/{run_id}/status"].name == "run-status"


def test_run_status_resource_reads_the_controller() -> None:
    template = _templates()["the tracker://runs/{run_id}/status"]
    payload = _read(template, run_id="7")
    assert payload["run_id"] == 7
    assert payload["status"] == "completed"
    assert payload["completed_at"] == NOW.isoformat()
    assert "hint" in payload


def test_repository_runs_resource_reads_the_controller() -> None:
    template = _templates()["the tracker://repositories/{repo_full_name}/runs"]
    payload = _read(template, repo_full_name="acme/demo")
    assert payload["repository"] == "acme/demo"
    assert payload["runs"][0]["run_id"] == 7


def test_resource_errors_are_reported_not_raised() -> None:
    class _Broken:
        async def get_run_status_by_id(self, run_id: int):
            raise RuntimeError("database down")

        async def list_runs(self, repository: str, per_page: int = 30):
            raise RuntimeError("database down")

    server = _server(_Broken())
    templates = {t.uri_template: t for t in server._resource_manager.list_templates()}
    payload = _read(templates["the tracker://runs/{run_id}/status"], run_id="7")
    assert payload["run_id"] == "7"
    assert payload["error"] == "RuntimeError: database down"
