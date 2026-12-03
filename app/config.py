from functools import lru_cache
from typing import Literal
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from pydantic import field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

DEV_JWT_SECRET = "dev-only-insecure-secret-change-me"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://erp:erp@localhost:5434/erp"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = DEV_JWT_SECRET
    access_token_minutes: int = 15
    refresh_token_days: int = 14
    cors_origins: list[str] = ["http://localhost:5173"]
    storage_backend: Literal["local", "s3", "gdrive"] = "local"
    local_storage_dir: str = "var/uploads"
    s3_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_key: str | None = None
    s3_secret: str | None = None
    s3_region: str | None = None
    max_upload_mb: int = 15
    invoice_ai_provider: Literal["gemini", "none"] = "none"
    gemini_api_key: str | None = None
    gemini_model: str = "gemini-3.8-flash"
    environment: Literal["development", "staging", "production", "test"] = "development"

    @field_validator(
        "s3_endpoint",
        "s3_bucket",
        "s3_key",
        "s3_secret",
        "s3_region",
        "gemini_api_key",
        mode="before",
    )
    @classmethod
    def _empty_s3_is_none(cls, v: object) -> object:
        return None if isinstance(v, str) and v.strip() == "" else v

    @field_validator("database_url", mode="after")
    @classmethod
    def _normalise_database_url(cls, v: str) -> str:
        # Managed providers (e.g. DigitalOcean) hand out postgresql:// or
        # postgres:// URLs; SQLAlchemy would pick psycopg2 for those.
        for prefix in ("postgresql://", "postgres://"):
            if v.startswith(prefix):
                return "postgresql+psycopg://" + v[len(prefix) :]
        return v

    @field_validator("redis_url", mode="after")
    @classmethod
    def _rediss_requires_cert_reqs(cls, v: str) -> str:
        # Celery/kombu refuse rediss:// URLs without ssl_cert_reqs, and managed
        # Valkey/Redis (DigitalOcean) hands out rediss://. "required" is the
        # spelling accepted by redis-py, kombu and Celery's result backend.
        if not v.startswith("rediss://"):
            return v
        parts = urlsplit(v)
        query = parse_qsl(parts.query, keep_blank_values=True)
        if any(k == "ssl_cert_reqs" for k, _ in query):
            return v
        query.append(("ssl_cert_reqs", "required"))
        return urlunsplit(parts._replace(query=urlencode(query)))

    @model_validator(mode="after")
    def _check_security(self) -> "Settings":
        if "*" in self.cors_origins:
            raise ValueError("cors_origins must not contain '*' (credentials allowed)")
        if self.environment in ("staging", "production") and (
            self.jwt_secret == DEV_JWT_SECRET or len(self.jwt_secret) < 32
        ):
            raise ValueError(
                "jwt_secret must be set to a value of at least 32 characters "
                "in staging/production"
            )
        return self


@lru_cache
def get_settings() -> Settings:
    return Settings()
