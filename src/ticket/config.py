from functools import lru_cache
from typing import Literal, Self
from urllib.parse import urlsplit
from zoneinfo import available_timezones

from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

# Entra issuers that would let accounts of any organization sign in
MULTI_TENANT = {"common", "organizations", "consumers"}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "mysql+pymysql://root:test@127.0.0.1:3308/ticket"
    session_secret: str = ""
    base_url: str = "http://localhost:8000"
    # login answers 503 while the issuer is empty
    oidc_issuer: str = ""
    oidc_client_id: str = ""
    oidc_client_secret: str = ""
    timezone: str = "Europe/Zurich"
    log_level: str = "INFO"
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_security: Literal["starttls", "tls", "none"] = "starttls"
    smtp_user: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    webhook_url: str = ""
    webhook_token: str = ""

    @property
    def mail_enabled(self) -> bool:
        return bool(self.smtp_host)

    @model_validator(mode="after")
    def _check(self) -> Self:
        if len(self.session_secret) < 32:
            raise ValueError("SESSION_SECRET must be set to at least 32 characters")
        if MULTI_TENANT & set(self.oidc_issuer.lower().split("/")):
            raise ValueError("OIDC_ISSUER must name one tenant, not common/organizations/consumers")
        if self.timezone not in available_timezones():
            raise ValueError(f"TIMEZONE: unknown time zone {self.timezone!r}")
        if self.smtp_host and not self.smtp_from:
            raise ValueError("SMTP_FROM is required when SMTP_HOST is set")
        if self.webhook_url:
            url = urlsplit(self.webhook_url)
            if url.scheme not in ("http", "https") or not url.hostname:
                raise ValueError("WEBHOOK_URL must start with http:// or https://")
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
