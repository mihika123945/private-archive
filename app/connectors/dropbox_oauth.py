from __future__ import annotations

import json
import secrets
import hashlib
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

from app.connectors.credentials import CredentialStore


AUTH_URL = "https://www.dropbox.com/oauth2/authorize"
TOKEN_URL = "https://api.dropboxapi.com/oauth2/token"
DROPBOX_SCOPES = ["account_info.read", "files.metadata.read", "files.content.read"]
DROPBOX_KEYRING_SERVICE = "PrivateArchiveRAG-Dropbox"
DROPBOX_REFRESH_TOKEN_LABEL = "Dropbox refresh token"


@dataclass(frozen=True)
class DropboxOAuthSession:
    authorization_url: str
    state: str


class DropboxOAuthClient:
    def __init__(self, app_key: str, app_secret: str, redirect_uri: str, store: CredentialStore, service: str, account: str, scopes: list[str] | None = None) -> None:
        self.app_key = app_key
        self.app_secret = app_secret
        self.redirect_uri = redirect_uri
        self.scopes = scopes or DROPBOX_SCOPES
        self.store = store
        self.service = service
        self.account = account
        self._memory_access_token: str | None = None
        self._memory_expires_at = 0

    def begin(self) -> DropboxOAuthSession:
        state = secrets.token_urlsafe(24)
        params = {
            "client_id": self.app_key,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "token_access_type": "offline",
            "scope": " ".join(self.scopes),
            "state": state,
        }
        return DropboxOAuthSession(f"{AUTH_URL}?{urllib.parse.urlencode(params)}", state)

    def exchange_code(self, code: str) -> dict:
        payload = {
            "code": code,
            "grant_type": "authorization_code",
            "client_id": self.app_key,
            "client_secret": self.app_secret,
            "redirect_uri": self.redirect_uri,
        }
        token = self._post(payload)
        token["expires_at"] = int(time.time()) + int(token.get("expires_in", 0))
        return token

    def access_token(self) -> str:
        if self._memory_access_token and self._memory_expires_at > int(time.time()) + 60:
            return self._memory_access_token
        token = self.refresh(load_dropbox_token(self.store, self.account))
        return str(token["access_token"])

    def refresh(self, token: dict) -> dict:
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise RuntimeError("Stored Dropbox OAuth token has no refresh_token; reconnect account.")
        payload = {
            "refresh_token": refresh_token,
            "grant_type": "refresh_token",
            "client_id": self.app_key,
            "client_secret": self.app_secret,
        }
        refreshed = self._post(payload)
        refreshed["refresh_token"] = refresh_token
        refreshed["expires_at"] = int(time.time()) + int(refreshed.get("expires_in", 0))
        self._memory_access_token = str(refreshed["access_token"])
        self._memory_expires_at = int(refreshed["expires_at"])
        return refreshed

    def _post(self, payload: dict) -> dict:
        data = urllib.parse.urlencode(payload).encode("utf-8")
        request = urllib.request.Request(TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))


def validate_dropbox_token_response(token: dict) -> dict:
    if not isinstance(token, dict):
        raise TypeError("Dropbox token response was not a JSON object.")
    access_token = token.get("access_token")
    refresh_token = token.get("refresh_token")
    if not isinstance(access_token, str) or not access_token:
        raise RuntimeError("Dropbox token response did not include an access token.")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise RuntimeError("Dropbox token response did not include a refresh token.")
    normalized = {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(token.get("expires_at") or (int(time.time()) + int(token.get("expires_in", 0)))),
        "scope": str(token.get("scope") or ""),
        "token_type": str(token.get("token_type") or ""),
    }
    return normalized


def store_dropbox_token(store: CredentialStore, account: str, token: dict) -> None:
    normalized = validate_dropbox_token_response(token)
    _set_secret(store, dropbox_refresh_username(account), normalized["refresh_token"])


def load_dropbox_token(store: CredentialStore, account: str) -> dict:
    refresh_token = _get_secret(store, dropbox_refresh_username(account))
    if not refresh_token:
        raise RuntimeError("No Dropbox OAuth token stored. Complete Dropbox authorization first.")
    return {
        "refresh_token": refresh_token,
        "expires_at": 0,
        "scope": "",
        "token_type": "",
    }


def delete_dropbox_token(store: CredentialStore, account: str) -> None:
    store.delete(DROPBOX_KEYRING_SERVICE, dropbox_refresh_username(account))


def dropbox_refresh_username(account: str) -> str:
    digest = hashlib.sha256(account.encode("utf-8")).hexdigest()[:16]
    return f"dropbox-refresh-{digest}"


def credential_write_diagnostic(logical_name: str, value: object) -> dict:
    return {
        "logical_name": logical_name,
        "type": type(value).__name__,
        "length": len(value) if isinstance(value, str) else None,
    }


def validate_windows_keyring_roundtrip(store: CredentialStore, length: int) -> dict:
    service = DROPBOX_KEYRING_SERVICE
    username = "dropbox-test"
    synthetic = "x" * max(1, int(length))
    result = {"write": False, "read": False, "delete": False}
    _set_secret(store, username, synthetic)
    result["write"] = True
    result["read"] = _get_secret(store, username) == synthetic
    store.delete(service, username)
    result["delete"] = True
    return result


def _set_secret(store: CredentialStore, account: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise TypeError("Dropbox credential value must be a non-empty string.")
    setter = getattr(store, "set_secret", None)
    if not setter:
        raise RuntimeError("Credential store must support string secret writes for Dropbox.")
    setter(DROPBOX_KEYRING_SERVICE, account, value)


def _get_secret(store: CredentialStore, account: str) -> str | None:
    getter = getattr(store, "get_secret", None)
    if not getter:
        raise RuntimeError("Credential store must support string secret reads for Dropbox.")
    value = getter(DROPBOX_KEYRING_SERVICE, account)
    return value if isinstance(value, str) else None
