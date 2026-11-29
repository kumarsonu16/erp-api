import pytest
from sqlalchemy import select

from app.audit.models import AuditLog
from app.auth.models import User
from app.auth.service import create_user
from app.rbac.models import Role
from app.rbac.service import user_role_names
from scripts.seed import SeedError, seed

PW = "a-long-enough-password"


def _admin_logs(db):
    return list(db.scalars(select(AuditLog).where(AuditLog.action == "user.create")))


def test_seed_creates_admin_with_role_and_audit(db):
    msg = seed(db, "Admin@Corp.com", PW)
    assert "created" in msg
    u = db.scalar(select(User).where(User.email == "admin@corp.com"))
    assert u.is_superadmin
    assert user_role_names(db, [u.id])[u.id] == ["Super Admin"]
    [row] = _admin_logs(db)
    assert row.actor_id is None
    assert row.entity_id == u.id
    assert row.after == {"email": "admin@corp.com", "source": "seed"}


def test_seed_is_idempotent_and_leaves_existing_superadmin_roles_alone(db):
    seed(db, "admin@corp.com", PW)
    u = db.scalar(select(User).where(User.email == "admin@corp.com"))
    from app.rbac.service import set_user_roles

    set_user_roles(db, u, [])  # operator deliberately removed the role
    db.commit()
    assert "exists" in seed(db, "admin@corp.com", PW)
    assert user_role_names(db, [u.id])[u.id] == []
    assert len(_admin_logs(db)) == 1


def test_seed_without_admin_env_skips_admin(db):
    assert "skipping" in seed(db, "", "")
    assert db.scalar(select(Role).where(Role.name == "Super Admin")) is not None
    assert _admin_logs(db) == []


def test_seed_refuses_existing_non_superadmin(db):
    create_user(db, "bob@corp.com", "Bob", PW)
    with pytest.raises(SeedError, match="not a superadmin"):
        seed(db, "bob@corp.com", PW)
    u = db.scalar(select(User).where(User.email == "bob@corp.com"))
    assert not u.is_superadmin
    assert user_role_names(db, [u.id])[u.id] == []


@pytest.mark.parametrize(
    "email,password",
    [
        ("not-an-email", PW),
        ("a@b", PW),
        ("@corp.com", PW),
        ("a@@corp.com", PW),
        ("a@corp.", PW),
        ("admin@corp.com", "short"),
        ("admin@corp.com", "REPLACE_ME"),
        ("replace_me", PW),
        ("REPLACE_ME", "REPLACE_ME"),
    ],
)
def test_seed_rejects_invalid_credentials(db, email, password):
    with pytest.raises(SeedError):
        seed(db, email, password)
    assert db.scalar(select(User).where(User.email == email.lower())) is None


def test_main_exits_nonzero_on_invalid(monkeypatch, db):
    from scripts import seed as seed_mod

    monkeypatch.setattr(seed_mod, "get_db", lambda: iter([db]))
    monkeypatch.setenv("SEED_ADMIN_EMAIL", "bad")
    monkeypatch.setenv("SEED_ADMIN_PASSWORD", PW)
    assert seed_mod.main() == 1
