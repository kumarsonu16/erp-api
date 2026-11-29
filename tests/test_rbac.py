import pytest
from sqlalchemy import func, select

from app.auth.service import create_user
from app.rbac.models import Permission, Role
from app.rbac.permissions import ALL_CODES
from app.rbac.seed import seed_rbac

PW = "correct horse battery"
ME = "/api/crm/auth/me"
USERS = "/api/crm/users"
ROLES = "/api/crm/roles"


@pytest.fixture
def seeded(db):
    seed_rbac(db)
    db.commit()


def _role(db, name):
    return db.scalar(select(Role).where(Role.name == name))


def _make(db, email, role_names=(), **kw):
    user = create_user(db, email, email.split("@")[0], PW, **kw)
    from app.rbac.service import set_user_roles

    set_user_roles(db, user, [_role(db, n).id for n in role_names])
    db.commit()
    return user


def _hdr(client, email):
    r = client.post("/api/crm/auth/login", json={"email": email, "password": PW})
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


def test_seed_is_idempotent(db):
    seed_rbac(db)
    seed_rbac(db)
    db.commit()
    assert db.scalar(select(func.count()).select_from(Role)) == 8
    assert db.scalar(select(func.count()).select_from(Permission)) == len(ALL_CODES)
    assert len(ALL_CODES) == 27 * 7


def test_sales_executive_cannot_create_user(client, db, seeded):
    _make(db, "se@x.com", ["Sales Executive"])
    r = client.post(
        USERS,
        headers=_hdr(client, "se@x.com"),
        json={
            "email": "n@x.com",
            "full_name": "N",
            "password": "x" * 12,
            "role_ids": [],
        },
    )
    assert r.status_code == 403
    assert r.json() == {"detail": "Missing permission: users.create"}


def test_unauthenticated_is_401_not_403(client, seeded):
    assert client.get(USERS).status_code == 401


