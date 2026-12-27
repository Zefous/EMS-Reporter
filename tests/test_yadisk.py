"""Tests for Yandex Disk integration, cloud token protection and config migration."""

from __future__ import annotations

import hashlib
import json
import tempfile
import time
import types
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from app import cloud_common
from app.cloud_common import (
    TOKEN_ENTROPY,
    TokenProtectionError,
    protect_data,
    unprotect_data,
    unprotect_token,
)
from app.yadisk import (
    API_BASE,
    TOKEN_URL,
    YaDiskError,
    YandexDiskClient,
    find_yandex_credentials,
    format_yadisk_error,
    sanitize_yadisk_name,
)

API = "https://cloud-api.yandex.net/v1/disk"
UPLOADER_PREFIX = "https://uploader.disk.yandex.ru/upload/"


class FakeYandexTransport:
    """In-memory simulation of Yandex Disk REST API and OAuth token endpoint."""

    def __init__(self):
        self.dirs = {"app:/"}
        self.files = {}            # path -> bytes
        self.published = set()
        self.pending_uploads = {}  # href -> path
        self.calls = []
        self.deleted = []
        self.total_space = 10_000
        self.used_space = 1_000
        self.valid_tokens = set()
        self.token_responses = [
            {"access_token": "ya-access-1", "refresh_token": "ya-refresh-1", "expires_in": 3600},
            {"access_token": "ya-access-2", "refresh_token": "ya-refresh-2", "expires_in": 3600},
        ]
        self.token_requests = []
        self.login = "test-login"

    # helpers
    def _exists(self, path):
        return path in self.dirs or path in self.files

    @staticmethod
    def _disk_path(path):
        """Real API reports paths in disk:/ scheme even for app:/ resources."""
        if path.startswith("app:/"):
            return "disk:/Приложения/TestApp/" + path[len("app:/"):]
        return path

    def _children(self, path):
        prefix = path.rstrip("/") + "/"
        items = []
        for d in sorted(self.dirs):
            if d != path and d.startswith(prefix) and "/" not in d[len(prefix):]:
                items.append({
                    "name": d[len(prefix):],
                    "path": self._disk_path(d),
                    "type": "dir",
                    "modified": "2026-12-26T10:00:00+00:00",
                    "public_url": f"https://disk.yandex.ru/d/{quote(d[len(prefix):])}" if d in self.published else "",
                })
        for f, data in sorted(self.files.items()):
            if f.startswith(prefix) and "/" not in f[len(prefix):]:
                items.append({
                    "name": f[len(prefix):],
                    "path": self._disk_path(f),
                    "type": "file",
                    "size": len(data),
                    "md5": hashlib.md5(data).hexdigest(),
                    "modified": "2026-12-26T10:00:00+00:00",
                })
        return items

    @staticmethod
    def _err(status, code, description):
        return status, {}, json.dumps({"error": code, "description": description, "message": description}).encode("utf-8")

    def _check_auth(self, headers):
        auth = (headers or {}).get("Authorization", "")
        token = auth.replace("OAuth ", "") if auth.startswith("OAuth ") else ""
        if not token or token not in self.valid_tokens:
            return self._err(401, "UnauthorizedError", "Invalid OAuth token")
        return None

    def __call__(self, method, url, *, headers=None, data=None, timeout=60):
        self.calls.append((method, url, headers or {}, data))
        parts = urlsplit(url)
        qs = {k: v[0] for k, v in parse_qs(parts.query).items()}

        if url == TOKEN_URL:
            form = {k: v[0] for k, v in parse_qs((data or b"").decode("utf-8")).items()}
            self.token_requests.append(form)
            if form.get("client_id") != "test-client-id" or form.get("client_secret") != "test-secret":
                return self._err(400, "invalid_client", "Bad client credentials")
            if form.get("grant_type") == "authorization_code" and form.get("code") != "123456":
                return self._err(400, "invalid_grant", "Bad verification code")
            if not self.token_responses:
                return self._err(400, "invalid_grant", "No more tokens")
            resp = self.token_responses.pop(0)
            self.valid_tokens.add(resp["access_token"])
            return 200, {}, json.dumps(resp).encode("utf-8")

        if url.startswith(UPLOADER_PREFIX):
            dest = self.pending_uploads.get(url)
            if not dest:
                return 404, {}, b""
            self.files[dest] = data or b""
            return 201, {}, b""

        if url == API_BASE:
            auth_err = self._check_auth(headers)
            if auth_err:
                return auth_err
            body = {
                "user": {"login": self.login, "display_name": "Test User"},
                "total_space": self.total_space,
                "used_space": self.used_space,
                "trash_size": 0,
            }
            return 200, {}, json.dumps(body).encode("utf-8")

        if not url.startswith(API_BASE + "/"):
            return 404, {}, b""

        auth_err = self._check_auth(headers)
        if auth_err:
            return auth_err

        route = parts.path[len("/v1/disk"):]

        if route == "/resources" and method == "GET":
            path = qs.get("path", "")
            if path in self.dirs:
                items = self._children(path)
                body = {
                    "path": self._disk_path(path),
                    "name": path.rsplit("/", 1)[-1],
                    "type": "dir",
                    "public_url": f"https://disk.yandex.ru/d/{quote(path.rsplit('/', 1)[-1])}" if path in self.published else "",
                    "_embedded": {"items": items, "total": len(items)},
                }
                return 200, {}, json.dumps(body).encode("utf-8")
            if path in self.files:
                name = path.rsplit("/", 1)[-1]
                body = {
                    "path": self._disk_path(path),
                    "name": name,
                    "type": "file",
                    "size": len(self.files[path]),
                    "md5": hashlib.md5(self.files[path]).hexdigest(),
                }
                return 200, {}, json.dumps(body).encode("utf-8")
            return self._err(404, "DiskNotFoundError", "Resource not found")

        if route == "/resources" and method == "PUT":
            path = qs.get("path", "")
            if self._exists(path):
                return self._err(409, "DiskResourceAlreadyExistsError", "Resource already exists")
            self.dirs.add(path)
            return 201, {}, b""

        if route == "/resources" and method == "DELETE":
            path = qs.get("path", "")
            if path not in self.files and path not in self.dirs:
                return self._err(404, "DiskNotFoundError", "Resource not found")
            self.files.pop(path, None)
            self.dirs.discard(path)
            self.deleted.append(path)
            return 204, {}, b""

        if route == "/resources/publish" and method == "PUT":
            path = qs.get("path", "")
            if not self._exists(path):
                return self._err(404, "DiskNotFoundError", "Resource not found")
            self.published.add(path)
            link = {
                "href": f"{API_BASE}/resources?path={quote(path)}",
                "method": "GET",
                "templated": False,
            }
            return 200, {}, json.dumps(link).encode("utf-8")

        if route == "/resources/public":
            # This endpoint is NOT path-scoped resource metadata in the real API;
            # a client calling it for public_url resolution is incorrect.
            return self._err(404, "DiskNotFoundError", "Unsupported endpoint")

        if route == "/resources/upload" and method == "GET":
            path = qs.get("path", "")
            href = f"{UPLOADER_PREFIX}{len(self.pending_uploads)}"
            self.pending_uploads[href] = path
            return 200, {}, json.dumps({"href": href, "method": "PUT"}).encode("utf-8")

        return 404, {}, b"{}"


