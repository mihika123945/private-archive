from __future__ import annotations

import json

from app.connectors.dropbox_config import load_dropbox_oauth_config
from app.connectors.google_config import google_setting
from app.connectors.outlook_config import (
    OUTLOOK_DEFAULT_REDIRECT_URI,
    OUTLOOK_DEFAULT_TENANT,
    OUTLOOK_LOCAL_CONFIG_PATH,
    OUTLOOK_NOT_CONFIGURED_MESSAGE,
    load_outlook_oauth_config,
    safe_outlook_oauth_diagnostics,
)


def clear_outlook_env(monkeypatch):
    monkeypatch.delenv("MICROSOFT_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_REDIRECT_URI", raising=False)
    monkeypatch.delenv("MICROSOFT_TENANT", raising=False)


def test_outlook_config_loads_from_json(tmp_path, monkeypatch):
    clear_outlook_env(monkeypatch)
    path = tmp_path / "outlook_oauth.local.json"
    path.write_text(
        json.dumps(
            {
                "client_id": "client-json",
                "client_secret": "secret-json",
                "redirect_uri": "http://localhost:8502",
                "tenant": "organizations",
            }
        ),
        encoding="utf-8",
    )

    config = load_outlook_oauth_config(path)

    assert config.client_id == "client-json"
    assert config.client_secret == "secret-json"
    assert config.redirect_uri == "http://localhost:8502"
    assert config.tenant == "organizations"
    assert config.source == "json"
    assert config.is_configured


