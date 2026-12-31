# src/rhosocial/github_actions_tracker/adapters/web/capture.py
"""The capture-queue admin page: observe the queue and act on one row.

Why a page of its own rather than a route on the REST listener: the REST
surface authenticates a bearer header, which a browser navigating to a page
cannot send, and its JSON is not a console. The only other browser-facing app in
this repository is the delegated-link confirmation app -- a one-time, purpose-
bound flow, not an admin console -- so this is a small FastAPI app that reuses
the same web templates directory and the framework's CSRF primitives.

The page renders the shared view models (``CaptureQueueSummary`` /
``CaptureJobView``) that MCP and REST also render: one queue, one shape.

Two gates, both injected from the deployment:

* ``authorize`` decides who is an admin. There is no web login in this project
  yet, so the default refuses everyone rather than pretending the page is the
  authentication.
* the write forms are CSRF-protected by a double-submit cookie (the same
  ``CsrfConfig`` the delegated pages use): the token is not a secret, it only
  proves the form came from a page this browser loaded.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from rhosocial.agentplane.security.csrf.base import (
    CsrfConfig,
    check,
    cookie_header,
)
from rhosocial.webui import WebUIAssets

from ...controllers.capture import CaptureQueueData
from ...views import CAPTURE_STATE_NAMES
from .errors import resolve_error
from .format import install_filters
from .i18n import (
    DEFAULT_LOCALE,
    LOCALE_COOKIE,
    normalize_locale,
    resolve_locale,
    translations,
)
from .security import SecurityHeaders

#: Where this adapter's templates live; the same directory the delegated pages use.
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

#: One stylesheet for every browser page this adapter serves.
STATIC_DIR = Path(__file__).resolve().parent / "static"

#: Where the shared webui stylesheets are served inside this app. The app is
#: mounted under ``/admin``, so the browser sees this under that prefix.
WEBUI_PREFIX = "/static/webui"

#: Decides whether a request may see or change the queue. The deployment plugs
#: in its own; the default is "nobody", which is the honest answer while there
#: is no web login.
AdminCheck = Callable[[Request], bool]


def _deny(request: Request) -> bool:
    """Default admin check: no web identity, no admin."""
    return False


#: One environment per locale: the i18n extension keeps the translation
#: functions on the environment, so a shared environment would race between
#: concurrent requests in different languages.
_ENVIRONMENTS: dict[str, Environment] = {}


def _environment(locale: str) -> Environment:
    """Jinja environment over this adapter's templates for one locale."""
    environment = _ENVIRONMENTS.get(locale)
    if environment is None:
        environment = Environment(
            loader=FileSystemLoader(str(TEMPLATES_DIR)),
            autoescape=select_autoescape(["html"]),
        )
        environment.add_extension("jinja2.ext.i18n")
        environment.install_gettext_translations(translations(locale), newstyle=True)
        install_filters(environment)
        _ENVIRONMENTS[locale] = environment
    return environment


def _queue_of(container: Any) -> CaptureQueueData | None:
    """The container's queue, if this process has one."""
    return getattr(container, "capture_queue", None)


def _csrf_token(request: Request, config: CsrfConfig) -> tuple[str, dict[str, str]]:
    """The token for this page, and the header that keeps it on the browser.

    Reuses the cookie the browser already has: issuing a new one on every GET
    would invalidate a second tab's form.
    """
    existing = request.cookies.get(config.cookie_name)
    if existing:
        return existing, {}
    token = config.issue()
    return token, {"Set-Cookie": cookie_header(config, token)}


