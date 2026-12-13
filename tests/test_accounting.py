import uuid
from datetime import date
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from app.accounting.models import Account, JournalEntry, JournalLine
from app.accounting.seed import seed_chart_of_accounts
from app.accounting.service import (
    LineIn,
    UnbalancedJournalError,
    post_journal,
    reverse_journal,
)
from app.audit.models import AuditLog
from app.auth.service import create_user
from app.rbac.models import Role
from app.rbac.seed import seed_rbac
from app.rbac.service import set_user_roles

PW = "correct horse battery"
D = Decimal
DAY = date(2026, 11, 29)


@pytest.fixture
def actor(db):
    seed_rbac(db)
    seed_chart_of_accounts(db)
    return create_user(db, "poster@x.com", "Poster", PW)


def _lines(amount="100.00"):
    return [
        LineIn("1000", debit=D(amount)),
        LineIn("4000", credit=D(amount)),
    ]


def _post(db, actor, lines=None, **kw):
    return post_journal(
        db,
        entry_date=kw.pop("entry_date", DAY),
        narration=kw.pop("narration", "test"),
        lines=lines if lines is not None else _lines(),
        actor=actor,
        **kw,
    )


def _count(db, model):
    return db.scalar(select(func.count()).select_from(model))


def test_seed_creates_34_accounts_idempotently(db):
    seed_chart_of_accounts(db)
    seed_chart_of_accounts(db)
    db.commit()
    assert _count(db, Account) == 34
    cash = db.scalar(select(Account).where(Account.code == "1000"))
    assert (cash.name, cash.type, cash.is_system, cash.is_active) == (
        "Cash in Hand",
        "asset",
        True,
        True,
    )


def test_balanced_journal_posts_with_number(db, actor):
    e = _post(db, actor)
    assert e.number == "JV/26-27/00001"
    assert e.posted_by_id == actor.id
    assert len(e.lines) == 2
    assert sum(line.debit for line in e.lines) == D("100.00")
    assert sum(line.credit for line in e.lines) == D("100.00")


def test_unbalanced_rejected_and_nothing_written(db, actor):
    before_entries = _count(db, JournalEntry)
    with pytest.raises(UnbalancedJournalError):
        _post(
            db, actor, [LineIn("1000", debit=D("100")), LineIn("4000", credit=D("90"))]
        )
    assert _count(db, JournalEntry) == before_entries
    assert _count(db, JournalLine) == 0
    assert _post(db, actor).number == "JV/26-27/00001"  # number not consumed


@pytest.mark.parametrize(
    "lines",
    [
        [LineIn("1000", debit=D("10"))],
        [LineIn("1000", debit=D("0")), LineIn("4000", credit=D("0"))],
        [LineIn("1000", debit=D("-10")), LineIn("4000", credit=D("-10"))],
        [LineIn("1000", debit=D("10"), credit=D("10")), LineIn("4000", credit=D("0"))],
        [LineIn("1000"), LineIn("4000", credit=D("10"))],
        [LineIn("1000", debit=D("10.005")), LineIn("4000", credit=D("10.005"))],
        [LineIn("9999", debit=D("10")), LineIn("4000", credit=D("10"))],
        [
            LineIn("1000", debit=D("10"), party_type="employee", party_id=uuid.uuid4()),
            LineIn("4000", credit=D("10")),
        ],
        [
            LineIn("1000", debit=D("10"), party_type="customer"),
            LineIn("4000", credit=D("10")),
        ],
        [
            LineIn("1000", debit=D("10"), party_id=uuid.uuid4()),
            LineIn("4000", credit=D("10")),
        ],
    ],
)
def test_invalid_lines_rejected(db, actor, lines):
    with pytest.raises(ValueError):
        _post(db, actor, lines)
    assert _count(db, JournalEntry) == 0


def test_float_is_type_error(db, actor):
    with pytest.raises(TypeError):
        _post(db, actor, [LineIn("1000", debit=10.0), LineIn("4000", credit=D("10"))])


def test_int_amounts_accepted(db, actor):
    e = _post(db, actor, [LineIn("1000", debit=10), LineIn("4000", credit=10)])
    assert e.lines[0].debit == D("10.00")


def test_inactive_account_rejected_naming_code(db, actor):
    db.scalar(select(Account).where(Account.code == "1000")).is_active = False
    db.flush()
    with pytest.raises(ValueError, match="1000"):
        _post(db, actor)


def test_party_fields_stored(db, actor):
    pid = uuid.uuid4()
    e = _post(
        db,
        actor,
        [
            LineIn("1100", debit=D("5"), party_type="customer", party_id=pid),
            LineIn("4000", credit=D("5")),
        ],
    )
    assert (e.lines[0].party_type, e.lines[0].party_id) == ("customer", pid)


