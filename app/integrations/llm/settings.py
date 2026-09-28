from __future__ import annotations

from dataclasses import dataclass

from app.connectors.credentials import CredentialStore, KeyringCredentialStore


LLM_KEYRING_SERVICE = "PrivateArchiveRAG-LLM"
SUPPORTED_LLM_PROVIDERS = {"openai", "anthropic", "gemini"}


@dataclass(frozen=True)
class SavedKeyStatus:
    provider: str
    configured: bool


class LLMCredentialManager:
    def __init__(self, store: CredentialStore | None = None) -> None:
        self.store = store or KeyringCredentialStore()

    def save_api_key(self, provider: str, api_key: str) -> SavedKeyStatus:
        provider_id = self._provider(provider)
        if not isinstance(api_key, str) or not api_key.strip():
            raise ValueError("API key is required.")
        self.store.set_secret(LLM_KEYRING_SERVICE, self._account(provider_id), api_key.strip())
        return SavedKeyStatus(provider_id, True)

    def remove_api_key(self, provider: str) -> SavedKeyStatus:
        provider_id = self._provider(provider)
        self.store.delete(LLM_KEYRING_SERVICE, self._account(provider_id))
        return SavedKeyStatus(provider_id, False)

    def is_configured(self, provider: str) -> bool:
        provider_id = self._provider(provider)
        return bool(self.store.get_secret(LLM_KEYRING_SERVICE, self._account(provider_id)))

    def safe_status(self, provider: str) -> SavedKeyStatus:
        provider_id = self._provider(provider)
        return SavedKeyStatus(provider_id, self.is_configured(provider_id))

    @staticmethod
    def _account(provider: str) -> str:
        return f"llm-api-key-{provider}"

    @staticmethod
    def _provider(provider: str) -> str:
        provider_id = provider.lower().replace("google ", "").replace(" ", "_")
        if provider_id not in SUPPORTED_LLM_PROVIDERS:
            raise ValueError("Unsupported LLM provider.")
        return provider_id
