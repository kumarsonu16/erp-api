from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect
from testcontainers.community.postgres import PostgresContainer

from alembic import command

API_DIR = Path(__file__).resolve().parent.parent


def test_migrations_up_down_up() -> None:
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url

        command.upgrade(cfg, "head")
        command.downgrade(cfg, "base")

        engine = create_engine(url)
        try:
            tables = set(inspect(engine).get_table_names())
            assert tables <= {"alembic_version"}, tables
        finally:
            engine.dispose()

        command.upgrade(cfg, "head")
