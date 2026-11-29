import uuid
from collections.abc import Callable
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.audit.service import record
from app.auth import service as auth_service
from app.auth.models import User
from app.db import get_db
from app.rbac import service
from app.rbac.deps import require
from app.rbac.models import Role
from app.rbac.permissions import ALL_CODES
from app.rbac.schemas import (
    RoleOut,
    RolePermissionsIn,
    UserCreate,
    UserList,
    UserOut,
    UserUpdate,
)

router = APIRouter(prefix="/api/crm", tags=["rbac"])

DbSession = Annotated[Session, Depends(get_db)]
Actor = Annotated[User, Depends(require("users.edit"))]


def _user_out(user: User, roles: list[str]) -> UserOut:
    return UserOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        is_active=user.is_active,
        is_superadmin=user.is_superadmin,
        roles=roles,
    )


def _role_out(role: Role) -> RoleOut:
    return RoleOut(
        id=role.id,
        name=role.name,
        description=role.description,
        is_system=role.is_system,
        permissions=[p.code for p in role.permissions],
    )


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _guard(check: Callable[..., None], *args: Any) -> None:
    try:
        check(*args)
    except service.Forbidden as e:
        raise HTTPException(status.HTTP_403_FORBIDDEN, str(e)) from None


def _unknown_roles() -> HTTPException:
    return HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown role id")


@router.get("/users", response_model=UserList)
def list_users(
    db: DbSession,
    _: Annotated[User, Depends(require("users.view"))],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 25,
    q: Annotated[str | None, Query(max_length=200)] = None,
) -> UserList:
    where = []
    if q:
        like = f"%{q.strip().lower().replace('%', r'\%').replace('_', r'\_')}%"
        where.append(
            or_(
                func.lower(User.email).like(like, escape="\\"),
                func.lower(User.full_name).like(like, escape="\\"),
            )
        )
    total = db.scalar(select(func.count()).select_from(User).where(*where)) or 0
    users = db.scalars(
        select(User)
        .where(*where)
        .order_by(User.email)
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).all()
    names = service.user_role_names(db, [u.id for u in users])
    return UserList(
        items=[_user_out(u, names[u.id]) for u in users],
        total=total,
        page=page,
        page_size=page_size,
    )


@router.post("/users", response_model=UserOut, status_code=status.HTTP_201_CREATED)
def create_user(
    body: UserCreate,
    request: Request,
    db: DbSession,
    actor: Annotated[User, Depends(require("users.create"))],
) -> UserOut:
    email = auth_service.normalize_email(body.email)
    if db.scalar(select(User.id).where(User.email == email)) is not None:
        raise HTTPException(status.HTTP_409_CONFLICT, "Email already registered")
    try:
        roles = service.load_roles(db, body.role_ids)
    except service.UnknownRoles:
        raise _unknown_roles() from None
    _guard(service.check_can_assign, db, actor, roles)
    try:
        user = auth_service.create_user(
            db, email, body.full_name, body.password, commit=False
        )
        service.set_user_roles(db, user, body.role_ids)
        out = _user_out(user, service.user_role_names(db, [user.id])[user.id])
        record(
            db,
            actor=actor,
            action="user.create",
            entity_type="user",
            entity_id=user.id,
            after=out.model_dump(mode="json"),
            ip=_ip(request),
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise HTTPException(
            status.HTTP_409_CONFLICT, "Email already registered"
        ) from None
    return out


@router.patch("/users/{user_id}", response_model=UserOut)
def update_user(
    user_id: uuid.UUID,
    body: UserUpdate,
    request: Request,
    db: DbSession,
    actor: Actor,
) -> UserOut:
    user = db.get(User, user_id)
    if user is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "User not found")
    if user.is_superadmin and not actor.is_superadmin:
        raise HTTPException(
            status.HTTP_403_FORBIDDEN, "Only a superadmin can modify a superadmin"
        )
    if body.is_active is False and user.id == actor.id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "You cannot deactivate your own account"
        )
    if (
        body.is_active is False
        and user.is_superadmin
        and user.is_active
        and service.active_superadmins_excluding(db, user.id) == 0
    ):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Cannot deactivate the last active superadmin"
        )
    if body.role_ids is not None and user.id == actor.id:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "You cannot change your own roles"
        )
    roles = []
    if body.role_ids is not None:
        try:
            roles = service.load_roles(db, body.role_ids)
        except service.UnknownRoles:
            raise _unknown_roles() from None
        _guard(service.check_can_assign, db, actor, roles)
    before = {
        "full_name": user.full_name,
        "is_active": user.is_active,
        "roles": service.user_role_names(db, [user.id])[user.id],
    }
    if body.full_name is not None:
        user.full_name = body.full_name
    if body.is_active is not None:
        user.is_active = body.is_active
        if not body.is_active:
            auth_service.revoke_user_sessions(db, user.id)
    if body.role_ids is not None:
        service.set_user_roles(db, user, body.role_ids)
    out = _user_out(user, service.user_role_names(db, [user.id])[user.id])
    after = {
        "full_name": out.full_name,
        "is_active": out.is_active,
        "roles": out.roles,
    }
    record(
        db,
        actor=actor,
        action="user.update",
        entity_type="user",
        entity_id=user.id,
        before={k: v for k, v in before.items() if v != after[k]},
        after={k: v for k, v in after.items() if v != before[k]},
        ip=_ip(request),
    )
    db.commit()
    return out


@router.get("/roles", response_model=list[RoleOut])
def list_roles(
    db: DbSession, _: Annotated[User, Depends(require("roles.view"))]
) -> list[RoleOut]:
    return [_role_out(r) for r in db.scalars(select(Role).order_by(Role.name))]


@router.put("/roles/{role_id}/permissions", response_model=RoleOut)
def set_role_permissions(
    role_id: uuid.UUID,
    body: RolePermissionsIn,
    request: Request,
    db: DbSession,
    actor: Annotated[User, Depends(require("roles.edit"))],
) -> RoleOut:
    role = db.get(Role, role_id)
    if role is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Role not found")
    if role.name == "Super Admin":
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "Super Admin permissions cannot be edited"
        )
    if not set(body.codes) <= set(ALL_CODES):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown permission code"
        )
    _guard(service.check_can_edit_role, db, actor, role, body.codes)
    before = sorted(p.code for p in role.permissions)
    try:
        service.set_role_permissions(db, role, body.codes)
    except service.UnknownPermissions:
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown permission code"
        ) from None
    record(
        db,
        actor=actor,
        action="role.permissions_update",
        entity_type="role",
        entity_id=role.id,
        before={"permissions": before},
        after={"permissions": sorted(p.code for p in role.permissions)},
        ip=_ip(request),
    )
    db.commit()
    return _role_out(role)
