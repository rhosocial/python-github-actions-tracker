# tests/adapters/test_app_manifest.py
"""The application manifest published at ``/.well-known/agent-app.json``.

The document is read by the management plane, which holds no session for this
application: the route is anonymous, answers from a document assembled at
startup, and must not name a credential. Everything it states is checked by
reading it back through the framework's own ``AppManifest`` reader, so a field
the console could not parse fails here rather than at the console.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import httpx
from rhosocial.agentplane.registry import AppManifest, AppVersion
from rhosocial.agentplane.security.delegated.store.async_ import (
    AsyncInMemoryDelegatedLinkStore,
)

from rhosocial.github_actions_tracker import __version__
from rhosocial.github_actions_tracker.adapters.mcp.scopes import (
    ADMIN_SCOPE,
    TOOL_SCOPES,
    WEBHOOK_SCOPE,
)
from rhosocial.github_actions_tracker.adapters.web.manifest import TrackerManifest
from rhosocial.github_actions_tracker.adapters.web.security import SecurityHeaders
from rhosocial.github_actions_tracker.agentplane_app import build_delegated_web_app
from rhosocial.github_actions_tracker.config import IdentitySettings, ServiceSettings

WEB = "https://tracker.example.com"
PUBLIC = "https://api.tracker.example.com"
RESOURCE = "https://mcp.tracker.example.com/mcp"
#: The values a deployment supplies to the ends the settings already name.
ENVIRON = {
    "GHAT_PUBLIC_BASE_URL": PUBLIC,
    "GHAT_RESOURCE_URL": RESOURCE,
    "GHAT_OAUTH_AUDIENCE": "ghat",
}


def _document() -> AppManifest:
    """The manifest a deployment with all three ends configured would publish."""
    settings = SimpleNamespace(
        service=ServiceSettings(
            delegated_web_url=WEB,
            api_key="ghp_do_not_publish_this",
            directory_sync_token="sync-token-do-not-publish",
        )
    )
    return TrackerManifest(settings=settings, identity=IdentitySettings.from_env(ENVIRON)).build()


def _web(*, login_url: str = "") -> Any:
    return build_delegated_web_app(
        SimpleNamespace(),
        store=AsyncInMemoryDelegatedLinkStore(usages=()),
        manifest=_document(),
        login_url=login_url,
    )


def _client(web: Any) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url="http://test")


async def test_the_manifest_is_served_without_a_session() -> None:
    async with _client(_web()) as client:
        response = await client.get(TrackerManifest.PATH)

    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("application/json")
    # The web policy covers this path like every other one, including the
    # redirect-free answer to a caller that holds no session.
    assert response.headers["content-security-policy"] == SecurityHeaders.CSP


async def test_a_configured_login_does_not_gate_the_manifest() -> None:
    """The management plane has no browser session, so the document stays open."""
    web = _web(login_url="https://login.example/auth/continue")

    async with _client(web) as client:
        response = await client.get(TrackerManifest.PATH, follow_redirects=False)

    assert response.status_code == 200, response.text


async def test_the_document_reads_back_as_an_app_manifest() -> None:
    async with _client(_web()) as client:
        response = await client.get(TrackerManifest.PATH)

    document = AppManifest.from_mapping(response.json())

    assert document.app_id == "ghat"
    assert document.name == "GitHub Actions Tracker"
    assert document.version == AppVersion.parse(__version__)
    assert document.license == "Apache-2.0"
    assert document.source == "https://github.com/rhosocial/python-github-actions-tracker"
    assert document.languages == ("en", "zh-CN", "ar", "fr", "ru", "es")
    assert document.default_language == "en"
    assert document.entry_points == {
        "web": WEB,
        "rest": f"{PUBLIC}/api/v1",
        "mcp": RESOURCE,
    }
    assert document.health == {"live": f"{WEB}/livez", "ready": f"{WEB}/readyz"}
    assert document.identity["binding"] == "token_claims"
    assert document.identity["audience"] == "ghat"
    assert document.capabilities == {"directory_snapshot": False}
    assert document.feeds == ()


async def test_the_only_card_is_a_link_to_the_web_root() -> None:
    async with _client(_web()) as client:
        response = await client.get(TrackerManifest.PATH)

    document = AppManifest.from_mapping(response.json())

    assert len(document.widgets) == 1
    widget = document.widgets[0]
    assert widget.kind == "link"
    assert widget.url == f"{WEB}/"
    assert {"en", "zh_CN"} <= set(widget.title)


async def test_every_tool_scope_becomes_a_translated_permission() -> None:
    async with _client(_web()) as client:
        response = await client.get(TrackerManifest.PATH)

    document = AppManifest.from_mapping(response.json())

    names = {permission.name for permission in document.permissions}
    assert names == set(TOOL_SCOPES.values()) | {ADMIN_SCOPE}
    # A webhook delivery credential is not a permission a role grants.
    assert WEBHOOK_SCOPE not in names
    for permission in document.permissions:
        assert permission.name.startswith(f"{document.app_id}.")
        assert {"en", "zh_CN"} <= set(permission.label)


async def test_the_document_names_no_credential() -> None:
    async with _client(_web()) as client:
        response = await client.get(TrackerManifest.PATH)

    body = json.dumps(response.json())

    # ``token_claims`` is the *name* of the binding; no field or value in the
    # document may look like a credential the caller could use.
    assert '"token"' not in body
    assert '"api_key"' not in body
    assert "secret" not in body.lower()
    assert "password" not in body.lower()
    assert "ghp_" not in body
    assert "do_not_publish" not in body


async def test_the_default_document_is_built_from_the_process_settings() -> None:
    """Without an argument the route publishes what the process knows about itself."""
    web = build_delegated_web_app(
        SimpleNamespace(),
        store=AsyncInMemoryDelegatedLinkStore(usages=()),
    )

    async with _client(web) as client:
        response = await client.get(TrackerManifest.PATH)

    assert response.status_code == 200, response.text
    document = AppManifest.from_mapping(response.json())
    assert document.app_id == "ghat"
    assert document.languages == ("en", "zh-CN", "ar", "fr", "ru", "es")
