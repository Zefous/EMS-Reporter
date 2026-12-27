"""Yandex Disk REST API integration (OAuth Yandex ID, DPAPI token storage, incremental sync)."""

from __future__ import annotations

import hashlib
import http.client
import json
import os
import re
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from app.cloud_common import (
    TOKEN_ENTROPY,
    TokenProtectionError,
    get_app_data_dir,
    plan_sync,
    protect_data,
    unprotect_token,
)

PROVIDER_NAME = "Яндекс Диск"
AUTHORIZE_URL = "https://oauth.yandex.ru/authorize"
TOKEN_URL = "https://oauth.yandex.ru/token"
API_BASE = "https://cloud-api.yandex.net/v1/disk"
REDIRECT_URI = "https://oauth.yandex.ru/verification_code"
APP_ROOT = "app:/"
UPLOAD_MAX_ATTEMPTS = 3
UPLOAD_RETRY_BASE_DELAY = 1.0  # seconds; multiplied by attempt number

_FORBIDDEN_CHARS_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_RESERVED_NAMES = {
    "con", "prn", "aux", "nul",
    *(f"com{i}" for i in range(1, 10)),
    *(f"lpt{i}" for i in range(1, 10)),
}

# Transport signature: (method, url, *, headers=None, data=None, timeout=60) -> (status, headers, body_bytes)
Transport = Callable[..., Tuple[int, Dict[str, str], bytes]]


class YaDiskError(RuntimeError):
    """Yandex Disk API or OAuth error with HTTP status and API error code."""

    def __init__(
        self,
        message: str,
        status: Optional[int] = None,
        code: str = "",
        retry_after: Optional[float] = None,
    ):
        super().__init__(message)
        self.status = status
        self.code = code
        self.retry_after = retry_after


def get_token_path() -> Path:
    """Return path to the encrypted Yandex Disk token file."""
    return get_app_data_dir() / "yadisk_token.dat"


def find_yandex_credentials(custom_path: Optional[str] = None) -> Optional[Path]:
    """Locate yadisk_client.json in user directory, app directory, or PyInstaller bundle."""
    candidates: List[Path] = []
    if custom_path:
        candidates.append(Path(custom_path))

    if getattr(sys, "frozen", False):
        candidates.append(Path(sys.executable).parent / "yadisk_client.json")
    else:
        candidates.append(Path.cwd() / "yadisk_client.json")

    candidates.append(get_app_data_dir() / "yadisk_client.json")

    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        candidates.append(Path(sys._MEIPASS) / "yadisk_client.json")

    for p in candidates:
        if p.is_file():
            return p
    return None


def sanitize_yadisk_name(name: str, fallback: str = "Без названия", max_len: int = 200) -> str:
    """Make a safe Yandex Disk resource name (no forbidden chars, length limit, not reserved).

    Valid Windows file names are left unchanged (apart from length limit), so synced
    remote names keep matching local names in plan_sync.
    """
    cleaned = _FORBIDDEN_CHARS_RE.sub("_", str(name or ""))
    cleaned = cleaned.strip().rstrip(". ")
    cleaned = cleaned[:max_len].rstrip(". ")
    if not cleaned:
        cleaned = fallback
    if cleaned.lower().split(".")[0] in _RESERVED_NAMES:
        cleaned = f"_{cleaned}"
    return cleaned


