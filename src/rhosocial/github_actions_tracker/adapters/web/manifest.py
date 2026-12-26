# src/rhosocial/github_actions_tracker/adapters/web/manifest.py
"""The document this application publishes to the management plane.

``GET /.well-known/agent-app.json`` answers the framework's ``AppManifest``:
what this service is (its stable ``app_id``, version, source and languages),
where its ends are reachable, which permissions it can judge, and the one card
it offers the dashboard. The document is unauthenticated by design, so nothing
here is a secret -- it names the audience a token must carry, never a
credential.

Everything comes from what the process already knows: the service settings, the
scope vocabulary the tools are registered under, and the package's own version.
A URL this deployment did not declare is omitted rather than guessed at; the
manifest validator refuses anything that is not ``http(s)``, and a made-up
address would send the management plane somewhere that does not answer.

The document is assembled once per web application (see
:func:`~rhosocial.github_actions_tracker.agentplane_app.build_delegated_web_app`),
not per request: it changes only when the process's settings do.
"""

from __future__ import annotations

from typing import Any

from rhosocial.agentplane.registry import (
    AppManifest,
    AppVersion,
    PermissionDescriptor,
    WidgetDescriptor,
)

from ... import __version__
from ...config import IdentitySettings, get_settings
from ..mcp.scopes import SCOPES, WEBHOOK_SCOPE


