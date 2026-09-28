from __future__ import annotations

import os
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]


def google_setting(name: str, default: str | None = None) -> str | None:
    value = os.environ.get(name)
    if value:
        return value
    secrets = PROJECT_ROOT / ".streamlit" / "secrets.toml"
    if not secrets.exists():
        return default
    try:
        import tomllib
        data = tomllib.loads(secrets.read_text(encoding="utf-8"))
    except Exception:
        return default
    google = data.get("google", {})
    return google.get(name) or google.get(name.lower()) or default
