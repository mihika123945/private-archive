from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True)
class LLMProviderStatus:
    provider: str
    configured: bool
    state: str
    message: str


class LLMProvider(Protocol):
    name: str

    def is_configured(self) -> bool: ...

    def answer(self, question: str, evidence: list[dict], conversation_context: list[dict] | None = None) -> str: ...


class PlaceholderLLMProvider:
    def __init__(self, name: str, configured: bool = False) -> None:
        self.name = name
        self._configured = configured

    def is_configured(self) -> bool:
        return self._configured

    def answer(self, question: str, evidence: list[dict], conversation_context: list[dict] | None = None) -> str:
        raise NotImplementedError(f"{self.name} API answering is not enabled yet.")

    def status(self) -> LLMProviderStatus:
        state = "CONFIGURED" if self._configured else "NOT_CONFIGURED"
        message = "API key saved securely. Real API answering is not enabled yet." if self._configured else "Provider connection not configured."
        return LLMProviderStatus(self.name, self._configured, state, message)
