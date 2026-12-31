# src/rhosocial/github_actions_tracker/adapters/web/app.py
"""The browser-facing application: task pages, self-service, queue console.

One listener for the page groups because all of them are the browser's: the
shared shell from :mod:`.shell` resolves one principal per request, and each
page app enforces its own CSRF, evidence and action.

``/admin/tasks`` and ``/admin/manage`` are mounted before the capture app: Starlette
matches the first route that fits, and ``/admin`` is a prefix mount that would
otherwise swallow them.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Request
from starlette.responses import RedirectResponse

from .capture import AdminCheck, build_capture_web_app
from .permissions import build_permissions_web_app
from .self_service import build_manage_web_app, build_task_web_app
from .shell import build_web_shell

#: Where the queue console lives inside this app.
ADMIN_PREFIX = "/admin"

#: The page groups mounted under ``ADMIN_PREFIX``.
PAGE_GROUPS = (f"{ADMIN_PREFIX}/tasks", f"{ADMIN_PREFIX}/manage", f"{ADMIN_PREFIX}/permissions")


class TrailingSlashRedirect:
    """Send an unslashed page-group name to the group's own URL.

    A Starlette mount only matches with its trailing slash, and ``/admin/tasks``
    without one is otherwise a bare 404. The operator who types the name should
    land on the page, so the unslashed name is its own route.
    """

    def __init__(self, path: str) -> None:
        self._path = path.rstrip("/")

    def handler(self) -> Callable[[Request], RedirectResponse]:
        """The FastAPI endpoint for this path: a 307 that keeps the method."""

        def endpoint(request: Request) -> RedirectResponse:
            return RedirectResponse(f"{self._path}/", status_code=307)

        return endpoint


def create_web_app(
    container: Any,
    *,
    store: Any | None = None,
    task_store: Any | None = None,
    manifest: Any | None = None,
    identity_resolver: Any = None,
    authorize: AdminCheck | None = None,
    login_url: str = "",
    directory_sync_token: str = "",
    step_up: Any = None,
    asset_base_url: str = "",
    login_surface: Any = None,
) -> FastAPI:
    """Assemble the browser-facing app.

    Args:
        container: The composition root the pages act through.
        store: Ignored; kept so a caller built against the retired delegated
            pages still constructs. Task pages use ``task_store``.
        task_store: The user-task store. ``None`` keeps the task pages unmounted;
            a deployment without one still serves the manage page and the queue.
        identity_resolver: Async ``request -> Principal | None``; defaults to
            nobody, which is the honest answer without a web login.
        authorize: Who may use the self-service and queue pages; defaults to
            refusing everyone.
        login_url: Where an anonymous browser is sent.
        step_up: The evidence check the task and manage pages run before a
            sensitive write.
        asset_base_url: Where the shared stylesheets are linked from.
        login_surface: A mountable sign-in router served on this origin.

    Returns:
        A FastAPI app serving the page groups and their probes.
    """
    # A deployment that serves its own form wants anonymous pages redirected
    # into it; one that delegates the sign-in elsewhere names that URL.
    target = login_url
    if login_surface is not None and not target:
        target = login_surface.login_path

    app = build_web_shell(
        container,
        identity_resolver=identity_resolver,
        login_url=target,
        login_surface=login_surface,
        directory_sync_token=directory_sync_token,
        asset_base_url=asset_base_url,
        manifest=manifest,
    )
    if login_surface is not None:
        app.include_router(login_surface.router())

    # The page groups match only with their trailing slash; the unslashed name
    # is a route of its own so an operator who types it lands on the page.
    for group in PAGE_GROUPS:
        app.add_route(group, TrailingSlashRedirect(group).handler(), include_in_schema=False)

    if task_store is not None:
        app.mount(
            "/admin/tasks/",
            build_task_web_app(
                container,
                store=task_store,
                identity_resolver=identity_resolver,
                login_url=target,
                step_up=step_up,
                asset_base_url=asset_base_url,
            ),
        )
        app.mount(
            "/admin/manage/",
            build_manage_web_app(
                container,
                authorize=authorize,
                identity_resolver=identity_resolver,
                login_url=target,
                step_up=step_up,
                asset_base_url=asset_base_url,
            ),
        )
    app.mount(
        "/admin/permissions/",
        build_permissions_web_app(
            container,
            authorize=authorize,
            identity_resolver=identity_resolver,
            login_url=target,
            asset_base_url=asset_base_url,
        ),
    )
    app.mount(
        ADMIN_PREFIX + "/",
        build_capture_web_app(
            container,
            authorize=authorize,
            link_prefix=ADMIN_PREFIX,
            asset_base_url=asset_base_url,
        ),
    )
    return app


__all__ = ["ADMIN_PREFIX", "create_web_app"]
