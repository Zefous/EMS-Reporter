"""Local UI preferences stored in %LOCALAPPDATA%/EMS_Reporter/ui_state.json."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict, Optional

from app.cloud_common import PROVIDER_GDRIVE, PROVIDER_LABELS, get_app_data_dir

UI_STATE_FILENAME = "ui_state.json"
DEFAULT_CLOUD_PROVIDER = PROVIDER_GDRIVE


def get_ui_state_path() -> Path:
    """Return path to the local UI preferences file."""
    return get_app_data_dir() / UI_STATE_FILENAME


def load_ui_state(path: Optional[Path] = None) -> Dict[str, Any]:
    """Load UI preferences; missing/corrupted file yields an empty dict."""
    p = Path(path) if path else get_ui_state_path()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}
    return data if isinstance(data, dict) else {}


def save_ui_state(state: Dict[str, Any], path: Optional[Path] = None) -> None:
    """Atomically save UI preferences; failures are ignored (non-critical data)."""
    p = Path(path) if path else get_ui_state_path()
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_name(p.name + ".tmp")
        tmp.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
        os.replace(tmp, p)
    except OSError:
        pass


def load_last_cloud_provider(path: Optional[Path] = None) -> str:
    """Return last selected cloud provider id or default 'gdrive'."""
    value = load_ui_state(path).get("last_cloud_provider")
    return value if value in PROVIDER_LABELS else DEFAULT_CLOUD_PROVIDER


def save_last_cloud_provider(provider: str, path: Optional[Path] = None) -> None:
    """Remember selected cloud provider, preserving other UI preferences."""
    if provider not in PROVIDER_LABELS:
        provider = DEFAULT_CLOUD_PROVIDER
    state = load_ui_state(path)
    state["last_cloud_provider"] = provider
    save_ui_state(state, path)