def build_capture_web_app(
    container: Any,
    *,
    authorize: AdminCheck | None = None,
    csrf: CsrfConfig | None = None,
    link_prefix: str = "",
    asset_base_url: str = "",
) -> FastAPI:
    """Assemble the admin page that lists, re-queues and drops capture rows.

    Args:
        container: The composition root; ``capture_queue`` may be absent, which
            the page reports as "not configured" rather than as an empty queue.
        authorize: Who may use the page. Defaults to refusing everyone.
        csrf: Cookie/field names; the framework default travels.
        link_prefix: Path the app is mounted under (``/admin``), used in the
            links and redirects the page renders. The routes themselves stay
            relative to the mount.
        asset_base_url: Where the shared webui stylesheets are linked from
            (``GHAT_WEB_ASSET_BASE_URL``). Empty serves them from this app.

    Returns:
        A FastAPI app serving ``GET /capture`` and the two POST forms.
    """
    prefix = link_prefix.rstrip("/")
    allowed: AdminCheck = authorize or _deny
    csrf_config = csrf or CsrfConfig()
    app = FastAPI(title="GitHub Actions Tracker capture queue", docs_url=None, redoc_url=None)
    app.mount(
        WEBUI_PREFIX,
        StaticFiles(directory=str(WebUIAssets.static_directory())),
        name="webui",
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def locale_middleware(request: Request, call_next):
        request.state.locale = resolve_locale(
            request.cookies.get(LOCALE_COOKIE), request.headers.get("accept-language")
        )
        return await call_next(request)

    # Outermost: every response, including a short-circuiting redirect, carries
    # the policy. Registered last because add_middleware prepends.
    app.add_middleware(SecurityHeaders, asset_base=asset_base_url)

    shell = {
        "static_prefix": prefix,
        "webui_base": (asset_base_url or f"{prefix}{WEBUI_PREFIX}").rstrip("/"),
        "locale_prefix": prefix,
        "home_url": f"{prefix}/capture",
        "nav": [{"label": "Capture", "href": f"{prefix}/capture", "active": True}],
    }

    def _error(
        request: Request,
        code: str,
        *,
        back_url: str | None = None,
        **params: Any,
    ) -> Response:
        locale = getattr(request.state, "locale", DEFAULT_LOCALE)
        gettext = translations(locale).gettext
        status, title, message, values = resolve_error(code, gettext, params)
        return HTMLResponse(
            _environment(locale)
            .get_template("web_error.html")
            .render(
                title=title,
                message=message,
                error_code=code,
                status=status,
                back_url=back_url,
                back_label="Back to capture queue",
                locale=locale,
                **shell,
            ),
            status_code=status,
        )

    def _refused(request: Request) -> Response:
        return _error(request, "capture.forbidden")

    @app.get("/locale/{lang}")
    async def switch_locale(request: Request, lang: str, next: str = "/") -> Response:
        locale = normalize_locale(lang)
        if locale is None:
            return _error(request, "language.unsupported")
        target = next if next.startswith("/") and not next.startswith("//") else "/"
        response = RedirectResponse(target, status_code=303)
        response.set_cookie(
            LOCALE_COOKIE,
            locale,
            max_age=365 * 24 * 3600,
            httponly=True,
            secure=request.url.scheme == "https",
            samesite="lax",
            path="/",
        )
        return response

    @app.get("/")
    async def index(request: Request) -> Response:
        """Send the mount root to the queue page.

        ``/admin/`` is this app's root, and it has no landing content of its
        own: the queue is the one page here.
        """
        return RedirectResponse(f"{request.url.path}capture", status_code=307)

    @app.get("/capture", response_class=HTMLResponse)
    async def capture_queue(request: Request, state: str | None = None) -> Response:
        """One page of the queue, with summary cards and a state filter."""
        if not allowed(request):
            return _refused(request)
        queue = _queue_of(container)
        if queue is None:
            return _error(request, "capture.not_configured")
        selected = state if state in CAPTURE_STATE_NAMES else None
        summary = await queue.summary()
        page = await queue.page(state=selected, limit=50)
        token, headers = _csrf_token(request, csrf_config)
        locale = getattr(request.state, "locale", DEFAULT_LOCALE)
        return HTMLResponse(
            _environment(locale)
            .get_template("capture_queue.html")
            .render(
                summary=summary,
                page=page,
                states=CAPTURE_STATE_NAMES,
                selected=selected,
                csrf_field=csrf_config.form_field,
                csrf_token=token,
                prefix=prefix,
                locale=locale,
                **shell,
            ),
            headers=headers,
        )

    async def _act(request: Request, job_id: int, action: str) -> Response:
        """Shared POST half: admin, CSRF, then the one queue operation."""
        if not allowed(request):
            return _refused(request)
        queue = _queue_of(container)
        if queue is None:
            return _error(request, "capture.not_configured")
        form = {key: str(value) for key, value in (await request.form()).items()}
        if not check(
            csrf_config,
            method=request.method,
            cookie=request.cookies.get(csrf_config.cookie_name),
            header=request.headers.get(csrf_config.header_name),
            form=form,
        ):
            return _error(request, "capture.csrf_invalid")
        changed = await queue.requeue(job_id) if action == "requeue" else await queue.drop(job_id)
        if not changed:
            return _error(
                request,
                "capture.not_actionable",
                job_id=job_id,
                action=action,
                back_url=f"{prefix}/capture",
            )
        return RedirectResponse(f"{prefix}/capture", status_code=303)

    @app.post("/capture/{job_id}/requeue")
    async def requeue_capture(job_id: int, request: Request) -> Response:
        """Re-open a finished row for a retry."""
        return await _act(request, job_id, "requeue")

    @app.post("/capture/{job_id}/drop")
    async def drop_capture(job_id: int, request: Request) -> Response:
        """Give up on a row (and ask a leased worker to stop)."""
        return await _act(request, job_id, "drop")

    return app


__all__ = ["AdminCheck", "TEMPLATES_DIR", "build_capture_web_app"]
