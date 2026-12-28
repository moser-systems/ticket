from typing import Any

import pytest
from pydantic import ValidationError

from ticket.config import Settings


def make(**kw: Any) -> Settings:
    return Settings(_env_file=None, **({"session_secret": "x" * 32} | kw))  # type: ignore[call-arg]


@pytest.mark.parametrize("tenant", ["common", "organizations", "consumers"])
def test_multi_tenant_issuer_rejected(tenant):
    with pytest.raises(ValidationError, match="tenant"):
        make(oidc_issuer=f"https://login.microsoftonline.com/{tenant}/v2.0")


def test_tenant_issuer_accepted():
    assert make(oidc_issuer="https://login.microsoftonline.com/0000-11/v2.0").oidc_issuer


def test_mail_disabled_without_host():
    assert make().mail_enabled is False


def test_smtp_host_requires_from():
    with pytest.raises(ValidationError, match="SMTP_FROM"):
        make(smtp_host="mail.example.com", smtp_from="")


def test_unknown_timezone_rejected():
    with pytest.raises(ValidationError, match="time zone"):
        make(timezone="Mars/Base")


def test_short_session_secret_rejected():
    with pytest.raises(ValidationError, match="SESSION_SECRET"):
        make(session_secret="short")


@pytest.mark.parametrize("url", ["n8n.example.com/webhook", "ftp://n8n.example.com", "https://"])
def test_webhook_url_must_be_http(url):
    with pytest.raises(ValidationError, match="WEBHOOK_URL"):
        make(webhook_url=url)
