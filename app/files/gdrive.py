"""Google Drive storage backend (scope drive.file: only app-created files).

Storage keys stay the source of truth: each Drive file carries
``appProperties={"erpKey": key}`` and is looked up by it, so callers keep using
the key-based ``Storage`` protocol.
"""

import io
import logging
import re
import threading
import time
from collections.abc import Callable
from datetime import date
from functools import lru_cache
from typing import TYPE_CHECKING, Any

from app.common.time import today_ist
from app.files.storage import PutResult, StorageDisconnected, StorageError

if TYPE_CHECKING:
    from app.config import Settings

log = logging.getLogger(__name__)

DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"
TOKEN_URI = "https://oauth2.googleapis.com/token"
FOLDER_MIME = "application/vnd.google-apps.folder"
DRAFTS_PATH = ("Purchase Invoices", "Drafts")
TIMEOUT_S = 30
RETRIES = 2
BACKOFF_S = 0.5
_ANYONE_READER = {"type": "anyone", "role": "reader"}
_RETRY_REASONS = (b"rateLimitExceeded", b"userRateLimitExceeded")

# Folder ids by (root name, path...) shared by every instance built from
# settings (get_storage builds one per request). Single-process only.
_FOLDER_CACHE: dict[tuple[str, ...], str] = {}
_FOLDER_LOCK = threading.Lock()


