import uuid

import pytest
from sqlalchemy import func, select

from app.audit.models import AuditLog
from app.rbac.models import role_permissions
from app.rbac.seed import seed_rbac
from tests.test_rbac import ROLES, _hdr, _make, _role

CATALOG = "/api/crm/permissions/catalog"


@pytest.fixture
def seeded(db):
    seed_rbac(db)
    db.commit()


@pytest.fixture
def root(client, db, seeded):
    _make(db, "root@x.com", ["Super Admin"], is_superadmin=True)
    return _hdr(client, "root@x.com")


def _create(client, h, name="Auditor", **kw):
    return client.post(ROLES, headers=h, json={"name": name, **kw})


def _audit(db, action):
    return list(db.scalars(select(AuditLog).where(AuditLog.action == action)))


def test_list_roles_has_user_count_and_flags(client, db, seeded, root):
    _make(db, "e1@x.com", ["Employee"])
    _make(db, "e2@x.com", ["Employee"])
    rows = {r["name"]: r for r in client.get(ROLES, headers=root).json()}
    assert rows["Employee"]["user_count"] == 2
    assert rows["Employee"]["is_system"] is True
    assert rows["Admin"]["user_count"] == 0
    assert "description" in rows["Employee"]


def test_get_role(client, db, seeded, root):
    rid = _role(db, "Employee").id
    r = client.get(f"{ROLES}/{rid}", headers=root)
    assert r.status_code == 200
    assert r.json()["name"] == "Employee"
    assert r.json()["user_count"] == 0
    assert sorted(r.json()["permissions"]) == ["inventory.view", "products.view"]
    assert (
        client.get(f"{ROLES}/{rid.__class__(int=0)}", headers=root).status_code == 404
    )


def test_create_role(client, db, seeded, root):
    r = _create(client, root, "  Auditor  ", description="d", codes=["audit.view"])
    assert r.status_code == 201
    body = r.json()
    assert body["name"] == "Auditor"
    assert body["is_system"] is False
    assert body["permissions"] == ["audit.view"]
    assert body["user_count"] == 0
    assert len(_audit(db, "role.created")) == 1


def test_create_role_validation(client, db, seeded, root):
    assert _create(client, root, "A").status_code == 422
    assert _create(client, root, "x" * 101).status_code == 422
    assert _create(client, root, "ok", description="d" * 501).status_code == 422
    assert _create(client, root, "ok", codes=["nope.view"]).status_code == 422


def test_create_role_duplicate_name_409_case_insensitive(client, db, seeded, root):
    assert _create(client, root, "Auditor").status_code == 201
    r = _create(client, root, "auditor")
    assert r.status_code == 409
    assert r.json()["detail"] == "A role named auditor already exists"
    assert _create(client, root, "admin").status_code == 409


def test_create_role_escalation_blocked(client, db, seeded, root):
    r = _create(client, root, "Mgr", codes=["roles.view", "roles.create"])
    assert r.status_code == 201
    _make(db, "m@x.com", ["Mgr"])
    h = _hdr(client, "m@x.com")
    assert _create(client, h, "Ok", codes=["roles.view"]).status_code == 201
    r = _create(client, h, "Bad", codes=["users.delete"])
    assert r.status_code == 403
    assert _role(db, "Bad") is None


def test_rename_custom_role(client, db, seeded, root):
    rid = _create(client, root, "Auditor", description="a").json()["id"]
    r = client.patch(
        f"{ROLES}/{rid}", headers=root, json={"name": "Reviewer", "description": "b"}
    )
    assert r.status_code == 200
    assert (r.json()["name"], r.json()["description"]) == ("Reviewer", "b")
    a = _audit(db, "role.updated")[0]
    assert a.before == {"name": "Auditor", "description": "a"}
    assert a.after == {"name": "Reviewer", "description": "b"}
    _create(client, root, "Other")
    r = client.patch(f"{ROLES}/{rid}", headers=root, json={"name": "OTHER"})
    assert r.status_code == 409
    assert r.json()["detail"] == "A role named OTHER already exists"
    # renaming to a case-variant of itself is fine
    r = client.patch(f"{ROLES}/{rid}", headers=root, json={"name": "reviewer"})
    assert r.status_code == 200


def test_rename_system_role_400(client, db, seeded, root):
    rid = _role(db, "Employee").id
    r = client.patch(f"{ROLES}/{rid}", headers=root, json={"name": "Staff"})
    assert r.status_code == 400
    assert r.json()["detail"] == "System role names can't be changed"
    r = client.patch(f"{ROLES}/{rid}", headers=root, json={"description": "new"})
    assert r.status_code == 200
    assert r.json()["description"] == "new"


def test_super_admin_patch_400(client, db, seeded, root):
    rid = _role(db, "Super Admin").id
    r = client.patch(f"{ROLES}/{rid}", headers=root, json={"description": "x"})
    assert r.status_code == 400
    assert r.json()["detail"] == "Super Admin cannot be edited"


def test_super_admin_delete_400(client, db, seeded, root):
    r = client.delete(f"{ROLES}/{_role(db, 'Super Admin').id}", headers=root)
    assert r.status_code == 400
    assert r.json()["detail"] == "System roles can't be deleted"


