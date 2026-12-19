# tests/adapters/test_web_assets.py
"""The shared webui stylesheets: one source for the tokens and element styles.

The tracker keeps only its own layout and components; the design tokens and the
generic element styles come from ``rhosocial-webui``. By default this process
serves those two files itself (offline-first), and a deployment may point the
links at a base URL instead. These checks render the real templates and read the
real stylesheet -- no browser and no running console.
"""

from __future__ import annotations

import re
from types import SimpleNamespace

from fastapi.testclient import TestClient
from rhosocial.agentplane.security.delegated.store.async_ import (
    AsyncInMemoryDelegatedLinkStore,
)

from rhosocial.github_actions_tracker.adapters.web.app import create_web_app
from rhosocial.github_actions_tracker.adapters.web.capture import build_capture_web_app
from rhosocial.github_actions_tracker.adapters.web.security import SecurityHeaders
from rhosocial.github_actions_tracker.agentplane_app import (
    WEB_STATIC_DIR,
    WEBUI_PREFIX,
    TrackerDelegatedPages,
    _web_environment,
    build_delegated_web_app,
)
from rhosocial.github_actions_tracker.views import CaptureQueuePage, CaptureQueueSummary


class _Queue:
    """An empty queue: enough for the capture console to render."""

    async def summary(self) -> CaptureQueueSummary:
        return CaptureQueueSummary()

    async def page(
        self, *, state: str | None = None, limit: int = 50, offset: int = 0
    ) -> CaptureQueuePage:
        return CaptureQueuePage(limit=limit, offset=offset, state=state)


class _WebContainer(SimpleNamespace):
    """The web listener's container: a queue plus a readiness report."""

    async def readiness(self, surface: str = "web") -> dict:
        assert surface == "web"
        return {"ready": True, "checks": {"database": "ok"}}


def _container() -> _WebContainer:
    return _WebContainer(capture_queue=_Queue())


def _store() -> AsyncInMemoryDelegatedLinkStore:
    return AsyncInMemoryDelegatedLinkStore(usages=())


def _render_base(**context: object) -> str:
    return _web_environment("en").get_template("base.html").render(**context)


def _stylesheets(html: str) -> list[str]:
    return re.findall(r'<link rel="stylesheet" href="([^"]+)">', html)


# -- the template's load order -------------------------------------------------


def test_the_base_template_loads_tokens_then_base_then_the_app_stylesheet() -> None:
    # base.css reads the tokens and app.css adds to both, so the order is the
    # contract -- reordering them silently changes what overrides what.
    assert _stylesheets(_render_base()) == [
        f"{WEBUI_PREFIX}/tokens.css",
        f"{WEBUI_PREFIX}/base.css",
        "/static/app.css",
    ]


def test_the_shared_asset_base_is_configurable() -> None:
    links = _stylesheets(_render_base(webui_base="https://cdn.example/webui"))

    assert links == [
        "https://cdn.example/webui/tokens.css",
        "https://cdn.example/webui/base.css",
        "/static/app.css",
    ]


def test_the_local_prefix_follows_the_surface_mount() -> None:
    # The console lives under /admin, so its relative asset links do too.
    links = _stylesheets(_render_base(static_prefix="/admin"))

    assert links[0] == "/admin/static/webui/tokens.css"
    assert links[1] == "/admin/static/webui/base.css"
    assert links[2] == "/admin/static/app.css"


# -- serving -------------------------------------------------------------------


def test_the_delegated_app_serves_the_shared_stylesheets() -> None:
    app = build_delegated_web_app(_container(), store=_store())

    with TestClient(app) as client:
        tokens = client.get(f"{WEBUI_PREFIX}/tokens.css")
        base = client.get(f"{WEBUI_PREFIX}/base.css")
        own = client.get("/static/app.css")

    assert (tokens.status_code, base.status_code, own.status_code) == (200, 200, 200)
    assert "--accent" in tokens.text
    assert "box-sizing" in base.text
    assert "--accent" in own.text


def test_the_console_serves_the_shared_stylesheets_under_admin() -> None:
    app = create_web_app(_container(), store=_store(), authorize=lambda _: True)

    with TestClient(app) as client:
        page = client.get("/admin/capture")
        tokens = client.get("/admin/static/webui/tokens.css")
        base = client.get("/admin/static/webui/base.css")

    assert page.status_code == 200
    assert "/admin/static/webui/tokens.css" in page.text
    assert "/admin/static/webui/base.css" in page.text
    assert (tokens.status_code, base.status_code) == (200, 200)


def test_a_configured_base_replaces_the_local_prefix_everywhere() -> None:
    app = create_web_app(
        _container(),
        store=_store(),
        authorize=lambda _: True,
        asset_base_url="https://cdn.example/webui/",
    )

    with TestClient(app) as client:
        page = client.get("/admin/capture")

    # The trailing slash is not doubled.
    assert 'href="https://cdn.example/webui/tokens.css"' in page.text
    assert 'href="https://cdn.example/webui/base.css"' in page.text
    # The tracker's own stylesheet stays local; only the shared files move.
    assert 'href="/admin/static/app.css"' in page.text


def test_an_external_asset_base_is_admitted_by_the_content_policy() -> None:
    # A CDN base would otherwise be blocked by style-src 'self' and the page
    # would silently lose its tokens.
    app = build_capture_web_app(
        _container(),
        authorize=lambda _: True,
        asset_base_url="https://cdn.example/webui",
    )

    with TestClient(app) as client:
        policy = client.get("/capture").headers["content-security-policy"]

    assert policy == SecurityHeaders.policy("https://cdn.example/webui")
    assert "style-src 'self' https://cdn.example" in policy
    # Everything else is unchanged.
    assert "script-src 'self';" in policy


def test_the_local_asset_base_keeps_the_policy_verbatim() -> None:
    app = build_capture_web_app(_container(), authorize=lambda _: True)

    with TestClient(app) as client:
        policy = client.get("/capture").headers["content-security-policy"]

    assert policy == SecurityHeaders.CSP


def test_the_delegated_pages_carry_the_configured_base_into_their_templates() -> None:
    pages = TrackerDelegatedPages(
        _store(),
        object(),
        webui_base="https://cdn.example/webui",
    )

    html = pages._environment_for("en").get_template("base.html").render()

    assert 'href="https://cdn.example/webui/tokens.css"' in html
    assert 'href="https://cdn.example/webui/base.css"' in html


# -- the tracker's stylesheet is only the delta ---------------------------------


def test_the_app_stylesheet_no_longer_owns_the_shared_tokens() -> None:
    css = (WEB_STATIC_DIR / "app.css").read_text(encoding="utf-8")
    root = css[css.index(":root {") : css.index("}", css.index(":root {"))]

    for token in (
        "--bg:",
        "--surface:",
        "--text:",
        "--muted:",
        "--border:",
        "--accent:",
        "--radius:",
        "--radius-sm:",
        "--font:",
        "--mono:",
    ):
        assert token not in root
    # The dark palette belongs to tokens.css; a second override here would
    # drift from it.
    assert "prefers-color-scheme" not in css
    # Divergent local names were folded into the shared vocabulary.
    assert "var(--font-mono)" in css
    assert "var(--danger)" in css
    assert "var(--ok)" in css
