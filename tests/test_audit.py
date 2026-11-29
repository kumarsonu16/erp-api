import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError

from app.audit.models import AuditLog
from app.audit.service import record
from app.rbac.models import Role
from tests.test_rbac import PW, USERS, _hdr, _make, seeded  # noqa: F401

LOGS = "/api/crm/audit-logs"


def test_user_update_writes_before_after(client, db, seeded):  # noqa: F811
    _make(db, "adm@x.com", ["Admin"])
    target = _make(db, "t@x.com", [])
    r = client.patch(
        f"{USERS}/{target.id}",
        headers=_hdr(client, "adm@x.com"),
        json={"is_active": False},
    )
    assert r.status_code == 200
    row = db.scalar(select(AuditLog).where(AuditLog.action == "user.update"))
    assert row.entity_id == target.id
    assert row.before["is_active"] is True
    assert row.after["is_active"] is False


def test_password_never_in_audit(client, db, seeded):  # noqa: F811
    _make(db, "adm@x.com", ["Admin"])
    role = db.scalar(select(Role).where(Role.name == "Sales Executive"))
    r = client.post(
        USERS,
        headers=_hdr(client, "adm@x.com"),
        json={
            "email": "n@x.com",
            "full_name": "N",
            "password": "supersecretpw123",
            "role_ids": [str(role.id)],
        },
    )
    assert r.status_code == 201
    row = db.scalar(select(AuditLog).where(AuditLog.action == "user.create"))
    assert row.after["roles"] == ["Sales Executive"]
    dump = str([r.after for r in db.scalars(select(AuditLog))])
    assert "supersecretpw123" not in dump and "password" not in dump
    record(
        db,
        actor=None,
        action="x.y",
        entity_type="x",
        entity_id=None,
        after={
            "a": [{"password_hash": "h", "token_hash": "t", "ok": 1}],
            "password": "p",
        },
    )
    last = db.scalar(select(AuditLog).where(AuditLog.action == "x.y"))
    assert last.after == {"a": [{"ok": 1}]}


def test_audit_rows_cannot_be_updated(db):
    record(db, actor=None, action="a.b", entity_type="t", entity_id=None)
    db.flush()
    with pytest.raises(DBAPIError):
        db.execute(text("UPDATE audit_logs SET action = 'z'"))


def test_audit_rows_cannot_be_deleted(db):
    record(db, actor=None, action="a.b", entity_type="t", entity_id=None)
    db.flush()
    with pytest.raises(DBAPIError):
        db.execute(text("DELETE FROM audit_logs"))


def test_failed_login_recorded(client, db, seeded):  # noqa: F811
    _make(db, "u@x.com", [])
    r = client.post(
        "/api/crm/auth/login", json={"email": "U@x.com", "password": "wrong"}
    )
    assert r.status_code == 401
    row = db.scalar(select(AuditLog).where(AuditLog.action == "auth.login_failed"))
    assert row.actor_id is None
    assert row.after == {"email": "u@x.com"}


def test_login_success_recorded(client, db, seeded):  # noqa: F811
    u = _make(db, "u@x.com", [])
    _hdr(client, "u@x.com")
    row = db.scalar(select(AuditLog).where(AuditLog.action == "auth.login"))
    assert row.actor_id == u.id


def test_list_requires_permission_and_filters(client, db, seeded):  # noqa: F811
    assert client.get(LOGS).status_code == 401
    _make(db, "se@x.com", ["Sales Executive"])
    assert client.get(LOGS, headers=_hdr(client, "se@x.com")).status_code == 403
    adm = _make(db, "adm@x.com", ["Admin"])
    hdr = _hdr(client, "adm@x.com")
    r = client.get(LOGS, headers=hdr, params={"actor_id": str(adm.id)})
    body = r.json()
    assert r.status_code == 200
    assert body["page"] == 1 and body["page_size"] == 50
    assert body["total"] >= 1
    assert all(i["actor_id"] == str(adm.id) for i in body["items"])
    r = client.get(LOGS, headers=hdr, params={"entity_type": "nope"})
    assert r.json()["total"] == 0
    assert client.get(LOGS, headers=hdr, params={"page_size": 101}).status_code == 422
