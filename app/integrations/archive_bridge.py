from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from app.services.archive_search import ArchiveSearchService


@dataclass
class BridgeStatus:
    state: str
    message: str
    details: dict[str, Any]


class ArchiveBridge:
    """Read-only provider-neutral bridge for external AI tools."""

    def __init__(self, service: ArchiveSearchService) -> None:
        self.service = service

    def search_archive(self, query: str, limit: int = 5) -> dict[str, Any]:
        return self.service.search_archive(query, limit)

    def get_evidence(self, query: str, limit: int = 5) -> dict[str, Any]:
        return self.search_archive(query, limit)

    def fetch_evidence_block(self, evidence_id: str) -> dict[str, Any] | None:
        return self.service.fetch_evidence_block(evidence_id)

    def health_check(self) -> BridgeStatus:
        details = self.service.health_check()
        state = "READY" if details.get("database_available") and details.get("index_available") else "NOT_CONFIGURED"
        message = "Private Archive bridge is available." if state == "READY" else "Private Archive bridge is available, but no searchable index was found."
        return BridgeStatus(state, message, details)
