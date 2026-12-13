import logging
import uuid
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest
from alembic.config import Config
from sqlalchemy import create_engine, text
from sqlalchemy import select as sa_select
from testcontainers.community.postgres import PostgresContainer

from alembic import command
from app.accounting import posting
from app.accounting.models import Account, JournalEntry
from app.accounting.seed import seed_chart_of_accounts
from app.accounting.service import LineIn
from app.auth.service import create_user
from app.rbac.permissions import IN_USE_MODULES
from app.rbac.seed import seed_rbac

API_DIR = Path(__file__).resolve().parent.parent
D = Decimal
DAY = date(2026, 12, 1)
PW = "correct horse battery"


@pytest.fixture
def seeded(db):
    seed_rbac(db)
    seed_chart_of_accounts(db)
    return db


def _two(amount="100.00"):
    return [LineIn("1000", debit=D(amount)), LineIn("4000", credit=D(amount))]


def test_new_accounts_seeded(seeded):
    rows = {
        a.code: a.type
        for a in seeded.scalars(
            sa_select(Account).where(Account.code.in_(["1303", "5210"]))
        )
    }
    assert rows == {"1303": "asset", "5210": "expense"}


def test_cash_account():
    assert posting.cash_account("cash") == "1000"
    for m in ("upi", "bank_transfer", "cheque"):
        assert posting.cash_account(m) == "1010"
    with pytest.raises(ValueError):
        posting.cash_account("barter")


def test_system_actor_missing(seeded):
    with pytest.raises(RuntimeError):
        posting.system_actor(seeded)


def test_post_drops_zero_lines_and_uses_system_actor(seeded):
    admin = create_user(seeded, "root@x.com", "Root", PW, is_superadmin=True)
    sid = uuid.uuid4()
    lines = _two() + [
        LineIn("1100", debit=D("0"), party_type="customer", party_id=uuid.uuid4())
    ]
    e = posting.post(
        seeded, entry_date=DAY, narration="n", lines=lines, actor=None,
        source_type="sales_invoice", source_id=sid,
    )  # fmt: skip
    assert e.posted_by_id == admin.id
    assert len(e.lines) == 2
    assert posting.original_entry(seeded, "sales_invoice", sid).id == e.id


def test_post_needs_two_lines_after_dropping(seeded):
    create_user(seeded, "root@x.com", "Root", PW, is_superadmin=True)
    with pytest.raises(ValueError):
        posting.post(
            seeded, entry_date=DAY, narration="n",
            lines=[LineIn("1000", debit=D("5")), LineIn("4000", credit=D("0"))],
            actor=None, source_type="sales_invoice", source_id=uuid.uuid4(),
        )  # fmt: skip


def test_reverse_source_once(seeded):
    create_user(seeded, "root@x.com", "Root", PW, is_superadmin=True)
    sid = uuid.uuid4()
    posting.post(
        seeded, entry_date=DAY, narration="n", lines=_two(), actor=None,
        source_type="purchase_invoice", source_id=sid,
    )  # fmt: skip
    rev = posting.reverse_source(
        seeded, "purchase_invoice", sid, actor=None, reason="cancel"
    )
    assert rev is not None and rev.reverses_id is not None
    n = len(seeded.scalars(sa_select(JournalEntry)).all())
    assert (
        posting.reverse_source(seeded, "purchase_invoice", sid, actor=None, reason="x")
        is None
    )
    assert len(seeded.scalars(sa_select(JournalEntry)).all()) == n
    assert posting.original_entry(seeded, "purchase_invoice", sid).reverses_id is None


def test_reverse_source_missing_logs_warning(seeded, caplog):
    create_user(seeded, "root@x.com", "Root", PW, is_superadmin=True)
    with caplog.at_level(logging.WARNING):
        out = posting.reverse_source(
            seeded, "sales_invoice", uuid.uuid4(), actor=None, reason="cancel"
        )
    assert out is None
    assert any(r.levelno == logging.WARNING for r in caplog.records)


def test_journals_in_use_module():
    assert "journals" in IN_USE_MODULES


def test_migration_0024_up_down_up():
    def codes(engine):
        with engine.connect() as c:
            return {
                r[0]
                for r in c.execute(
                    text("select code from accounts where code in ('1303','5210')")
                )
            }

    def has_index(engine):
        with engine.connect() as c:
            return bool(
                c.execute(
                    text(
                        "select 1 from pg_indexes where indexname='ix_journal_entries_source'"
                    )
                ).first()
            )

    with PostgresContainer("postgres:16", driver="psycopg") as pg:
        url = pg.get_connection_url()
        cfg = Config(str(API_DIR / "alembic.ini"))
        cfg.attributes["database_url"] = url
        command.upgrade(cfg, "0023")
        engine = create_engine(url)
        try:
            command.upgrade(cfg, "0024")
            assert codes(engine) == {"1303", "5210"} and has_index(engine)
            command.downgrade(cfg, "0023")
            assert codes(engine) == set() and not has_index(engine)
            command.upgrade(cfg, "0024")
            assert codes(engine) == {"1303", "5210"} and has_index(engine)
        finally:
            engine.dispose()