def _default_transport(
    method: str,
    url: str,
    *,
    headers: Optional[Dict[str, str]] = None,
    data: Optional[bytes] = None,
    timeout: int = 60,
) -> Tuple[int, Dict[str, str], bytes]:
    """Perform an HTTPS request using stdlib urllib (certificate verification enabled)."""
    req = urllib.request.Request(url, data=data, headers=headers or {}, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as e:
        try:
            body = e.read()
        except Exception:
            body = b""
        return e.code, dict(e.headers.items()) if e.headers else {}, body
    except urllib.error.URLError as e:
        raise YaDiskError(f"Нет соединения с Яндекс Диском: {e.reason}") from e
    except OSError as e:
        raise YaDiskError(f"Ошибка сети при обращении к Яндекс Диску: {e}") from e


class _HttpSession:
    """Per-thread keep-alive HTTPS session based on stdlib http.client (cert verification on)."""

    def __init__(self):
        self._conns: Dict[Tuple[str, int, int], http.client.HTTPSConnection] = {}

    def _get_conn(self, host: str, port: int, timeout: int) -> http.client.HTTPSConnection:
        key = (host, port, timeout)
        conn = self._conns.get(key)
        if conn is None:
            conn = http.client.HTTPSConnection(
                host,
                port,
                timeout=timeout,
                context=ssl.create_default_context(),
            )
            self._conns[key] = conn
        return conn

    def _close(self, key: Tuple[str, int, int]) -> None:
        conn = self._conns.pop(key, None)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
        timeout: int = 60,
    ) -> Tuple[int, Dict[str, str], bytes]:
        parts = urllib.parse.urlsplit(url)
        if (parts.scheme or "https").lower() != "https":
            return _default_transport(method, url, headers=headers, data=data, timeout=timeout)
        host = parts.hostname or ""
        port = parts.port or 443
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        key = (host, port, timeout)
        last_exc: Optional[Exception] = None
        attempts = 1 if method.upper() == "POST" else 2
        for attempt in range(1, attempts + 1):
            conn = self._get_conn(host, port, timeout)
            try:
                conn.request(method, path, body=data, headers=dict(headers or {}))
                resp = conn.getresponse()
                body = resp.read()
                resp_headers = dict(resp.getheaders())
                status = resp.status
                if resp.will_close:
                    self._close(key)
                return status, resp_headers, body
            except (http.client.HTTPException, OSError, ssl.SSLError) as e:
                last_exc = e
                self._close(key)
                if attempt >= attempts:
                    break
        raise YaDiskError(f"Нет соединения с Яндекс Диском: {last_exc}") from last_exc