def make_client(tmp_path, transport, creds=True, token=None):
    creds_path = None
    if creds:
        creds_path = tmp_path / "yadisk_client.json"
        creds_path.write_text(
            json.dumps({"client_id": "test-client-id", "client_secret": "test-secret"}),
            encoding="utf-8",
        )
    client = YandexDiskClient(
        token_path=tmp_path / "yadisk_token.dat",
        credentials_path=creds_path,
        transport=transport,
    )
    if token:
        client.save_token(token)
        client._token = None  # simulate a fresh start: load token from disk (checks expiry)
    return client


# --- Name sanitizing / OAuth / token storage ---

def test_sanitize_yadisk_name():
    assert sanitize_yadisk_name("ПМП/день: отчёт*?") == "ПМП_день_ отчёт__"
    assert sanitize_yadisk_name("  Отчёт — 26.12.2026.  ") == "Отчёт — 26.12.2026"
    assert sanitize_yadisk_name("shot  two.png") == "shot  two.png"  # valid Windows name unchanged
    assert sanitize_yadisk_name("") == "Без названия"
    assert sanitize_yadisk_name("   ", fallback="Поле") == "Поле"
    assert sanitize_yadisk_name("CON") == "_CON"
    assert len(sanitize_yadisk_name("x" * 500)) <= 200
    assert len(sanitize_yadisk_name("x" * 500, max_len=255)) <= 255