class TrackerManifest:
    """Build this service's :class:`AppManifest` from the process settings."""

    #: The stable identity, and the prefix of every permission name below.
    APP_ID = "ghat"
    NAME = "GitHub Actions Tracker"
    SOURCE = "https://github.com/rhosocial/python-github-actions-tracker"
    LICENSE = "Apache-2.0"
    #: The six UN working languages the web pages already ship.
    LANGUAGES = ("en", "zh-CN", "ar", "fr", "ru", "es")
    DEFAULT_LANGUAGE = "en"

    #: Where the document is published. The web middleware lets this path
    #: through without a session: the management plane holds none.
    PATH = "/.well-known/agent-app.json"

    REST_SUFFIX = "/api/v1"
    HEALTH_LIVE = "/livez"
    HEALTH_READY = "/readyz"

    LINK_WIDGET_ID = "open-tracker"
    LINK_WIDGET_TITLE = {
        "en": "Open GitHub Actions Tracker",
        "zh_CN": "打开 GitHub Actions Tracker",
    }

    #: One label per scope the tools are registered under. A scope with no
    #: label here still becomes a permission, labelled with its own name, so
    #: adding a tool never silently drops it from the catalogue.
    PERMISSION_LABELS = {
        "ghat.status:read": {"en": "Read service status", "zh_CN": "读取服务状态"},
        "ghat.repos:read": {"en": "Read tracked repositories", "zh_CN": "读取跟踪的仓库"},
        "ghat.repos:write": {"en": "Manage repository access", "zh_CN": "管理仓库访问"},
        "ghat.runs:read": {"en": "Read runs", "zh_CN": "读取运行"},
        "ghat.runs:write": {"en": "Trigger and cancel runs", "zh_CN": "触发与取消运行"},
        "ghat.jobs:read": {"en": "Read jobs", "zh_CN": "读取作业"},
        "ghat.logs:read": {"en": "Read logs", "zh_CN": "读取日志"},
        "ghat.credentials:write": {"en": "Rotate stored credentials", "zh_CN": "轮换存储的凭据"},
        "ghat.tasks:write": {
            "en": "Ask a person to perform one task",
            "zh_CN": "请求人执行一项任务",
        },
        "ghat.tasks:read": {"en": "Read a task's state", "zh_CN": "读取任务状态"},
        "ghat.admin:admin": {"en": "Administer the service", "zh_CN": "管理服务"},
    }

    def __init__(
        self,
        settings: Any = None,
        *,
        identity: IdentitySettings | None = None,
    ) -> None:
        self._settings = get_settings() if settings is None else settings
        self._identity = self._identity_block(identity)

    def _identity_block(self, identity: IdentitySettings | None) -> IdentitySettings:
        """The identity block the settings carry, unless one was handed in.

        The document is a function of the deployment's own coordinates, and the
        identity block is the one place those names are read -- so a caller that
        already resolved it (a test naming deprecated aliases) passes it here
        rather than a second resolver reading the environment again.
        """
        if identity is not None:
            return identity
        declared = getattr(self._settings, "identity", None)
        if isinstance(declared, IdentitySettings):
            return declared
        return get_settings().identity

    def service_settings(self) -> Any:
        """The service settings, whether the whole ``Settings`` or that half was given."""
        settings = self._settings
        return settings.service if hasattr(settings, "service") else settings

    @staticmethod
    def declared_url(value: Any) -> str:
        """The value as an ``http(s)`` URL without a trailing slash, or ``""``."""
        text = str(value or "").strip().rstrip("/")
        if not text.startswith(("http://", "https://")):
            return ""
        return text

    def public_base_url(self) -> str:
        """The deployment's own name for this host (``GHAT_PUBLIC_URL``)."""
        return self.declared_url(self._identity.public_url)

    def web_base_url(self) -> str:
        """Where the browser end is reachable.

        ``GHAT_TASK_WEB_URL`` names it exactly; the public base is the
        deployment's name for the host and stands in when nothing more specific
        is configured. ``web_host`` / ``web_port`` are a bind address, not a
        published URL, so they are never turned into one here.
        """
        delegated = self.declared_url(getattr(self.service_settings(), "task_web_url", ""))
        return delegated or self.public_base_url()

    def resource_url(self) -> str:
        """The MCP resource this deployment publishes, when it names one.

        ``GHAT_IDENTITY_RESOURCE`` names it exactly; the public URL plus ``/mcp``
        stands in when only that is configured, which is the same default the
        identity block gives the verifier.
        """
        return self.declared_url(self._identity.surface_resource)

    def audience(self) -> str:
        """The ``aud`` a token must carry (``GHAT_IDENTITY_OAUTH_AUDIENCE``)."""
        return self._identity.audience

    def entry_points(self) -> dict[str, str]:
        """The ends this deployment can name; an unknown address is left out."""
        resolved: dict[str, str] = {}
        web = self.web_base_url()
        if web:
            resolved["web"] = web
        public_base = self.public_base_url()
        if public_base:
            resolved["rest"] = public_base + self.REST_SUFFIX
        mcp = self.resource_url()
        if mcp:
            resolved["mcp"] = mcp
        return resolved

    def health(self) -> dict[str, str]:
        """The probe URLs, which only exist where the web end does."""
        web = self.web_base_url()
        if not web:
            return {}
        return {"live": web + self.HEALTH_LIVE, "ready": web + self.HEALTH_READY}

    def identity(self) -> dict[str, Any]:
        """How a caller's token is bound to this application.

        The binding is ``token_claims``: the management plane maps roles to
        permissions and the issuer writes them into the token; this service
        verifies locally and judges by claim. The snapshot mode is not offered.
        """
        resolved: dict[str, Any] = {"binding": "token_claims"}
        audience = self.audience()
        if audience:
            resolved["audience"] = audience
        resolved["scopes"] = list(dict.fromkeys(SCOPES))
        return resolved

    def permission_label(self, scope: str) -> dict[str, str]:
        """The translated label of one scope; the scope name if none was written."""
        label = self.PERMISSION_LABELS.get(scope)
        if label is None:
            return {"en": scope, "zh_CN": scope}
        return dict(label)

    def permissions(self) -> tuple[PermissionDescriptor, ...]:
        """The permissions a person may hold, in the scope vocabulary's order.

        The webhook scope is a machine credential, not something a role grants,
        so it is not offered as a permission. ``ghat.admin:admin`` is: an
        operator role holds it like any other.
        """
        scopes = (scope for scope in dict.fromkeys(SCOPES) if scope != WEBHOOK_SCOPE)
        return tuple(
            PermissionDescriptor(name=scope, label=self.permission_label(scope)) for scope in scopes
        )

    def widgets(self) -> tuple[WidgetDescriptor, ...]:
        """The single card: a link to the tracker's own web root.

        No ``summary`` card yet: it would need an endpoint that answers the
        dashboard's item shape, and the console is not built here.
        """
        web = self.web_base_url()
        if not web:
            return ()
        return (
            WidgetDescriptor(
                id=self.LINK_WIDGET_ID,
                kind="link",
                title=dict(self.LINK_WIDGET_TITLE),
                url=web + "/",
            ),
        )

    def build(self) -> AppManifest:
        """Assemble the document; call once per application, not per request."""
        return AppManifest(
            app_id=self.APP_ID,
            name=self.NAME,
            version=AppVersion.parse(__version__),
            languages=self.LANGUAGES,
            default_language=self.DEFAULT_LANGUAGE,
            source=self.SOURCE,
            license=self.LICENSE,
            entry_points=self.entry_points(),
            health=self.health(),
            identity=self.identity(),
            permissions=self.permissions(),
            widgets=self.widgets(),
            feeds=(),
            capabilities={"directory_snapshot": False},
        )


__all__ = ["TrackerManifest"]
