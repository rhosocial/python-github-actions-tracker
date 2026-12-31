# src/rhosocial/github_actions_tracker/adapters/web/self_service.py
"""The browser's self-service pages: one task, its inbox, and the manage page.

One idea on every route: the person acts in their own session, on this
application's origin.

* the inbox lists this subject's waiting tasks and the ones that expired within
  the last day, so "I opened it too late" has an answer;
* one task shows the agent's stated reason (labelled unverified), the read-only
  target, the form the action needs and a decline button;
* completing runs the action here, with the same controllers the MCP tools use;
* the manage page is self-service: the person's PATs and repositories, each
  form one action on one target.

The pages grant nothing. Completion is decided by the action's own validation
and the person's session; a sensitive action asks for evidence before anything
is written; the secret is typed here and never leaves.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from fastapi import FastAPI, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from pydantic import SecretStr
from rhosocial.agentplane import ActionContext
from rhosocial.agentplane.security.csrf.base import CsrfConfig, check, cookie_header
from rhosocial.webui import WebUIAssets

from ...authorization.identity import identity_key
from ...controllers.user_task import AsyncUserTaskStore, TaskView
from ..mcp.scopes import CREDENTIAL_SCOPE, REPOSITORY_WRITE_SCOPE
from ..web.capture import STATIC_DIR, TEMPLATES_DIR, WEBUI_PREFIX
from .errors import resolve_error
from .format import install_filters
from .i18n import DEFAULT_LOCALE, LOCALE_COOKIE, resolve_locale, translations
from .security import SecurityHeaders

IdentityResolver = Callable[[Request], Any]
AccessCheck = Callable[[Request], bool]

_ENVIRONMENTS: dict[str, Environment] = {}


def _environment(locale: str) -> Environment:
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


def _deny(request: Request) -> bool:
    return False


class _Pages:
    """The shell, CSRF and identity plumbing the two page groups share."""

    def __init__(
        self,
        container: Any,
        *,
        identity_resolver: IdentityResolver | None,
        login_url: str,
        step_up: Callable[[ActionContext], Any] | None,
        csrf: CsrfConfig | None,
        prefix: str,
        asset_base_url: str,
        home: str,
        nav: list[dict[str, Any]],
    ) -> None:
        self.container = container
        self.resolver = identity_resolver
        self.login_url = login_url
        self.step_up = step_up
        self.csrf = csrf or CsrfConfig()
        self.prefix = prefix.rstrip("/")
        self.asset_base_url = asset_base_url
        self.home = home
        self.nav = nav

    # -- shell -----------------------------------------------------------------

    def _shell(self, active: str) -> dict[str, Any]:
        return {
            "static_prefix": self.prefix,
            "webui_base": (self.asset_base_url or f"{self.prefix}{WEBUI_PREFIX}").rstrip("/"),
            "locale_prefix": self.prefix,
            "home_url": self.home,
            "nav": [dict(item, active=item["href"] == active) for item in self.nav],
        }

    def render(
        self,
        request: Request,
        template: str,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        active: str = "",
        **context: Any,
    ) -> HTMLResponse:
        locale = getattr(request.state, "locale", DEFAULT_LOCALE)
        page = (
            _environment(locale)
            .get_template(template)
            .render(
                locale=locale,
                gettext=translations(locale).gettext,
                **self._shell(active),
                **context,
            )
        )
        return HTMLResponse(page, status_code=status, headers=headers)

    def error(
        self, request: Request, code: str, *, status: int | None = None, **params: Any
    ) -> HTMLResponse:
        """Render one structured error page for a stable code.

        ``status`` overrides the code's declared status when a caller has a
        reason to say something different; a code with no declaration still
        falls back to the internal-error page, reference and all.
        """
        locale = getattr(request.state, "locale", DEFAULT_LOCALE)
        resolved, title, message, _values = resolve_error(
            code, translations(locale).gettext, params
        )
        final = resolved if status is None else status
        page = (
            _environment(locale)
            .get_template("web_error.html")
            .render(
                locale=locale,
                gettext=translations(locale).gettext,
                title=title,
                message=message,
                status=final,
                **self._shell(""),
            )
        )
        return HTMLResponse(page, status_code=final)

    # -- identity --------------------------------------------------------------

    async def principal(self, request: Request) -> Any | None:
        if self.resolver is None:
            return None
        return await self.resolver(request)

    async def user_id(self, principal: Any) -> int | None:
        key = identity_key(principal)
        if key is None:
            return None
        directory = getattr(self.container, "directory", None)
        if directory is None:
            return None
        user = await directory.resolve(key.issuer, key.subject)
        return getattr(user, "id", None)

    def redirect_to_login(self, request: Request) -> RedirectResponse:
        target = f"{self.login_url}?next={request.url.path}"
        return RedirectResponse(target, status_code=303)

    def csrf_token(self, request: Request) -> tuple[str, dict[str, str]]:
        existing = request.cookies.get(self.csrf.cookie_name)
        if existing:
            return existing, {}
        token = self.csrf.issue()
        return token, {"Set-Cookie": cookie_header(self.csrf, token)}

    # -- guards ----------------------------------------------------------------

    def csrf_ok(self, request: Request, submitted: str) -> bool:
        return check(
            self.csrf,
            method="POST",
            cookie=request.cookies.get(self.csrf.cookie_name),
            form={self.csrf.form_field: submitted},
        )

    async def need_principal(self, request: Request) -> Any | HTMLResponse:
        principal = await self.principal(request)
        if principal is None:
            if self.login_url:
                return self.redirect_to_login(request)
            return self.error(request, "unauthenticated", status=401)
        return principal

    async def evidence(
        self, request: Request, principal: Any
    ) -> HTMLResponse | RedirectResponse | None:
        """The provider's answer for a sensitive write, or ``None`` when enough."""
        if self.step_up is None:
            return None
        ctx = ActionContext(identity=principal)
        try:
            await self.step_up(ctx)
        except Exception as exc:  # noqa: BLE001 - the framework's own refusal type
            redirect = str(getattr(exc, "details", {}).get("redirect_url", "") or "")
            if redirect:
                return RedirectResponse(redirect, status_code=303)
            return self.error(request, "reauthentication_required", status=403)
        return None


