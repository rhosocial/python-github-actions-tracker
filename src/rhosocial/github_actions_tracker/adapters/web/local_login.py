# src/rhosocial/github_actions_tracker/adapters/web/local_login.py
"""The standalone sign-in form on this process's own web origin.

``user_app`` signs browsers in and hands the tracker a Keycloak session cookie.
A standalone deployment has no such application: the tracker *is* the origin,
so it mounts the library's login router itself, writes its own host-only cookie,
and verifies that cookie on every page request.

Three things are deliberately not duplicated here:

* the form, its CSRF double submit, the six-language copy and the signed
  cookie format belong to ``rhosocial.user.identity.web`` / ``.session`` --
  every application that mounts the surface serves the same page and the same
  refusal codes;
* the tables behind it belong to :mod:`models.impl.postgres.identity`;
* the database checks belong to
  :class:`~rhosocial.github_actions_tracker.authorization.local.LocalIdentity`,
  which owns the one account source and the one token verifier.

What this adapter owns is the *host* half: which template directory renders the
page, which cookie names and flags this deployment uses, and how a verified
session becomes the principal the existing web middleware publishes.  The
privilege model is the standalone one: a signed-in local user holds this
deployment's whole scope vocabulary, because a single-user installation has one
role.  Per-user row access (registered repositories) is still resolved through
the tracker's directory, keyed on ``(local, <user id>)``.
"""

from __future__ import annotations

import importlib
from pathlib import Path
from typing import Any

from rhosocial.agentplane.security import SELF_ISSUED, Principal

from ...authorization.local import LOCAL_ISSUER
from ...config import LocalIdentitySettings
from ..mcp.scopes import SCOPES
from .format import install_filters
from .i18n import LOCALE_COOKIE, translations

#: This adapter's own shell, the same directory the confirmation pages use.
TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"

#: The base shell the login page extends.  The library ships the form; the
#: tracker's shell supplies the top bar, the language switcher and the
#: stylesheet links, exactly as it does for the confirmation pages.
BASE_TEMPLATE = "base.html"

#: Where this deployment serves the form and its submission.
LOGIN_PATH = "/auth/login"
LOGOUT_PATH = "/auth/logout"

#: The one module that owns the form and its value objects.  Imported
#: dynamically so the optional dependency stays visible as optional.
LOGIN_MODULE = "rhosocial.user.identity.web"


def _templates_for_locale(locale: str) -> Any:
    """One ``Jinja2Templates`` per locale, with the tracker's shell translated.

    The library prepends its own template directory, so the page it ships wins
    over any host file with the same name while ``base.html`` still comes from
    here.  A fresh environment per call keeps two readers in different
    languages from sharing one ``gettext`` installation.
    """
    from fastapi.templating import Jinja2Templates

    templates = Jinja2Templates(directory=[str(TEMPLATES_DIR)])
    environment = templates.env
    environment.add_extension("jinja2.ext.i18n")
    environment.install_gettext_translations(translations(locale), newstyle=True)
    install_filters(environment)
    return templates


class _LoginSeams:
    """The login surface's database questions, inside the identity's scope.

    The library ships the two implementations (``user_infos.username`` lookup
    and ``password_auths`` verification, including the constant-cost refusal of
    an unknown username); this class only wraps them so each runs inside the
    connection scope that binds the identity models to the process pool.
    """

    def __init__(self, local: Any) -> None:
        self._local = local

    async def find_user(self, username: str) -> Any:
        web = importlib.import_module(LOGIN_MODULE)
        return await self._local.within_connection(
            web.LocalProfileUsernameLookup().find_user, username
        )

    async def check(self, user: Any, password: str) -> bool:
        web = importlib.import_module(LOGIN_MODULE)
        return bool(
            await self._local.within_connection(web.LocalPasswordCheck().check, user, password)
        )

    async def refuse(self, password: str) -> None:
        web = importlib.import_module(LOGIN_MODULE)
        await web.LocalPasswordCheck().refuse(password)


