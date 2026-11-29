from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request, Response, status
from sqlalchemy.orm import Session

from app.auth import service
from app.auth.deps import CurrentUser
from app.auth.ratelimit import RateLimiter, get_login_limiter
from app.auth.schemas import LoginRequest, MeResponse, TokenResponse
from app.config import get_settings
from app.db import get_db
from app.rbac.service import user_permissions

router = APIRouter(prefix="/api/crm/auth", tags=["auth"])

DbSession = Annotated[Session, Depends(get_db)]
Limiter = Annotated[RateLimiter, Depends(get_login_limiter)]

COOKIE = "refresh_token"
COOKIE_PATH = "/api/crm/auth"
MAX_FAILURES = 5


def _set_cookie(response: Response, raw: str) -> None:
    s = get_settings()
    response.set_cookie(
        COOKIE,
        raw,
        max_age=s.refresh_token_days * 86400,
        httponly=True,
        samesite="strict",
        secure=s.environment not in ("development", "test"),
        path=COOKIE_PATH,
    )


def _ip(request: Request) -> str | None:
    return request.client.host if request.client else None


def _unauthorized(detail: str) -> HTTPException:
    return HTTPException(status.HTTP_401_UNAUTHORIZED, detail=detail)


@router.post("/login", response_model=TokenResponse)
def login(
    body: LoginRequest,
    request: Request,
    response: Response,
    db: DbSession,
    limiter: Limiter,
) -> TokenResponse:
    key = f"login:{service.normalize_email(body.email)}"
    # Reserve an attempt atomically before checking the password so parallel
    # requests cannot all slip under the limit.
    ip = request.client.host if request.client else None
    if limiter.hit(key) > MAX_FAILURES:
        service.record_login_locked(db, body.email, ip)
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many failed attempts. Try again later.",
            headers={"Retry-After": "900"},
        )
    try:
        access, raw = service.login(
            db,
            body.email,
            body.password,
            ip=ip,
        )
    except service.AuthError as e:
        raise _unauthorized(str(e)) from None
    limiter.reset(key)
    _set_cookie(response, raw)
    return TokenResponse(access_token=access)


@router.post("/refresh", response_model=TokenResponse)
def refresh(
    request: Request,
    response: Response,
    db: DbSession,
    refresh_token: Annotated[str | None, Cookie()] = None,
) -> TokenResponse:
    if not refresh_token:
        raise _unauthorized(service.INVALID_SESSION)
    try:
        access, raw = service.rotate_refresh(db, refresh_token, _ip(request))
    except service.AuthError as e:
        raise _unauthorized(str(e)) from None
    _set_cookie(response, raw)
    return TokenResponse(access_token=access)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
def logout(
    request: Request,
    response: Response,
    db: DbSession,
    refresh_token: Annotated[str | None, Cookie()] = None,
) -> None:
    if refresh_token:
        service.logout(db, refresh_token, _ip(request))
    response.delete_cookie(COOKIE, path=COOKIE_PATH)


@router.get("/me", response_model=MeResponse)
def me(user: CurrentUser, db: DbSession) -> MeResponse:
    return MeResponse(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        is_superadmin=user.is_superadmin,
        permissions=sorted(user_permissions(db, user)),
    )