def _app(name: str, pages: _Pages, *, authorize: AccessCheck | None = None) -> FastAPI:
    """A small page app: locale + security headers + the shared static mount."""
    app = FastAPI(title=name, docs_url=None, redoc_url=None)
    app.mount(
        WEBUI_PREFIX, StaticFiles(directory=str(WebUIAssets.static_directory())), name="webui"
    )
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def locale_middleware(request: Request, call_next):
        request.state.locale = resolve_locale(
            request.cookies.get(LOCALE_COOKIE), request.headers.get("accept-language")
        )
        return await call_next(request)

    app.add_middleware(SecurityHeaders, asset_base=pages.asset_base_url)
    return app


def _task_outcome(exc: Exception) -> dict[str, Any]:
    """A failed action's outcome: a stable code and a bounded explanation."""
    code = str(getattr(exc, "code", "") or type(exc).__name__)
    message = str(exc)[:512]
    return {"status": "failed", "error_code": code, "message": message}


async def _run_task_async(
    container: Any, task: TaskView, principal: Any, form: dict[str, str]
) -> Any:
    """The awaited half of :func:`_run_task` (one place constructs the input)."""
    from ...agentplane_app import (
        AddPat,
        AddPatInput,
        ManageRepositories,
        ManageRepositoriesInput,
        UpdatePat,
        UpdatePatInput,
    )

    subject = str(principal.subject)
    target = dict(task.target)
    ctx = ActionContext(identity=principal)
    if task.action_id in ("pat_add", "pat_update"):
        token = str(form.get("token") or "")
        if not token:
            raise ValueError("the token is required")
        name = str(target.get("credential_name") or "")
        if task.action_id == "pat_add":
            ctx.input = AddPatInput(user=subject, name=name, token=SecretStr(token))
            return await AddPat(container).run(ctx)
        ctx.input = UpdatePatInput(user=subject, name=name, token=SecretStr(token))
        return await UpdatePat(container).run(ctx)
    operation = "register" if task.action_id == "repo_register" else "unregister"
    repository = str(target.get("repository") or "")
    ctx.input = ManageRepositoriesInput(user=subject, operation=operation, repository=repository)
    return await ManageRepositories(container).run(ctx)


