import json
import uuid
from typing import Any

from sqlalchemy.orm import Session

from app.audit.models import AuditLog
from app.auth.models import User

SENSITIVE = frozenset({"password", "password_hash", "token_hash"})


def _clean(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items() if k not in SENSITIVE}
    if isinstance(value, list | tuple | set):
        return [_clean(v) for v in value]
    return value


def _safe(data: dict[str, Any] | None) -> dict[str, Any] | None:
    if data is None:
        return None
    return json.loads(json.dumps(_clean(data), default=str))


def record(
    db: Session,
    *,
    actor: User | None,
    action: str,
    entity_type: str,
    entity_id: uuid.UUID | None,
    before: dict[str, Any] | None = None,
    after: dict[str, Any] | None = None,
    ip: str | None = None,
) -> None:
    """Add an audit row in the caller's transaction; the caller commits."""
    db.add(
        AuditLog(
            actor_id=actor.id if actor else None,
            action=action,
            entity_type=entity_type,
            entity_id=entity_id,
            before=_safe(before),
            after=_safe(after),
            ip=ip,
        )
    )
    db.flush()
