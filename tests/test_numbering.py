import threading
from datetime import UTC, date, datetime

import pytest
from sqlalchemy import create_engine, delete, update
from sqlalchemy.orm import Session

from app.common.time import fiscal_year
from app.numbering.models import DocumentSequence
from app.numbering.service import (
    DOC_PREFIXES,
    SequenceExhaustedError,
    doc_date_for,
    next_number,
)


def test_first_number(db: Session) -> None:
    assert next_number(db, "tax_invoice", date(2026, 11, 29)) == "INV/26-27/00001"
    assert next_number(db, "tax_invoice", date(2026, 11, 29)) == "INV/26-27/00002"


def test_resets_per_fiscal_year(db: Session) -> None:
    next_number(db, "tax_invoice", date(2027, 3, 31))
    assert next_number(db, "tax_invoice", date(2027, 4, 1)) == "INV/27-28/00001"


def test_doc_types_have_independent_sequences(db: Session) -> None:
    assert next_number(db, "grn", date(2026, 11, 29)) == "GRN/26-27/00001"
    assert next_number(db, "journal", date(2026, 11, 29)) == "JV/26-27/00001"


def test_rollback_does_not_consume_number(db: Session) -> None:
    d = date(2028, 6, 1)
    sp = db.begin_nested()
    assert next_number(db, "tax_invoice", d) == "INV/28-29/00001"
    sp.rollback()
    assert next_number(db, "tax_invoice", d) == "INV/28-29/00001"


def test_unknown_doc_type_raises_value_error(db: Session) -> None:
    with pytest.raises(ValueError):
        next_number(db, "nope", date(2026, 11, 29))


def test_all_prefixes_within_16_chars() -> None:
    for prefix in DOC_PREFIXES.values():
        assert len(f"{prefix}/26-27/{99999:05d}") <= 16


def test_overflow_raises(db: Session) -> None:
    d = date(2029, 6, 1)
    next_number(db, "journal", d)
    db.execute(
        update(DocumentSequence)
        .where(
            DocumentSequence.doc_type == "journal",
            DocumentSequence.fiscal_year == "2029-30",
        )
        .values(next_value=100000)
    )
    with pytest.raises(SequenceExhaustedError):
        next_number(db, "journal", d)


def test_fy_uses_ist_date() -> None:
    d = doc_date_for(datetime(2027, 3, 31, 18, 45, tzinfo=UTC))
    assert d == date(2027, 4, 1)
    assert fiscal_year(d) == "2027-28"


def test_concurrent_numbers_unique(pg_url: str) -> None:
    n = 20
    d = date(2031, 6, 1)
    engine = create_engine(pg_url, pool_size=n, max_overflow=0)
    barrier = threading.Barrier(n)
    results: list[str] = []
    errors: list[BaseException] = []
    lock = threading.Lock()

    def worker() -> None:
        try:
            with Session(engine) as s:
                barrier.wait(timeout=30)
                num = next_number(s, "tax_invoice", d)
                s.commit()
            with lock:
                results.append(num)
        except BaseException as e:  # noqa: BLE001
            with lock:
                errors.append(e)

    def cleanup() -> None:
        with Session(engine) as s:
            s.execute(
                delete(DocumentSequence).where(
                    DocumentSequence.doc_type == "tax_invoice",
                    DocumentSequence.fiscal_year == "2031-32",
                )
            )
            s.commit()

    cleanup()
    try:
        threads = [threading.Thread(target=worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=60)
        assert not errors, errors
        assert sorted(results) == [f"INV/31-32/{i:05d}" for i in range(1, n + 1)]
    finally:
        cleanup()
        engine.dispose()
