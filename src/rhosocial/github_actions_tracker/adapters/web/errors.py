# src/rhosocial/github_actions_tracker/adapters/web/errors.py
"""Structured errors for the browser pages.

The adapter names a stable code and its parameters; the template layer looks the
code up in the active catalogue. The exception text stays in the log.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class ErrorSpec:
    message: str
    status: int = 400
    title: str = "Request rejected"


ERROR_SPECS: dict[str, ErrorSpec] = {
    "capture.forbidden": ErrorSpec(
        "The capture queue is admin-only.", status=403, title="Forbidden"
    ),
    "capture.not_configured": ErrorSpec(
        "The capture queue is not configured.", status=503, title="Unavailable"
    ),
    "capture.csrf_invalid": ErrorSpec(
        "CSRF check failed: reload the page.", status=403, title="Request rejected"
    ),
    "capture.not_actionable": ErrorSpec(
        "Capture job %(job_id)s is not in a state to %(action)s.",
        status=404,
        title="Not found",
    ),
    "language.unsupported": ErrorSpec(
        "Unsupported language.", status=400, title="Unsupported language"
    ),
    "delegated.invalid": ErrorSpec(
        "This link is invalid, expired or already used.",
        status=410,
        title="Link unavailable",
    ),
    "common.internal_error": ErrorSpec(
        "An internal error occurred. Reference: %(request_id)s.",
        status=500,
        title="Request rejected",
    ),
}

DEFAULT_ERROR = "common.internal_error"


def resolve_error(
    code: str, gettext: Any, params: Mapping[str, Any] | None = None
) -> tuple[int, str, str, dict[str, Any]]:
    """Return ``(status, title, message, params)`` for presentation."""
    spec = ERROR_SPECS.get(code, ERROR_SPECS[DEFAULT_ERROR])
    values = dict(params or {})
    if code == DEFAULT_ERROR or code not in ERROR_SPECS:
        values.setdefault("request_id", uuid.uuid4().hex[:8])
    message = gettext(spec.message)
    if values:
        message = message % values
    return spec.status, gettext(spec.title), message, values


__all__ = ["DEFAULT_ERROR", "ERROR_SPECS", "ErrorSpec", "resolve_error"]