class YandexDiskClient:
    """Yandex Disk REST API client for EMS Reporter.

    Works inside the application folder (app:/) only — the OAuth app is expected to
    request the minimal rights cloud_api:disk.app_folder and cloud_api:disk.info.
    """

    provider_name = PROVIDER_NAME
    max_upload_workers = 3

    def __init__(
        self,
        token_path: Optional[Path] = None,
        credentials_path: Optional[Path] = None,
        transport: Optional[Transport] = None,
    ):
        self.token_path = Path(token_path) if token_path else get_token_path()
        self.credentials_path = Path(credentials_path) if credentials_path else None
        self._transport: Optional[Transport] = transport
        self._token: Optional[Dict[str, Any]] = None
        self._credentials: Optional[Dict[str, str]] = None
        self._token_lock = threading.RLock()
        self._local = threading.local()

    def _do_transport(
        self,
        method: str,
        url: str,
        *,
        headers: Optional[Dict[str, str]] = None,
        data: Optional[bytes] = None,
        timeout: int = 60,
    ) -> Tuple[int, Dict[str, str], bytes]:
        if self._transport is not None:
            return self._transport(method, url, headers=headers, data=data, timeout=timeout)
        session = getattr(self._local, "session", None)
        if session is None:
            session = _HttpSession()
            self._local.session = session
        return session.request(method, url, headers=headers, data=data, timeout=timeout)

    # --- Errors / provider interface ---

    def format_error(self, exc: Exception) -> str:
        return format_yadisk_error(exc)

    # --- OAuth application credentials ---

    def set_credentials_path(self, path: Optional[str]) -> None:
        self.credentials_path = Path(path) if path else None
        self._credentials = None

    def find_credentials(self) -> Optional[Path]:
        return find_yandex_credentials(str(self.credentials_path) if self.credentials_path else None)

    def _get_credentials(self) -> Dict[str, str]:
        if self._credentials:
            return self._credentials
        path = self.find_credentials()
        if not path:
            raise FileNotFoundError(
                "Файл yadisk_client.json не найден.\n"
                "Положите yadisk_client.json рядом с программой или укажите его вручную."
            )
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception as e:
            raise ValueError(f"Не удалось прочитать файл yadisk_client.json: {e}") from e
        section = data.get("installed") if isinstance(data.get("installed"), dict) else data
        client_id = section.get("client_id") or section.get("clientId") or section.get("id")
        client_secret = section.get("client_secret") or section.get("clientSecret") or section.get("secret")
        if not client_id or not client_secret:
            raise ValueError("В файле yadisk_client.json не указаны client_id и client_secret.")
        self._credentials = {"client_id": str(client_id), "client_secret": str(client_secret)}
        return self._credentials

    # --- Token storage (Windows DPAPI, no plaintext fallback) ---

    def save_token(self, token: Dict[str, Any]) -> None:
        with self._token_lock:
            self.token_path.parent.mkdir(parents=True, exist_ok=True)
            raw = json.dumps(token, ensure_ascii=False).encode("utf-8")
            encrypted = protect_data(raw, TOKEN_ENTROPY)
            tmp_path = self.token_path.with_name(self.token_path.name + ".tmp")
            tmp_path.write_bytes(encrypted)
            os.replace(tmp_path, self.token_path)
            self._token = token

    def _save_token(self, token: Dict[str, Any]) -> None:  # backwards-friendly alias
        self.save_token(token)

    def load_token(self) -> Optional[Dict[str, Any]]:
        if self._token:
            return self._token
        with self._token_lock:
            if self._token:
                return self._token
            if not self.token_path.is_file():
                return None
            try:
                raw = self.token_path.read_bytes()
                decrypted = unprotect_token(raw)
                token = json.loads(decrypted.decode("utf-8"))
            except Exception:
                return None
            if not isinstance(token, dict) or not token.get("access_token"):
                return None
            expires_at = token.get("expires_at")
            expired = False
            if expires_at is not None:
                try:
                    expired = time.time() >= float(expires_at) - 60
                except (TypeError, ValueError):
                    return None
            if expired:
                if not token.get("refresh_token"):
                    return None
                try:
                    token = self._refresh_token(token)
                    self.save_token(token)
                except Exception:
                    return None
            self._token = token
            return token

    def _token_request(self, form: Dict[str, str]) -> Dict[str, Any]:
        data = urllib.parse.urlencode(form).encode("utf-8")
        status, _headers, body = self._do_transport(
            "POST",
            TOKEN_URL,
            headers={"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            data=data,
            timeout=30,
        )
        if status >= 400:
            code = "auth_error"
            description = ""
            try:
                payload = json.loads(body.decode("utf-8"))
                if isinstance(payload, dict):
                    code = str(payload.get("error") or "auth_error")
                    description = str(
                        payload.get("error_description")
                        or payload.get("description")
                        or payload.get("message")
                        or ""
                    )
            except Exception:
                description = body.decode("utf-8", "replace")[:300]
            raise YaDiskError(
                description or f"Ошибка авторизации Яндекса (HTTP {status})",
                status=status,
                code=code,
            )
        try:
            token = json.loads(body.decode("utf-8"))
        except Exception as e:
            raise YaDiskError("Некорректный ответ сервера авторизации Яндекса.", code="auth_error") from e
        if not isinstance(token, dict) or not token.get("access_token"):
            raise YaDiskError("Яндекс не вернул токен доступа.", code="auth_error")
        expires_in = token.get("expires_in")
        if expires_in:
            try:
                token["expires_at"] = time.time() + float(expires_in)
            except (TypeError, ValueError):
                pass
        return token

    def _refresh_token(self, token: Dict[str, Any]) -> Dict[str, Any]:
        creds = self._get_credentials()
        form = {
            "grant_type": "refresh_token",
            "refresh_token": str(token.get("refresh_token", "")),
            "client_id": creds["client_id"],
            "client_secret": creds["client_secret"],
        }
        new_token = self._token_request(form)
        if not new_token.get("refresh_token"):
            new_token["refresh_token"] = token.get("refresh_token", "")
        return new_token

    # --- OAuth flow (code verification page) ---

    def build_auth_url(self) -> str:
        creds = self._get_credentials()
        params = {
            "response_type": "code",
            "client_id": creds["client_id"],
            "redirect_uri": REDIRECT_URI,
        }
        return f"{AUTHORIZE_URL}?{urllib.parse.urlencode(params)}"

    def exchange_code(self, code: str) -> Optional[Dict[str, str]]:
        """Exchange a verification code from the browser for a token and save it."""
        code = (code or "").strip()
        if not code:
            raise ValueError("Не введён код подтверждения Яндекса.")
        creds = self._get_credentials()
        token = self._token_request(
            {
                "grant_type": "authorization_code",
                "code": code,
                "client_id": creds["client_id"],
                "client_secret": creds["client_secret"],
            }
        )
        self.save_token(token)
        return self.get_user_info()

    def is_authenticated(self) -> bool:
        return self.load_token() is not None

    def logout(self) -> None:
        with self._token_lock:
            self._token = None
        if self.token_path.is_file():
            try:
                self.token_path.unlink()
            except OSError:
                pass

    # --- API request helpers ---

    def _api_request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        use_auth: bool = True,
        retry_auth: bool = True,
        timeout: int = 60,
    ) -> Tuple[int, Dict[str, str], bytes]:
        is_absolute = path_or_url.startswith(("http://", "https://"))
        if is_absolute:
            url = path_or_url
            if params:
                sep = "&" if "?" in url else "?"
                url = f"{url}{sep}{urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})}"
        else:
            url = f"{API_BASE}{path_or_url}"
            if params:
                url = f"{url}?{urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})}"

        req_headers: Dict[str, str] = {"Accept": "application/json"}
        token = None
        if use_auth:
            token = self.load_token()
            if not token:
                raise YaDiskError(
                    "Не выполнена авторизация в Яндекс Диске.",
                    status=401,
                    code="not_authenticated",
                )
            req_headers["Authorization"] = f"OAuth {token['access_token']}"
        if headers:
            req_headers.update(headers)

        status, resp_headers, body = self._do_transport(method, url, headers=req_headers, data=data, timeout=timeout)

        if status == 401 and use_auth and retry_auth and token and token.get("refresh_token"):
            refreshed = False
            with self._token_lock:
                current = self._token or token
                if current.get("access_token") != token.get("access_token"):
                    # Another worker thread already refreshed the token.
                    refreshed = True
                else:
                    try:
                        new_token = self._refresh_token(token)
                        self.save_token(new_token)
                        refreshed = True
                    except Exception:
                        pass
            if refreshed:
                return self._api_request(
                    method,
                    path_or_url,
                    params=params,
                    data=data,
                    headers=headers,
                    use_auth=use_auth,
                    retry_auth=False,
                    timeout=timeout,
                )
        return status, resp_headers, body

    @staticmethod
    def _error_from_response(status: int, body: bytes, headers: Optional[Dict[str, str]] = None) -> YaDiskError:
        code = ""
        description = ""
        try:
            payload = json.loads(body.decode("utf-8"))
            if isinstance(payload, dict):
                code = str(payload.get("error", "") or "")
                description = str(payload.get("description") or payload.get("message") or "")
        except Exception:
            description = body.decode("utf-8", "replace")[:300]
        retry_after: Optional[float] = None
        if headers:
            try:
                raw_ra = headers.get("Retry-After") or headers.get("retry-after")
                if raw_ra is not None:
                    retry_after = max(0.0, min(30.0, float(raw_ra)))
            except (TypeError, ValueError):
                retry_after = None
        return YaDiskError(description or f"HTTP {status}", status=status, code=code, retry_after=retry_after)

    def _json_request(
        self,
        method: str,
        path_or_url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        data: Optional[bytes] = None,
        headers: Optional[Dict[str, str]] = None,
        use_auth: bool = True,
        timeout: int = 60,
    ) -> Dict[str, Any]:
        status, resp_headers, body = self._api_request(
            method, path_or_url, params=params, data=data, headers=headers,
            use_auth=use_auth, timeout=timeout,
        )
        if status >= 400:
            raise self._error_from_response(status, body, resp_headers)
        if not body:
            return {}
        try:
            parsed = json.loads(body.decode("utf-8"))
        except Exception:
            return {}
        return parsed if isinstance(parsed, dict) else {}

    # --- Path helpers ---

    @staticmethod
    def _join(parent_path: str, name: str) -> str:
        parent = parent_path.rstrip("/") + "/"
        return f"{parent}{name}"

    def _list_all(self, path: str, limit: int = 200) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        offset = 0
        while True:
            res = self._json_request(
                "GET",
                "/resources",
                params={"path": path, "limit": limit, "offset": offset, "sort": "-modified"},
            )
            if res.get("type") == "file":
                return [res]
            embedded = res.get("_embedded") or {}
            batch = embedded.get("items") or []
            items.extend(batch)
            try:
                total = int(embedded.get("total", len(items)) or 0)
            except (TypeError, ValueError):
                total = len(items)
            offset += len(batch)
            if not batch or offset >= total:
                break
        return items

    def _publish_and_get_url(self, path: str) -> str:
        # PUT /resources/publish returns a Link to the resource metadata; the public_url
        # attribute is then available in standard GET /resources metadata.
        self._json_request("PUT", "/resources/publish", params={"path": path})
        meta = self._json_request("GET", "/resources", params={"path": path})
        return meta.get("public_url") or ""

    # --- Provider interface (same shape as GoogleDriveClient) ---

    def get_user_info(self) -> Optional[Dict[str, str]]:
        """Return normalized user info: emailAddress = Yandex login, displayName."""
        try:
            disk = self._json_request("GET", "", timeout=15)
            user = disk.get("user") or {}
            login = user.get("login") or user.get("display_name") or ""
            if not login:
                return None
            return {
                "emailAddress": login,
                "displayName": user.get("display_name") or login,
            }
        except Exception:
            return None

    def list_report_folders(self) -> List[Dict[str, Any]]:
        """List folders inside the application folder (app:/), newest first."""
        folders: List[Dict[str, Any]] = []
        for item in self._list_all(APP_ROOT):
            if item.get("type") != "dir":
                continue
            name = item.get("name", "")
            # API responses report paths in disk:/ scheme even for app-folder resources;
            # app_folder-only tokens must address resources through app:/.
            folders.append({
                "id": self._join(APP_ROOT, name),
                "name": name,
                "webViewLink": item.get("public_url", ""),
                "modifiedTime": item.get("modified", ""),
            })
        folders.sort(key=lambda f: f.get("modifiedTime") or "", reverse=True)
        return folders

    def create_unique_report_folder(self, base_name: str) -> Dict[str, Any]:
        """Create a report folder in app:/; if the name exists, append (2), (3), etc."""
        safe_name = sanitize_yadisk_name(base_name, "Отчёт EMS")
        existing_names = {f.get("name", "") for f in self.list_report_folders()}
        candidate = safe_name
        if candidate in existing_names:
            idx = 2
            while f"{safe_name} ({idx})" in existing_names:
                idx += 1
            candidate = f"{safe_name} ({idx})"

        path = self._join(APP_ROOT, candidate)
        self._json_request("PUT", "/resources", params={"path": path})
        link = self._publish_and_get_url(path)
        return {"id": path, "name": candidate, "webViewLink": link}

    def get_or_create_subfolder(self, parent_id: str, folder_name: str) -> Dict[str, Any]:
        """Find or create a field subfolder inside parent_id and publish it publicly by link."""
        clean_name = str(folder_name or "").strip()
        safe_name = sanitize_yadisk_name(folder_name, "Поле")
        if safe_name != clean_name:
            # The name had characters that are invalid on Yandex Disk. Add a short stable
            # hash of the original name so two different fields cannot collide in one folder.
            digest = hashlib.sha1(clean_name.encode("utf-8")).hexdigest()[:6]
            safe_name = sanitize_yadisk_name(f"{safe_name} ({digest})", "Поле")
        path = self._join(parent_id, safe_name)
        existing: Optional[Dict[str, Any]] = None
        try:
            existing = self._json_request("GET", "/resources", params={"path": path})
        except YaDiskError as e:
            if e.status != 404:
                raise
        if existing and existing.get("type") != "dir":
            raise YaDiskError(
                f"На Яндекс Диске по пути «{path}» уже есть файл с таким именем.",
                status=409,
                code="DiskResourceAlreadyExistsError",
            )
        if not existing:
            self._json_request("PUT", "/resources", params={"path": path})
            existing = {"path": path, "name": safe_name, "type": "dir"}
        link = existing.get("public_url") or ""
        if not link:
            link = self._publish_and_get_url(path)
        return {"id": path, "name": safe_name, "webViewLink": link}

    def list_files_in_folder(self, folder_id: str) -> List[Dict[str, Any]]:
        """List non-folder files inside folder_id normalized for plan_sync."""
        files: List[Dict[str, Any]] = []
        for item in self._list_all(folder_id):
            if item.get("type") != "file":
                continue
            name = item.get("name", "")
            files.append({
                # Keep app:/ scheme IDs instead of disk:/ paths returned by the API.
                "id": self._join(folder_id, name),
                "name": name,
                "size": item.get("size"),
                "md5Checksum": item.get("md5"),
            })
        return files

    @staticmethod
    def _is_retryable_error(exc: Exception) -> bool:
        if isinstance(exc, YaDiskError):
            if exc.status is None:
                return True  # connection errors from transport
            return exc.status == 429 or 500 <= exc.status < 600
        return False

    def upload_file(self, parent_id: str, file_path: Path) -> Dict[str, Any]:
        """Upload a local file into parent_id on Yandex Disk (with retries on transient errors)."""
        file_path = Path(file_path)
        safe_name = sanitize_yadisk_name(file_path.name, "file", max_len=255)
        dest = self._join(parent_id, safe_name)
        data = file_path.read_bytes()
        last_exc: Optional[Exception] = None
        for attempt in range(1, UPLOAD_MAX_ATTEMPTS + 1):
            try:
                upload = self._json_request(
                    "GET",
                    "/resources/upload",
                    params={"path": dest, "overwrite": "true"},
                )
                href = upload.get("href")
                if not href:
                    raise YaDiskError("Яндекс Диск не вернул ссылку для загрузки файла.")
                method = str(upload.get("method") or "PUT").upper()
                status, resp_headers, body = self._api_request(
                    method,
                    href,
                    data=data,
                    headers={"Content-Type": "application/octet-stream"},
                    use_auth=False,
                    timeout=120,
                )
                if status >= 400:
                    raise self._error_from_response(status, body, resp_headers)
                return {"id": dest, "name": safe_name}
            except Exception as e:
                last_exc = e
                if attempt >= UPLOAD_MAX_ATTEMPTS or not self._is_retryable_error(e):
                    raise
                delay = getattr(e, "retry_after", None)
                if delay is None:
                    delay = UPLOAD_RETRY_BASE_DELAY * attempt
                time.sleep(delay)
        raise last_exc if last_exc else YaDiskError("Не удалось загрузить файл на Яндекс Диск.")

    def delete_file(self, file_id: str) -> None:
        """Permanently delete a file from Yandex Disk."""
        self._json_request(
            "DELETE",
            "/resources",
            params={"path": file_id, "permanently": "true"},
        )

    def get_storage_quota(self) -> Optional[Dict[str, int]]:
        """Return {'limit', 'usage', 'free'} in bytes, or None if unavailable."""
        try:
            disk = self._json_request("GET", "")
            total = int(disk.get("total_space", 0) or 0)
            used = int(disk.get("used_space", 0) or 0)
            if total <= 0:
                return None
            return {"limit": total, "usage": used, "free": max(0, total - used)}
        except Exception:
            return None

    def check_quota_for_files(self, files_to_upload: List[Path]) -> Optional[str]:
        """Return a Russian error message if Yandex Disk lacks free space, else None."""
        needed_bytes = 0
        for p in files_to_upload:
            try:
                if Path(p).exists():
                    needed_bytes += Path(p).stat().st_size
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
                "На вашем Яндекс Диске недостаточно свободного места.\n"
                f"Требуется для новых файлов: {needed_mb:.1f} МБ, доступно: {free_mb:.1f} МБ.\n"
                "Освободите место на Яндекс Диске и повторите выгрузку — уже загруженные файлы будут пропущены."
            )
        return None


