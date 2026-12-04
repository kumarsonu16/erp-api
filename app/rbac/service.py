import uuid
from collections.abc import Sequence

from sqlalchemy import delete, func, insert, select
from sqlalchemy.orm import Session

from app.auth.models import User
from app.rbac.models import Permission, Role, role_permissions, user_roles
from app.rbac.permissions import ALL_CODES


class UnknownRoles(Exception):
    pass


class UnknownPermissions(Exception):
    pass


class Forbidden(Exception):
    """Actor lacks the authority for the requested grant; message is client-safe."""


SUPER_ADMIN = "Super Admin"
CANNOT_GRANT = "Cannot grant permissions you do not have"


def load_roles(db: Session, role_ids: Sequence[uuid.UUID]) -> list[Role]:
    ids = set(role_ids)
    roles = list(db.scalars(select(Role).where(Role.id.in_(ids)))) if ids else []
    if len(roles) != len(ids):
        raise UnknownRoles
    return roles


def check_can_assign(db: Session, actor: User, roles: Sequence[Role]) -> None:
    """Non-superadmins may only hand out roles within their own permissions."""
    if actor.is_superadmin:
        return
    own = user_permissions(db, actor)
    for role in roles:
        if role.name == SUPER_ADMIN or not {p.code for p in role.permissions} <= own:
            raise Forbidden(CANNOT_GRANT)


def check_can_grant(db: Session, actor: User, codes: Sequence[str]) -> None:
    """Non-superadmins may only grant permissions they hold themselves."""
    if actor.is_superadmin:
        return
    if not set(codes) <= user_permissions(db, actor):
        raise Forbidden(CANNOT_GRANT)


def check_can_edit_role(
    db: Session, actor: User, role: Role, codes: Sequence[str]
) -> None:
    if actor.is_superadmin:
        return
    held = db.scalar(
        select(user_roles.c.role_id).where(
            user_roles.c.user_id == actor.id, user_roles.c.role_id == role.id
        )
    )
    if held is not None:
        raise Forbidden("You cannot edit a role you hold")
    # Only the change needs authority: codes added or removed, not ones kept.
    current = {p.code for p in role.permissions}
    check_can_grant(db, actor, sorted(set(codes) ^ current))


def held_role_ids(db: Session, user: User) -> set[uuid.UUID]:
    return set(
        db.scalars(select(user_roles.c.role_id).where(user_roles.c.user_id == user.id))
    )


def lock_role(db: Session, role: Role) -> None:
    """Row-lock the role so concurrent assignments wait for this transaction."""
    db.execute(select(Role.id).where(Role.id == role.id).with_for_update())


def active_superadmins_excluding(db: Session, user_id: uuid.UUID) -> int:
    return len(
        db.scalars(
            select(User.id).where(
                User.is_superadmin.is_(True),
                User.is_active.is_(True),
                User.id != user_id,
            )
        ).all()
    )


def user_permissions(db: Session, user: User) -> set[str]:
    if user.is_superadmin:
        return set(ALL_CODES)
    stmt = (
        select(Permission.code)
        .join(role_permissions, role_permissions.c.permission_id == Permission.id)
        .join(user_roles, user_roles.c.role_id == role_permissions.c.role_id)
        .where(user_roles.c.user_id == user.id)
    )
    return set(db.scalars(stmt))


def set_user_roles(db: Session, user: User, role_ids: Sequence[uuid.UUID]) -> None:
    ids = set(role_ids)
    found = set(db.scalars(select(Role.id).where(Role.id.in_(ids)))) if ids else set()
    if found != ids:
        raise UnknownRoles
    db.execute(delete(user_roles).where(user_roles.c.user_id == user.id))
    if ids:
        db.execute(
            insert(user_roles), [{"user_id": user.id, "role_id": r} for r in ids]
        )


def user_role_names(
    db: Session, user_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[str]]:
    out: dict[uuid.UUID, list[str]] = {u: [] for u in user_ids}
    rows = db.execute(
        select(user_roles.c.user_id, Role.name)
        .join(Role, Role.id == user_roles.c.role_id)
        .where(user_roles.c.user_id.in_(user_ids))
        .order_by(Role.name)
    )
    for uid, name in rows:
        out[uid].append(name)
    return out


def set_role_permissions(db: Session, role: Role, codes: Sequence[str]) -> None:
    wanted = set(codes)
    if not wanted <= set(ALL_CODES):
        raise UnknownPermissions
    perms = (
        list(db.scalars(select(Permission).where(Permission.code.in_(wanted))))
        if wanted
        else []
    )
    role.permissions = perms


def role_user_counts(
    db: Session, role_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, int]:
    out = {r: 0 for r in role_ids}
    rows = db.execute(
        select(user_roles.c.role_id, func.count())
        .where(user_roles.c.role_id.in_(role_ids))
        .group_by(user_roles.c.role_id)
    )
    for rid, n in rows:
        out[rid] = n
    return out


def role_name_taken(
    db: Session, name: str, exclude_id: uuid.UUID | None = None
) -> bool:
    stmt = select(Role.id).where(func.lower(Role.name) == name.lower())
    if exclude_id is not None:
        stmt = stmt.where(Role.id != exclude_id)
    return db.scalar(stmt) is not None
