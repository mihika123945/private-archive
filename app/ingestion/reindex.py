from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from app.chunking import ChunkingService
from app.database import KnowledgeRepository, MetadataRepository


CURRENT_CHUNKER_FINGERPRINT = ChunkingService.current_fingerprint()


@dataclass
class ReindexInventory:
    total_searchable_documents: int
    chunker_1_0_documents: int
    chunker_1_1_documents: int
    other_stale_documents: int
    requiring_reindex: int
    parser_versions: dict[str, int] = field(default_factory=dict)
    ocr_versions: dict[str, int] = field(default_factory=dict)
    chunker_versions: dict[str, int] = field(default_factory=dict)
    embedding_versions: dict[str, int] = field(default_factory=dict)
    source_types: dict[str, int] = field(default_factory=dict)


class ChunkReindexService:
    def __init__(self, repository: MetadataRepository, provider, chunker: ChunkingService | None = None) -> None:
        self.repository = repository
        self.provider = provider
        self.chunker = chunker or ChunkingService(repository)
        KnowledgeRepository(repository).initialize()

    def inventory(self) -> ReindexInventory:
        with self.repository.connect() as db:
            total = db.execute("SELECT COUNT(DISTINCT document_id) FROM chunks").fetchone()[0]
            current = db.execute("SELECT COUNT(DISTINCT document_id) FROM chunks WHERE chunker_version=?", (self.chunker.fingerprint(),)).fetchone()[0]
            one_oh = db.execute("SELECT COUNT(DISTINCT document_id) FROM chunks WHERE chunker_version LIKE '1.0:%' OR chunker_version='1.0'").fetchone()[0]
            stale = db.execute("SELECT COUNT(DISTINCT document_id) FROM chunks WHERE chunker_version<>?", (self.chunker.fingerprint(),)).fetchone()[0]
            parser_versions = _counts(db.execute("SELECT parser_name || ' ' || parser_version AS label,COUNT(*) AS count FROM parsed_documents GROUP BY label").fetchall())
            ocr_versions = _counts(db.execute("""SELECT COALESCE(ocr_provider,'unknown') || ' ' || COALESCE(ocr_model_version,'unknown') AS label,COUNT(DISTINCT document_id) AS count
                FROM document_sections WHERE ocr_provider IS NOT NULL GROUP BY label""").fetchall())
            chunker_versions = _counts(db.execute("SELECT chunker_version AS label,COUNT(DISTINCT document_id) AS count FROM chunks GROUP BY chunker_version").fetchall())
            embedding_versions = _counts(db.execute("SELECT model_name || ' ' || model_version AS label,COUNT(DISTINCT c.document_id) AS count FROM embeddings e JOIN chunks c USING(chunk_id) GROUP BY label").fetchall())
            source_types = _counts(db.execute("""SELECT connector_type AS label,COUNT(DISTINCT document_id) AS count
                FROM document_sources WHERE document_id IN (SELECT DISTINCT document_id FROM chunks) GROUP BY connector_type""").fetchall())
        return ReindexInventory(total, one_oh, current, stale - one_oh, stale, parser_versions, ocr_versions, chunker_versions, embedding_versions, source_types)

    def stale_document_ids(self) -> list[str]:
        with self.repository.connect() as db:
            rows = db.execute("""SELECT document_id
                FROM chunks
                GROUP BY document_id
                HAVING SUM(CASE WHEN chunker_version<>? THEN 1 ELSE 0 END)>0
                ORDER BY document_id""", (self.chunker.fingerprint(),)).fetchall()
        return [row["document_id"] for row in rows]

    def run(self, document_ids: list[str] | None = None) -> dict[str, Any]:
        targets = document_ids or self.stale_document_ids()
        report = {
            "documents_requested": len(targets),
            "documents_migrated": 0,
            "documents_skipped": 0,
            "documents_failed": 0,
            "new_chunks": 0,
            "new_embeddings": 0,
            "original_source_files_reopened": 0,
            "cloud_source_bytes_downloaded": 0,
            "parsed_text_reused": 0,
            "items": [],
        }
        for document_id in targets:
            try:
                if self._document_current(document_id):
                    report["documents_skipped"] += 1
                    report["items"].append({"document_id": document_id, "status": "SKIPPED", "reason": "already current"})
                    continue
                chunks = self._build_chunks(document_id)
                if not chunks:
                    report["documents_skipped"] += 1
                    report["items"].append({"document_id": document_id, "status": "SKIPPED", "reason": "no trusted parsed text"})
                    continue
                vectors = self.provider.encode([chunk["text"] for chunk in chunks])
                self._replace_index(document_id, chunks, vectors)
                report["documents_migrated"] += 1
                report["new_chunks"] += len(chunks)
                report["new_embeddings"] += len(chunks)
                report["parsed_text_reused"] += 1
                report["items"].append({"document_id": document_id, "status": "MIGRATED", "chunks": len(chunks), "embeddings": len(chunks)})
            except Exception as error:
                report["documents_failed"] += 1
                report["items"].append({"document_id": document_id, "status": "FAILED", "reason": f"{type(error).__name__}: {error}"})
        return report

    def _document_current(self, document_id: str) -> bool:
        with self.repository.connect() as db:
            chunks = db.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?", (document_id,)).fetchone()[0]
            if chunks < 1:
                return False
            current = db.execute("SELECT COUNT(*) FROM chunks WHERE document_id=? AND chunker_version=?", (document_id, self.chunker.fingerprint())).fetchone()[0]
            if current != chunks:
                return False
            embeddings = db.execute("""SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id)
                WHERE c.document_id=? AND e.model_name=? AND e.model_version=? AND e.text_hash=c.text_hash""", (document_id, self.provider.name, self.provider.version)).fetchone()[0]
            return embeddings == chunks

    def _build_chunks(self, document_id: str) -> list[dict[str, Any]]:
        with self.repository.connect() as db:
            sections = db.execute("""SELECT s.*,src.filename,src.relative_path,src.extension,src.processing_level,src.privacy_level,src.progressive_state,src.sensitivity,src.source_item_id,src.source_location
                FROM document_sections s
                JOIN document_sources src ON src.source_id=(SELECT source_id FROM document_sources WHERE document_id=s.document_id AND availability_status='AVAILABLE' ORDER BY absolute_path LIMIT 1)
                WHERE s.document_id=? AND src.processing_level='FULL_INDEX'
                ORDER BY s.section_index""", (document_id,)).fetchall()
        chunks = []
        heading_context: list[str] = []
        index = 0
        for section in sections:
            is_ocr = str(section["extraction_method"]).startswith("OCR")
            if is_ocr and not self.chunker._trusted_ocr(section):
                continue
            source_text = section["user_verified_transcription"] if section["user_verified_transcription"] else section["cleaned_text"]
            heading = self.chunker._heading_text(section, source_text)
            if heading:
                heading_context[:] = (heading_context + [heading])[-3:]
            for text in self.chunker._chunks_for_section(section, source_text, heading_context):
                text_hash = hashlib.sha256(text.encode()).hexdigest()
                chunk_id = str(uuid.uuid5(uuid.UUID("a894d7f7-3ad6-46d1-b407-5bdfc0a90398"), f"{document_id}:{index}:{text_hash}"))
                chunks.append({"chunk_id": chunk_id, "document_id": document_id, "section": section, "chunk_index": index, "text": text, "text_hash": text_hash})
                index += 1
        return chunks

    def _replace_index(self, document_id: str, chunks: list[dict[str, Any]], vectors) -> None:
        with self.repository.connect() as db:
            db.execute("DELETE FROM embeddings WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)", (document_id,))
            db.execute("DELETE FROM chunks_fts WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id=?)", (document_id,))
            db.execute("DELETE FROM chunks WHERE document_id=?", (document_id,))
            for chunk, vector in zip(chunks, vectors):
                section = chunk["section"]
                db.execute("""INSERT INTO chunks(chunk_id,document_id,section_id,chunk_index,text,text_hash,filename,relative_path,extension,page_number,sheet_name,row_start,row_end,confidence,chunker_version,processing_level,privacy_level,progressive_state,sensitivity,source_item_id,source_location,ocr_provider,ocr_quality_score,ocr_state)
                    VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""", (chunk["chunk_id"], document_id, section["section_id"], chunk["chunk_index"], chunk["text"], chunk["text_hash"], section["filename"], section["relative_path"], section["extension"], section["page_number"], section["sheet_name"], section["row_start"], section["row_end"], section["confidence"], self.chunker.fingerprint(), section["processing_level"], section["privacy_level"], "FULLY_INDEXED", section["sensitivity"], section["source_item_id"], section["source_location"], section["ocr_provider"], section["ocr_quality_score"], section["ocr_state"]))
                db.execute("INSERT INTO chunks_fts(chunk_id,text,filename,relative_path) VALUES(?,?,?,?)", (chunk["chunk_id"], chunk["text"], section["filename"], section["relative_path"]))
                vector = np.asarray(vector, dtype="float32")
                db.execute("INSERT INTO embeddings(chunk_id,model_name,model_version,text_hash,dimension,vector) VALUES(?,?,?,?,?,?)", (chunk["chunk_id"], self.provider.name, self.provider.version, chunk["text_hash"], len(vector), vector.tobytes()))
            db.execute("UPDATE documents SET progressive_state='FULLY_INDEXED' WHERE document_id=?", (document_id,))
            db.execute("UPDATE document_sources SET progressive_state='FULLY_INDEXED' WHERE document_id=? AND processing_level='FULL_INDEX'", (document_id,))
            db.execute("UPDATE source_items SET progressive_state='FULLY_INDEXED' WHERE document_id=? AND processing_level='FULL_INDEX'", (document_id,))


def _counts(rows) -> dict[str, int]:
    return {str(row["label"] or "unknown"): int(row["count"]) for row in rows}
