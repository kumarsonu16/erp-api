from collections.abc import Callable
from typing import Annotated

from fastapi import Depends, HTTPException, status
from sqlalchemy.orm import Session

from app.auth.deps import CurrentUser
from app.auth.models import User
from app.db import get_db
from app.rbac.permissions import ALL_CODES
from app.rbac.service import user_permissions


def require(code: str) -> Callable[..., User]:
    if code not in ALL_CODES:
        raise ValueError(f"Unknown permission code: {code}")

    def dependency(user: CurrentUser, db: Annotated[Session, Depends(get_db)]) -> User:
        if code not in user_permissions(db, user):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN, detail=f"Missing permission: {code}"
            )
        return user

    return dependency


def require_any(*codes: str) -> Callable[..., User]:
    """Allow the request when the user holds at least one of `codes`."""
    if not codes:
        raise ValueError("require_any needs at least one permission code")
    unknown = [c for c in codes if c not in ALL_CODES]
    if unknown:
        raise ValueError(f"Unknown permission code(s): {', '.join(unknown)}")

    def dependency(user: CurrentUser, db: Annotated[Session, Depends(get_db)]) -> User:
        if user_permissions(db, user).isdisjoint(codes):
            raise HTTPException(
                status.HTTP_403_FORBIDDEN,
                detail=f"Missing permission: one of {', '.join(codes)}",
            )
        return user

    return dependency