def test_delete_custom_role(client, db, seeded, root):
    rid = _create(client, root, "Auditor").json()["id"]
    assert client.delete(f"{ROLES}/{rid}", headers=root).status_code == 204
    assert client.get(f"{ROLES}/{rid}", headers=root).status_code == 404
    assert len(_audit(db, "role.deleted")) == 1
    assert client.delete(f"{ROLES}/{rid}", headers=root).status_code == 404


def test_delete_system_role_400(client, db, seeded, root):
    r = client.delete(f"{ROLES}/{_role(db, 'Employee').id}", headers=root)
    assert r.status_code == 400
    assert r.json()["detail"] == "System roles can't be deleted"


def test_delete_assigned_role_409(client, db, seeded, root):
    rid = _create(client, root, "Auditor").json()["id"]
    _make(db, "a@x.com", ["Auditor"])
    r = client.delete(f"{ROLES}/{rid}", headers=root)
    assert r.status_code == 409
    assert r.json()["detail"] == (
        "This role is assigned to 1 user — remove it from them first"
    )
    _make(db, "b@x.com", ["Auditor"])
    r = client.delete(f"{ROLES}/{rid}", headers=root)
    assert r.json()["detail"] == (
        "This role is assigned to 2 users — remove it from them first"
    )


def test_catalog_shape_labels_groups(client, db, seeded, root):
    c = client.get(CATALOG, headers=root).json()
    assert [(a["code"], a["label"]) for a in c["actions"]] == [
        ("view", "View"), ("create", "Create"), ("edit", "Edit"),
        ("delete", "Delete"), ("approve", "Approve"), ("export", "Export"),
        ("download", "Download"),
    ]  # fmt: skip
    secs = c["sections"]
    assert len(secs) == 31
    labels = {s["module"]: s["label"] for s in secs}
    assert labels["roles"] == "Roles & Permissions"
    assert labels["hsn"] == "HSN / SAC"
    assert labels["invoice_ai"] == "Invoice Upload & AI"
    assert labels["invoices"] == "Sales Invoices"
    assert labels["audit"] == "Audit Log"
    assert labels["files"] == "Files"
    assert labels["vendor_payments"] == "Vendor Payments"
    assert labels["stock_adjustments"] == "Stock Adjustments"
    assert labels["credit_notes"] == "Credit Notes"
    assert labels["debit_notes"] == "Debit Notes"
    in_use = {s["module"] for s in secs if s["group"] == "in_use"}
    assert in_use == {
        "users", "roles", "audit", "vendors", "customers", "brands", "categories",
        "hsn", "products", "inventory", "purchases", "invoice_ai", "files",
        "settings", "quotations", "sales", "invoices", "payments",
        "journals", "vendor_payments", "reports", "stock_adjustments",
        "credit_notes", "debit_notes", "gst",
    }  # fmt: skip
    assert all(s["group"] in ("in_use", "coming_soon") for s in secs)
    assert all(len(s["actions"]) == 7 for s in secs)
    assert secs[0]["actions"][0] == "users.view"


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("get", ROLES, None),
        ("get", f"{ROLES}/00000000-0000-0000-0000-000000000001", None),
        ("post", ROLES, {"name": "Zed"}),
        ("patch", f"{ROLES}/00000000-0000-0000-0000-000000000001", {"name": "Zed"}),
        ("delete", f"{ROLES}/00000000-0000-0000-0000-000000000001", None),
        ("get", CATALOG, None),
    ],
)
def test_employee_forbidden(client, db, seeded, method, path, body):
    _make(db, "emp@x.com", ["Employee"])
    r = getattr(client, method)(
        path, headers=_hdr(client, "emp@x.com"), **({"json": body} if body else {})
    )
    assert r.status_code == 403


def test_put_permissions_still_works(client, db, seeded, root):
    rid = _create(client, root, "Auditor").json()["id"]
    r = client.put(
        f"{ROLES}/{rid}/permissions", headers=root, json={"codes": ["audit.view"]}
    )
    assert r.status_code == 200
    assert r.json()["user_count"] == 0


def test_delete_role_cleans_permissions_and_audits(client, db, seeded, root):
    rid = _create(client, root, "Auditor", codes=["audit.view", "users.view"]).json()[
        "id"
    ]
    assert client.delete(f"{ROLES}/{rid}", headers=root).status_code == 204
    left = db.scalar(
        select(func.count())
        .select_from(role_permissions)
        .where(role_permissions.c.role_id == uuid.UUID(rid))
    )
    assert left == 0
    a = _audit(db, "role.deleted")[0]
    assert a.before["name"] == "Auditor"
    assert a.before["permissions"] == ["audit.view", "users.view"]


def test_put_permissions_escalation_blocked(client, db, seeded, root):
    rid = _create(client, root, "Auditor", codes=["audit.view"]).json()["id"]
    _make(db, "adm@x.com", ["Admin"])
    r = client.put(
        f"{ROLES}/{rid}/permissions",
        headers=_hdr(client, "adm@x.com"),
        json={"codes": ["audit.view", "roles.delete"]},
    )
    assert r.status_code == 403
    assert r.json()["detail"] == "Cannot grant permissions you do not have"
    got = client.get(f"{ROLES}/{rid}", headers=root).json()
    assert got["permissions"] == ["audit.view"]