def test_outlook_env_vars_override_json(tmp_path, monkeypatch):
    path = tmp_path / "outlook_oauth.local.json"
    path.write_text(
        json.dumps(
            {
                "client_id": "client-json",
                "client_secret": "secret-json",
                "redirect_uri": "http://localhost:8501",
                "tenant": "common",
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "client-env")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "secret-env")
    monkeypatch.setenv("MICROSOFT_OAUTH_REDIRECT_URI", "http://localhost:8503")
    monkeypatch.setenv("MICROSOFT_TENANT", "consumers")

    config = load_outlook_oauth_config(path)

    assert config.client_id == "client-env"
    assert config.client_secret == "secret-env"
    assert config.redirect_uri == "http://localhost:8503"
    assert config.tenant == "consumers"
    assert config.source == "environment"


def test_outlook_blank_env_vars_do_not_override_json(tmp_path, monkeypatch):
    path = tmp_path / "outlook_oauth.local.json"
    path.write_text(json.dumps({"client_id": "client-json", "client_secret": "secret-json", "redirect_uri": "http://localhost:8501", "tenant": "common"}), encoding="utf-8")
    monkeypatch.setenv("MICROSOFT_CLIENT_ID", "")
    monkeypatch.setenv("MICROSOFT_CLIENT_SECRET", "")
    monkeypatch.setenv("MICROSOFT_OAUTH_REDIRECT_URI", "")
    monkeypatch.setenv("MICROSOFT_TENANT", "")

    config = load_outlook_oauth_config(path)

    assert config.client_id == "client-json"
    assert config.client_secret == "secret-json"
    assert config.source == "json"


def test_outlook_partial_env_vars_do_not_erase_json_credentials(tmp_path, monkeypatch):
    path = tmp_path / "outlook_oauth.local.json"
    path.write_text(json.dumps({"client_id": "client-json", "client_secret": "secret-json", "redirect_uri": "http://localhost:8501", "tenant": "common"}), encoding="utf-8")
    monkeypatch.delenv("MICROSOFT_CLIENT_ID", raising=False)
    monkeypatch.delenv("MICROSOFT_CLIENT_SECRET", raising=False)
    monkeypatch.delenv("MICROSOFT_OAUTH_REDIRECT_URI", raising=False)
    monkeypatch.setenv("MICROSOFT_TENANT", "consumers")

    config = load_outlook_oauth_config(path)

    assert config.client_id == "client-json"
    assert config.client_secret == "secret-json"
    assert config.tenant == "consumers"
    assert config.source == "environment"


def test_outlook_tenant_defaults_to_common(tmp_path, monkeypatch):
    clear_outlook_env(monkeypatch)
    path = tmp_path / "outlook_oauth.local.json"
    path.write_text(json.dumps({"client_id": "client-json", "client_secret": "secret-json"}), encoding="utf-8")

    config = load_outlook_oauth_config(path)

    assert config.tenant == OUTLOOK_DEFAULT_TENANT
    assert config.redirect_uri == OUTLOOK_DEFAULT_REDIRECT_URI


def test_outlook_missing_file_is_handled_cleanly(tmp_path, monkeypatch):
    clear_outlook_env(monkeypatch)

    config = load_outlook_oauth_config(tmp_path / "missing.json")

    assert not config.is_configured
    assert config.safe_status == OUTLOOK_NOT_CONFIGURED_MESSAGE
    assert config.source == "missing"


def test_outlook_missing_client_id_is_handled(tmp_path, monkeypatch):
    clear_outlook_env(monkeypatch)
    path = tmp_path / "outlook_oauth.local.json"
    path.write_text(json.dumps({"client_id": "", "client_secret": "secret-json"}), encoding="utf-8")

    config = load_outlook_oauth_config(path)

    assert not config.is_configured
    assert config.safe_status == OUTLOOK_NOT_CONFIGURED_MESSAGE


def test_outlook_missing_secret_is_handled(tmp_path, monkeypatch):
    clear_outlook_env(monkeypatch)
    path = tmp_path / "outlook_oauth.local.json"
    path.write_text(json.dumps({"client_id": "client-json", "client_secret": ""}), encoding="utf-8")

    config = load_outlook_oauth_config(path)

    assert not config.is_configured
    assert config.safe_status == OUTLOOK_NOT_CONFIGURED_MESSAGE


def test_outlook_secret_never_appears_in_safe_status(tmp_path, monkeypatch):
    clear_outlook_env(monkeypatch)
    path = tmp_path / "outlook_oauth.local.json"
    path.write_text(json.dumps({"client_id": "client-json", "client_secret": "super-secret-value"}), encoding="utf-8")

    config = load_outlook_oauth_config(path)

    assert config.safe_status == "configured"
    assert "super-secret-value" not in config.safe_status


def test_outlook_safe_diagnostics_never_include_secret(tmp_path, monkeypatch):
    clear_outlook_env(monkeypatch)
    path = tmp_path / "outlook_oauth.local.json"
    path.write_text(json.dumps({"client_id": "client-json", "client_secret": "super-secret-value", "redirect_uri": "http://localhost:8501", "tenant": "common"}), encoding="utf-8")

    diagnostics = safe_outlook_oauth_diagnostics(path)

    assert diagnostics["client_secret present"] == "YES"
    assert "super-secret-value" not in json.dumps(diagnostics)


def test_outlook_default_config_path_is_project_root_relative():
    assert OUTLOOK_LOCAL_CONFIG_PATH.is_absolute()
    assert OUTLOOK_LOCAL_CONFIG_PATH.name == "outlook_oauth.local.json"
    assert OUTLOOK_LOCAL_CONFIG_PATH.parent.name == "config"


def test_outlook_local_json_is_gitignored():
    gitignore = open(".gitignore", encoding="utf-8").read()
    assert "config/outlook_oauth.local.json" in gitignore
    assert "*.local.json" in gitignore


def test_dropbox_and_google_config_regressions(monkeypatch):
    monkeypatch.setenv("DROPBOX_APP_KEY", "dropbox-key")
    monkeypatch.setenv("DROPBOX_APP_SECRET", "dropbox-secret")
    assert load_dropbox_oauth_config().app_key == "dropbox-key"
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "google-client")
    assert google_setting("GOOGLE_OAUTH_CLIENT_ID") == "google-client"
