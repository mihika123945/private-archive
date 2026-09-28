from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
DROPBOX_LOCAL_CONFIG_PATH = PROJECT_ROOT / "config" / "dropbox_oauth.local.json"
DROPBOX_EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config" / "dropbox_oauth.example.json"
DROPBOX_NOT_CONFIGURED_MESSAGE = "Dropbox is not configured yet. Add your Dropbox App Key and App Secret to config/dropbox_oauth.local.json."


@dataclass(frozen=True)
class DropboxOAuthConfig:
    app_key: str = ""
    app_secret: str = ""
    redirect_uri: str = "http://localhost:8501"
    source: str = "missing"

    @property
    def is_configured(self) -> bool:
        return bool(self.app_key and self.app_secret)

    @property
    def safe_status(self) -> str:
        return "configured" if self.is_configured else DROPBOX_NOT_CONFIGURED_MESSAGE


def load_dropbox_oauth_config(path: Path | None = None) -> DropboxOAuthConfig:
    config_path = path or DROPBOX_LOCAL_CONFIG_PATH
    app_key = ""
    app_secret = ""
    redirect_uri = "http://localhost:8501"
    source = "missing"
    if not config_path.exists():
        data = {}
    else:
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
            source = "json" if isinstance(data, dict) else "invalid"
        except Exception:
            data = {}
            source = "invalid"
    if isinstance(data, dict):
        app_key = str(data.get("app_key") or "").strip()
        app_secret = str(data.get("app_secret") or "").strip()
        redirect_uri = str(data.get("redirect_uri") or redirect_uri).strip() or redirect_uri

    env_key = os.environ.get("DROPBOX_APP_KEY", "").strip()
    env_secret = os.environ.get("DROPBOX_APP_SECRET", "").strip()
    env_redirect = os.environ.get("DROPBOX_OAUTH_REDIRECT_URI", "").strip()
    env_used = False
    if env_key:
        app_key = env_key
        env_used = True
    if env_secret:
        app_secret = env_secret
        env_used = True
    if env_redirect:
        redirect_uri = env_redirect
        env_used = True
    return DropboxOAuthConfig(app_key, app_secret, redirect_uri, "environment" if env_used else source)