class LocalWebLogin:
    """The mounted login surface and the session resolver beside it.

    Args:
        local: The process's
            :class:`~rhosocial.github_actions_tracker.authorization.local.LocalIdentity`.
        settings: The process settings, which own every cookie value.
    """

    def __init__(self, *, local: Any, settings: Any) -> None:
        self._local = local
        self._settings = settings
        self._cookie_name = settings.local_identity.session_cookie
        self._surface = self._build_surface()

    @classmethod
    def from_container(cls, container: Any) -> LocalWebLogin | None:
        """The login this deployment mounts, or ``None`` under ``agentplane``.

        The console deployment has the user app's sign-in, so it mounts none.
        A ``local`` deployment always has a facade -- assembly refuses one with
        no session secret -- so the absence here is only the other identity
        system.
        """
        local = getattr(container, "local_identity", None)
        if local is None:
            return None
        settings = getattr(container, "settings", None)
        if settings is None:
            return None
        return cls(local=local, settings=settings)

    @property
    def surface(self) -> Any:
        """The library's ``LocalLoginSurface`` (a mountable router)."""
        return self._surface

    @property
    def login_path(self) -> str:
        """Where the form lives; the web middleware redirects here."""
        return LOGIN_PATH

    @property
    def logout_path(self) -> str:
        """Where the CSRF-protected sign-out lives."""
        return LOGOUT_PATH

    @property
    def cookie_name(self) -> str:
        """The host-only session cookie this deployment writes and reads."""
        return self._cookie_name

    def mount_assets(self, app: Any) -> None:
        """Serve the shared design system from this process.

        A no-op when the web application already mounts ``/static/webui``
        (this one does); kept so a host assembled differently still renders
        the page without reaching the network.
        """
        self._surface.mount_assets(app)

    def router(self) -> Any:
        """The ``APIRouter`` to include on the web application."""
        return self._surface.router

    async def resolve(self, request: Any) -> Principal | None:
        """Turn the browser's signed cookie into a principal, or ``None``.

        The cookie is *not* trusted on its own: the library's session verifier
        re-reads ``users.session_epoch`` and ``user_infos.status`` through the
        identity facade on every request, so a disabled account or a password
        change refuses the cookie immediately.
        """
        cookie = request.cookies.get(self._cookie_name, "")
        if not cookie:
            return None
        session = await self._local.verify_session(cookie)
        if session is None:
            return None
        return Principal(
            subject=str(session.user_id),
            scopes=frozenset(SCOPES),
            client_id=SELF_ISSUED,
            issuer=LOCAL_ISSUER,
            # The local analogue of the JWT's ``auth_time``: when this session
            # was signed in. The framework's evidence check reads the same
            # claim for both identity systems, so a sensitive action asks a
            # stale local session to sign in again instead of refusing forever.
            claims={"auth_time": int(session.issued_at)},
        )

    def _build_surface(self) -> Any:
        """Construct the library's surface from this deployment's values."""
        web = importlib.import_module(LOGIN_MODULE)
        attributes = self._settings.local_identity
        seams = _LoginSeams(self._local)
        return web.LocalLoginSurface(
            usernames=seams,
            passwords=seams,
            accounts=self._local,
            secret=self._local.session_secret,
            cookie=web.LocalLoginCookie(
                name=attributes.session_cookie,
                secure=attributes.session_secure,
                samesite=LocalIdentitySettings.SESSION_SAME_SITE,
                path=LocalIdentitySettings.COOKIE_PATH,
                max_age=attributes.session_max_age_seconds,
                domain="",
            ),
            csrf=web.LocalLoginCsrf(
                cookie_name=attributes.csrf_cookie,
                form_field=LocalIdentitySettings.CSRF_FORM_FIELD,
                same_site=LocalIdentitySettings.SESSION_SAME_SITE,
                secure=attributes.session_secure,
                domain="",
                path=LocalIdentitySettings.COOKIE_PATH,
            ),
            templates=_templates_for_locale,
            base_template=BASE_TEMPLATE,
            locale=web.LocalLoginLocale(cookie_name=LOCALE_COOKIE),
            login_path=LOGIN_PATH,
            logout_path=LOGOUT_PATH,
            logout_redirect=LOGIN_PATH,
        )


__all__ = ["BASE_TEMPLATE", "LOGIN_PATH", "LOGOUT_PATH", "LocalWebLogin"]
