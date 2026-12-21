# src/rhosocial/github_actions_tracker/adapters/web/app.py
"""The browser-facing application: confirmation pages and the queue console.

One listener for the two page groups because both are the browser's: the
delegated-link confirmation page (a one-time, purpose-bound form) and the
capture-queue console (an admin view of background work). Neither is JSON, and
neither accepts the REST bearer -- the session cookie resolved by
:class:`~.session.WebSessionIdentity` is their identity, and CSRF is their
write protection.

The console is mounted under ``/admin``; the confirmation page keeps the
framework's ``/auth/delegated`` prefix, so a reverse proxy can route the two
independently if a deployment wants the console on an internal network only.

The visual shell follows the shared interaction contract
(``python-user/UI_CONTRACT.md``). This adapter is its second implementation and
keeps a local copy of the templates and stylesheet; there is no account menu
here because the web surface has no local login -- the Keycloak cookie is the
identity. The pages share the ``RHOSOCIAL_LOCALE`` cookie with the user app and
load their ``.po`` catalogs from ``adapters/web/locales``. Browser errors carry a
stable code and params (``adapters/web/errors.py``); the template translates the
code and the exception text stays in the log.
"""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from ...agentplane_app import build_delegated_web_app
from .capture import AdminCheck, build_capture_web_app

#: Where the queue console lives inside this app.
ADMIN_PREFIX = "/admin"


def create_web_app(
    container: Any,
    *,
    store: Any,
    identity_resolver: Any = None,
    authorize: AdminCheck | None = None,
    login_url: str = "",
    directory_sync_token: str = "",
    directory_sync_enabled: bool = True,
    step_up: Any = None,
    asset_base_url: str = "",
) -> FastAPI:
    """Assemble the browser-facing app.

    Args:
        container: The composition root the pages act through.
        store: The delegated-link store. Required: an in-memory store would
            make links issued by another process invisible, and the two ends
            of a link are meant to be separate processes.
        identity_resolver: Async ``request -> Principal | None``; defaults to
            nobody, which is the honest answer without a web login.
        authorize: Who may use the queue console; defaults to refusing
            everyone.
        asset_base_url: Where the shared webui stylesheets are linked from
            (``GHAT_WEB_ASSET_BASE_URL``); empty serves them locally.

    Returns:
        A FastAPI app serving the delegated pages and ``/admin/capture``.
    """
    app = build_delegated_web_app(
        container,
        store=store,
        identity_resolver=identity_resolver,
        login_url=login_url,
        directory_sync_token=directory_sync_token,
        directory_sync_enabled=directory_sync_enabled,
        asset_base_url=asset_base_url,
        **({} if step_up is None else {"step_up": step_up}),
    )
    app.mount(
        ADMIN_PREFIX,
        build_capture_web_app(
            container,
            authorize=authorize,
            link_prefix=ADMIN_PREFIX,
            asset_base_url=asset_base_url,
        ),
    )
    return app


__all__ = ["ADMIN_PREFIX", "create_web_app"]