def test_yadisk_oauth_flow_and_encrypted_token(tmp_path):
    transport = FakeYandexTransport()
    client = make_client(tmp_path, transport)

    assert client.is_authenticated() is False
    auth_url = client.build_auth_url()
    assert auth_url.startswith("https://oauth.yandex.ru/authorize?")
    assert "client_id=test-client-id" in auth_url
    assert "redirect_uri=https%3A%2F%2Foauth.yandex.ru%2Fverification_code" in auth_url

    info = client.exchange_code("123456")
    assert info["emailAddress"] == "test-login"
    assert client.is_authenticated() is True

    token_file = tmp_path / "yadisk_token.dat"
    raw = token_file.read_bytes()
    assert b"ya-access-1" not in raw  # token is not stored in plaintext
    assert b"ya-refresh-1" not in raw
    decrypted = json.loads(unprotect_data(raw, TOKEN_ENTROPY).decode("utf-8"))
    assert decrypted["access_token"] == "ya-access-1"
    assert decrypted["refresh_token"] == "ya-refresh-1"

    # Logout removes the token file
    client.logout()
    assert not token_file.exists()
    assert client.is_authenticated() is False


def test_yadisk_bad_code_raises():
    transport = FakeYandexTransport()
    with tempfile.TemporaryDirectory() as tmp:
        client = make_client(Path(tmp), transport)
        with pytest.raises(YaDiskError) as exc_info:
            client.exchange_code("000000")
        assert exc_info.value.code == "invalid_grant"
        assert "код подтверждения" in format_yadisk_error(exc_info.value).lower()
        with pytest.raises(ValueError):
            client.exchange_code("  ")


def test_yadisk_refreshes_expired_token(tmp_path):
    transport = FakeYandexTransport()
    transport.valid_tokens.add("ya-access-1")
    transport.token_responses = [
        {"access_token": "ya-access-2", "refresh_token": "ya-refresh-2", "expires_in": 3600},
    ]
    client = make_client(
        tmp_path,
        transport,
        token={
            "access_token": "ya-access-1",
            "refresh_token": "ya-refresh-1",
            "expires_at": time.time() - 10,
        },
    )
    assert client.is_authenticated() is True
    assert transport.token_requests[-1]["grant_type"] == "refresh_token"
    token = client.load_token()
    assert token["access_token"] == "ya-access-2"
    assert token["refresh_token"] == "ya-refresh-2"


def test_yadisk_retries_after_401_with_refresh(tmp_path):
    transport = FakeYandexTransport()
    # Only the refreshed token is valid; old token triggers 401 -> refresh -> retry
    transport.valid_tokens.add("ya-access-2")
    transport.token_responses = [
        {"access_token": "ya-access-2", "refresh_token": "ya-refresh-2", "expires_in": 3600},
    ]
    client = make_client(
        tmp_path,
        transport,
        token={
            "access_token": "ya-access-1",
            "refresh_token": "ya-refresh-1",
            "expires_at": time.time() + 3600,
        },
    )
    folders = client.list_report_folders()
    assert folders == []
    assert any(r.get("grant_type") == "refresh_token" for r in transport.token_requests)