def format_yadisk_error(exc: Exception) -> str:
    """Convert Yandex Disk API / OAuth exceptions into clear Russian messages."""
    msg = str(exc)
    lower = msg.lower()
    code = str(getattr(exc, "code", "") or "").lower()
    status = getattr(exc, "status", None)

    # Local configuration / validation errors already carry actionable Russian text.
    if isinstance(exc, (FileNotFoundError, ValueError)) or "yadisk_client.json" in lower:
        return msg
    if isinstance(exc, TokenProtectionError) or "dpapi" in lower:
        return (
            "Не удалось безопасно зашифровать или расшифровать токен Яндекс Диска с помощью Windows DPAPI.\n"
            "Вход не выполнен. Попробуйте перезапустить программу и войти заново."
        )
    if code == "invalid_client":
        return (
            "Не удалось войти в Яндекс: неверные ключи OAuth-приложения.\n"
            "Проверьте client_id и client_secret в файле yadisk_client.json."
        )
    if code in ("invalid_grant", "bad_verification_code", "invalid_request"):
        return (
            "Не удалось войти в Яндекс: код подтверждения неверный или устарел.\n"
            "Нажмите «🔑 Войти в Яндекс» и получите новый код."
        )
    if status == 400 and code == "auth_error":
        return (
            "Не удалось войти в Яндекс. Проверьте код подтверждения и ключи приложения "
            "yadisk_client.json и попробуйте снова."
        )
    if "diskquotaexceeded" in code or "quota" in lower or "insufficient storage" in lower or status == 507:
        return (
            "На вашем Яндекс Диске закончилось свободное место.\n"
            "Освободите место и повторите выгрузку — уже загруженные файлы будут пропущены."
        )
    if "ratelimit" in lower or "too many" in lower or status == 429:
        return "Превышен лимит запросов к Яндекс Диску. Подождите немного и повторите попытку."
    if (
        status == 401
        or code == "unauthorizederror"
        or "unauthorized" in lower
        or "invalid_token" in lower
        or "не выполнена авторизация" in lower
        or "сессия" in lower
    ):
        return "Сессия Яндекс Диска устарела или недостаточно прав. Нажмите «Выйти» и войдите в Яндекс заново."
    if code == "disknotfounderror" or status == 404:
        return "Папка или файл не найдены на Яндекс Диске."
    if "diskaccessdenied" in code or status == 403:
        return (
            "Недостаточно прав для доступа к папке приложения на Яндекс Диске.\n"
            "Проверьте, что OAuth-приложение имеет право «Доступ к папке приложения на Диске»."
        )
    if status == 409 or "alreadyexists" in code:
        return "Ресурс с таким именем уже существует на Яндекс Диске."
    if status == 413:
        return "Файл слишком большой для Яндекс Диска."
    if status == 423:
        return "Действие временно заблокировано Яндекс Диском. Подождите и повторите попытку."
    if status == 503:
        return "Сервис Яндекс Диска временно недоступен. Повторите попытку позже."
    return msg
