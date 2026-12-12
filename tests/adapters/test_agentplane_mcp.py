# tests/adapters/test_agentplane_mcp.py
"""A1.3 slice: the ci_status tool through the agentplane MCP shell.

The point of the slice is equivalence: the legacy adapter and the agentplane
Action call the same ``CiStatusReporter``, so their payloads must be identical.
The shell adds declaration (ActionSpec), scope enforcement (AccessFeature) and
schema generation -- not behaviour.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

from mcp.server import MCPServer
from rhosocial.agentplane import ActionContext, Principal

from rhosocial.github_actions_tracker.adapters.mcp.tools import repository as repository_tools
from rhosocial.github_actions_tracker.adapters.mcp.tools import status as status_tools
from rhosocial.github_actions_tracker.agentplane_app import (
    CiStatusInput,
    ListReposInput,
    build_application,
    build_mcp_server,
)
from rhosocial.github_actions_tracker.views import (
    BindingSummary,
    StatusSnapshot,
    StreamHealth,
)


class _Repositories:
    async def list_repositories(self, filter=None):  # noqa: ANN001, ANN202
        return [SimpleNamespace(full_name="acme/demo", is_private=False, default_branch="main")]

    async def binding_summary(self):  # noqa: ANN202
        return BindingSummary(bound=1, anonymous=0)

    async def workflows_of(self, names):  # noqa: ANN001, ANN202
        workflow = SimpleNamespace(path=".github/workflows/ci.yml", name="CI")
        return {"acme/demo": [workflow]}


class _Tokens:
    async def list_tokens(self, limit=100, offset=0):  # noqa: ANN001, ANN202
        return [
            {
                "credential": "pat/work",
                "owner_login": "alice",
                "is_active": True,
                "expires_at": None,
                "can_write_actions": True,
            }
        ]


class _Status:
    async def snapshot(self):  # noqa: ANN202
        return StatusSnapshot(
            repository_count=1,
            runs_tracked=2,
            streams={"workflow_run": StreamHealth(event_type="workflow_run")},
            push_channel="unknown",
        )


def _container() -> SimpleNamespace:
    return SimpleNamespace(repository=_Repositories(), token=_Tokens(), status=_Status())


class _RepositoriesForListing:
    async def list_repositories(self, filter=None):  # noqa: ANN001, ANN202
        return [
            SimpleNamespace(
                full_name="acme/demo",
                is_private=False,
                default_branch="main",
                created_at=None,
            )
        ]

    async def get_repository_info(self, name):  # noqa: ANN001, ANN202
        return {
            "full_name": name,
            "owner": "acme",
            "name": "demo",
            "is_private": False,
            "default_branch": "main",
            "subscribed_at": None,
        }

    async def list_workflows(self, name):  # noqa: ANN001, ANN202
        return [
            SimpleNamespace(
                path=".github/workflows/ci.yml", name="CI", workflow_id=1, state="active"
            )
        ]

    async def refresh_workflows(self, name):  # noqa: ANN001, ANN202
        return await self.list_workflows(name)


class _Recorder:
    def __init__(self) -> None:
        self.registered: dict[str, object] = {}

    def tool(self, *, name: str, **_: object):
        def decorate(function):
            self.registered[name] = function
            return function

        return decorate


def _legacy_payload(container) -> dict:
    recorder = _Recorder()
    status_tools.register_status_tools(recorder, container)  # type: ignore[arg-type]
    return asyncio.run(recorder.registered["ci_status"](include_repositories=True))  # type: ignore[operator]


def _agentplane_payload(container) -> dict:
    application = build_application(container)
    ctx = ActionContext(
        identity=Principal("alice", frozenset({"ghat.status:read"})),
        input=CiStatusInput(),
    )

    async def run() -> dict:
        return await application.dispatch("ci_status", ctx)

    return asyncio.run(run())


def test_action_and_legacy_tool_return_the_same_payload() -> None:
    container = _container()
    assert _agentplane_payload(container) == _legacy_payload(container)


def test_list_repos_action_and_legacy_tool_agree() -> None:
    container = SimpleNamespace(repository=_RepositoriesForListing())

    recorder = _Recorder()
    repository_tools.register_repository_tools(recorder, container)  # type: ignore[arg-type]
    legacy = asyncio.run(recorder.registered["list_repos"](limit=10))  # type: ignore[operator]

    application = build_application(container)
    ctx = ActionContext(
        identity=Principal("alice", frozenset({"ghat.repos:read"})),
        input=ListReposInput(limit=10),
    )

    async def run() -> dict:
        return await application.dispatch("list_repos", ctx)

    migrated = asyncio.run(run())
    assert migrated == legacy
    assert migrated["items"][0]["full_name"] == "acme/demo"


def test_list_repos_without_its_scope_is_refused() -> None:
    from rhosocial.agentplane import PermissionDenied

    application = build_application(SimpleNamespace(repository=_RepositoriesForListing()))
    ctx = ActionContext(
        identity=Principal("alice", frozenset({"ghat.status:read"})),
        input=ListReposInput(),
    )

    async def run() -> None:
        await application.dispatch("list_repos", ctx)

    try:
        asyncio.run(run())
    except PermissionDenied as exc:
        assert "ghat.repos:read" in str(exc)
    else:  # pragma: no cover - the assertion above is the contract
        raise AssertionError("a principal without ghat.repos:read was allowed")


def test_a_principal_without_the_status_scope_is_refused() -> None:
    from rhosocial.agentplane import PermissionDenied

    application = build_application(_container())
    ctx = ActionContext(
        identity=Principal("writer", frozenset({"ghat.runs:write"})),
        input=CiStatusInput(),
    )

    async def run() -> None:
        await application.dispatch("ci_status", ctx)

    try:
        asyncio.run(run())
    except PermissionDenied as exc:
        assert "ghat.status:read" in str(exc)
    else:  # pragma: no cover - the assertion above is the contract
        raise AssertionError("a principal without ghat.status:read was allowed")


def test_missing_identity_is_refused_before_the_action() -> None:
    from rhosocial.agentplane import Unauthenticated

    application = build_application(_container())
    ctx = ActionContext(input=CiStatusInput())

    async def run() -> None:
        await application.dispatch("ci_status", ctx)

    try:
        asyncio.run(run())
    except Unauthenticated:
        pass
    else:  # pragma: no cover - the assertion above is the contract
        raise AssertionError("an anonymous caller reached the action")


def test_tool_is_registered_with_spec_schema_and_annotations() -> None:
    server = MCPServer("test")
    build_application(_container()).mount_mcp(server)
    tool = server._tool_manager.get_tool("ci_status")
    assert tool is not None
    properties = tool.parameters["properties"]
    assert properties["repository"]["type"] == "string"
    assert properties["include_repositories"]["type"] == "boolean"
    assert tool.annotations is not None
    assert tool.annotations.read_only_hint is True


def _auth_settings() -> object:
    from mcp.server.auth.settings import AuthSettings

    return AuthSettings(
        issuer_url="https://tracker.example",
        resource_server_url="https://tracker.example",
        required_scopes=[],
        validate_token_resource=False,
    )


def test_real_mcp_server_with_the_tracker_verifier() -> None:
    """The tracker's static bearer stays the only comparison; scopes are mapped."""
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

    from rhosocial.github_actions_tracker.adapters.mcp.auth import StaticBearerCredentialSource
    from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES
    from rhosocial.github_actions_tracker.agentplane_scopes import MappedScopeTokenVerifier

    source = StaticBearerCredentialSource("operator-key", SCOPES)
    server = build_mcp_server(_container(), credential_source=source, auth=_auth_settings())
    tool = server._tool_manager.get_tool("ci_status")
    assert tool is not None

    access = asyncio.run(MappedScopeTokenVerifier(source).verify_token("operator-key"))
    assert access is not None
    assert "ghat.status:read" in access.scopes
    marker = auth_context_var.set(AuthenticatedUser(access))
    try:
        payload = asyncio.run(tool.fn(include_repositories=True))
    finally:
        auth_context_var.reset(marker)
    assert payload == _legacy_payload(_container())


def test_real_mcp_server_refuses_an_unknown_key() -> None:
    from mcp.server.mcpserver.exceptions import ToolError

    from rhosocial.github_actions_tracker.adapters.mcp.auth import StaticBearerCredentialSource
    from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES

    source = StaticBearerCredentialSource("operator-key", SCOPES)
    server = build_mcp_server(_container(), credential_source=source, auth=_auth_settings())
    tool = server._tool_manager.get_tool("ci_status")
    assert tool is not None
    assert asyncio.run(source.verify_token("wrong")) is None
    try:
        asyncio.run(tool.fn())
    except ToolError as exc:
        assert "unauthorized" in str(exc)
    else:  # pragma: no cover - the assertion above is the contract
        raise AssertionError("an anonymous caller reached the action")