# --- Folders / subfolders / upload / delete / quota ---

def test_yadisk_folders_unique_and_published(tmp_path):
    transport = FakeYandexTransport()
    transport.dirs.update({"app:/Paramedic — 26.12.2026", "app:/Paramedic — 26.12.2026 (2)"})
    client = make_client(
        tmp_path,
        transport,
        token={"access_token": "ya-access-1", "expires_at": time.time() + 3600},
    )
    transport.valid_tokens.add("ya-access-1")

    folders = client.list_report_folders()
    assert sorted(f["name"] for f in folders) == [
        "Paramedic — 26.12.2026",
        "Paramedic — 26.12.2026 (2)",
    ]

    created = client.create_unique_report_folder("Paramedic — 26.12.2026")
    assert created["name"] == "Paramedic — 26.12.2026 (3)"
    assert created["id"] == "app:/Paramedic — 26.12.2026 (3)"
    assert created["webViewLink"].startswith("https://disk.yandex.ru/d/")
    assert "app:/Paramedic — 26.12.2026 (3)" in transport.dirs
    assert "app:/Paramedic — 26.12.2026 (3)" in transport.published

    # New folder with sanitized forbidden characters
    created_bad = client.create_unique_report_folder('Отчёт/тест:*?"<>|')
    assert created_bad["name"].startswith("Отчёт_тест")
    assert not any(ch in created_bad["name"] for ch in '\\/:*?"<>|')
    assert created_bad["id"] in transport.dirs

    # Subfolder creation and reuse (names with forbidden chars get a stable hash suffix)
    sub = client.get_or_create_subfolder(created["id"], "ПМП/день")
    digest = hashlib.sha1("ПМП/день".encode("utf-8")).hexdigest()[:6]
    assert sub["id"] == f"{created['id']}/ПМП_день ({digest})"
    assert sub["webViewLink"].startswith("https://disk.yandex.ru/d/")
    publish_calls = sum(1 for c in transport.calls if c[1].endswith("/resources/publish"))
    sub_again = client.get_or_create_subfolder(created["id"], "ПМП/день")
    assert sub_again["id"] == sub["id"]
    assert sub_again["webViewLink"] == sub["webViewLink"]
    assert sum(1 for c in transport.calls if c[1].endswith("/resources/publish")) == publish_calls

    # Two different field names that sanitize to the same base name do not collide
    sub_colon = client.get_or_create_subfolder(created["id"], "ПМП:день")
    assert sub_colon["id"] != sub["id"]
    assert sub_colon["id"].startswith(f"{created['id']}/ПМП_день (")

    # Ordinary field name stays unchanged (no hash suffix)
    plain = client.get_or_create_subfolder(created["id"], "Поле 1")
    assert plain["id"] == f"{created['id']}/Поле 1"