def build_task_web_app(
    container: Any,
    *,
    store: AsyncUserTaskStore,
    identity_resolver: IdentityResolver | None = None,
    login_url: str = "",
    step_up: Callable[[ActionContext], Any] | None = None,
    csrf: CsrfConfig | None = None,
    link_prefix: str = "/admin/tasks",
    asset_base_url: str = "",
) -> FastAPI:
    """The task pages: inbox, one task, complete and decline."""
    prefix = link_prefix.rstrip("/")
    pages = _Pages(
        container,
        identity_resolver=identity_resolver,
        login_url=login_url,
        step_up=step_up,
        csrf=csrf,
        prefix=prefix,
        asset_base_url=asset_base_url,
        home=f"{prefix}/",
        nav=[
            {"label": "Tasks", "href": f"{prefix}/"},
            {"label": "Manage", "href": "/admin/manage"},
            {"label": "Permissions", "href": "/admin/permissions"},
        ],
    )
    # ``home`` is the inbox itself; the header link may point at this mount.
    pages.home = f"{prefix}/"
    app = _app("GitHub Actions Tracker tasks", pages)

    @app.get("/", response_class=HTMLResponse)
    async def inbox(request: Request):
        principal = await pages.need_principal(request)
        if isinstance(principal, HTMLResponse):
            return principal
        tasks = await store.list_for(str(principal.subject))
        token, headers = pages.csrf_token(request)
        return pages.render(
            request,
            "task_inbox.html",
            headers=headers,
            active=f"{prefix}/",
            tasks=tasks,
            csrf_token=token,
            csrf_field=pages.csrf.form_field,
        )

    @app.get("/{uuid}", response_class=HTMLResponse)
    async def one(request: Request, uuid: str):
        principal = await pages.need_principal(request)
        if isinstance(principal, HTMLResponse):
            return principal
        view = await store.load(uuid, subject=str(principal.subject))
        if view is None:
            return pages.error(request, "task_not_found", status=404)
        token, headers = pages.csrf_token(request)
        return pages.render(
            request,
            "task.html",
            headers=headers,
            active=f"{prefix}/",
            task=view,
            terminal=view.state != "pending",
            needs_secret=view.action_id in ("pat_add", "pat_update"),
            csrf_token=token,
            csrf_field=pages.csrf.form_field,
        )

    @app.post("/{uuid}/complete", response_class=HTMLResponse)
    async def complete(
        request: Request,
        uuid: str,
        csrf_token: str = Form(...),
        token: str = Form(""),
    ):
        if not pages.csrf_ok(request, csrf_token):
            return pages.error(request, "csrf_mismatch", status=403)
        principal = await pages.need_principal(request)
        if isinstance(principal, HTMLResponse):
            return principal
        view = await store.load(uuid, subject=str(principal.subject))
        if view is None:
            return pages.error(request, "task_not_found", status=404)
        if view.state != "pending":
            return pages.render(
                request,
                "task.html",
                active=f"{prefix}/",
                task=view,
                terminal=True,
                needs_secret=False,
                csrf_token="",
                csrf_field=pages.csrf.form_field,
            )
        refusal = await pages.evidence(request, principal)
        if refusal is not None:
            return refusal
        required = (
            CREDENTIAL_SCOPE
            if view.action_id in ("pat_add", "pat_update")
            else REPOSITORY_WRITE_SCOPE
        )
        if not principal.has_scope(required):
            return pages.error(request, "forbidden", status=403)
        try:
            await _run_task_async(container, view, principal, {"token": token})
        except Exception as exc:  # noqa: BLE001 - mapped to the task's outcome
            outcome = _task_outcome(exc)
        else:
            outcome = {"status": "succeeded"}
        completed = await store.complete(uuid, subject=str(principal.subject), outcome=outcome)
        if not completed:
            return pages.error(request, "task_not_live", status=409)
        view = await store.load(uuid, subject=str(principal.subject))
        return pages.render(
            request,
            "task.html",
            active=f"{prefix}/",
            task=view,
            terminal=True,
            needs_secret=False,
            csrf_token="",
            csrf_field=pages.csrf.form_field,
        )

    @app.post("/{uuid}/decline", response_class=HTMLResponse)
    async def decline(
        request: Request,
        uuid: str,
        csrf_token: str = Form(...),
    ):
        if not pages.csrf_ok(request, csrf_token):
            return pages.error(request, "csrf_mismatch", status=403)
        principal = await pages.need_principal(request)
        if isinstance(principal, HTMLResponse):
            return principal
        view = await store.load(uuid, subject=str(principal.subject))
        if view is None:
            return pages.error(request, "task_not_found", status=404)
        declined = await store.decline(uuid, subject=str(principal.subject))
        if not declined:
            return pages.error(request, "task_not_live", status=409)
        view = await store.load(uuid, subject=str(principal.subject))
        return pages.render(
            request,
            "task.html",
            active=f"{prefix}/",
            task=view,
            terminal=True,
            needs_secret=False,
            csrf_token="",
            csrf_field=pages.csrf.form_field,
        )

    return app


