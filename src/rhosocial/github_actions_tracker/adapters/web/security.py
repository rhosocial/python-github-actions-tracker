# src/rhosocial/github_actions_tracker/adapters/web/security.py
"""The response policy every browser-facing page carries.

The two web applications in this adapter (the delegated-link pages and the
capture-queue console) load only their own scripts, stylesheets and fonts, so
the policy can be stated once and asserted by name. It is enforced: the pages
carry no inline script, style or event handler, and every asset is same-origin.

The middleware is a plain ASGI callable class so it wraps a mounted
sub-application and a streamed response the same way, and so the policy is a
value on the class rather than a literal repeated at each assembly.
"""

from __future__ import annotations

from typing import Any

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

    def __init__(self, app: Any) -> None:
        self.app = app

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        """Wrap ``send`` so the policy travels on the response start."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_header(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers.setdefault(self.HEADER, self.CSP)
            await send(message)

        await self.app(scope, receive, send_with_header)


__all__ = ["SecurityHeaders"]