def test_yadisk_upload_sync_delete_and_quota(tmp_path):
    from app.cloud_common import compute_md5, plan_sync

    transport = FakeYandexTransport()
    client = make_client(
        tmp_path,
        transport,
        token={"access_token": "ya-access-1", "expires_at": time.time() + 3600},
    )
    transport.valid_tokens.add("ya-access-1")

    folder = client.create_unique_report_folder("Смена — 26.12.2026")
    sub = client.get_or_create_subfolder(folder["id"], "Поле 1")

    local_dir = tmp_path / "local"
    local_dir.mkdir()
    shot = local_dir / "shot 1.png"
    shot.write_bytes(b"png-bytes")
    shot2 = local_dir / "shot2.png"
    shot2.write_bytes(b"other")

    assert client.list_files_in_folder(sub["id"]) == []
    plan1 = plan_sync([shot, shot2], client.list_files_in_folder(sub["id"]))
    assert sorted(p.name for p in plan1.to_upload) == ["shot 1.png", "shot2.png"]

    client.upload_file(sub["id"], shot)
    client.upload_file(sub["id"], shot2)

    remote = client.list_files_in_folder(sub["id"])
    by_name = {f["name"]: f for f in remote}
    assert by_name["shot 1.png"]["md5Checksum"] == compute_md5(shot)
    assert by_name["shot 1.png"]["size"] == len(b"png-bytes")

    # Second sync: both files already in cloud, orphaned shot2 (deleted locally)
    shot2.unlink()
    plan2 = plan_sync([shot], client.list_files_in_folder(sub["id"]))
    assert [p.name for p in plan2.to_upload] == []
    assert [p.name for p in plan2.already_synced] == ["shot 1.png"]
    assert [f["name"] for f in plan2.orphaned_remote] == ["shot2.png"]

    # Delete orphaned file permanently (IDs must stay in app:/ scheme, not disk:/)
    orphan = plan2.orphaned_remote[0]
    assert orphan["id"].startswith("app:/")
    assert "disk:/" not in orphan["id"]
    client.delete_file(orphan["id"])
    assert not any(p.endswith("/shot2.png") for p in transport.files)
    assert [f["name"] for f in client.list_files_in_folder(sub["id"])] == ["shot 1.png"]

    # Windows-valid file name with double space stays unchanged and syncs without re-upload
    weird = local_dir / "shot  two.png"
    weird.write_bytes(b"two")
    client.upload_file(sub["id"], weird)
    weird_remote = [f for f in client.list_files_in_folder(sub["id"]) if f["name"] == "shot  two.png"]
    assert len(weird_remote) == 1
    weird_plan = plan_sync([weird], weird_remote)
    assert [p.name for p in weird_plan.already_synced] == ["shot  two.png"]
    assert weird_plan.to_upload == [] and weird_plan.orphaned_remote == []

    # Quota check
    transport.total_space = 1000
    transport.used_space = 990
    big = local_dir / "big.png"
    big.write_bytes(b"x" * 50)
    err = client.check_quota_for_files([big])
    assert err is not None and "недостаточно свободного места" in err.lower()
    transport.total_space = 100_000
    assert client.check_quota_for_files([big]) is None

    quota = client.get_storage_quota()
    assert quota["limit"] == 100_000 and quota["usage"] == 990


def test_yadisk_connection_and_auth_errors(tmp_path):
    transport = FakeYandexTransport()
    client = make_client(tmp_path, transport)
    with pytest.raises(YaDiskError) as exc_info:
        client.list_report_folders()
    assert exc_info.value.status == 401
    msg = client.format_error(exc_info.value)
    assert "сессия" in msg.lower() and "войдите" in msg.lower()


def test_yadisk_error_formatting():
    quota_msg = format_yadisk_error(YaDiskError("quota", status=507, code="DiskQuotaExceededError"))
    assert "закончилось свободное место" in quota_msg.lower()

    limit_msg = format_yadisk_error(YaDiskError("too many requests", status=429, code="TooManyRequests"))
    assert "лимит запросов" in limit_msg.lower()

    not_found = format_yadisk_error(YaDiskError("missing", status=404, code="DiskNotFoundError"))
    assert "не найден" in not_found.lower()

    auth_msg = format_yadisk_error(YaDiskError("Invalid token", status=401, code="UnauthorizedError"))
    assert "сессия яндекс диска устарела" in auth_msg.lower()

    denied = format_yadisk_error(YaDiskError("forbidden", status=403, code="DiskAccessDeniedError"))
    assert "недостаточно прав" in denied.lower()

    bad_code = format_yadisk_error(YaDiskError("Bad verification code", status=400, code="invalid_grant"))
    assert "код подтверждения" in bad_code.lower()
    bad_client = format_yadisk_error(YaDiskError("bad client", status=401, code="invalid_client"))
    assert "ключи" in bad_client.lower()
    missing_creds = format_yadisk_error(FileNotFoundError("Файл yadisk_client.json не найден."))
    assert "yadisk_client.json" in missing_creds
    exists = format_yadisk_error(YaDiskError("exists", status=409, code="DiskResourceAlreadyExistsError"))
    assert "уже существует" in exists.lower()
    too_big = format_yadisk_error(YaDiskError("too large", status=413))
    assert "слишком большой" in too_big.lower()