def build_manage_web_app(
    container: Any,
    *,
    authorize: AccessCheck | None = None,
    identity_resolver: IdentityResolver | None = None,
    login_url: str = "",
    step_up: Callable[[ActionContext], Any] | None = None,
    csrf: CsrfConfig | None = None,
    link_prefix: str = "/admin/manage",
    asset_base_url: str = "",
) -> FastAPI:
    """The self-service page: PATs and repositories, one form per action."""
    prefix = link_prefix.rstrip("/")
    pages = _Pages(
        container,
        identity_resolver=identity_resolver,
        login_url=login_url,
        step_up=step_up,
        csrf=csrf,
        prefix=prefix,
        asset_base_url=asset_base_url,
        home=f"{prefix}/",
        nav=[
            {"label": "Tasks", "href": "/admin/tasks/"},
            {"label": "Manage", "href": f"{prefix}/"},
            {"label": "Permissions", "href": "/admin/permissions"},
        ],
    )
    allowed: AccessCheck = authorize or _deny
    app = _app("GitHub Actions Tracker manage", pages)

    async def _entries(principal: Any) -> tuple[list[dict[str, Any]], list[str], int | None]:
        user_id = await pages.user_id(principal)
        if user_id is None:
            return [], [], None
        tokens = await container.token.list_tokens_for_user(user_id)
        directory = getattr(container, "directory", None)
        repositories = await directory.list_for_user(user_id) if directory is not None else []
        return (
            [{"name": record.get("name")} for record in tokens],
            [str(getattr(repo, "full_name", repo)) for repo in repositories],
            user_id,
        )

    def _page(request: Request, entries, message: str = "", error: str = "") -> HTMLResponse:
        token, headers = pages.csrf_token(request)
        return pages.render(
            request,
            "manage.html",
            headers=headers,
            active=f"{prefix}/",
            credentials=entries[0],
            repositories=entries[1],
            message=message,
            error=error,
            csrf_token=token,
            csrf_field=pages.csrf.form_field,
        )

    @app.get("/", response_class=HTMLResponse)
    async def index(request: Request):
        principal = await pages.need_principal(request)
        if isinstance(principal, HTMLResponse):
            return principal
        request.state.principal = principal
        if not allowed(request):
            return pages.error(request, "forbidden", status=403)
        return _page(request, await _entries(principal))

    @app.post("/pat", response_class=HTMLResponse)
    async def pat(
        request: Request,
        csrf_token: str = Form(...),
        mode: str = Form(...),
        name: str = Form(...),
        token: str = Form(...),
    ):
        if not pages.csrf_ok(request, csrf_token):
            return pages.error(request, "csrf_mismatch", status=403)
        principal = await pages.need_principal(request)
        if isinstance(principal, HTMLResponse):
            return principal
        request.state.principal = principal
        if not allowed(request):
            return pages.error(request, "forbidden", status=403)
        refusal = await pages.evidence(request, principal)
        if refusal is not None:
            return refusal
        if not principal.has_scope(CREDENTIAL_SCOPE):
            return pages.error(request, "forbidden", status=403)
        user_id = await pages.user_id(principal)
        try:
            if mode == "add":
                await container.token.add_token_for_user(user_id=user_id, name=name, token=token)
            else:
                await container.token.rotate_token_for_user(name, token, user_id=user_id)
        except Exception as exc:  # noqa: BLE001 - shown as a stable reason
            return _page(request, await _entries(principal), error=str(exc)[:512])
        return _page(request, await _entries(principal), message="saved")

    @app.post("/repo", response_class=HTMLResponse)
    async def repo(
        request: Request,
        csrf_token: str = Form(...),
        operation: str = Form(...),
        repository: str = Form(...),
    ):
        if not pages.csrf_ok(request, csrf_token):
            return pages.error(request, "csrf_mismatch", status=403)
        principal = await pages.need_principal(request)
        if isinstance(principal, HTMLResponse):
            return principal
        request.state.principal = principal
        if not allowed(request):
            return pages.error(request, "forbidden", status=403)
        refusal = await pages.evidence(request, principal)
        if refusal is not None:
            return refusal
        if not principal.has_scope(REPOSITORY_WRITE_SCOPE):
            return pages.error(request, "forbidden", status=403)
        user_id = await pages.user_id(principal)
        directory = getattr(container, "directory", None)
        try:
            if operation == "register":
                await directory.register(user_id, repository)
            else:
                await directory.unregister(user_id, repository)
        except Exception as exc:  # noqa: BLE001 - shown as a stable reason
            return _page(request, await _entries(principal), error=str(exc)[:512])
        return _page(request, await _entries(principal), message="saved")

    return app


__all__ = ["build_task_web_app", "build_manage_web_app"]
