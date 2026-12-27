"""Google Drive API v3 integration with DPAPI token encryption and incremental sync."""

from __future__ import annotations

import http.client
import json
import mimetypes
import socket
import ssl
import sys
import threading
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.cloud_common import (
    TOKEN_ENTROPY,
    SyncPlan,
    TokenProtectionError,
    compute_md5,
    get_app_data_dir,
    plan_sync,
    protect_data,
    unprotect_data,
    unprotect_token,
)

SCOPES = ["https://www.googleapis.com/auth/drive.file"]
REPORT_FOLDER_PROP_KEY = "ems_reporter_type"
REPORT_FOLDER_PROP_VAL = "report_folder"
RESUMABLE_UPLOAD_THRESHOLD_BYTES = 5 * 1024 * 1024  # <= 5 MB use single-request multipart upload
UPLOAD_MAX_ATTEMPTS = 3
UPLOAD_RETRY_BASE_DELAY = 1.0  # seconds; multiplied by attempt number


def get_token_path() -> Path:
    """Return path to the encrypted Google Drive token file."""
    return get_app_data_dir() / "gdrive_token.dat"


def find_client_secrets(custom_path: Optional[str] = None) -> Optional[Path]:
    """Locate client_secrets.json in user directory, app directory, or PyInstaller bundle."""
    candidates: List[Path] = []
    if custom_path:
        candidates.append(Path(custom_path))

    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).parent / "client_secrets.json")
    else:
        candidates.append(Path.cwd() / "client_secrets.json")

    candidates.append(get_app_data_dir() / "client_secrets.json")

    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "client_secrets.json")

    for p in candidates:
        if p.is_file():
            return p
    return None


def _escape_query_val(val: str) -> str:
    return val.replace("\\", "\\\\").replace("'", "\\'")