def test_noop_patch_writes_no_audit(client, db, seeded, root):
    rid = _create(client, root, "Auditor", description="a").json()["id"]
    r = client.patch(
        f"{ROLES}/{rid}", headers=root, json={"name": "Auditor", "description": "a"}
    )
    assert r.status_code == 200
    assert _audit(db, "role.updated") == []


def _put_codes(client, h, rid, codes):
    return client.put(f"{ROLES}/{rid}/permissions", headers=h, json={"codes": codes})


def test_put_permissions_checks_only_the_change(client, db, seeded, root):
    # Admin holds everything except roles.delete.
    rid = _create(client, root, "Deleter", codes=["roles.delete"]).json()["id"]
    _make(db, "adm@x.com", ["Admin"])
    adm = _hdr(client, "adm@x.com")
    r = _put_codes(client, adm, rid, ["roles.delete", "audit.view"])
    assert r.status_code == 200
    assert sorted(r.json()["permissions"]) == ["audit.view", "roles.delete"]


def test_put_permissions_removing_unheld_code_403(client, db, seeded, root):
    rid = _create(client, root, "Deleter", codes=["roles.delete", "audit.view"]).json()[
        "id"
    ]
    _make(db, "adm@x.com", ["Admin"])
    r = _put_codes(client, _hdr(client, "adm@x.com"), rid, ["audit.view"])
    assert r.status_code == 403
    assert r.json()["detail"] == "Cannot grant permissions you do not have"
    got = client.get(f"{ROLES}/{rid}", headers=root).json()
    assert sorted(got["permissions"]) == ["audit.view", "roles.delete"]


def test_put_permissions_adding_unheld_code_403(client, db, seeded, root):
    rid = _create(client, root, "Viewer", codes=["users.view"]).json()["id"]
    _make(db, "adm@x.com", ["Admin"])
    r = _put_codes(
        client, _hdr(client, "adm@x.com"), rid, ["users.view", "roles.delete"]
    )
    assert r.status_code == 403
    assert r.json()["detail"] == "Cannot grant permissions you do not have"


def test_put_permissions_held_role_still_403(client, db, seeded, root):
    rid = _create(client, root, "Mine", codes=["roles.edit", "users.view"]).json()["id"]
    _make(db, "me@x.com", ["Mine"])
    r = _put_codes(client, _hdr(client, "me@x.com"), rid, ["roles.edit"])
    assert r.status_code == 403
    assert r.json()["detail"] == "You cannot edit a role you hold"


def test_role_out_held_by_me(client, db, seeded, root):
    _make(db, "adm@x.com", ["Admin", "Employee"])
    adm = _hdr(client, "adm@x.com")
    rows = {r["name"]: r for r in client.get(ROLES, headers=adm).json()}
    assert rows["Admin"]["held_by_me"] is True
    assert rows["Employee"]["held_by_me"] is True
    assert rows["Accountant"]["held_by_me"] is False
    rid = _role(db, "Admin").id
    assert client.get(f"{ROLES}/{rid}", headers=adm).json()["held_by_me"] is True
    acc = _role(db, "Accountant").id
    assert client.get(f"{ROLES}/{acc}", headers=adm).json()["held_by_me"] is False
    # root holds only Super Admin
    rows = {r["name"]: r for r in client.get(ROLES, headers=root).json()}
    assert rows["Super Admin"]["held_by_me"] is True
    assert rows["Admin"]["held_by_me"] is False
    created = _create(client, root, "Fresh").json()
    assert created["held_by_me"] is False


def test_list_roles_held_by_me_no_n_plus_one(client, db, seeded, root, engine):
    from sqlalchemy import event

    stmts: list[str] = []

    def _count(conn, cursor, statement, *a):
        stmts.append(statement)

    event.listen(engine, "before_cursor_execute", _count)
    try:
        client.get(ROLES, headers=root)
    finally:
        event.remove(engine, "before_cursor_execute", _count)
    held_q = [s for s in stmts if "user_roles" in s and "role_id" in s]
    # role counts + held_by_me lookup (+ auth's own lookups) — not one per role
    assert len(held_q) < 8


def test_delete_role_locks_row_before_counting(client, db, seeded, root, engine):
    from sqlalchemy import event

    rid = _create(client, root, "Auditor").json()["id"]
    stmts: list[str] = []

    def _capture(conn, cursor, statement, *a):
        stmts.append(statement)

    event.listen(engine, "before_cursor_execute", _capture)
    try:
        assert client.delete(f"{ROLES}/{rid}", headers=root).status_code == 204
    finally:
        event.remove(engine, "before_cursor_execute", _capture)
    lock = [i for i, s in enumerate(stmts) if "FROM roles" in s and "FOR UPDATE" in s]
    count = [i for i, s in enumerate(stmts) if "count(" in s and "user_roles" in s]
    assert lock and count and lock[0] < count[0]
