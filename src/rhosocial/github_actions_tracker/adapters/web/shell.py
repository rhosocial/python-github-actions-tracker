# src/rhosocial/github_actions_tracker/adapters/web/shell.py
"""The web listener's shell: static assets, locale, one principal, probes.

The pages live in their own apps (tasks, manage, capture); this module owns the
parts every browser request shares: the design system, the locale, one
principal resolved once per request, the anonymous-to-login redirect, the
health probes, the application manifest and the directory-sync endpoint.

Nothing here decides anything about a request beyond "who is this". A page
still asks for evidence, checks CSRF and enforces its own action.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from rhosocial.agentplane.shell.web.assets import AgentplaneAssets
from rhosocial.webui import WebUIAssets

from ... import __version__
from ...authorization.identity import identity_key
from ...build import build_info
from ...config import get_settings
from ..web.i18n import LOCALE_COOKIE, resolve_locale
from .manifest import TrackerManifest
from .security import SecurityHeaders

#: Where the shared design system is served inside this process.
WEBUI_PREFIX = "/static/webui"
#: This adapter's own static directory.
STATIC_DIR = Path(__file__).resolve().parent / "static"

IdentityResolver = Callable[[Request], Any]


async def _active_user(directory: Any, issuer: str, subject: str) -> Any:
    """Resolve an identity and refuse a locally disabled row."""
    from rhosocial.agentplane.errors import Unauthenticated

    user = await directory.resolve(issuer, subject)
    if getattr(user, "is_disabled", False):
        raise Unauthenticated("this identity is disabled")
    return user


def build_web_shell(
    container: Any,
    *,
    identity_resolver: IdentityResolver | None = None,
    login_url: str = "",
    login_surface: Any | None = None,
    directory_sync_token: str = "",
    asset_base_url: str = "",
    manifest: Any | None = None,
) -> FastAPI:
    """Assemble the browser listener's shared shell.

    Args:
        container: The composition root: probes ask it for readiness, the
        principal middleware asks its directory whether an account is disabled.
        identity_resolver: Async ``request -> Principal | None``; ``None``
        resolves nobody, which is the honest answer without a sign-in.
        login_url: Where an anonymous browser is sent. A relative URL is this
        process's own form (``next`` stays a path); an absolute one is the
        user app's ``/auth/continue``. Empty keeps anonymous pages anonymous.
        login_surface: A mountable sign-in router served on this origin when the
        deployment owns the login (``local`` mode).
        directory_sync_token: Shared secret for the user app's enable/disable
        push; empty disables the endpoint.
        asset_base_url: Where the shared stylesheets are linked from; empty
        means this process serves them.
    """
    app = FastAPI(title="GitHub Actions Tracker Web", docs_url=None, redoc_url=None)
    app.mount(
        WEBUI_PREFIX,
        StaticFiles(directory=str(WebUIAssets.static_directory())),
        name="webui",
    )
    app.mount(
        AgentplaneAssets.PREFIX,
        StaticFiles(directory=str(AgentplaneAssets.DIRECTORY)),
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")
    if login_surface is not None:
        login_surface.mount_assets(app)

    @app.middleware("http")
    async def attach_locale(request: Request, call_next):
        request.state.locale = resolve_locale(
            request.cookies.get(LOCALE_COOKIE), request.headers.get("accept-language")
        )
        return await call_next(request)

    public_paths = frozenset({"/livez", "/readyz", "/health", "/healthz", TrackerManifest.PATH})
    if login_surface is not None:
        public_paths = public_paths | {
            login_surface.login_path,
            login_surface.logout_path,
        }
    directory_sync_path = "/internal/users/status"
    resolve = identity_resolver

    @app.middleware("http")
    async def attach_principal(request: Request, call_next):
        """Resolve the browser's principal once per request, and route anonymous."""
        path = request.url.path
        if path in public_paths or path == directory_sync_path or path.startswith("/static"):
            return await call_next(request)
        if resolve is not None:
            principal = await resolve(request)
            if principal is not None:
                key = identity_key(principal)
                directory = getattr(container, "directory", None)
                if key is not None and directory is not None:
                    try:
                        user = await _active_user(directory, key.issuer, key.subject)
                        if getattr(user, "is_disabled", False):
                            principal = None
                    except Exception:  # noqa: BLE001 - fail closed on a status lookup
                        principal = None
            request.state.principal = principal
        if login_url and getattr(request.state, "principal", None) is None:
            from urllib.parse import quote

            if login_url.startswith("/"):
                target = str(request.url.path)
                if request.url.query:
                    target = f"{target}?{request.url.query}"
            else:
                target = str(request.url)
            separator = "&" if "?" in login_url else "?"
            return RedirectResponse(
                f"{login_url}{separator}next={quote(target, safe='')}",
                status_code=303,
            )
        return await call_next(request)

    stamp = getattr(getattr(container, "settings", None), "build", None) or get_settings().build

    @app.get("/livez")
    async def livez() -> dict:
        """Liveness: the process is running; no I/O at all."""
        return {
            "status": "alive",
            "version": __version__,
            "build": build_info(stamp).as_dict(),
        }

    @app.get("/readyz")
    @app.get("/health")
    @app.get("/healthz")
    async def readyz() -> JSONResponse:
        """Readiness: this web listener can answer -- today, the database."""
        report = await container.readiness(surface="web")
        ready = bool(report["ready"])
        return JSONResponse(
            status_code=200 if ready else 503,
            content={
                "status": "ready" if ready else "not_ready",
                "version": __version__,
                "build": build_info(stamp).as_dict(),
                "checks": report["checks"],
            },
        )

    document = manifest if manifest is not None else TrackerManifest().build()

    @app.get(TrackerManifest.PATH, include_in_schema=False)
    async def agent_app_manifest() -> JSONResponse:
        """What the management plane may know about this application."""
        return JSONResponse(document.to_mapping())

    @app.post(directory_sync_path, include_in_schema=False)
    async def sync_local_user_status(request: Request) -> Response:
        """Receive a local enable/disable change from the user application."""
        import hmac

        if not directory_sync_token:
            return JSONResponse(
                status_code=503, content={"error": "directory sync is not configured"}
            )
        provided = request.headers.get("x-directory-token", "")
        if not hmac.compare_digest(provided, directory_sync_token):
            return JSONResponse(status_code=403, content={"error": "forbidden"})
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001 - malformed JSON is a client error
            return JSONResponse(status_code=400, content={"error": "invalid JSON"})
        issuer = body.get("issuer") if isinstance(body, dict) else None
        subject = body.get("subject") if isinstance(body, dict) else None
        disabled = body.get("disabled") if isinstance(body, dict) else None
        reason = body.get("reason") if isinstance(body, dict) else None
        if (
            not isinstance(issuer, str)
            or not subject
            or not isinstance(subject, str)
            or not isinstance(disabled, bool)
            or (reason is not None and not isinstance(reason, str))
        ):
            return JSONResponse(
                status_code=400, content={"error": "issuer, subject, disabled"}
            )
        directory = getattr(container, "directory", None)
        if directory is None:
            return JSONResponse(status_code=503, content={"error": "no directory"})
        user = await directory.set_disabled(
            issuer, subject, disabled=disabled, reason=reason
        )
        return JSONResponse(
            status_code=200, content={"id": getattr(user, "id", None), "disabled": disabled}
        )

    app.add_middleware(SecurityHeaders, asset_base=asset_base_url)
    return app


__all__ = ["STATIC_DIR", "WEBUI_PREFIX", "build_web_shell"]