def test_find_yandex_credentials(tmp_path):
    custom = tmp_path / "yadisk_client.json"
    custom.write_text("{}", encoding="utf-8")
    assert find_yandex_credentials(str(custom)) == custom


def test_ui_state_cloud_provider(tmp_path):
    from app.ui_state import (
        DEFAULT_CLOUD_PROVIDER,
        load_last_cloud_provider,
        load_ui_state,
        save_last_cloud_provider,
        save_ui_state,
    )

    state_path = tmp_path / "ui_state.json"
    assert DEFAULT_CLOUD_PROVIDER == "gdrive"
    assert load_last_cloud_provider(state_path) == "gdrive"  # missing file -> default

    # Corrupted file and unknown values fall back to default
    state_path.write_text("{not valid json", encoding="utf-8")
    assert load_last_cloud_provider(state_path) == "gdrive"
    state_path.write_text(json.dumps({"last_cloud_provider": "unknown"}), encoding="utf-8")
    assert load_last_cloud_provider(state_path) == "gdrive"

    # Saving keeps other UI preferences and survives a re-read
    save_ui_state({"window": "maximized"}, state_path)
    save_last_cloud_provider("yadisk", state_path)
    assert load_last_cloud_provider(state_path) == "yadisk"
    assert load_ui_state(state_path)["window"] == "maximized"

    # Invalid provider falls back to default
    save_last_cloud_provider("bogus", state_path)
    assert load_last_cloud_provider(state_path) == "gdrive"


# --- Upload speed/reliability (keep-alive, retries) ---

def test_yadisk_http_session_keep_alive_reuses_connection(monkeypatch):
    import app.yadisk as yadisk

    created = []

    class FakeResp:
        status = 200
        will_close = False

        def read(self):
            return b"{}"

        def getheaders(self):
            return [("Content-Type", "application/json")]

    class FakeConn:
        def __init__(self, host, port, timeout=None, context=None):
            self.host = host
            self.requests = 0
            created.append(self)

        def request(self, method, path, body=None, headers=None):
            self.requests += 1

        def getresponse(self):
            return FakeResp()

        def close(self):
            pass

    monkeypatch.setattr(yadisk.http.client, "HTTPSConnection", FakeConn)
    session = yadisk._HttpSession()
    assert session.request("GET", "https://cloud-api.yandex.net/v1/disk")[0] == 200
    assert session.request("GET", "https://cloud-api.yandex.net/v1/disk/resources")[0] == 200
    assert len(created) == 1
    assert created[0].requests == 2


def _yandex_upload_client(tmp_path, transport):
    creds_path = tmp_path / "yadisk_client.json"
    creds_path.write_text(
        json.dumps({"client_id": "test-client-id", "client_secret": "test-secret"}),
        encoding="utf-8",
    )
    client = YandexDiskClient(
        token_path=tmp_path / "tok.dat",
        credentials_path=creds_path,
        transport=transport,
    )
    client.save_token({"access_token": "ya-access-1", "refresh_token": "r", "expires_at": time.time() + 3600})
    client._token = None
    return client


