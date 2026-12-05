from pathlib import Path

from alembic.config import Config
from sqlalchemy import create_engine, inspect
from testcontainers.community.postgres import PostgresContainer

from alembic import command

API_DIR = Path(__file__).resolve().parent.parent
TABLES = ("quotation_lines", "sales_order_lines")


def _has_col(engine) -> dict[str, dict | None]:
    insp = inspect(engine)
    out = {}
    for t in TABLES:
        cols = {c["name"]: c for c in insp.get_columns(t)}
        out[t] = cols.get("gst_rate_manual")
    return out


def test_migration_0021_up_down_up() -> None:
    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0021")
        engine = create_engine(url)
        try:
            for col in _has_col(engine).values():
                assert col is not None and col["nullable"] is False
                assert "false" in str(col["default"]).lower()
            command.downgrade(cfg, "0020")
            assert all(c is None for c in _has_col(engine).values())
            command.upgrade(cfg, "0021")
            assert all(c is not None for c in _has_col(engine).values())
        finally:
            engine.dispose()