def _q(value: str) -> str:
    """Quote a string literal for a Drive `q` expression."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def _clean_name(name: str) -> str:
    """Drive allows any characters; drop control characters and cap length."""
    name = re.sub(r"[\x00-\x1f\x7f]", "", name).strip()[:255]
    return name or "upload"


@lru_cache
def _credentials(client_id: str | None, secret: str | None, refresh: str | None) -> Any:
    """One Credentials per token, so the access token (about an hour) is reused
    across requests instead of being refreshed on every request."""
    from google.oauth2.credentials import Credentials

    return Credentials(
        None,
        refresh_token=refresh,
        client_id=client_id,
        client_secret=secret,
        token_uri=TOKEN_URI,
        scopes=[DRIVE_SCOPE],
    )


class GoogleDriveStorage:
    """Storage protocol over the Drive v3 API.

    ``service`` is a discovery-built Drive v3 resource (or a fake in tests).
    ``relocate``'s ``folder_path`` is relative to the root folder, e.g.
    ``["Purchase Invoices", "2026-27", "11-November", "Vendor"]``.
    """

    def __init__(
        self,
        service: Any,
        root_folder_name: str,
        sleep: Callable[[float], None] = time.sleep,
        *,
        today: Callable[[], date] = today_ist,
        folder_cache: dict[tuple[str, ...], str] | None = None,
    ) -> None:
        self.service = service
        self.root_folder_name = root_folder_name
        self._sleep = sleep
        self._today = today
        self._folders = folder_cache if folder_cache is not None else {}

    @classmethod
    def from_settings(cls, settings: "Settings | None" = None) -> "GoogleDriveStorage":
        import google_auth_httplib2
        import httplib2
        from googleapiclient.discovery import build

        from app.config import get_settings

        s = settings or get_settings()
        creds = _credentials(
            s.gdrive_client_id, s.gdrive_client_secret, s.gdrive_refresh_token
        )
        # The timeout lives on the transport: every Drive call (and the token
        # refresh made through it) gives up after TIMEOUT_S seconds.
        http = google_auth_httplib2.AuthorizedHttp(
            creds, http=httplib2.Http(timeout=TIMEOUT_S)
        )
        service = build("drive", "v3", http=http, cache_discovery=False)
        return cls(service, s.gdrive_root_folder_name, folder_cache=_FOLDER_CACHE)

    # --- plumbing -----------------------------------------------------------

    def _exec(self, request: Any) -> Any:
        """Execute with retries on 429/5xx; map auth failures to Disconnected."""
        from google.auth.exceptions import RefreshError, TransportError
        from googleapiclient.errors import HttpError
        from httplib2 import HttpLib2Error

        attempt = 0
        while True:
            try:
                return request.execute()
            except RefreshError as e:
                raise StorageDisconnected("Google Drive authorisation failed") from e
            except HttpError as e:
                status = int(getattr(e.resp, "status", 0) or 0)
                if status == 401:
                    raise StorageDisconnected("Google Drive rejected the token") from e
                content = e.content or b""
                retryable = (
                    status == 429
                    or status >= 500
                    or (status == 403 and any(r in content for r in _RETRY_REASONS))
                )
                if status == 404:
                    raise FileNotFoundError("Drive file not found") from e
                if not retryable or attempt >= RETRIES:
                    raise StorageError(f"Google Drive error {status}") from e
            except (TransportError, HttpLib2Error, OSError) as e:
                if attempt >= RETRIES:
                    raise StorageError("Google Drive unreachable") from e
            self._sleep(BACKOFF_S * (2**attempt))
            attempt += 1

    def _find(self, key: str, fields: str = "id") -> dict | None:
        q = f"appProperties has {{ key='erpKey' and value={_q(key)} }} and trashed=false"
        res = self._exec(
            self.service.files().list(
                q=q, spaces="drive", pageSize=1, fields=f"files({fields})"
            )
        )
        files = res.get("files") or []
        return files[0] if files else None

    def _require(self, key: str, fields: str = "id") -> dict:
        f = self._find(key, fields)
        if f is None:
            raise FileNotFoundError(key)
        return f

    def _ensure_folder(self, path: tuple[str, ...]) -> str:
        """Id of root/<path>, creating missing folders. Cached by path."""
        full = (self.root_folder_name, *path)
        with _FOLDER_LOCK:
            if full in self._folders:
                return self._folders[full]
            parent = "root"
            for i, name in enumerate(full):
                sub = full[: i + 1]
                cached = self._folders.get(sub)
                if cached:
                    parent = cached
                    continue
                q = (
                    f"name={_q(name)} and {_q(parent)} in parents and "
                    f"mimeType='{FOLDER_MIME}' and trashed=false"
                )
                found = (
                    self._exec(
                        self.service.files().list(
                            q=q, spaces="drive", pageSize=1, fields="files(id)"
                        )
                    ).get("files")
                    or []
                )
                if found:
                    fid = found[0]["id"]
                else:
                    fid = self._exec(
                        self.service.files().create(
                            body={
                                "name": name,
                                "mimeType": FOLDER_MIME,
                                "parents": [parent],
                            },
                            fields="id",
                        )
                    )["id"]
                self._folders[sub] = fid
                parent = fid
            return parent

    def _forget_folders(self) -> None:
        with _FOLDER_LOCK:
            for k in [k for k in self._folders if k[0] == self.root_folder_name]:
                del self._folders[k]

    def _with_folder(self, path: tuple[str, ...], fn: Callable[[str], Any]) -> Any:
        """Run fn(folder_id); on 404 (stale cached folder) re-resolve once."""
        try:
            return fn(self._ensure_folder(path))
        except FileNotFoundError:
            self._forget_folders()
            return fn(self._ensure_folder(path))

    def _share_or_trash(self, file_id: str) -> None:
        try:
            self._exec(
                self.service.permissions().create(
                    fileId=file_id, body=dict(_ANYONE_READER), fields="id"
                )
            )
        except Exception:
            self._trash_quietly(file_id)
            raise

    def _trash_quietly(self, file_id: str) -> None:
        try:
            self._exec(
                self.service.files().update(
                    fileId=file_id, body={"trashed": True}, fields="id"
                )
            )
        except Exception:
            log.exception("failed to trash Drive file %s", file_id)

    def _draft_name(self, name: str) -> str:
        return f"{self._today():%Y-%m-%d}_{_clean_name(name)}"

    # --- Storage protocol ---------------------------------------------------

    def put(
        self, key: str, data: bytes, content_type: str, filename: str | None = None
    ) -> PutResult:
        from googleapiclient.http import MediaIoBaseUpload

        name = self._draft_name(filename or key.rsplit("/", 1)[-1])

        def create(folder_id: str) -> dict:
            media = MediaIoBaseUpload(
                io.BytesIO(data), mimetype=content_type, resumable=False
            )
            return self._exec(
                self.service.files().create(
                    body={
                        "name": name,
                        "mimeType": content_type,
                        "parents": [folder_id],
                        "appProperties": {"erpKey": key},
                    },
                    media_body=media,
                    fields="id,webViewLink",
                )
            )

        f = self._with_folder(DRAFTS_PATH, create)
        self._share_or_trash(f["id"])
        return PutResult(external_id=f["id"], web_url=f.get("webViewLink"))

    def copy(self, src_key: str, dst_key: str) -> PutResult:
        src = self._require(src_key, "id,name")
        name = self._draft_name(src.get("name") or dst_key.rsplit("/", 1)[-1])

        def do_copy(folder_id: str) -> dict:
            return self._exec(
                self.service.files().copy(
                    fileId=src["id"],
                    body={
                        "name": name,
                        "parents": [folder_id],
                        "appProperties": {"erpKey": dst_key},
                    },
                    fields="id,webViewLink",
                )
            )

        f = self._with_folder(DRAFTS_PATH, do_copy)
        self._share_or_trash(f["id"])
        return PutResult(external_id=f["id"], web_url=f.get("webViewLink"))

    def relocate(self, key: str, folder_path: list[str], name: str) -> None:
        f = self._require(key, "id,parents")
        old_parents = ",".join(f.get("parents") or [])

        def move(folder_id: str) -> None:
            remove = ",".join(p for p in old_parents.split(",") if p and p != folder_id)
            self._exec(
                self.service.files().update(
                    fileId=f["id"],
                    body={"name": _clean_name(name)},
                    addParents=folder_id,
                    removeParents=remove or None,
                    fields="id",
                )
            )

        self._with_folder(tuple(folder_path), move)

    def get(self, key: str) -> bytes:
        f = self._require(key)
        return self._exec(self.service.files().get_media(fileId=f["id"]))

    def delete(self, key: str) -> None:
        """Move to Drive's trash (recoverable for 30 days). Missing → no-op."""
        f = self._find(key)
        if f is None:
            return
        self._exec(
            self.service.files().update(
                fileId=f["id"], body={"trashed": True}, fields="id"
            )
        )

    def presigned_url(
        self, key: str, expires_s: int = 300, content_type: str | None = None
    ) -> str:
        # Downloads are streamed by the API (files/{id}/content) so the
        # permission check applies; Drive links are exposed as web_url.
        raise NotImplementedError("GoogleDriveStorage has no presigned URLs")

    def check(self) -> None:
        """Cheap authenticated call; raises StorageDisconnected on auth failure."""
        self._exec(self.service.about().get(fields="user"))