def test_admin_can_create_user_and_assign_role(client, db, seeded):
    _make(db, "adm@x.com", ["Admin"])
    hdr = _hdr(client, "adm@x.com")
    role = _role(db, "Sales Executive")
    r = client.post(
        USERS,
        headers=hdr,
        json={
            "email": "New@X.com",
            "full_name": "New",
            "password": PW + " 123",
            "role_ids": [str(role.id)],
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["email"] == "new@x.com"
    assert body["roles"] == ["Sales Executive"]
    assert "password_hash" not in body
    new_hdr = {
        "Authorization": "Bearer "
        + client.post(
            "/api/crm/auth/login",
            json={"email": "new@x.com", "password": PW + " 123"},
        ).json()["access_token"]
    }
    perms = client.get(ME, headers=new_hdr).json()["permissions"]
    expected = sorted(p.code for p in role.permissions)
    assert perms == expected and perms


def test_create_user_duplicate_409_and_unknown_role_422(client, db, seeded):
    _make(db, "adm@x.com", ["Admin"])
    hdr = _hdr(client, "adm@x.com")
    base = {
        "email": "adm@x.com",
        "full_name": "D",
        "password": "x" * 12,
        "role_ids": [],
    }
    assert client.post(USERS, headers=hdr, json=base).status_code == 409
    bad = {
        **base,
        "email": "z@x.com",
        "role_ids": ["00000000-0000-0000-0000-000000000001"],
    }
    assert client.post(USERS, headers=hdr, json=bad).status_code == 422
    short = {**base, "email": "z@x.com", "password": "short"}
    assert client.post(USERS, headers=hdr, json=short).status_code == 422


def test_superadmin_has_all_permissions(client, db, seeded):
    _make(db, "root@x.com", ["Super Admin"], is_superadmin=True)
    perms = client.get(ME, headers=_hdr(client, "root@x.com")).json()["permissions"]
    assert perms == sorted(ALL_CODES)


def test_union_of_multiple_roles(client, db, seeded):
    _make(db, "u@x.com", ["Sales Executive", "Inventory Manager"])
    perms = client.get(ME, headers=_hdr(client, "u@x.com")).json()["permissions"]
    assert "inventory.create" in perms and "quotations.create" in perms
    assert perms == sorted(perms)


def test_default_role_mappings(db, seeded):
    admin = {p.code for p in _role(db, "Admin").permissions}
    assert admin == set(ALL_CODES) - {"roles.delete"}
    emp = {p.code for p in _role(db, "Employee").permissions}
    assert emp == {"products.view", "inventory.view"}


def test_cannot_deactivate_self(client, db, seeded):
    u = _make(db, "adm@x.com", ["Admin"])
    r = client.patch(
        f"{USERS}/{u.id}", headers=_hdr(client, "adm@x.com"), json={"is_active": False}
    )
    assert r.status_code == 400


def test_deactivate_revokes_refresh_tokens(client, db, seeded):
    from app.auth.models import RefreshToken

    _make(db, "adm@x.com", ["Admin"])
    victim = _make(db, "v@x.com", ["Employee"])
    _hdr(client, "v@x.com")
    r = client.patch(
        f"{USERS}/{victim.id}",
        headers=_hdr(client, "adm@x.com"),
        json={"is_active": False},
    )
    assert r.status_code == 200
    rows = db.scalars(
        select(RefreshToken).where(RefreshToken.user_id == victim.id)
    ).all()
    assert rows and all(t.revoked_at is not None for t in rows)


def test_patch_user_roles_and_name_and_404(client, db, seeded):
    _make(db, "adm@x.com", ["Admin"])
    hdr = _hdr(client, "adm@x.com")
    v = _make(db, "v@x.com", ["Employee"])
    r = client.patch(
        f"{USERS}/{v.id}",
        headers=hdr,
        json={"full_name": "Vee", "role_ids": [str(_role(db, "Accountant").id)]},
    )
    assert r.status_code == 200
    assert r.json()["full_name"] == "Vee" and r.json()["roles"] == ["Accountant"]
    missing = client.patch(
        f"{USERS}/00000000-0000-0000-0000-000000000009", headers=hdr, json={}
    )
    assert missing.status_code == 404


def test_list_users_paging_and_search(client, db, seeded):
    _make(db, "adm@x.com", ["Admin"])
    _make(db, "alice@x.com", ["Employee"])
    hdr = _hdr(client, "adm@x.com")
    r = client.get(USERS, headers=hdr, params={"q": "alice"})
    body = r.json()
    assert body["total"] == 1 and body["items"][0]["roles"] == ["Employee"]
    assert client.get(USERS, headers=hdr, params={"page_size": 101}).status_code == 422
    r = client.get(USERS, headers=hdr, params={"page_size": 1, "page": 2})
    assert len(r.json()["items"]) == 1 and r.json()["total"] == 2


def test_list_roles_and_update_permissions(client, db, seeded):
    _make(db, "adm@x.com", ["Admin"])
    hdr = _hdr(client, "adm@x.com")
    roles = client.get(ROLES, headers=hdr).json()
    assert len(roles) == 8
    emp = next(r for r in roles if r["name"] == "Employee")
    assert sorted(emp["permissions"]) == ["inventory.view", "products.view"]
    url = f"{ROLES}/{emp['id']}/permissions"
    r = client.put(url, headers=hdr, json={"codes": ["vendors.view"]})
    assert r.status_code == 200 and r.json()["permissions"] == ["vendors.view"]
    assert (
        client.put(url, headers=hdr, json={"codes": ["nope.view"]}).status_code == 422
    )
    sa_id = next(r for r in roles if r["name"] == "Super Admin")["id"]
    r = client.put(f"{ROLES}/{sa_id}/permissions", headers=hdr, json={"codes": []})
    assert r.status_code == 400


def test_require_rejects_unknown_code():
    from app.rbac.deps import require

    with pytest.raises(ValueError):
        require("vendors.typo")
