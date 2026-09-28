from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path


PROJECT_ROOT = Path(__file__).resolve().parents[2]
OUTLOOK_LOCAL_CONFIG_PATH = PROJECT_ROOT / "config" / "outlook_oauth.local.json"
OUTLOOK_EXAMPLE_CONFIG_PATH = PROJECT_ROOT / "config" / "outlook_oauth.example.json"
OUTLOOK_LOCAL_CONFIG_DISPLAY_PATH = "config/outlook_oauth.local.json"
OUTLOOK_DEFAULT_REDIRECT_URI = "http://localhost:8501"
OUTLOOK_DEFAULT_TENANT = "common"
OUTLOOK_NOT_CONFIGURED_MESSAGE = "Outlook is not configured yet. Add your Microsoft Client ID and Client Secret to config/outlook_oauth.local.json."


@dataclass(frozen=True)
class OutlookOAuthConfig:
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = OUTLOOK_DEFAULT_REDIRECT_URI
    tenant: str = OUTLOOK_DEFAULT_TENANT
    source: str = "missing"

    @property
    def is_configured(self) -> bool:
        return bool(self.client_id and self.client_secret)

    @property
    def safe_status(self) -> str:
        return "configured" if self.is_configured else OUTLOOK_NOT_CONFIGURED_MESSAGE


def load_outlook_oauth_config(path: Path | None = None) -> OutlookOAuthConfig:
    diagnostics = outlook_oauth_diagnostics(path)
    return OutlookOAuthConfig(
        diagnostics["client_id"],
        diagnostics["client_secret"],
        diagnostics["redirect_uri"],
        diagnostics["tenant"],
        diagnostics["config_source"],
    )


def outlook_oauth_diagnostics(path: Path | None = None) -> dict:
    config_path = (path or OUTLOOK_LOCAL_CONFIG_PATH).resolve()
    data: dict[str, object] = {}
    json_loaded = False
    json_source = "missing"
    if config_path.exists():
        try:
            data = json.loads(config_path.read_text(encoding="utf-8"))
            json_loaded = isinstance(data, dict)
            json_source = "json" if json_loaded else "invalid"
        except Exception:
            data = {}
            json_source = "invalid"

    client_id = str(data.get("client_id") or "").strip()
    client_secret = str(data.get("client_secret") or "").strip()
    redirect_uri = str(data.get("redirect_uri") or OUTLOOK_DEFAULT_REDIRECT_URI).strip() or OUTLOOK_DEFAULT_REDIRECT_URI
    tenant = str(data.get("tenant") or OUTLOOK_DEFAULT_TENANT).strip() or OUTLOOK_DEFAULT_TENANT

    env_client_id = os.environ.get("MICROSOFT_CLIENT_ID", "").strip()
    env_client_secret = os.environ.get("MICROSOFT_CLIENT_SECRET", "").strip()
    env_redirect = os.environ.get("MICROSOFT_OAUTH_REDIRECT_URI", "").strip()
    env_tenant = os.environ.get("MICROSOFT_TENANT", "").strip()
    env_overrides = {
        "client_id": bool(env_client_id),
        "client_secret": bool(env_client_secret),
        "redirect_uri": bool(env_redirect),
        "tenant": bool(env_tenant),
    }
    if env_client_id:
        client_id = env_client_id
    if env_client_secret:
        client_secret = env_client_secret
    if env_redirect:
        redirect_uri = env_redirect
    if env_tenant:
        tenant = env_tenant

    return {
        "current_working_directory": str(Path.cwd()),
        "resolved_config_path": str(config_path),
        "file_exists": config_path.exists(),
        "json_loaded": json_loaded,
        "client_id": client_id,
        "client_secret": client_secret,
        "client_id_present": bool(client_id),
        "client_secret_present": bool(client_secret),
        "redirect_uri": redirect_uri,
        "tenant": tenant,
        "config_source": "environment" if any(env_overrides.values()) else json_source,
        "environment_overrides": env_overrides,
    }


def safe_outlook_oauth_diagnostics(path: Path | None = None) -> dict:
    diagnostics = outlook_oauth_diagnostics(path)
    return {
        "current working directory": diagnostics["current_working_directory"],
        "resolved config path": diagnostics["resolved_config_path"],
        "file exists": "YES" if diagnostics["file_exists"] else "NO",
        "JSON loaded": "YES" if diagnostics["json_loaded"] else "NO",
        "client_id present": "YES" if diagnostics["client_id_present"] else "NO",
        "client_secret present": "YES" if diagnostics["client_secret_present"] else "NO",
        "redirect_uri": diagnostics["redirect_uri"],
        "tenant": diagnostics["tenant"],
        "config source": diagnostics["config_source"],
        "environment overrides": diagnostics["environment_overrides"],
    }
