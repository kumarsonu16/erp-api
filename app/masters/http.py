from fastapi import HTTPException
from sqlalchemy.orm import Session

from app.masters.service import MastersError


def http_error(e: MastersError) -> HTTPException:
    """Map a service error to HTTP; `field` errors use FastAPI's 422 shape."""
    if e.field is not None:
        detail = [{"type": "value_error", "loc": ["body", e.field], "msg": str(e)}]
        return HTTPException(e.status_code, detail)
    return HTTPException(e.status_code, str(e))


def get_or_404[T](db: Session, model: type[T], row_id: object, label: str) -> T:
    row = db.get(model, row_id)
    if row is None:
        raise HTTPException(404, f"{label} not found")
    return row
