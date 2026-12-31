# src/rhosocial/github_actions_tracker/adapters/web/security.py
"""The response policy every browser-facing page carries.

The web applications in this adapter (the task and self-service pages and the
capture-queue console) load only their own scripts, stylesheets and fonts, so
the policy can be stated once and asserted by name. It is enforced: the pages
carry no inline script, style or event handler, and every asset is same-origin.

The middleware is a plain ASGI callable class so it wraps a mounted
sub-application and a streamed response the same way, and so the policy is a
value on the class rather than a literal repeated at each assembly.
"""

from __future__ import annotations

from typing import Any
from urllib.parse import urlsplit

from starlette.datastructures import MutableHeaders

#: An ASGI message; the shape differs per ``type``, so it stays a plain mapping.
Message = dict[str, Any]


class SecurityHeaders:
    """Add the content policy to every HTTP response that lacks one.

    Only ``http.response.start`` is touched: a response that already states a
    policy (an application-specific one) keeps it, and a websocket or lifespan
    scope passes through untouched.
    """

    #: The policy: same-origin for everything, no framing, no base rewriting,
    #: forms only back to this origin, no plugins.
    CSP = (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
        "object-src 'none'"
    )

    #: The header name browsers enforce.
    HEADER = "Content-Security-Policy"

    @classmethod
    def origin_of(cls, url: str) -> str:
        """The ``scheme://host[:port]`` part of a URL, or empty when it is relative.

        A relative asset base stays same-origin, so it needs no extra source.
        """
        parts = urlsplit(url)
        if not parts.scheme or not parts.netloc:
            return ""
        return f"{parts.scheme}://{parts.netloc}"

    @classmethod
    def policy(cls, asset_base: str = "") -> str:
        """The policy, admitting the origin a configured shared-asset base uses.

        Only ``style-src`` grows: the asset base changes where the two shared
        stylesheets are linked from, nothing else.
        """
        origin = cls.origin_of(asset_base)
        if not origin:
            return cls.CSP
        return cls.CSP.replace("style-src 'self'", f"style-src 'self' {origin}")

    def __init__(self, app: Any, *, asset_base: str = "") -> None:
        self.app = app
        self.policy_text = self.policy(asset_base)

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Wrap ``send`` so the policy travels on the response start."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault(self.HEADER, self.policy_text)
            await send(message)

        await self.app(scope, receive, send_with_header)


__all__ = ["SecurityHeaders"]
