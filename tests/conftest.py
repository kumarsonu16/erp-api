import os
from collections.abc import Iterator
from pathlib import Path

import pytest
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.auth.ratelimit import InMemoryRateLimiter, get_login_limiter
from app.db import get_db
from app.main import create_app

# Hermetic tests: the developer's .env may select a real backend (e.g.
# STORAGE_BACKEND=gdrive); environment variables take precedence over .env.
os.environ["STORAGE_BACKEND"] = "local"

API_DIR = Path(__file__).resolve().parent.parent

pytest_plugins = ["tests.purchase_fixtures"]


@pytest.fixture(scope="session")
def pg_url() -> Iterator[str]:
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "head")
        yield url


@pytest.fixture(scope="session")
def engine(pg_url: str) -> Iterator[Engine]:
    eng = create_engine(pg_url)
    yield eng
    eng.dispose()


@pytest.fixture
def db(engine: Engine) -> Iterator[Session]:
    """Session joined to an outer transaction; commits become savepoint releases
    and everything is rolled back after the test."""
    connection = engine.connect()
    outer = connection.begin()
    session = Session(
        bind=connection,
        join_transaction_mode="create_savepoint",
        expire_on_commit=False,
    )
    try:
        yield session
    finally:
        session.close()
        outer.rollback()
        connection.close()


@pytest.fixture
def client(db: Session) -> Iterator[TestClient]:
    app = create_app()
    app.dependency_overrides[get_db] = lambda: db
    limiter = InMemoryRateLimiter()
    app.dependency_overrides[get_login_limiter] = lambda: limiter
    with TestClient(app) as c:
        yield c