def test_yadisk_upload_retries_transient_error(tmp_path, monkeypatch):
    import app.yadisk as yadisk

    sleeps = []
    monkeypatch.setattr(yadisk.time, "sleep", lambda s: sleeps.append(s))
    base = FakeYandexTransport()
    base.valid_tokens.add("ya-access-1")
    base.dirs.add("app:/Отчёт/Поле")
    upload_calls = {"n": 0}

    def flaky(method, url, *, headers=None, data=None, timeout=60):
        if url.startswith(UPLOADER_PREFIX):
            upload_calls["n"] += 1
            if upload_calls["n"] == 1:
                return 503, {"Retry-After": "2"}, b'{"error":"ServiceUnavailable","description":"try later"}'
        return base(method, url, headers=headers, data=data, timeout=timeout)

    client = _yandex_upload_client(tmp_path, flaky)
    f = tmp_path / "shot.png"
    f.write_bytes(b"data")

    res = client.upload_file("app:/Отчёт/Поле", f)

    assert res["id"] == "app:/Отчёт/Поле/shot.png"
    assert upload_calls["n"] == 2
    assert sleeps == [2.0]
    assert "app:/Отчёт/Поле/shot.png" in base.files


def test_yadisk_upload_retries_exhausted(tmp_path, monkeypatch):
    import app.yadisk as yadisk

    sleeps = []
    monkeypatch.setattr(yadisk.time, "sleep", lambda s: sleeps.append(s))
    base = FakeYandexTransport()
    base.valid_tokens.add("ya-access-1")
    base.dirs.add("app:/Отчёт/Поле")
    upload_calls = {"n": 0}

    def always_503(method, url, *, headers=None, data=None, timeout=60):
        if url.startswith(UPLOADER_PREFIX):
            upload_calls["n"] += 1
            return 503, {}, b'{"error":"ServiceUnavailable","description":"down"}'
        return base(method, url, headers=headers, data=data, timeout=timeout)

    client = _yandex_upload_client(tmp_path, always_503)
    f = tmp_path / "shot.png"
    f.write_bytes(b"data")

    with pytest.raises(yadisk.YaDiskError) as exc_info:
        client.upload_file("app:/Отчёт/Поле", f)

    assert exc_info.value.status == 503
    assert upload_calls["n"] == 3
    assert sleeps == [1.0, 2.0]


# --- DPAPI hardening ---

def test_dpapi_never_stores_plaintext(monkeypatch):
    raw = b"super-secret-token-value"

    enc = protect_data(raw, TOKEN_ENTROPY)
    assert raw not in enc
    assert unprotect_data(enc, TOKEN_ENTROPY) == raw
    assert unprotect_token(enc) == raw

    # Legacy tokens saved without entropy are still readable
    legacy = protect_data(raw, None)
    assert unprotect_token(legacy) == raw

    # Non-Windows or failing DPAPI must raise instead of silently returning plaintext
    monkeypatch.setattr(cloud_common, "sys", types.SimpleNamespace(platform="linux"))
    with pytest.raises(TokenProtectionError):
        protect_data(raw, TOKEN_ENTROPY)
    with pytest.raises(TokenProtectionError):
        unprotect_data(enc, TOKEN_ENTROPY)


# --- Config migration ---

def test_config_auto_bind_alias_migration():
    from app.models import DepartmentTab, ReporterConfig

    old = ReporterConfig.model_validate({"tabs": [], "auto_bind_gdrive_links": False})
    assert old.auto_bind_cloud_links is False

    dumped = old.model_dump(mode="json")
    assert dumped["auto_bind_cloud_links"] is False
    assert "auto_bind_gdrive_links" not in dumped

    # Export keeps the renamed setting
    cfg = ReporterConfig(
        auto_bind_cloud_links=False,
        tabs=[DepartmentTab(id="t1", title="Tab", fields=[])],
    )
    assert cfg.create_export_copy().auto_bind_cloud_links is False
    assert cfg.create_export_copy(as_template=True).auto_bind_cloud_links is False
