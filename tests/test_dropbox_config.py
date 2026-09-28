from __future__ import annotations

import json

from app.connectors.dropbox_config import DROPBOX_NOT_CONFIGURED_MESSAGE, load_dropbox_oauth_config
from app.connectors.google_config import google_setting


def test_dropbox_config_loads_from_json(tmp_path, monkeypatch):
    monkeypatch.delenv("DROPBOX_APP_KEY", raising=False)
    monkeypatch.delenv("DROPBOX_APP_SECRET", raising=False)
    monkeypatch.delenv("DROPBOX_OAUTH_REDIRECT_URI", raising=False)
    path = tmp_path / "dropbox_oauth.local.json"
    path.write_text(json.dumps({"app_key": "key-json", "app_secret": "secret-json", "redirect_uri": "http://localhost:8502"}), encoding="utf-8")

    config = load_dropbox_oauth_config(path)

    assert config.app_key == "key-json"
    assert config.app_secret == "secret-json"
    assert config.redirect_uri == "http://localhost:8502"
    assert config.source == "json"
    assert config.is_configured


def test_dropbox_env_vars_override_json(tmp_path, monkeypatch):
    path = tmp_path / "dropbox_oauth.local.json"
    path.write_text(json.dumps({"app_key": "key-json", "app_secret": "secret-json", "redirect_uri": "http://localhost:8501"}), encoding="utf-8")
    monkeypatch.setenv("DROPBOX_APP_KEY", "key-env")
    monkeypatch.setenv("DROPBOX_APP_SECRET", "secret-env")
    monkeypatch.setenv("DROPBOX_OAUTH_REDIRECT_URI", "http://localhost:8503")

    config = load_dropbox_oauth_config(path)

    assert config.app_key == "key-env"
    assert config.app_secret == "secret-env"
    assert config.redirect_uri == "http://localhost:8503"
    assert config.source == "environment"


def test_dropbox_partial_env_vars_do_not_erase_json_credentials(tmp_path, monkeypatch):
    path = tmp_path / "dropbox_oauth.local.json"
    path.write_text(json.dumps({"app_key": "key-json", "app_secret": "secret-json", "redirect_uri": "http://localhost:8501"}), encoding="utf-8")
    monkeypatch.delenv("DROPBOX_APP_KEY", raising=False)
    monkeypatch.delenv("DROPBOX_APP_SECRET", raising=False)
    monkeypatch.setenv("DROPBOX_OAUTH_REDIRECT_URI", "http://localhost:8502")

    config = load_dropbox_oauth_config(path)

    assert config.app_key == "key-json"
    assert config.app_secret == "secret-json"
    assert config.redirect_uri == "http://localhost:8502"
    assert config.source == "environment"


def test_dropbox_blank_env_vars_do_not_override_json(tmp_path, monkeypatch):
    path = tmp_path / "dropbox_oauth.local.json"
    path.write_text(json.dumps({"app_key": "key-json", "app_secret": "secret-json", "redirect_uri": "http://localhost:8501"}), encoding="utf-8")
    monkeypatch.setenv("DROPBOX_APP_KEY", "")
    monkeypatch.setenv("DROPBOX_APP_SECRET", "")
    monkeypatch.setenv("DROPBOX_OAUTH_REDIRECT_URI", "")

    config = load_dropbox_oauth_config(path)

    assert config.app_key == "key-json"
    assert config.app_secret == "secret-json"
    assert config.redirect_uri == "http://localhost:8501"
    assert config.source == "json"


def test_dropbox_missing_file_is_handled_cleanly(tmp_path, monkeypatch):
    monkeypatch.delenv("DROPBOX_APP_KEY", raising=False)
    monkeypatch.delenv("DROPBOX_APP_SECRET", raising=False)
    monkeypatch.delenv("DROPBOX_OAUTH_REDIRECT_URI", raising=False)

    config = load_dropbox_oauth_config(tmp_path / "missing.json")

    assert not config.is_configured
    assert config.safe_status == DROPBOX_NOT_CONFIGURED_MESSAGE


def test_dropbox_missing_credentials_are_handled_cleanly(tmp_path, monkeypatch):
    monkeypatch.delenv("DROPBOX_APP_KEY", raising=False)
    monkeypatch.delenv("DROPBOX_APP_SECRET", raising=False)
    path = tmp_path / "dropbox_oauth.local.json"
    path.write_text(json.dumps({"app_key": "", "app_secret": "", "redirect_uri": "http://localhost:8501"}), encoding="utf-8")

    config = load_dropbox_oauth_config(path)

    assert not config.is_configured
    assert config.safe_status == DROPBOX_NOT_CONFIGURED_MESSAGE


def test_dropbox_secret_never_appears_in_safe_status(tmp_path, monkeypatch):
    monkeypatch.delenv("DROPBOX_APP_KEY", raising=False)
    monkeypatch.delenv("DROPBOX_APP_SECRET", raising=False)
    path = tmp_path / "dropbox_oauth.local.json"
    path.write_text(json.dumps({"app_key": "key-json", "app_secret": "super-secret-value", "redirect_uri": "http://localhost:8501"}), encoding="utf-8")

    config = load_dropbox_oauth_config(path)

    assert config.safe_status == "configured"
    assert "super-secret-value" not in config.safe_status


def test_dropbox_local_json_is_gitignored():
    gitignore = open(".gitignore", encoding="utf-8").read()
    assert "config/dropbox_oauth.local.json" in gitignore
    assert "*.local.json" in gitignore


def test_google_oauth_env_regression(monkeypatch):
    monkeypatch.setenv("GOOGLE_OAUTH_CLIENT_ID", "google-client")
    assert google_setting("GOOGLE_OAUTH_CLIENT_ID") == "google-client"
