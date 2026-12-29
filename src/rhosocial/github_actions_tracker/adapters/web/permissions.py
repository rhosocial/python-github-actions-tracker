# src/rhosocial/github_actions_tracker/adapters/web/permissions.py
"""The permission declaration page: what this service can be asked to do.

One page, generated from the same tables the tools are registered under: the
scope vocabulary, each scope's declaration (what it allows, who should hold it,
the risk and the tools that enforce it), the machine-readable manifest labels and
the systems this deployment depends on.

The page is part of the management surface: it answers a person (or an
administrator) rather than a model, and it never displays a secret or performs a
lookup. Other applications in the deployment are shown only when the deployment
publishes a registry; this application does not announce them itself.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse

from ...adapters.mcp.catalog import declarations
from ..mcp.scopes import SCOPES
from .i18n import DEFAULT_LOCALE
from .manifest import TrackerManifest
from .self_service import _app, _deny, _Pages

AccessCheck = Callable[[Request], bool]


def build_permissions_web_app(
    container: Any,
    *,
    authorize: AccessCheck | None = None,
    identity_resolver: Any = None,
    login_url: str = "",
    csrf: Any = None,
    link_prefix: str = "/admin/permissions",
    asset_base_url: str = "",
) -> FastAPI:
    """Assemble ``/admin/permissions``: the human-readable declaration."""
    prefix = link_prefix.rstrip("/")
    pages = _Pages(
        container,
        identity_resolver=identity_resolver,
        login_url=login_url,
        step_up=None,
        csrf=csrf,
        prefix=prefix,
        asset_base_url=asset_base_url,
        home=f"{prefix}/",
        nav=[
            {"label": "Tasks", "href": "/admin/tasks/"},
            {"label": "Manage", "href": "/admin/manage"},
            {"label": "Permissions", "href": f"{prefix}/"},
        ],
    )
    allowed: AccessCheck = authorize or _deny
    app = _app("GitHub Actions Tracker permissions", pages)

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request) -> HTMLResponse:
        principal = await pages.need_principal(request)
        if isinstance(principal, HTMLResponse):
            return principal
        request.state.principal = principal
        if not allowed(request):
            return pages.error(request, "forbidden", status=403)

        settings = container.settings
        manifest = TrackerManifest(settings=settings)
        locale = getattr(request.state, "locale", DEFAULT_LOCALE)
        rows = []
        for declared in declarations():
            label = manifest.permission_label(declared.scope).get(locale)
            rows.append(
                {
                    "scope": declared.scope,
                    "label": label or declared.scope,
                    "allows": declared.allows,
                    "holder": declared.holder,
                    "risk": declared.risk,
                    "enforced": declared.enforced_on,
                    "surfaces": declared.surfaces,
                }
            )

        # ``Settings.identity`` and ``Settings.service`` are declared blocks; the
        # page asks them directly instead of probing an object for attributes it
        # is guaranteed to carry.
        identity = settings.identity
        service = settings.service
        related = {
            "Issuer": identity.issuer,
            "Sign-in": service.login_url,
            "Console": "",
        }
        return pages.render(
            request,
            "permissions.html",
            active=f"{prefix}/",
            rows=rows,
            application={
                "id": "ghat",
                "purpose": (
                    "Track GitHub Actions runs, jobs and logs, and let a person "
                    "perform one bounded follow-up action in their own session."
                ),
                "base": manifest.public_base_url(),
                "scopes": len(SCOPES),
            },
            related={key: value for key, value in related.items() if value},
            other_apps=None,
        )

    return app


__all__ = ["build_permissions_web_app"]