def test_reverse_creates_mirror_entry(db, actor):
    sid = uuid.uuid4()
    orig = _post(db, actor, source_type="sale", source_id=sid)
    rev = reverse_journal(db, orig.id, actor=actor, reason="wrong customer")
    assert rev.number == "JV/26-27/00002"
    assert rev.narration == f"Reversal of {orig.number}: wrong customer"
    assert rev.reverses_id == orig.id
    assert orig.reversed_by_id == rev.id
    assert (rev.source_type, rev.source_id) == ("sale", sid)
    by_code = {line.account.code: line for line in rev.lines}
    assert by_code["1000"].credit == D("100.00") and by_code["1000"].debit == 0
    assert by_code["4000"].debit == D("100.00")
    actions = db.scalars(
        select(AuditLog.action).where(AuditLog.entity_id == rev.id)
    ).all()
    assert actions == ["journal.reverse"]


def test_reverse_entry_date_kwarg(db, actor):
    orig = _post(db, actor)
    rev = reverse_journal(
        db, orig.id, actor=actor, reason="r", entry_date=date(2026, 12, 1)
    )
    assert rev.entry_date == date(2026, 12, 1)


def test_cannot_reverse_twice(db, actor):
    orig = _post(db, actor)
    reverse_journal(db, orig.id, actor=actor, reason="a")
    with pytest.raises(ValueError):
        reverse_journal(db, orig.id, actor=actor, reason="b")


def test_cannot_reverse_a_reversal(db, actor):
    orig = _post(db, actor)
    rev = reverse_journal(db, orig.id, actor=actor, reason="a")
    with pytest.raises(ValueError):
        reverse_journal(db, rev.id, actor=actor, reason="b")


def test_reverse_unknown_entry(db, actor):
    with pytest.raises(ValueError):
        reverse_journal(db, uuid.uuid4(), actor=actor, reason="a")


def test_db_check_blocks_both_sides(db, actor):
    e = _post(db, actor)
    acct = db.scalar(select(Account).where(Account.code == "1000"))
    with pytest.raises(IntegrityError), db.begin_nested():
        db.execute(
            text(
                "INSERT INTO journal_lines (id, entry_id, account_id, debit, credit) "
                "VALUES (:i, :e, :a, 5, 5)"
            ),
            {"i": uuid.uuid4(), "e": e.id, "a": acct.id},
        )


def _expect_append_only(db, sql, params):
    with pytest.raises(DBAPIError, match="append-only"), db.begin_nested():
        db.execute(text(sql), params)


def test_entries_and_lines_are_append_only(db, actor):
    e = _post(db, actor)
    p = {"id": e.id}
    _expect_append_only(db, "UPDATE journal_entries SET narration='x' WHERE id=:id", p)
    _expect_append_only(db, "DELETE FROM journal_entries WHERE id=:id", p)
    _expect_append_only(
        db, "UPDATE journal_lines SET debit=1, credit=0 WHERE entry_id=:id", p
    )
    _expect_append_only(db, "DELETE FROM journal_lines WHERE entry_id=:id", p)


def test_reversed_by_id_may_be_set_once_only(db, actor):
    a = _post(db, actor)
    b = _post(db, actor)
    # setting NULL -> value is allowed (reverse_journal relies on it)
    db.execute(
        text("UPDATE journal_entries SET reversed_by_id=:b WHERE id=:a"),
        {"a": a.id, "b": b.id},
    )
    # changing it again is not
    _expect_append_only(
        db,
        "UPDATE journal_entries SET reversed_by_id=:a WHERE id=:a",
        {"a": a.id},
    )
    # nor setting it while also changing another column
    c = _post(db, actor)
    _expect_append_only(
        db,
        "UPDATE journal_entries SET reversed_by_id=:b, narration='x' WHERE id=:c",
        {"b": b.id, "c": c.id},
    )


def test_post_journal_writes_audit(db, actor):
    e = _post(db, actor)
    log = db.scalar(
        select(AuditLog).where(
            AuditLog.entity_id == e.id, AuditLog.action == "journal.post"
        )
    )
    assert log.entity_type == "journal_entry"
    assert log.actor_id == actor.id
    assert log.after["number"] == e.number
    assert log.after["entry_date"] == "2026-11-29"
    assert log.after["lines"] == [
        {"account_code": "1000", "debit": "100.00", "credit": "0.00"},
        {"account_code": "4000", "debit": "0.00", "credit": "100.00"},
    ]


