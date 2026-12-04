"""HTTP mapping for storage backend failures, shared by the file routes."""

import logging

from fastapi import HTTPException

from app.files.storage import StorageDisconnected, StorageError

log = logging.getLogger(__name__)

DRIVE_DISCONNECTED = (
    "Google Drive is disconnected — ask an admin to run scripts/gdrive_connect.py"
)
DRIVE_SAVE_FAILED = "Couldn't save the bill to Google Drive, please try again"
DRIVE_LOAD_FAILED = "Couldn't load the bill from Google Drive, please try again"
STORAGE_ERROR_RESPONSES: dict[int | str, dict[str, str]] = {
    502: {"description": DRIVE_SAVE_FAILED},
    503: {"description": DRIVE_DISCONNECTED},
}
STORAGE_READ_ERROR_RESPONSES: dict[int | str, dict[str, str]] = {
    502: {"description": DRIVE_LOAD_FAILED},
    503: {"description": DRIVE_DISCONNECTED},
}


def storage_http_error(
    e: StorageError, failed_message: str = DRIVE_SAVE_FAILED
) -> HTTPException:
    """503 when Drive needs reconnecting, 502 for any other storage failure.

    Logs the cause: backend errors (HttpError/RefreshError) carry no secrets.
    """
    log.warning("storage failure: %s", e, exc_info=e)
    if isinstance(e, StorageDisconnected):
        return HTTPException(503, DRIVE_DISCONNECTED)
    return HTTPException(502, failed_message)
