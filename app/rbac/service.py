import uuid
from collections.abc import Sequence

from sqlalchemy import delete, insert, select
from sqlalchemy.orm import Session

from app.auth.models import User
from app.rbac.models import Permission, Role, role_permissions, user_roles
from app.rbac.permissions import ALL_CODES


class UnknownRoles(Exception):
    pass


class UnknownPermissions(Exception):
    pass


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
