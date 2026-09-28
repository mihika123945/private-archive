from __future__ import annotations

import time
import uuid
import json
from dataclasses import replace
from pathlib import Path

from app.chunking import ChunkingService
from app.connectors.base import SourceConnector
from app.connectors.models import SourceItem
from app.database import MetadataRepository
from app.database.repository import ID_NAMESPACE
from app.deduplication import full_hash
from app.embeddings.service import EmbeddingService
from app.ingestion.capabilities import support_status
from app.ingestion.connectors import ConnectorSyncService
from app.ingestion.file_availability import AVAILABLE_LOCAL, HydrationError, HydrationTimeout, InsufficientDiskForHydration, default_file_availability_provider
from app.ingestion.policy import IngestionPolicy, PolicyEngine, ProcessingBudget, ProcessingLevel, PrivacyLevel
from app.parsers.registry import ParserRegistry
from app.parsers.service import ParseWorker

IMAGE_EXTENSIONS = {".jpg",".jpeg",".png",".tiff",".tif",".bmp"}

class PromotionService:
    def __init__(self, repository: MetadataRepository, cache_root: Path | None = None, policy: IngestionPolicy | None = None, budget: ProcessingBudget | None = None, availability_provider=None) -> None:
        self.repository = repository
        self.sync = ConnectorSyncService(repository, cache_root, policy, budget)
        self.policy_engine = PolicyEngine(policy)
        self.budget = budget or ProcessingBudget()
        self.availability_provider = availability_provider or default_file_availability_provider()

    def promote_source_item(self, connector: SourceConnector, source_item_id: str, target_level: str = "FULL_INDEX", parser_registry: ParserRegistry | None = None, embedding_provider=None, image_ocr_enabled: bool = False) -> dict[str, object]:
        total_started = time.perf_counter()
        timings: dict[str, float] = {}
        parser_registry = parser_registry or ParserRegistry(image_ocr=image_ocr_enabled)
        row = self.repository.source_item(source_item_id)
        if row is None:
            raise KeyError(source_item_id)
        if self.budget.max_items_promoted < 1:
            return {"promoted": False, "reason": "max items promoted limit reached"}
        if row["privacy_level"] == PrivacyLevel.DO_NOT_PROCESS.value:
            return {"promoted": False, "downloaded": False, "reason": "source item privacy is DO_NOT_PROCESS"}
        existing_cache = Path(row["cache_path"]) if row["cache_path"] else None
        if target_level == "FULL_INDEX" and existing_cache and self._source_has_current_index(row, parser_registry, existing_cache, row["content_hash"], embedding_provider):
            return self._already_searchable_result(row["document_id"], row["source_id"], source_item_id, timings, total_started)
        item = _source_item_from_row(row) if existing_cache and existing_cache.exists() else connector.get_item_metadata(row["external_id"])
        if "storage_mode" in row.keys() and row["storage_mode"]:
            item = replace(item, metadata={**item.metadata, "storage_mode": row["storage_mode"]})
        is_image = (item.extension or "").lower() in IMAGE_EXTENSIONS
        if is_image and not image_ocr_enabled:
            return {"promoted": False, "downloaded": False, "ocr_attempted": False, "reason": "standalone image OCR is disabled; enable OCR explicitly", "processing_level": row["processing_level"], "progressive_state": row["progressive_state"], "timings": timings, "total_seconds": time.perf_counter() - total_started}
        level = ProcessingLevel(target_level)
        decision = self.policy_engine.evaluate(item, level)
        if not decision.requires_content_download:
            self.repository.persist_connector_source(item, None, None, support_status(item.extension), None, decision)
            return {"promoted": True, "downloaded": False, "processing_level": decision.processing_level.value, "timings": timings, "total_seconds": time.perf_counter() - total_started}
        tick = time.perf_counter()
        if existing_cache and existing_cache.exists() and row["content_hash"]:
            cache_path = existing_cache
        else:
            cache_path = self.sync.cache.materialize(connector, item)
        timings["download_seconds"] = time.perf_counter() - tick
        tick = time.perf_counter()
        result = full_hash(cache_path)
        timings["hash_seconds"] = time.perf_counter() - tick
        tick = time.perf_counter()
        self.sync._hash_same_size_candidates(result.bytes_read)
        timings["same_size_hash_seconds"] = time.perf_counter() - tick
        existing_before = False
        with self.repository.connect() as db:
            existing_before = db.execute("SELECT 1 FROM document_sources WHERE canonical_hash=? AND (source_item_id IS NULL OR source_item_id<>?) LIMIT 1",(result.digest,source_item_id)).fetchone() is not None
        tick = time.perf_counter()
        document_id, source_id, change = self.repository.persist_connector_source(item, cache_path, result.digest, support_status(item.extension), None, decision)
        timings["canonicalization_seconds"] = time.perf_counter() - tick
        self.repository.update_cache_state(source_item_id=source_item_id, source_id=source_id, cache_state="PROCESSING", cache_path=str(cache_path), cache_bytes=result.bytes_read)
        parsed = chunks = embedded = 0
        duplicate_processing_avoided = False
        if document_id and existing_before and self._has_current_index(document_id, parser_registry, cache_path, result.digest, embedding_provider):
            duplicate_processing_avoided = True
            with self.repository.connect() as db:
                db.execute("UPDATE document_sources SET progressive_state='FULLY_INDEXED' WHERE source_id=?",(source_id,))
                db.execute("UPDATE source_items SET progressive_state='FULLY_INDEXED' WHERE source_item_id=?",(source_item_id,))
                db.execute("UPDATE documents SET progressive_state='FULLY_INDEXED' WHERE document_id=?",(document_id,))
        if document_id and (parser_registry or is_image):
            if duplicate_processing_avoided:
                timings["parse_seconds"] = 0.0
                timings["chunk_seconds"] = 0.0
                timings["embedding_seconds"] = 0.0
                self._release_if_safe(row, source_item_id, source_id, cache_path, document_id, duplicate_processing_avoided=True)
            else:
                self._reset_stale_parse_job(document_id, source_id, parser_registry, cache_path, result.digest)
                tick = time.perf_counter()
                parsed_result = ParseWorker(self.repository, parser_registry).run(100000,{document_id})
                timings["parse_seconds"] = time.perf_counter() - tick
                parsed = int(parsed_result["parsed"])
                if target_level == "FULL_INDEX":
                    tick = time.perf_counter()
                    chunks = ChunkingService(self.repository).run({document_id})
                    timings["chunk_seconds"] = time.perf_counter() - tick
                    if embedding_provider:
                        tick = time.perf_counter()
                        embedded = EmbeddingService(self.repository, embedding_provider).run({document_id})[0]
                        timings["embedding_seconds"] = time.perf_counter() - tick
                self._release_if_safe(row, source_item_id, source_id, cache_path, document_id, duplicate_processing_avoided=False)
        cache_state = self._cache_state(source_item_id, source_id)
        return {"promoted": True, "downloaded": True, "download_bytes": result.bytes_read, "document_id": document_id, "source_id": source_id, "change": change, "canonical_status": "EXISTING_CANONICAL_REUSED" if existing_before else "NEW_CANONICAL", "existing_canonical_reused": existing_before, "duplicate_processing_avoided": duplicate_processing_avoided, "cache_state": cache_state, "parsed": parsed, "chunks": chunks, "embedded": embedded, "timings": timings, "total_seconds": time.perf_counter() - total_started}

    def promote_local_source(self, source_id: str, target_level: str = "FULL_INDEX", parser_registry: ParserRegistry | None = None, embedding_provider=None, image_ocr_enabled: bool = False) -> dict[str, object]:
        total_started = time.perf_counter()
        timings: dict[str, float] = {}
        parser_registry = parser_registry or ParserRegistry(image_ocr=image_ocr_enabled)
        with self.repository.connect() as db:
            row = db.execute("SELECT * FROM document_sources WHERE source_id=?", (source_id,)).fetchone()
        if row is None:
            raise KeyError(source_id)
        if row["privacy_level"] == PrivacyLevel.DO_NOT_PROCESS.value:
            return {"promoted": False, "downloaded": False, "reason": "source privacy is DO_NOT_PROCESS", "timings": timings, "total_seconds": time.perf_counter() - total_started}
        if row["support_status"] != "SUPPORTED":
            return {"promoted": False, "downloaded": False, "reason": f"source support status is {row['support_status']}", "timings": timings, "total_seconds": time.perf_counter() - total_started}
        path = Path(row["absolute_path"])
        availability = self.availability_provider.get_availability(path)
        if availability.status in {"ONLINE_ONLY", "HYDRATING", "WAITING_FOR_DOWNLOAD"}:
            with self.repository.connect() as db:
                db.execute("UPDATE document_sources SET availability_status='HYDRATING',policy_reason=?,last_seen=CURRENT_TIMESTAMP WHERE source_id=?", ("Downloading from iCloud...", source_id))
            tick = time.perf_counter()
            try:
                availability = self.availability_provider.ensure_available(path, row["size_bytes"], timeout_seconds=60.0)
            except HydrationTimeout as error:
                with self.repository.connect() as db:
                    db.execute("UPDATE document_sources SET availability_status='WAITING_FOR_DOWNLOAD',policy_reason=?,last_seen=CURRENT_TIMESTAMP WHERE source_id=?", (str(error), source_id))
                return {"promoted": False, "downloaded": False, "reason": str(error), "source_id": source_id, "document_id": row["document_id"], "timings": {**timings, "hydration_seconds": time.perf_counter() - tick}, "total_seconds": time.perf_counter() - total_started}
            except InsufficientDiskForHydration as error:
                with self.repository.connect() as db:
                    db.execute("UPDATE document_sources SET availability_status='WAITING_FOR_DOWNLOAD',policy_reason=?,last_seen=CURRENT_TIMESTAMP WHERE source_id=?", (str(error), source_id))
                return {"promoted": False, "downloaded": False, "reason": str(error), "source_id": source_id, "document_id": row["document_id"], "timings": {**timings, "hydration_seconds": time.perf_counter() - tick}, "total_seconds": time.perf_counter() - total_started}
            except HydrationError as error:
                with self.repository.connect() as db:
                    db.execute("UPDATE document_sources SET availability_status='WAITING_FOR_DOWNLOAD',policy_reason=?,last_seen=CURRENT_TIMESTAMP WHERE source_id=?", (str(error), source_id))
                return {"promoted": False, "downloaded": False, "reason": str(error), "source_id": source_id, "document_id": row["document_id"], "timings": {**timings, "hydration_seconds": time.perf_counter() - tick}, "total_seconds": time.perf_counter() - total_started}
            timings["hydration_seconds"] = time.perf_counter() - tick
        if availability.status != AVAILABLE_LOCAL or not path.exists():
            with self.repository.connect() as db:
                db.execute("UPDATE document_sources SET availability_status='MISSING',change_status='MISSING',last_seen=CURRENT_TIMESTAMP WHERE source_id=?", (source_id,))
                db.execute("UPDATE documents SET availability_status='MISSING',updated_at=CURRENT_TIMESTAMP WHERE document_id=? AND NOT EXISTS(SELECT 1 FROM document_sources WHERE document_id=? AND availability_status='AVAILABLE')", (row["document_id"], row["document_id"]))
            return {"promoted": False, "downloaded": False, "reason": "local file is missing", "source_id": source_id, "document_id": row["document_id"], "timings": timings, "total_seconds": time.perf_counter() - total_started}
        with self.repository.connect() as db:
            db.execute("UPDATE document_sources SET availability_status='AVAILABLE',policy_reason=NULL,last_seen=CURRENT_TIMESTAMP WHERE source_id=?", (source_id,))
        is_image = path.suffix.lower() in IMAGE_EXTENSIONS
        if is_image and not image_ocr_enabled:
            return {"promoted": False, "downloaded": False, "ocr_attempted": False, "reason": "standalone image OCR is disabled; enable OCR explicitly", "processing_level": row["processing_level"], "progressive_state": row["progressive_state"], "timings": timings, "total_seconds": time.perf_counter() - total_started}
        tick = time.perf_counter()
        result = full_hash(path)
        timings["hash_seconds"] = time.perf_counter() - tick
        document_id = str(uuid.uuid5(ID_NAMESPACE, result.digest))
        if target_level == "FULL_INDEX" and self._source_has_current_index(row, parser_registry, path, result.digest, embedding_provider):
            return self._already_searchable_result(row["document_id"], source_id, None, timings, total_started, download_bytes=result.bytes_read)
        existing_before = False
        with self.repository.connect() as db:
            existing_before = db.execute("SELECT 1 FROM document_sources WHERE canonical_hash=? AND source_id<>? LIMIT 1", (result.digest, source_id)).fetchone() is not None
            db.execute("INSERT OR IGNORE INTO documents(document_id,canonical_hash,size_bytes,document_status,partial_fingerprint,processing_level,privacy_level,progressive_state) VALUES(?,?,?,'DISCOVERED',?,?,?,?)", (document_id, result.digest, result.bytes_read, result.digest, target_level, row["privacy_level"], "DISCOVERED"))
            db.execute("""UPDATE document_sources SET document_id=?,canonical_hash=?,partial_fingerprint=?,size_bytes=?,processing_level=?,progressive_state='DISCOVERED',availability_status='AVAILABLE',support_status='SUPPORTED',last_seen=CURRENT_TIMESTAMP WHERE source_id=?""", (document_id, result.digest, result.digest, result.bytes_read, target_level, source_id))
            db.execute("UPDATE documents SET availability_status='AVAILABLE',processing_level=?,privacy_level=?,progressive_state='DISCOVERED',updated_at=CURRENT_TIMESTAMP WHERE document_id=?", (target_level, row["privacy_level"], document_id))
            db.execute("INSERT OR IGNORE INTO processing_jobs(document_id,source_id,job_type) VALUES(?,?,'PARSE')", (document_id, source_id))
            if row["document_id"] and row["document_id"] != document_id:
                db.execute("UPDATE processing_jobs SET status='CANCELLED',updated_at=CURRENT_TIMESTAMP WHERE document_id=? AND status='PENDING'", (row["document_id"],))
        parsed = chunks = embedded = 0
        duplicate_processing_avoided = False
        if existing_before and self._has_current_index(document_id, parser_registry, path, result.digest, embedding_provider):
            duplicate_processing_avoided = True
            with self.repository.connect() as db:
                db.execute("UPDATE document_sources SET progressive_state='FULLY_INDEXED' WHERE source_id=?", (source_id,))
                db.execute("UPDATE documents SET progressive_state='FULLY_INDEXED',updated_at=CURRENT_TIMESTAMP WHERE document_id=?", (document_id,))
        else:
            self._reset_stale_parse_job(document_id, source_id, parser_registry, path, result.digest)
            tick = time.perf_counter()
            parsed_result = ParseWorker(self.repository, parser_registry).run(100000, {document_id})
            timings["parse_seconds"] = time.perf_counter() - tick
            parsed = int(parsed_result["parsed"])
            if target_level == "FULL_INDEX":
                tick = time.perf_counter()
                chunks = ChunkingService(self.repository).run({document_id})
                timings["chunk_seconds"] = time.perf_counter() - tick
                if embedding_provider:
                    tick = time.perf_counter()
                    embedded = EmbeddingService(self.repository, embedding_provider).run({document_id})[0]
                    timings["embedding_seconds"] = time.perf_counter() - tick
        return {"promoted": True, "downloaded": False, "download_bytes": result.bytes_read, "document_id": document_id, "source_id": source_id, "change": row["change_status"], "canonical_status": "EXISTING_CANONICAL_REUSED" if existing_before else "NEW_CANONICAL", "existing_canonical_reused": existing_before, "duplicate_processing_avoided": duplicate_processing_avoided, "parsed": parsed, "chunks": chunks, "embedded": embedded, "timings": timings, "total_seconds": time.perf_counter() - total_started}

    def _reset_stale_parse_job(self, document_id: str, source_id: str | None, parser_registry: ParserRegistry, cache_path: Path, content_hash: str) -> None:
        parser = parser_registry.get(cache_path)
        with self.repository.connect() as db:
            has_parsed=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='parsed_documents'").fetchone() is not None
            has_sections=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='document_sections'").fetchone() is not None
            parsed = db.execute("""SELECT 1 FROM parsed_documents
                WHERE document_id=? AND parser_name=? AND parser_version=? AND content_hash=? AND status='PARSED'""",(document_id,parser.name,parser.version,content_hash)).fetchone() if has_parsed else None
            sections = db.execute("SELECT COUNT(*) FROM document_sections WHERE document_id=?",(document_id,)).fetchone()[0] if has_sections else 0
            if parsed and sections:
                return
            db.execute("""INSERT INTO processing_jobs(document_id,source_id,job_type,status)
                VALUES(?,?,'PARSE','PENDING')
                ON CONFLICT(document_id,job_type) DO UPDATE SET source_id=excluded.source_id,status='PENDING',last_error=NULL,updated_at=CURRENT_TIMESTAMP""",(document_id,source_id))

    def _source_has_current_index(self, row, parser_registry: ParserRegistry, path: Path, content_hash: str | None, embedding_provider=None) -> bool:
        if row["progressive_state"] != "FULLY_INDEXED" or not row["document_id"] or not content_hash:
            return False
        return self._has_current_index(row["document_id"], parser_registry, path, content_hash, embedding_provider)

    def _has_current_index(self, document_id: str, parser_registry: ParserRegistry, path: Path, content_hash: str | None, embedding_provider=None) -> bool:
        parser = parser_registry.get(path)
        with self.repository.connect() as db:
            required=("parsed_documents","chunks")
            if any(db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is None for name in required):
                return False
            parsed = db.execute("""SELECT 1 FROM parsed_documents
                WHERE document_id=? AND parser_name=? AND parser_version=? AND content_hash=? AND status='PARSED'""",(document_id,parser.name,parser.version,content_hash)).fetchone() is not None
            chunk_fingerprints = (
                ChunkingService.current_fingerprint(),
                ChunkingService.current_fingerprint(metadata_only=True),
                ChunkingService.version,
                f"{ChunkingService.version}:metadata",
            )
            chunks, current_chunks = db.execute(f"""SELECT COUNT(*),
                SUM(CASE WHEN chunker_version IN ({','.join('?' for _ in chunk_fingerprints)}) THEN 1 ELSE 0 END)
                FROM chunks WHERE document_id=?""",(*chunk_fingerprints, document_id)).fetchone()
            current_chunks = current_chunks or 0
            if not parsed or chunks < 1 or current_chunks != chunks:
                return False
            if embedding_provider is None:
                return True
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='embeddings'").fetchone() is None:
                return False
            embeddings = db.execute("""SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id)
                WHERE c.document_id=? AND e.model_name=? AND e.model_version=? AND e.text_hash=c.text_hash""",(document_id,embedding_provider.name,embedding_provider.version)).fetchone()[0]
            return embeddings >= chunks

    def _already_searchable_result(self, document_id: str | None, source_id: str | None, source_item_id: str | None, timings: dict[str, float], total_started: float, download_bytes: int = 0) -> dict[str, object]:
        return {
            "promoted": False,
            "downloaded": False,
            "download_bytes": download_bytes,
            "document_id": document_id,
            "source_id": source_id,
            "source_item_id": source_item_id,
            "change": "UNCHANGED",
            "canonical_status": "CURRENT_CANONICAL_REUSED",
            "cache_state": self._cache_state(source_item_id, source_id),
            "existing_canonical_reused": True,
            "duplicate_processing_avoided": True,
            "already_searchable": True,
            "skipped": True,
            "reason": "Already searchable",
            "parsed": 0,
            "chunks": 0,
            "embedded": 0,
            "timings": timings,
            "total_seconds": time.perf_counter() - total_started,
        }

    def _release_if_safe(self, original_row, source_item_id: str | None, source_id: str | None, cache_path: Path, document_id: str | None, duplicate_processing_avoided: bool) -> None:
        if not document_id:
            return
        storage_mode = original_row["storage_mode"] if "storage_mode" in original_row.keys() and original_row["storage_mode"] else "PROCESS_AND_RELEASE"
        if storage_mode == "KEEP_LOCAL_COPY":
            self.repository.update_cache_state(source_item_id=source_item_id, source_id=source_id, cache_state="RETAINED", cache_path=str(cache_path), cache_bytes=cache_path.stat().st_size if cache_path.exists() else 0)
            return
        if storage_mode != "PROCESS_AND_RELEASE":
            return
        state = self._source_progressive_state(source_item_id, source_id)
        if state != "FULLY_INDEXED":
            retain_state = "RETAINED" if state in {"LOW_CONFIDENCE","NEEDS_REVIEW","PASSWORD_REQUIRED","FAILED"} else "MATERIALIZED"
            self.repository.update_cache_state(source_item_id=source_item_id, source_id=source_id, cache_state=retain_state, cache_path=str(cache_path), cache_bytes=cache_path.stat().st_size if cache_path.exists() else 0)
            return
        if not duplicate_processing_avoided and not self._durable_full_index(document_id):
            self.repository.update_cache_state(source_item_id=source_item_id, source_id=source_id, cache_state="RETAINED", cache_path=str(cache_path), cache_bytes=cache_path.stat().st_size if cache_path.exists() else 0)
            return
        released = self.sync.cache.release(cache_path)
        self.repository.update_cache_state(source_item_id=source_item_id, source_id=source_id, cache_state="RELEASED" if released else "RELEASABLE", cache_path=str(cache_path), cache_bytes=0 if released else (cache_path.stat().st_size if cache_path.exists() else 0))

    def _durable_full_index(self, document_id: str) -> bool:
        with self.repository.connect() as db:
            chunks = db.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?", (document_id,)).fetchone()[0]
            embeddings = db.execute("""SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id)
                WHERE c.document_id=? AND e.text_hash=c.text_hash""", (document_id,)).fetchone()[0]
            parsed = db.execute("SELECT status FROM parsed_documents WHERE document_id=?", (document_id,)).fetchone()
            state = db.execute("SELECT progressive_state FROM documents WHERE document_id=?", (document_id,)).fetchone()
            return bool(parsed and parsed["status"] == "PARSED" and chunks > 0 and embeddings >= chunks and state and state["progressive_state"] == "FULLY_INDEXED")

    def _source_progressive_state(self, source_item_id: str | None, source_id: str | None) -> str:
        with self.repository.connect() as db:
            if source_item_id:
                row = db.execute("SELECT progressive_state FROM source_items WHERE source_item_id=?", (source_item_id,)).fetchone()
                if row:
                    return row["progressive_state"]
            if source_id:
                row = db.execute("SELECT progressive_state FROM document_sources WHERE source_id=?", (source_id,)).fetchone()
                if row:
                    return row["progressive_state"]
        return "UNKNOWN"

    def _cache_state(self, source_item_id: str | None, source_id: str | None) -> str:
        with self.repository.connect() as db:
            if source_item_id:
                row = db.execute("SELECT cache_state FROM source_items WHERE source_item_id=?", (source_item_id,)).fetchone()
                if row:
                    return row["cache_state"]
            if source_id:
                row = db.execute("SELECT cache_state FROM document_sources WHERE source_id=?", (source_id,)).fetchone()
                if row:
                    return row["cache_state"]
        return "NOT_MATERIALIZED"


def _source_item_from_row(row) -> SourceItem:
    try:
        metadata = json.loads(row["metadata_json"] or "{}")
    except json.JSONDecodeError:
        metadata = {}
    return SourceItem(
        source_item_id=row["source_item_id"],
        connector_id=row["connector_id"],
        connector_type=row["connector_type"],
        external_id=row["external_id"],
        display_name=row["display_name"],
        parent_external_id=row["parent_external_id"],
        original_filename=row["original_filename"],
        mime_type=row["mime_type"],
        extension=row["extension"],
        size_bytes=row["size_bytes"],
        content_hash=row["content_hash"],
        etag=row["etag"],
        source_location=row["source_location"],
        relative_path=row["relative_path"],
        web_url=row["web_url"],
        is_folder=bool(row["is_folder"]),
        is_deleted=bool(row["is_deleted"]),
        metadata=metadata,
    )
