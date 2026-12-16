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

from agentplane_support import register_tools
from mcp.server import MCPServer
from rhosocial.agentplane import ActionContext, Principal
from rhosocial.agentplane.security.delegated.store.async_ import (
    AsyncInMemoryDelegatedLinkStore,
)

from rhosocial.github_actions_tracker.adapters.mcp.scopes import DELEGATED_SCOPE
from rhosocial.github_actions_tracker.agentplane_app import (
    DELEGATED_PURPOSES,
    CancelRunInput,
    CiStatusInput,
    ListReposInput,
    RerunRunInput,
    TriggerWorkflowInput,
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
    register_tools(recorder, container)  # type: ignore[arg-type]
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
    register_tools(recorder, container)  # type: ignore[arg-type]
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


# --- the three write tools ----------------------------------------------------


class _TriggerTokens:
    async def list_tokens(self, limit=100, offset=0):  # noqa: ANN001, ANN202
        return [{"is_active": True}]


class _TriggerService:
    def __init__(self, result) -> None:  # noqa: ANN001
        self._result = result
        self.calls: list[tuple] = []

    async def trigger_workflow(
        self, repository, workflow, ref, inputs=None, *, if_absent=False, commit_sha=None
    ):  # noqa: ANN001, ANN202
        self.calls.append(("trigger", repository, workflow, ref, if_absent, commit_sha))
        return self._result

    async def rerun_workflow(self, repository, run_id, failed_only=False):  # noqa: ANN001, ANN202
        self.calls.append(("rerun", repository, run_id, failed_only))
        return self._result

    async def cancel_run(self, repository, run_id):  # noqa: ANN001, ANN202
        self.calls.append(("cancel", repository, run_id))
        return self._result


def _trigger_container(result) -> tuple[SimpleNamespace, _TriggerService]:  # noqa: ANN001
    trigger = _TriggerService(result)
    return SimpleNamespace(token=_TriggerTokens(), trigger=trigger), trigger


def _legacy_trigger_tool(name: str, container: SimpleNamespace):
    recorder = _Recorder()
    register_tools(recorder, container)  # type: ignore[arg-type]
    return recorder.registered[name]


def _migrated_tool(name: str, container: SimpleNamespace, input_value) -> dict:  # noqa: ANN001
    application = build_application(container)
    ctx = ActionContext(
        identity=Principal("alice", frozenset({"ghat.runs:write"})),
        input=input_value,
    )

    async def run() -> dict:
        return await application.dispatch(name, ctx)

    return asyncio.run(run())


def test_trigger_workflow_action_matches_the_legacy_tool() -> None:
    from rhosocial.github_actions_tracker.views import RunView

    container, trigger = _trigger_container(RunView(run_id=90_002, status="queued", attempt=1))
    legacy = asyncio.run(
        _legacy_trigger_tool("trigger_workflow", container)(
            repository="acme/demo", workflow="ci.yml", ref="main"
        )
    )
    migrated = _migrated_tool(
        "trigger_workflow",
        container,
        TriggerWorkflowInput(repository="acme/demo", workflow="ci.yml", ref="main"),
    )
    assert migrated == legacy
    assert trigger.calls[-1] == ("trigger", "acme/demo", "ci.yml", "main", False, None)


def test_rerun_action_matches_the_legacy_tool() -> None:
    from rhosocial.github_actions_tracker.views import RunView

    container, trigger = _trigger_container(
        RunView(run_id=90_001, status="queued", attempt=2, previous_attempt=1)
    )
    legacy = asyncio.run(
        _legacy_trigger_tool("rerun_run", container)(repository="acme/demo", run_id=90_001)
    )
    migrated = _migrated_tool(
        "rerun_run", container, RerunRunInput(repository="acme/demo", run_id=90_001)
    )
    assert migrated == legacy
    assert trigger.calls[-1] == ("rerun", "acme/demo", 90_001, False)


def test_cancel_action_matches_the_legacy_tool() -> None:
    from rhosocial.github_actions_tracker.views import RunView

    container, trigger = _trigger_container(
        RunView(run_id=90_003, status="cancelled", message="requested", html_url="u")
    )
    legacy = asyncio.run(
        _legacy_trigger_tool("cancel_run", container)(repository="acme/demo", run_id=90_003)
    )
    migrated = _migrated_tool(
        "cancel_run", container, CancelRunInput(repository="acme/demo", run_id=90_003)
    )
    assert migrated == legacy
    assert trigger.calls[-1] == ("cancel", "acme/demo", 90_003)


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


def test_tool_descriptions_are_the_legacy_text() -> None:
    from rhosocial.github_actions_tracker.adapters.mcp.descriptions import TOOL_DESCRIPTIONS

    server = MCPServer("test")
    build_application(_container()).mount_mcp(server)
    for name, expected in TOOL_DESCRIPTIONS.items():
        tool = server._tool_manager.get_tool(name)
        assert tool is not None, name
        assert tool.description == expected, name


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
    """The tracker's static bearer stays the only comparison and vocabulary."""
    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser

    from rhosocial.github_actions_tracker.adapters.mcp.auth import StaticBearerCredentialSource
    from rhosocial.github_actions_tracker.adapters.mcp.scopes import SCOPES

    source = StaticBearerCredentialSource("operator-key", SCOPES)
    server = build_mcp_server(_container(), credential_source=source, auth=_auth_settings())
    tool = server._tool_manager.get_tool("ci_status")
    assert tool is not None

    access = asyncio.run(source.verify_token("operator-key"))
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


def test_delegated_tools_exist_only_with_a_store_and_wait_is_neutral() -> None:
    """No store, no tools; with one, ``wait`` needs the neutral scope."""
    without = build_application(_container())
    assert not any(action.spec.id.startswith("delegated.") for action in without.actions)

    store = AsyncInMemoryDelegatedLinkStore(usages=DELEGATED_PURPOSES.values())
    with_store = build_application(_container(), delegated_store=store)
    specs = {action.spec.id: action.spec for action in with_store.actions}

    assert {
        "delegated.request",
        "delegated.wait",
        "delegated.status",
        "repo.manage.request",
    } <= set(specs)
    assert specs["delegated.wait"].scopes == frozenset({DELEGATED_SCOPE})
    assert specs["delegated.request"].scopes == frozenset({"ghat.credentials:write"})
    assert specs["delegated.purposes"].scopes == frozenset({DELEGATED_SCOPE})
    assert specs["delegated.purposes"].mcp.tool == "delegated_purposes"
    assert specs["delegated.status"].scopes == frozenset({DELEGATED_SCOPE})
    assert specs["delegated.status"].mcp.tool == "delegated_status"
