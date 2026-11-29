import pytest
from pydantic import ValidationError

from app.auth.models import RefreshToken, User
from app.auth.security import hash_password, verify_password
from app.auth.service import create_user
from app.config import Settings

PW = "correct horse battery"
LOGIN = "/api/crm/auth/login"
REFRESH = "/api/crm/auth/refresh"
ME = "/api/crm/auth/me"


@pytest.fixture
def user(db):
    return create_user(db, "A@x.com", "Alice", PW)


def _login(client, email="a@x.com", password=PW):
    return client.post(LOGIN, json={"email": email, "password": password})


def test_login_success_sets_cookie_and_returns_token(client, user):
    r = _login(client)
    assert r.status_code == 200
    assert r.json()["access_token"]
    cookie = r.headers["set-cookie"].lower()
    assert "refresh_token=" in cookie
    assert "httponly" in cookie
    assert "samesite=strict" in cookie
    assert "path=/api/crm/auth" in cookie


def test_login_wrong_password_401(client, user):
    r = _login(client, password="nope")
    assert r.status_code == 401
    assert r.json() == {"detail": "Invalid email or password"}


def test_login_unknown_email_401(client, user):
    r = _login(client, email="ghost@x.com")
    assert r.status_code == 401
    assert r.json() == {"detail": "Invalid email or password"}


def test_me_requires_token(client):
    r = client.get(ME)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


def test_me_returns_profile(client, user):
    token = _login(client).json()["access_token"]
    r = client.get(ME, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert r.json() == {
        "id": str(user.id),
        "email": "a@x.com",
        "full_name": "Alice",
        "is_superadmin": False,
        "permissions": [],
    }


def test_me_rejects_refresh_typed_and_garbage_tokens(client, user):
    import jwt

    from app.config import get_settings

    bad = jwt.encode(
        {"sub": str(user.id), "type": "refresh", "exp": 9999999999},
        get_settings().jwt_secret,
        algorithm="HS256",
    )
    for tok in (bad, "garbage"):
        r = client.get(ME, headers={"Authorization": f"Bearer {tok}"})
        assert r.status_code == 401
        assert r.headers["www-authenticate"] == "Bearer"


def test_refresh_rotates_token(client, user):
    _login(client)
    old = client.cookies.get("refresh_token")
    r = client.post(REFRESH)
    assert r.status_code == 200
    assert r.json()["access_token"]
    new = client.cookies.get("refresh_token")
    assert new and new != old
    client.cookies.clear()
    client.cookies.set("refresh_token", old, path="/api/crm/auth")
    assert client.post(REFRESH).status_code == 401


def test_refresh_reuse_revokes_family(client, user, db):
    _login(client)
    old = client.cookies.get("refresh_token")
    assert client.post(REFRESH).status_code == 200
    new = client.cookies.get("refresh_token")
    client.cookies.clear()
    client.cookies.set("refresh_token", old, path="/api/crm/auth")
    assert client.post(REFRESH).status_code == 401
    client.cookies.clear()
    client.cookies.set("refresh_token", new, path="/api/crm/auth")
    assert client.post(REFRESH).status_code == 401
    assert db.query(RefreshToken).filter(RefreshToken.revoked_at.is_(None)).count() == 0


def test_refresh_without_cookie_401(client):
    assert client.post(REFRESH).status_code == 401


def test_logout_revokes_refresh(client, user):
    _login(client)
    old = client.cookies.get("refresh_token")
    assert client.post("/api/crm/auth/logout").status_code == 204
    client.cookies.clear()
    client.cookies.set("refresh_token", old, path="/api/crm/auth")
    assert client.post(REFRESH).status_code == 401


def test_inactive_user_rejected(client, user, db):
    token = _login(client).json()["access_token"]
    user.is_active = False
    db.commit()
    r = client.get(ME, headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401
    assert client.post(REFRESH).status_code == 401
    assert _login(client).status_code == 401


def test_email_case_insensitive(client, user):
    assert _login(client, email="a@X.com").status_code == 200


def test_create_user_duplicate_email_case_insensitive(db, user):
    from sqlalchemy.exc import IntegrityError

    with pytest.raises(IntegrityError):
        create_user(db, "a@X.COM", "Dup", PW)
    db.rollback()


def test_login_rate_limited_after_5_failures(client, user):
    for _ in range(5):
        assert _login(client, password="bad").status_code == 401
    assert _login(client).status_code == 429  # correct password still blocked


def test_successful_login_resets_counter(client, user):
    for _ in range(4):
        _login(client, password="bad")
    assert _login(client).status_code == 200
    for _ in range(5):
        assert _login(client, password="bad").status_code == 401
    assert _login(client).status_code == 429


def test_password_hashing_roundtrip():
    h = hash_password("s3cret")
    assert h != "s3cret"
    assert verify_password("s3cret", h)
    assert not verify_password("other", h)


def test_user_model_defaults(db, user):
    u = db.get(User, user.id)
    assert u.is_active is True and u.is_superadmin is False and u.last_login_at is None


def test_prod_rejects_default_or_short_jwt_secret():
    with pytest.raises(ValidationError):
        Settings(environment="production")
    with pytest.raises(ValidationError):
        Settings(environment="staging", jwt_secret="short")
    Settings(environment="production", jwt_secret="x" * 32)
    Settings(environment="development")


def test_cors_wildcard_rejected():
    with pytest.raises(ValidationError):
        Settings(cors_origins=["*"])
