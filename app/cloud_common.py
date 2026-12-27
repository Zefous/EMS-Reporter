"""Shared helpers for cloud storage providers (Google Drive, Yandex Disk)."""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import hashlib
import os
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

PROVIDER_GDRIVE = "gdrive"
PROVIDER_YADISK = "yadisk"
PROVIDER_LABELS: Dict[str, str] = {
    PROVIDER_GDRIVE: "Google Диск",
    PROVIDER_YADISK: "Яндекс Диск",
}

# Additional DPAPI entropy bound to this application. Older tokens that were
# saved without entropy are still readable via unprotect_data(..., entropy=None).
TOKEN_ENTROPY = b"EMS_Reporter_Cloud_Token_v1"


class TokenProtectionError(RuntimeError):
    """Raised when a token cannot be encrypted or decrypted via Windows DPAPI."""


def get_app_data_dir() -> Path:
    """Return local user data directory for storing encrypted cloud tokens."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
        d = Path(base) / "EMS_Reporter"
    else:
        d = Path.home() / ".local" / "share" / "EMS_Reporter"
    d.mkdir(parents=True, exist_ok=True)
    return d


def compute_md5(file_path: Path) -> str:
    """Compute MD5 hex digest of a local file."""
    h = hashlib.md5()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


@dataclass
class SyncPlan:
    """Result of comparing local image files against remote cloud folder contents."""
    to_upload: List[Path] = field(default_factory=list)
    already_synced: List[Path] = field(default_factory=list)
    orphaned_remote: List[Dict[str, Any]] = field(default_factory=list)


def plan_sync(local_files: List[Path], remote_files: List[Dict[str, Any]]) -> SyncPlan:
    """Compare local files with remote files by name + md5Checksum (or size).

    - Files already present in remote with matching md5 (or size if md5 missing) are skipped.
    - New or modified local files are scheduled for upload.
    - Remote files whose names no longer exist locally are marked as orphaned_remote.
    """
    plan = SyncPlan()
    remote_by_name: Dict[str, List[Dict[str, Any]]] = {}
    for rf in remote_files:
        name = rf.get("name", "")
        remote_by_name.setdefault(name, []).append(rf)

    local_names = {p.name for p in local_files}

    for lp in local_files:
        candidates = remote_by_name.get(lp.name, [])
        if not candidates:
            plan.to_upload.append(lp)
            continue

        local_md5 = compute_md5(lp)
        local_size = str(lp.stat().st_size)
        matched = False
        for rf in candidates:
            r_md5 = rf.get("md5Checksum")
            r_size = str(rf.get("size", ""))
            if r_md5 and r_md5 == local_md5:
                matched = True
                break
            if not r_md5 and r_size == local_size:
                matched = True
                break

        if matched:
            plan.already_synced.append(lp)
        else:
            plan.to_upload.append(lp)

    for rf in remote_files:
        if rf.get("name", "") not in local_names:
            plan.orphaned_remote.append(rf)

    return plan


# --- Windows DPAPI encryption helpers ---

class _DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.POINTER(ctypes.c_char)),
    ]


def _make_blob(raw: bytes) -> tuple:
    """Return (buffer_ref, _DATA_BLOB) keeping the buffer alive as long as blob is used."""
    buf = ctypes.create_string_buffer(raw, len(raw))
    return buf, _DATA_BLOB(len(raw), buf)


def protect_data(raw: bytes, entropy: Optional[bytes] = None) -> bytes:
    """Encrypt bytes using Windows DPAPI (CryptProtectData).

    Never falls back to storing plaintext: raises TokenProtectionError on failure.
    """
    if not raw:
        return raw
    if sys.platform != "win32":
        raise TokenProtectionError("Шифрование токена доступно только в Windows (DPAPI).")
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        _in_buf, blob_in = _make_blob(raw)
        entropy_buf = None
        entropy_blob = None
        if entropy:
            entropy_buf, entropy_blob = _make_blob(entropy)
        blob_out = _DATA_BLOB()
        ok = crypt32.CryptProtectData(
            ctypes.byref(blob_in),
            "EMS_Reporter_Cloud_Token",
            ctypes.byref(entropy_blob) if entropy_blob is not None else None,
            None,
            None,
            0,
            ctypes.byref(blob_out),
        )
        if not ok:
            raise ctypes.WinError()
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
    except TokenProtectionError:
        raise
    except Exception as e:
        raise TokenProtectionError(f"Не удалось зашифровать токен через Windows DPAPI: {e}") from e


def unprotect_data(enc: bytes, entropy: Optional[bytes] = None) -> bytes:
    """Decrypt bytes using Windows DPAPI (CryptUnprotectData).

    Raises TokenProtectionError on failure instead of returning undecrypted data.
    """
    if not enc:
        return enc
    if sys.platform != "win32":
        raise TokenProtectionError("Расшифровка токена доступна только в Windows (DPAPI).")
    try:
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        _in_buf, blob_in = _make_blob(enc)
        entropy_buf = None
        entropy_blob = None
        if entropy:
            entropy_buf, entropy_blob = _make_blob(entropy)
        blob_out = _DATA_BLOB()
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in),
            None,
            ctypes.byref(entropy_blob) if entropy_blob is not None else None,
            None,
            None,
            0,
            ctypes.byref(blob_out),
        )
        if not ok:
            raise ctypes.WinError()
        try:
            return ctypes.string_at(blob_out.pbData, blob_out.cbData)
        finally:
            kernel32.LocalFree(blob_out.pbData)
    except TokenProtectionError:
        raise
    except Exception as e:
        raise TokenProtectionError(f"Не удалось расшифровать токен через Windows DPAPI: {e}") from e


def unprotect_token(raw: bytes, entropy: Optional[bytes] = TOKEN_ENTROPY) -> bytes:
    """Decrypt a stored token, supporting legacy tokens saved without entropy."""
    if entropy:
        try:
            return unprotect_data(raw, entropy)
        except TokenProtectionError:
            pass
    return unprotect_data(raw, None)
