from __future__ import annotations

import json
from typing import Protocol


class CredentialStore(Protocol):
    def get(self, service: str, account: str) -> dict | None: ...
    def set(self, service: str, account: str, value: dict) -> None: ...
    def get_secret(self, service: str, account: str) -> str | None: ...
    def set_secret(self, service: str, account: str, value: str) -> None: ...
    def delete(self, service: str, account: str) -> None: ...


class KeyringCredentialStore:
    def __init__(self) -> None:
        try:
            import keyring
        except ImportError as error:
            raise RuntimeError("Install the optional 'keyring' dependency for secure local token storage; plaintext SQLite token storage is intentionally disabled.") from error
        self.keyring = keyring

    def get(self, service: str, account: str) -> dict | None:
        value = self.keyring.get_password(service, account)
        return json.loads(value) if value else None

    def set(self, service: str, account: str, value: dict) -> None:
        self.keyring.set_password(service, account, json.dumps(value))

    def get_secret(self, service: str, account: str) -> str | None:
        return self.keyring.get_password(service, account)

    def set_secret(self, service: str, account: str, value: str) -> None:
        if not isinstance(value, str):
            raise TypeError("Credential value must be a string.")
        self.keyring.set_password(service, account, value)

    def delete(self, service: str, account: str) -> None:
        try:
            self.keyring.delete_password(service, account)
        except Exception:
            pass


class RefusingPlaintextCredentialStore:
    def get(self, service: str, account: str) -> dict | None:
        return None

    def set(self, service: str, account: str, value: dict) -> None:
        raise RuntimeError("Plaintext credential storage is disabled. Configure KeyringCredentialStore or another OS-backed store.")

    def get_secret(self, service: str, account: str) -> str | None:
        return None

    def set_secret(self, service: str, account: str, value: str) -> None:
        raise RuntimeError("Plaintext credential storage is disabled. Configure KeyringCredentialStore or another OS-backed store.")

    def delete(self, service: str, account: str) -> None:
        return None
