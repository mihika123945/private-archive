from __future__ import annotations

import base64
import hashlib
import json
import secrets
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass

from app.connectors.credentials import CredentialStore


AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"


@dataclass
class OAuthSession:
    authorization_url: str
    code_verifier: str
    state: str


class GoogleOAuthClient:
    def __init__(self, client_id: str, client_secret: str | None, redirect_uri: str, scopes: list[str], store: CredentialStore, service: str, account: str) -> None:
        self.client_id = client_id
        self.client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.scopes = scopes
        self.store = store
        self.service = service
        self.account = account

    def begin(self) -> OAuthSession:
        verifier = base64.urlsafe_b64encode(secrets.token_bytes(32)).rstrip(b"=").decode("ascii")
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        state = secrets.token_urlsafe(24)
        params = {
            "client_id": self.client_id,
            "redirect_uri": self.redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "access_type": "offline",
            "prompt": "consent",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": state,
        }
        return OAuthSession(f"{AUTH_URL}?{urllib.parse.urlencode(params)}", verifier, state)

    def exchange_code(self, code: str, code_verifier: str) -> dict:
        payload = {
            "client_id": self.client_id,
            "code": code,
            "code_verifier": code_verifier,
            "grant_type": "authorization_code",
            "redirect_uri": self.redirect_uri,
        }
        if self.client_secret:
            payload["client_secret"] = self.client_secret
        token = self._post(payload)
        token["expires_at"] = int(time.time()) + int(token.get("expires_in", 0))
        self.store.set(self.service, self.account, token)
        return token

    def access_token(self) -> str:
        token = self.store.get(self.service, self.account)
        if not token:
            raise RuntimeError("No OAuth token stored. Complete GoogleOAuthClient.begin()/exchange_code() first.")
        if int(token.get("expires_at", 0)) <= int(time.time()) + 60:
            token = self.refresh(token)
        return str(token["access_token"])

    def refresh(self, token: dict) -> dict:
        refresh_token = token.get("refresh_token")
        if not refresh_token:
            raise RuntimeError("Stored OAuth token has no refresh_token; reconnect account.")
        payload = {"client_id": self.client_id, "refresh_token": refresh_token, "grant_type": "refresh_token"}
        if self.client_secret:
            payload["client_secret"] = self.client_secret
        refreshed = self._post(payload)
        refreshed["refresh_token"] = refresh_token
        refreshed["expires_at"] = int(time.time()) + int(refreshed.get("expires_in", 0))
        self.store.set(self.service, self.account, refreshed)
        return refreshed

    def _post(self, payload: dict) -> dict:
        data = urllib.parse.urlencode(payload).encode("utf-8")
        request = urllib.request.Request(TOKEN_URL, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"}, method="POST")
        with urllib.request.urlopen(request, timeout=30) as response:
            return json.loads(response.read().decode("utf-8"))