def _login_hdr(client, db, role):
    seed_rbac(db)
    seed_chart_of_accounts(db)
    u = create_user(db, f"{role.replace(' ', '')}@x.com", "U", PW)
    set_user_roles(db, u, [db.scalar(select(Role).where(Role.name == role)).id])
    db.commit()
    r = client.post("/api/crm/auth/login", json={"email": u.email, "password": PW})
    return u, {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_accounts_route_lists_by_code(client, db):
    _, hdr = _login_hdr(client, db, "Admin")
    r = client.get("/api/crm/accounts", headers=hdr)
    assert r.status_code == 200
    codes = [a["code"] for a in r.json()]
    assert len(codes) == 34 and codes == sorted(codes)
    assert client.get("/api/crm/accounts").status_code == 401


def test_journal_route(client, db):
    u, hdr = _login_hdr(client, db, "Admin")
    e = _post(db, u)
    db.commit()
    r = client.get(f"/api/crm/journals/{e.id}", headers=hdr)
    assert r.status_code == 200
    body = r.json()
    assert body["number"] == e.number
    assert body["lines"][0] == {
        "account_code": "1000",
        "account_name": "Cash in Hand",
        "debit": "100.00",
        "credit": "0.00",
        "party_type": None,
        "party_id": None,
        "party_name": None,
    }
    assert (
        client.get(f"/api/crm/journals/{uuid.uuid4()}", headers=hdr).status_code == 404
    )


def _raw_entry(db, actor, number, reverses_id=None):
    eid = uuid.uuid4()
    db.execute(
        text(
            "INSERT INTO journal_entries (id, number, entry_date, narration, "
            "reverses_id, posted_by_id) VALUES (:i, :n, :d, 'raw', :r, :u)"
        ),
        {"i": eid, "n": number, "d": DAY, "r": reverses_id, "u": actor.id},
    )
    return eid


def _raw_line(db, entry_id, account_id, n, debit, credit):
    db.execute(
        text(
            "INSERT INTO journal_lines (id, entry_id, line_no, account_id, debit, credit) "
            "VALUES (:i, :e, :n, :a, :d, :c)"
        ),
        {
            "i": uuid.uuid4(),
            "e": entry_id,
            "n": n,
            "a": account_id,
            "d": debit,
            "c": credit,
        },
    )


def test_db_rejects_unbalanced_entry_at_commit(db, actor):
    acct = db.scalar(select(Account).where(Account.code == "1000")).id
    with pytest.raises(DBAPIError, match="unbalanced"), db.begin_nested():
        eid = _raw_entry(db, actor, "RAW-1")
        _raw_line(db, eid, acct, 1, 10, 0)
        _raw_line(db, eid, acct, 2, 0, 7)
        # the trigger is deferred to commit; force the check inside the savepoint
        db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def test_db_rejects_entry_with_fewer_than_two_lines(db, actor):
    acct = db.scalar(select(Account).where(Account.code == "1000")).id
    with pytest.raises(DBAPIError, match="fewer than 2 lines"), db.begin_nested():
        eid = _raw_entry(db, actor, "RAW-2")
        _raw_line(db, eid, acct, 1, 10, 0)
        db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


def test_db_accepts_balanced_raw_entry(db, actor):
    acct = db.scalar(select(Account).where(Account.code == "1000")).id
    eid = _raw_entry(db, actor, "RAW-3")
    _raw_line(db, eid, acct, 1, 10, 0)
    _raw_line(db, eid, acct, 2, 0, 10)
    db.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))


@pytest.fixture
def actor_committed(engine):
    """A user and account committed for real (idempotent seed + unique email)."""
    from sqlalchemy.orm import Session

    with Session(engine) as s:
        seed_rbac(s)
        seed_chart_of_accounts(s)
        u = create_user(s, f"c-{uuid.uuid4().hex[:8]}@x.com", "C", PW)
        acct = s.scalar(select(Account).where(Account.code == "1000")).id
        s.commit()
        uid = u.id
    yield acct, uid
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM users WHERE id = :i"), {"i": uid})


def test_db_rejects_unbalanced_on_real_commit(engine, actor_committed):
    """Real COMMIT on a committed connection fires the deferred trigger."""
    acct, uid = actor_committed
    with engine.connect() as conn:
        conn.execute(
            text(
                "INSERT INTO journal_entries (id, number, entry_date, narration, posted_by_id) "
                "VALUES (:i, 'RAW-C1', :d, 'raw', :u)"
            ),
            {"i": (eid := uuid.uuid4()), "d": DAY, "u": uid},
        )
        conn.execute(
            text(
                "INSERT INTO journal_lines (id, entry_id, line_no, account_id, debit, credit) "
                "VALUES (:i, :e, 1, :a, 10, 0)"
            ),
            {"i": uuid.uuid4(), "e": eid, "a": acct},
        )
        with pytest.raises(DBAPIError, match="fewer than 2 lines"):
            conn.commit()


def test_second_reversal_of_same_entry_violates_unique_index(db, actor):
    orig = _post(db, actor)
    _raw_entry(db, actor, "RAW-R1", reverses_id=orig.id)
    with pytest.raises(IntegrityError), db.begin_nested():
        _raw_entry(db, actor, "RAW-R2", reverses_id=orig.id)


def test_unknown_account_codes_all_listed(db, actor):
    with pytest.raises(ValueError, match="9998, 9999"):
        _post(
            db,
            actor,
            lines=[LineIn("9999", debit=D("1")), LineIn("9998", credit=D("1"))],
        )
