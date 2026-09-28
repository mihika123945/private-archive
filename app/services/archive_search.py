from __future__ import annotations

import hashlib
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from app.answering import ArchiveAnswer, LocalArchiveAnswerService
from app.answering.local import evidence_display_text
from app.config import Settings
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider, SentenceTransformerProvider
from app.retrieval import HybridRetriever, SearchResult


@dataclass
class ArchiveEvidence:
    evidence_id: str
    source: str
    document: str
    location: str
    text: str
    score: float

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


class ArchiveSearchService:
    def __init__(self, repository: MetadataRepository, provider=None, max_chars_per_block: int = 1200) -> None:
        self.repository = repository
        self.provider = provider or HashEmbeddingProvider()
        self.retriever = HybridRetriever(repository, self.provider)
        self.max_chars_per_block = max_chars_per_block

    @classmethod
    def from_settings(cls, settings: Settings | None = None, provider_name: str = "sentence-transformer") -> "ArchiveSearchService":
        settings = settings or Settings.from_environment()
        settings.ensure_directories()
        return cls.from_database(settings.database_path, provider_name)

    @classmethod
    def from_database(cls, database_path: Path, provider_name: str = "sentence-transformer") -> "ArchiveSearchService":
        repository = MetadataRepository(database_path)
        repository.initialize()
        try:
            provider = SentenceTransformerProvider() if provider_name == "sentence-transformer" else HashEmbeddingProvider()
        except Exception:
            provider = HashEmbeddingProvider()
        return cls(repository, provider)

    def search_archive(self, query: str, limit: int = 5) -> dict[str, Any]:
        evidence = self.get_evidence(query, limit)
        return {"query": query, "evidence": [item.to_dict() for item in evidence]}

    def get_evidence(self, query: str, limit: int = 5) -> list[ArchiveEvidence]:
        safe_limit = max(1, min(int(limit or 5), 10))
        results = self.retriever.expand_context(self.retriever.search(query, safe_limit))
        return [self._evidence(result, query) for result in results[:safe_limit]]

    def ask_local(self, question: str, limit: int = 5) -> ArchiveAnswer:
        return LocalArchiveAnswerService(self.repository, self.retriever, top_k=max(1, min(limit, 10))).answer(question)

    def fetch_evidence_block(self, evidence_id: str) -> dict[str, Any] | None:
        with self.repository.connect() as db:
            rows = db.execute("SELECT chunk_id FROM chunks").fetchall()
        chunk_id = ""
        for row in rows:
            if self._evidence_id(row["chunk_id"]) == evidence_id:
                chunk_id = row["chunk_id"]
                break
        if not chunk_id:
            return None
        result = self.retriever._rows([chunk_id]).get(chunk_id)
        if not result:
            return None
        search_result = SearchResult(
            result["chunk_id"],
            result["document_id"],
            result["text"],
            result["filename"],
            result["relative_path"],
            0.0,
            result["page_number"],
            result["sheet_name"],
            result["confidence"],
            "",
            result["row_start"],
            result["row_end"],
            result["section_type"],
            result["structured_data"],
        )
        return self._evidence(search_result).to_dict()

    def health_check(self) -> dict[str, Any]:
        with self.repository.connect() as db:
            chunks = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
            embeddings = db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]
        return {
            "database_available": Path(self.repository.database_path).exists(),
            "retrieval_initialized": True,
            "cli_available": (Path(__file__).resolve().parents[2] / "scripts" / "archive_query.py").exists(),
            "chunks": chunks,
            "embeddings": embeddings,
            "index_available": chunks > 0,
        }

    def _evidence(self, result: SearchResult, query: str = "", answer_span: str = "") -> ArchiveEvidence:
        source = self.repository.preferred_source(result.document_id)
        source_label = "Local"
        if source and "connector_type" in source.keys():
            connector = source["connector_type"] or "local"
            source_label = connector.replace("_", " ").title() if connector != "local" else "Local"
        return ArchiveEvidence(
            evidence_id=self._evidence_id(result.chunk_id),
            source=source_label,
            document=result.filename,
            location=self._location(result),
            text=self._bounded_text(evidence_display_text(result, query, answer_span, self.max_chars_per_block)),
            score=round(float(result.score or 0.0), 6),
        )

    def _bounded_text(self, text: str) -> str:
        normalized = " ".join((text or "").split())
        if len(normalized) <= self.max_chars_per_block:
            return normalized
        return normalized[: self.max_chars_per_block].rsplit(" ", 1)[0].strip()

    @staticmethod
    def _location(result: SearchResult) -> str:
        if result.page_number:
            return f"page {result.page_number}"
        if result.sheet_name:
            rows = f", rows {result.row_start}-{result.row_end}" if result.row_start and result.row_end else ""
            return f"sheet {result.sheet_name}{rows}"
        return ""

    @staticmethod
    def _evidence_id(chunk_id: str) -> str:
        return hashlib.sha256(chunk_id.encode("utf-8")).hexdigest()[:16]
