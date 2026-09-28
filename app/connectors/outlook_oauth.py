from __future__ import annotations

import hashlib
import json
import secrets
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

from app.connectors.credentials import CredentialStore
from app.connectors.outlook_config import OutlookOAuthConfig


OUTLOOK_SCOPES = ["openid", "profile", "offline_access", "User.Read", "Mail.Read"]
OUTLOOK_KEYRING_SERVICE = "PrivateArchiveRAG-Outlook"


@dataclass(frozen=True)
class OutlookOAuthSession:
    authorization_url: str
    state: str


class OutlookOAuthClient:
    def __init__(self, config: OutlookOAuthConfig, store: CredentialStore, service: str = OUTLOOK_KEYRING_SERVICE, account: str = "outlook:pending", scopes: list[str] | None = None) -> None:
        self.config = config
        self.store = store
        self.service = service
        self.account = account
        self.scopes = scopes or OUTLOOK_SCOPES
        self._memory_access_token: str | None = None
        self._memory_expires_at = 0

    @property
    def auth_url(self) -> str:
        return f"https://login.microsoftonline.com/{self.config.tenant}/oauth2/v2.0/authorize"

    @property
    def token_url(self) -> str:
        return f"https://login.microsoftonline.com/{self.config.tenant}/oauth2/v2.0/token"

    def begin(self) -> OutlookOAuthSession:
        state = secrets.token_urlsafe(24)
        params = {
            "client_id": self.config.client_id,
            "response_type": "code",
            "redirect_uri": self.config.redirect_uri,
            "response_mode": "query",
            "scope": " ".join(self.scopes),
            "state": state,
            "prompt": "select_account",
        }
        return OutlookOAuthSession(f"{self.auth_url}?{urllib.parse.urlencode(params)}", state)

    def exchange_code(self, code: str) -> dict:
        payload = {
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "code": code,
            "redirect_uri": self.config.redirect_uri,
            "grant_type": "authorization_code",
            "scope": " ".join(self.scopes),
        }
        token = self._post(payload)
        token["expires_at"] = int(time.time()) + int(token.get("expires_in", 0))
        return token

    def access_token(self) -> str:
        if self._memory_access_token and self._memory_expires_at > int(time.time()) + 60:
            return self._memory_access_token
        token = self.refresh(load_outlook_token(self.store, self.account))
        return str(token["access_token"])

    def refresh(self, token: dict) -> dict:
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise RuntimeError("Stored Outlook OAuth token has no refresh_token; reconnect account.")
        payload = {
            "client_id": self.config.client_id,
            "client_secret": self.config.client_secret,
            "refresh_token": refresh_token,
            "redirect_uri": self.config.redirect_uri,
            "grant_type": "refresh_token",
            "scope": " ".join(self.scopes),
        }
        refreshed = self._post(payload)
        refreshed["refresh_token"] = refreshed.get("refresh_token") or refresh_token
        refreshed["expires_at"] = int(time.time()) + int(refreshed.get("expires_in", 0))
        self._memory_access_token = str(refreshed["access_token"])
        self._memory_expires_at = int(refreshed["expires_at"])
        if isinstance(refreshed["refresh_token"], str) and refreshed["refresh_token"] != refresh_token:
            store_outlook_token(self.store, self.account, refreshed)
        return refreshed

    def _post(self, payload: dict) -> dict:
        data = urllib.parse.urlencode(payload).encode("utf-8")
        request = urllib.request.Request(self.token_url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))


def validate_outlook_token_response(token: dict) -> dict:
    if not isinstance(token, dict):
        raise TypeError("Outlook token response was not a JSON object.")
    access_token = token.get("access_token")
    refresh_token = token.get("refresh_token")
    scope = str(token.get("scope") or "")
    if not isinstance(access_token, str) or not access_token:
        raise RuntimeError("Outlook token response did not include an access token.")
    if not isinstance(refresh_token, str) or not refresh_token:
        raise RuntimeError("Outlook token response did not include a refresh token. Confirm offline_access was granted.")
    if "Mail.Read" not in scope.split() and scope:
        raise RuntimeError("Outlook token response did not include Mail.Read scope.")
    return {
        "access_token": access_token,
        "refresh_token": refresh_token,
        "expires_at": int(token.get("expires_at") or (int(time.time()) + int(token.get("expires_in", 0)))),
        "scope": scope,
        "token_type": str(token.get("token_type") or ""),
    }


def store_outlook_token(store: CredentialStore, account: str, token: dict) -> None:
    normalized = validate_outlook_token_response(token)
    _set_secret(store, outlook_refresh_username(account), normalized["refresh_token"])


def load_outlook_token(store: CredentialStore, account: str) -> dict:
    refresh_token = _get_secret(store, outlook_refresh_username(account))
    if not refresh_token:
        raise RuntimeError("No Outlook OAuth token stored. Complete Outlook authorization first.")
    return {"refresh_token": refresh_token, "expires_at": 0, "scope": "", "token_type": ""}


def delete_outlook_token(store: CredentialStore, account: str) -> None:
    store.delete(OUTLOOK_KEYRING_SERVICE, outlook_refresh_username(account))


def outlook_refresh_username(account: str) -> str:
    digest = hashlib.sha256(account.encode("utf-8")).hexdigest()[:16]
    return f"outlook-refresh-{digest}"


def _set_secret(store: CredentialStore, account: str, value: str) -> None:
    if not isinstance(value, str) or not value:
        raise TypeError("Outlook credential value must be a non-empty string.")
    setter = getattr(store, "set_secret", None)
    if not setter:
        raise RuntimeError("Credential store must support string secret writes for Outlook.")
    setter(OUTLOOK_KEYRING_SERVICE, account, value)


def _get_secret(store: CredentialStore, account: str) -> str | None:
    getter = getattr(store, "get_secret", None)
    if not getter:
        raise RuntimeError("Credential store must support string secret reads for Outlook.")
    value = getter(OUTLOOK_KEYRING_SERVICE, account)
    return value if isinstance(value, str) else None
