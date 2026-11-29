from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = "postgresql+psycopg://erp:erp@localhost:5432/erp"
    redis_url: str = "redis://localhost:6379/0"
    jwt_secret: str = "dev-only-insecure-secret-change-me"
    access_token_minutes: int = 15
    refresh_token_days: int = 14
    cors_origins: list[str] = ["http://localhost:5173"]
    storage_backend: Literal["local", "s3"] = "local"
    local_storage_dir: str = "var/uploads"
    s3_endpoint: str | None = None
    s3_bucket: str | None = None
    s3_key: str | None = None
    s3_secret: str | None = None
    s3_region: str | None = None
    max_upload_mb: int = 15
    environment: Literal["development", "staging", "production", "test"] = "development"


@lru_cache
def get_settings() -> Settings:
    return Settings()
