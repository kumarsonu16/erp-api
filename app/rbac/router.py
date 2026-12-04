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
from app.rbac.permissions import (
    ACTION_LABELS,
    ACTIONS,
    ALL_CODES,
    IN_USE_MODULES,
    MODULE_LABELS,
    MODULES,
)
from app.rbac.schemas import (
    CatalogAction,
    CatalogSection,
    PermissionCatalog,
    RoleCreate,
    RoleOut,
    RolePermissionsIn,
    RoleUpdate,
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


def _role_out(
    db: Session,
    role: Role,
    actor: User,
    user_count: int | None = None,
    held: set[uuid.UUID] | None = None,
) -> RoleOut:
    if user_count is None:
        user_count = service.role_user_counts(db, [role.id])[role.id]
    if held is None:
        held = service.held_role_ids(db, actor)
    return RoleOut(
        id=role.id,
        name=role.name,
        description=role.description,
        is_system=role.is_system,
        permissions=[p.code for p in role.permissions],
        user_count=user_count,
        held_by_me=role.id in held,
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
    db: DbSession, actor: Annotated[User, Depends(require("roles.view"))]
) -> list[RoleOut]:
    roles = list(db.scalars(select(Role).order_by(Role.name)))
    counts = service.role_user_counts(db, [r.id for r in roles])
    held = service.held_role_ids(db, actor)
    return [_role_out(db, r, actor, counts[r.id], held) for r in roles]


@router.get("/permissions/catalog", response_model=PermissionCatalog)
def permission_catalog(
    _: Annotated[User, Depends(require("roles.view"))],
) -> PermissionCatalog:
    return PermissionCatalog(
        actions=[CatalogAction(code=a, label=ACTION_LABELS[a]) for a in ACTIONS],
        sections=[
            CatalogSection(
                module=m,
                label=MODULE_LABELS[m],
                group="in_use" if m in IN_USE_MODULES else "coming_soon",
                actions=[f"{m}.{a}" for a in ACTIONS],
            )
            for m in MODULES
        ],
    )


def _name_conflict(name: str) -> HTTPException:
    return HTTPException(
        status.HTTP_409_CONFLICT, f"A role named {name} already exists"
    )


def _get_role(db: Session, role_id: uuid.UUID) -> Role:
    role = db.get(Role, role_id)
    if role is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "Role not found")
    return role


@router.get("/roles/{role_id}", response_model=RoleOut)
def get_role(
    role_id: uuid.UUID,
    db: DbSession,
    actor: Annotated[User, Depends(require("roles.view"))],
) -> RoleOut:
    return _role_out(db, _get_role(db, role_id), actor)


@router.post("/roles", response_model=RoleOut, status_code=status.HTTP_201_CREATED)
def create_role(
    body: RoleCreate,
    request: Request,
    db: DbSession,
    actor: Annotated[User, Depends(require("roles.create"))],
) -> RoleOut:
    if not set(body.codes) <= set(ALL_CODES):
        raise HTTPException(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "Unknown permission code"
        )
    _guard(service.check_can_grant, db, actor, body.codes)
    if service.role_name_taken(db, body.name):
        raise _name_conflict(body.name)
    try:
        role = Role(name=body.name, description=body.description, is_system=False)
        db.add(role)
        db.flush()
        service.set_role_permissions(db, role, body.codes)
        out = _role_out(db, role, actor, 0, held=set())
        record(
            db,
            actor=actor,
            action="role.created",
            entity_type="role",
            entity_id=role.id,
            after={
                "name": out.name,
                "description": out.description,
                "permissions": sorted(out.permissions),
            },
            ip=_ip(request),
        )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _name_conflict(body.name) from None
    return out


@router.patch("/roles/{role_id}", response_model=RoleOut)
def update_role(
    role_id: uuid.UUID,
    body: RoleUpdate,
    request: Request,
    db: DbSession,
    actor: Annotated[User, Depends(require("roles.edit"))],
) -> RoleOut:
    role = _get_role(db, role_id)
    if role.name == service.SUPER_ADMIN:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "Super Admin cannot be edited")
    renaming = body.name is not None and body.name != role.name
    if renaming and role.is_system:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "System role names can't be changed"
        )
    if renaming and service.role_name_taken(db, body.name, role.id):
        raise _name_conflict(body.name)
    before = {"name": role.name, "description": role.description}
    try:
        if body.name is not None:
            role.name = body.name
        if body.description is not None:
            role.description = body.description
        after = {"name": role.name, "description": role.description}
        if after != before:
            record(
                db,
                actor=actor,
                action="role.updated",
                entity_type="role",
                entity_id=role.id,
                before=before,
                after=after,
                ip=_ip(request),
            )
        db.commit()
    except IntegrityError:
        db.rollback()
        raise _name_conflict(body.name or "") from None
    return _role_out(db, role, actor)


@router.delete("/roles/{role_id}", status_code=status.HTTP_204_NO_CONTENT)
def delete_role(
    role_id: uuid.UUID,
    request: Request,
    db: DbSession,
    actor: Annotated[User, Depends(require("roles.delete"))],
) -> None:
    role = _get_role(db, role_id)
    if role.is_system:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST, "System roles can't be deleted"
        )
    service.lock_role(db, role)
    n = service.role_user_counts(db, [role.id])[role.id]
    if n:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"This role is assigned to {n} {'user' if n == 1 else 'users'}"
            " — remove it from them first",
        )
    record(
        db,
        actor=actor,
        action="role.deleted",
        entity_type="role",
        entity_id=role.id,
        before={
            "name": role.name,
            "description": role.description,
            "permissions": sorted(p.code for p in role.permissions),
        },
        ip=_ip(request),
    )
    db.delete(role)
    db.commit()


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
    return _role_out(db, role, actor)
