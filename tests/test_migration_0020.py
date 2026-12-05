from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect
from testcontainers.community.postgres import PostgresContainer

from alembic import command

API_DIR = Path(__file__).resolve().parent.parent
IX = "ix_stock_reservations_order_line_id"


def _indexes(engine) -> set[str]:
    return {i["name"] for i in inspect(engine).get_indexes("stock_reservations")}


def test_migration_0020_up_down_up() -> None:
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0020")
        engine = create_engine(url)
        try:
            assert IX in _indexes(engine)
            command.downgrade(cfg, "0019")
            assert IX not in _indexes(engine)
            command.upgrade(cfg, "0020")
            assert IX in _indexes(engine)
        finally:
            engine.dispose()
