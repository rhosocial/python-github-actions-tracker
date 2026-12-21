# tests/app/test_config.py
"""Service settings: the webhook listener's TLS material.

GitHub delivers only to an https callback with a publicly trusted certificate,
so the receiver terminates TLS itself. These cases pin the plumbing that feeds
the certificate and key to the listener: absent by default (local REST and MCP
stay plain HTTP), sourced from the environment when configured.
"""

from __future__ import annotations

import pytest

from rhosocial.github_actions_tracker.config import IdentitySettings, ServiceSettings


def test_webhook_tls_defaults_to_plain_http(monkeypatch: pytest.MonkeyPatch) -> None:
    """Absent variables mean no TLS, not a fallback path."""
    monkeypatch.delenv("GHAT_WEBHOOK_SSL_CERTFILE", raising=False)
    monkeypatch.delenv("GHAT_WEBHOOK_SSL_KEYFILE", raising=False)

    settings = ServiceSettings.from_env()

    assert settings.webhook_ssl_certfile == ""
    assert settings.webhook_ssl_keyfile == ""


def test_webhook_tls_reads_cert_and_key_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Both pieces come from the environment, independently of each other."""
    monkeypatch.setenv("GHAT_WEBHOOK_SSL_CERTFILE", "/etc/certs/fullchain.pem")
    monkeypatch.setenv("GHAT_WEBHOOK_SSL_KEYFILE", "/etc/certs/privkey.pem")

    settings = ServiceSettings.from_env()

    assert settings.webhook_ssl_certfile == "/etc/certs/fullchain.pem"
    assert settings.webhook_ssl_keyfile == "/etc/certs/privkey.pem"


def test_the_mcp_backchannel_is_off_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The default deployment keeps the stateless transport and its shape."""
    monkeypatch.delenv("GHAT_MCP_BACKCHANNEL", raising=False)

    settings = ServiceSettings.from_env()

    assert settings.mcp_backchannel is False
    assert settings.mcp_session_idle_timeout == 1800.0


def test_the_mcp_backchannel_reads_the_environment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("GHAT_MCP_BACKCHANNEL", "on")
    monkeypatch.setenv("GHAT_MCP_SESSION_IDLE_TIMEOUT", "900")

    settings = ServiceSettings.from_env()

    assert settings.mcp_backchannel is True
    assert settings.mcp_session_idle_timeout == 900.0


def test_a_meaningless_backchannel_value_keeps_the_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A typo must not silently turn a deployment inside out."""
    monkeypatch.setenv("GHAT_MCP_BACKCHANNEL", "sure")

    assert ServiceSettings.from_env().mcp_backchannel is False


def test_the_shared_asset_base_is_empty_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty means the application serves the webui stylesheets itself."""
    monkeypatch.delenv("GHAT_WEB_ASSET_BASE_URL", raising=False)

    assert ServiceSettings.from_env().web_asset_base_url == ""


def test_the_shared_asset_base_reads_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GHAT_WEB_ASSET_BASE_URL", "https://cdn.example/webui")

    assert ServiceSettings.from_env().web_asset_base_url == "https://cdn.example/webui"


def test_identity_settings_repr_hides_the_database_password() -> None:
    settings = IdentitySettings(db_password="identity-db-secret")

    assert "identity-db-secret" not in repr(settings)


def test_service_settings_repr_hides_tokens_and_the_api_key() -> None:
    settings = ServiceSettings(
        directory_sync_token="directory-sync-secret",
        api_key="operator-api-secret",
    )

    text = repr(settings)

    assert "directory-sync-secret" not in text
    assert "operator-api-secret" not in text