class GoogleDriveClient:
    """Wrapper around Google Drive API v3 for EMS Reporter."""

    provider_name = "Google Диск"
    max_upload_workers = 4

    def __init__(self, service: Any = None, token_path: Optional[Path] = None):
        self._service = service
        self.token_path = token_path or get_token_path()
        self._creds = None
        self._creds_lock = threading.RLock()
        self._local = threading.local()

    def load_credentials(self):
        """Load and refresh saved OAuth credentials if available (thread-safe)."""
        if self._service is not None:
            return None
        with self._creds_lock:
            if self._creds is not None:
                return self._creds

            from google.oauth2.credentials import Credentials
            from google.auth.transport.requests import Request

            if not self.token_path.is_file():
                return None

            try:
                raw_bytes = self.token_path.read_bytes()
                decrypted = unprotect_token(raw_bytes)
                info = json.loads(decrypted.decode("utf-8"))
                creds = Credentials.from_authorized_user_info(info, SCOPES)
            except Exception:
                return None

            if creds and creds.expired and creds.refresh_token:
                try:
                    creds.refresh(Request())
                    self._save_credentials(creds)
                except Exception:
                    return None

            if creds and creds.valid:
                self._creds = creds
                return creds
            return None

    def _save_credentials(self, creds) -> None:
        self.token_path.parent.mkdir(parents=True, exist_ok=True)
        raw = creds.to_json().encode("utf-8")
        self.token_path.write_bytes(protect_data(raw, TOKEN_ENTROPY))

    def format_error(self, exc: Exception) -> str:
        return format_gdrive_error(exc)

    def is_authenticated(self) -> bool:
        if self._service is not None:
            return True
        return self.load_credentials() is not None

    def authenticate(self, client_secrets_path: Optional[str] = None) -> Optional[Dict[str, str]]:
        """Run OAuth 2.0 browser flow and save encrypted token."""
        from google_auth_oauthlib.flow import InstalledAppFlow

        secrets_file = find_client_secrets(client_secrets_path)
        if not secrets_file:
            raise FileNotFoundError(
                "Файл client_secrets.json не найден.\n"
                "Положите client_secrets.json рядом с программой или укажите его вручную."
            )

        flow = InstalledAppFlow.from_client_secrets_file(str(secrets_file), SCOPES)
        creds = flow.run_local_server(port=0)
        with self._creds_lock:
            self._creds = creds
            self._save_credentials(creds)
            self._service = None
            self._local = threading.local()
        return self.get_user_info()

    def logout(self) -> None:
        """Remove saved token and reset service."""
        with self._creds_lock:
            self._creds = None
            self._service = None
            self._local = threading.local()
        if self.token_path.is_file():
            try:
                self.token_path.unlink()
            except OSError:
                pass

    @property
    def service(self):
        if self._service is not None:
            return self._service
        # Each worker thread gets its own service object (httplib2 is not thread-safe).
        svc = getattr(self._local, "service", None)
        if svc is not None:
            return svc
        creds = self._creds or self.load_credentials()
        if not creds:
            raise RuntimeError("Не выполнена авторизация в Google Диске.")
        from googleapiclient.discovery import build
        try:
            svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        except Exception:
            svc = build("drive", "v3", credentials=creds, cache_discovery=False, static_discovery=False)
        self._local.service = svc
        return svc

    def get_user_info(self) -> Optional[Dict[str, str]]:
        """Return authenticated user's displayName and emailAddress."""
        try:
            res = self.service.about().get(fields="user(displayName,emailAddress)").execute()
            return res.get("user")
        except Exception:
            return None

    def list_report_folders(self) -> List[Dict[str, Any]]:
        """List report folders previously created by EMS Reporter, newest first."""
        q = (
            "mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false "
            f"and appProperties has {{ key='{REPORT_FOLDER_PROP_KEY}' and value='{REPORT_FOLDER_PROP_VAL}' }}"
        )
        res = self.service.files().list(
            q=q,
            spaces="drive",
            fields="files(id, name, webViewLink, modifiedTime)",
            orderBy="modifiedTime desc",
            pageSize=100,
        ).execute()
        return res.get("files", [])

    def create_unique_report_folder(self, base_name: str) -> Dict[str, Any]:
        """Create a new report folder; if base_name exists, append (2), (3), etc."""
        existing = self.list_report_folders()
        existing_names = {f.get("name", "") for f in existing}

        candidate = base_name.strip() or "Отчёт EMS"
        if candidate in existing_names:
            idx = 2
            while f"{candidate} ({idx})" in existing_names:
                idx += 1
            candidate = f"{candidate} ({idx})"

        metadata = {
            "name": candidate,
            "mimeType": "application/vnd.google-apps.folder",
            "appProperties": {REPORT_FOLDER_PROP_KEY: REPORT_FOLDER_PROP_VAL},
        }
        folder = self.service.files().create(
            body=metadata,
            fields="id, name, webViewLink",
        ).execute()
        return folder

    def get_or_create_subfolder(self, parent_id: str, folder_name: str) -> Dict[str, Any]:
        """Find or create a field subfolder inside parent_id and ensure link-sharing is enabled."""
        escaped_name = _escape_query_val(folder_name)
        escaped_parent = _escape_query_val(parent_id)
        q = (
            f"name = '{escaped_name}' "
            f"and '{escaped_parent}' in parents "
            "and mimeType = 'application/vnd.google-apps.folder' "
            "and trashed = false"
        )
        res = self.service.files().list(
            q=q,
            spaces="drive",
            fields="files(id, name, webViewLink)",
            pageSize=10,
        ).execute()
        files = res.get("files", [])
        if files:
            folder = files[0]
        else:
            metadata = {
                "name": folder_name,
                "mimeType": "application/vnd.google-apps.folder",
                "parents": [parent_id],
            }
            folder = self.service.files().create(
                body=metadata,
                fields="id, name, webViewLink",
            ).execute()
            self.ensure_anyone_reader_permission(folder["id"])

        if not folder.get("webViewLink"):
            folder["webViewLink"] = f"https://drive.google.com/drive/folders/{folder['id']}"
        return folder

    def ensure_anyone_reader_permission(self, file_id: str) -> None:
        """Grant 'anyone with the link can view' permission on a folder."""
        try:
            self.service.permissions().create(
                fileId=file_id,
                body={"type": "anyone", "role": "reader"},
                fields="id",
            ).execute()
        except Exception:
            pass

    def list_files_in_folder(self, folder_id: str) -> List[Dict[str, Any]]:
        """List all non-trashed files inside a Google Drive folder."""
        escaped_parent = _escape_query_val(folder_id)
        q = (
            f"'{escaped_parent}' in parents "
            "and mimeType != 'application/vnd.google-apps.folder' "
            "and trashed = false"
        )
        all_files: List[Dict[str, Any]] = []
        page_token: Optional[str] = None
        while True:
            res = self.service.files().list(
                q=q,
                spaces="drive",
                fields="nextPageToken, files(id, name, size, md5Checksum)",
                pageSize=200,
                pageToken=page_token,
            ).execute()
            all_files.extend(res.get("files", []))
            page_token = res.get("nextPageToken")
            if not page_token:
                break
        return all_files

    @staticmethod
    def _error_status(exc: Exception) -> int:
        status = getattr(exc, "status_code", None)
        if status is not None:
            try:
                return int(status)
            except (TypeError, ValueError):
                pass
        resp = getattr(exc, "resp", None)
        if resp is not None:
            try:
                val = resp.get("status") if hasattr(resp, "get") else getattr(resp, "status", None)
                if val is not None:
                    return int(val)
            except (TypeError, ValueError):
                pass
        return 0

    @classmethod
    def _retry_after_seconds(cls, exc: Exception) -> Optional[float]:
        resp = getattr(exc, "resp", None)
        if resp is None:
            return None
        try:
            val = resp.get("retry-after") if hasattr(resp, "get") else getattr(resp, "retry-after", None)
            if val is not None:
                return max(0.0, min(30.0, float(val)))
        except (TypeError, ValueError):
            pass
        return None

    @classmethod
    def _is_retryable_error(cls, exc: Exception) -> bool:
        status = cls._error_status(exc)
        if status == 429 or 500 <= status < 600:
            return True
        if isinstance(exc, (TimeoutError, ConnectionError, socket.timeout, ssl.SSLError, http.client.HTTPException)):
            return True
        module = (type(exc).__module__ or "").split(".")[0]
        if module in ("httplib2", "http", "ssl", "socket", "urllib3"):
            return True
        if type(exc).__name__ == "TransportError":
            return True
        return False

    def _find_uploaded_file(self, parent_id: str, file_path: Path) -> Optional[Dict[str, Any]]:
        """Return an already uploaded copy (same name + MD5/size) before retrying an ambiguous upload."""
        try:
            escaped_name = _escape_query_val(file_path.name)
            escaped_parent = _escape_query_val(parent_id)
            q = (
                f"name = '{escaped_name}' "
                f"and '{escaped_parent}' in parents "
                "and mimeType != 'application/vnd.google-apps.folder' "
                "and trashed = false"
            )
            res = self.service.files().list(
                q=q,
                spaces="drive",
                fields="files(id, name, webViewLink, md5Checksum, size)",
                pageSize=10,
            ).execute()
            local_md5 = compute_md5(file_path)
            local_size = str(file_path.stat().st_size)
            for f in res.get("files", []):
                if f.get("md5Checksum") == local_md5:
                    return f
                if not f.get("md5Checksum") and str(f.get("size", "")) == local_size:
                    return f
        except Exception:
            return None
        return None

    def upload_file(self, parent_id: str, file_path: Path) -> Dict[str, Any]:
        """Upload a local file into parent_id on Google Drive.

        Files <= 5 MB use a single-request multipart upload; larger files stay resumable.
        Transient network/5xx/429 errors are retried (with duplicate check for small files).
        """
        from googleapiclient.http import MediaFileUpload

        file_path = Path(file_path)
        size = file_path.stat().st_size
        resumable = size > RESUMABLE_UPLOAD_THRESHOLD_BYTES
        mime_type, _ = mimetypes.guess_type(str(file_path))
        if not mime_type:
            mime_type = "application/octet-stream"

        metadata = {
            "name": file_path.name,
            "parents": [parent_id],
        }

        last_exc: Optional[Exception] = None
        for attempt in range(1, UPLOAD_MAX_ATTEMPTS + 1):
            try:
                media = MediaFileUpload(str(file_path), mimetype=mime_type, resumable=resumable)
                return self.service.files().create(
                    body=metadata,
                    media_body=media,
                    fields="id, name, webViewLink",
                ).execute()
            except Exception as e:
                last_exc = e
                if attempt >= UPLOAD_MAX_ATTEMPTS or not self._is_retryable_error(e):
                    raise
                if not resumable:
                    existing = self._find_uploaded_file(parent_id, file_path)
                    if existing:
                        return existing
                delay = self._retry_after_seconds(e)
                if delay is None:
                    delay = UPLOAD_RETRY_BASE_DELAY * attempt
                time.sleep(delay)
        raise last_exc if last_exc else RuntimeError("Не удалось загрузить файл на Google Диск.")

    def delete_file(self, file_id: str) -> None:
        """Delete a file from Google Drive."""
        self.service.files().delete(fileId=file_id).execute()

    def get_storage_quota(self) -> Optional[Dict[str, int]]:
        """Return {'limit': int, 'usage': int, 'free': int} in bytes, or None if unlimited/unavailable."""
        try:
            about = self.service.about().get(fields="storageQuota").execute()
            sq = about.get("storageQuota", {})
            limit_raw = sq.get("limit")
            if limit_raw is None:
                return None
            limit = int(limit_raw)
            usage = int(sq.get("usage", 0))
            return {
                "limit": limit,
                "usage": usage,
                "free": max(0, limit - usage),
            }
        except Exception:
            return None

    def check_quota_for_files(self, files_to_upload: List[Path]) -> Optional[str]:
        """Check if Google Drive has enough free space for files_to_upload.

        Returns a user-friendly Russian error message if quota is insufficient, or None if OK.
        """
        needed_bytes = 0
        for p in files_to_upload:
            try:
                if p.exists():
                    needed_bytes += p.stat().st_size
            except OSError:
                pass

        if needed_bytes <= 0:
            return None

        quota = self.get_storage_quota()
        if quota is None:
            return None

        if needed_bytes > quota["free"]:
            needed_mb = needed_bytes / (1024 * 1024)
            free_mb = quota["free"] / (1024 * 1024)
            return (
                "На вашем Google Диске недостаточно свободного места.\n"
                f"Требуется для новых файлов: {needed_mb:.1f} МБ, доступно: {free_mb:.1f} МБ.\n"
                "Освободите место на Диске и повторите выгрузку — уже загруженные файлы будут пропущены."
            )
        return None


def format_gdrive_error(exc: Exception) -> str:
    """Convert Google Drive API / OAuth exceptions into clear Russian messages."""
    msg = str(exc)
    lower = msg.lower()

    if isinstance(exc, TokenProtectionError) or "dpapi" in lower:
        return (
            "Не удалось безопасно зашифровать или расшифровать токен Google с помощью Windows DPAPI.\n"
            "Вход не выполнен. Попробуйте перезапустить программу и войти заново."
        )
    if "storagequotaexceeded" in lower or "quota exceeded" in lower:
        return (
            "На вашем Google Диске закончилось свободное место.\n"
            "Освободите место и повторите выгрузку — уже загруженные файлы будут пропущены."
        )
    if "ratelimitexceeded" in lower or "userratelimitexceeded" in lower or "429" in lower:
        return "Превышен лимит запросов к Google Диску. Подождите немного и повторите попытку."
    if "invalid_grant" in lower or "insufficientpermissions" in lower or "401" in lower:
        return "Сессия Google устарела или недостаточно прав. Нажмите «Выйти» и войдите в Google заново."
    return msg
