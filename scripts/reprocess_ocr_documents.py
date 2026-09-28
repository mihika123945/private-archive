from __future__ import annotations

import argparse
import sqlite3
import time
from pathlib import Path

from app.chunking import ChunkingService
from app.database import MetadataRepository
from app.embeddings import EmbeddingService, SentenceTransformerProvider
from app.parsers.ocr import OCRPipeline, TesseractOCR
from app.parsers.registry import ParserRegistry
from app.parsers.service import ParseWorker


def ocr_document_ids(db: sqlite3.Connection) -> set[str]:
    rows = db.execute(
        """
        SELECT DISTINCT document_id FROM document_sections
        WHERE extraction_method LIKE 'OCR%'
        UNION
        SELECT document_id FROM parsed_documents
        WHERE warnings_json LIKE '%OCR%' OR warnings_json LIKE '%Tesseract%'
        """
    ).fetchall()
    return {r[0] for r in rows}


def reset_jobs(repo: MetadataRepository, document_ids: set[str]) -> None:
    if not document_ids:
        return
    with repo.connect() as db:
        placeholders = ",".join("?" for _ in document_ids)
        db.execute(f"DELETE FROM embeddings WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id IN ({placeholders}))", tuple(document_ids))
        db.execute(f"DELETE FROM chunks_fts WHERE chunk_id IN (SELECT chunk_id FROM chunks WHERE document_id IN ({placeholders}))", tuple(document_ids))
        db.execute(f"DELETE FROM chunks WHERE document_id IN ({placeholders})", tuple(document_ids))
        db.execute(f"DELETE FROM document_sections WHERE document_id IN ({placeholders})", tuple(document_ids))
        db.execute(f"DELETE FROM parsed_documents WHERE document_id IN ({placeholders})", tuple(document_ids))
        db.execute(
            f"""
            UPDATE processing_jobs
            SET status='PENDING', last_error=NULL, updated_at=CURRENT_TIMESTAMP
            WHERE job_type='PARSE' AND document_id IN ({placeholders})
            """,
            tuple(document_ids),
        )


def report(repo: MetadataRepository, document_ids: set[str]) -> dict[str, int]:
    if not document_ids:
        return {}
    placeholders = ",".join("?" for _ in document_ids)
    with repo.connect() as db:
        states = {
            row["ocr_state"] or "UNCLASSIFIED": row["n"]
            for row in db.execute(
                f"SELECT ocr_state, count(*) n FROM document_sections WHERE document_id IN ({placeholders}) AND extraction_method LIKE 'OCR%' GROUP BY ocr_state",
                tuple(document_ids),
            )
        }
        metadata_chunks = db.execute(
            f"SELECT count(*) FROM chunks WHERE document_id IN ({placeholders}) AND chunker_version LIKE '%:metadata'",
            tuple(document_ids),
        ).fetchone()[0]
        trusted_ocr_chunks = db.execute(
            f"""
            SELECT count(*) FROM chunks c JOIN document_sections s USING(section_id)
            WHERE c.document_id IN ({placeholders})
              AND s.extraction_method LIKE 'OCR%'
              AND COALESCE(s.user_verified_transcription,'')=''
              AND s.ocr_state IN ('HIGH_CONFIDENCE','MEDIUM_CONFIDENCE')
            """,
            tuple(document_ids),
        ).fetchone()[0]
        embeddings = db.execute("SELECT count(*) FROM embeddings").fetchone()[0]
    return {**states, "METADATA_ONLY_CHUNKS": metadata_chunks, "TRUSTED_OCR_CHUNKS": trusted_ocr_chunks, "TOTAL_EMBEDDINGS": embeddings}


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=Path("data/metadata.db"))
    parser.add_argument("--image-ocr", action="store_true")
    parser.add_argument("--use-paddle", action="store_true", help="Enable PaddleOCR fallback during reprocessing.")
    args = parser.parse_args()

    repo = MetadataRepository(args.db)
    repo.initialize()
    with repo.connect() as db:
        document_ids = ocr_document_ids(db)
    print(f"OCR documents selected: {len(document_ids)}")
    if not document_ids:
        return

    reset_jobs(repo, document_ids)
    ocr = OCRPipeline.with_optional_fallbacks(use_paddle=args.use_paddle, use_trocr=False) if args.use_paddle else OCRPipeline([TesseractOCR()])
    started = time.perf_counter()
    parse = ParseWorker(repo, ParserRegistry(image_ocr=args.image_ocr, ocr=ocr)).run(100000)
    chunk_count = ChunkingService(repo).run(document_ids)
    provider = SentenceTransformerProvider()
    embedded = EmbeddingService(repo, provider).run()
    summary = report(repo, document_ids)
    print("parse", parse)
    print("chunks", chunk_count)
    print("embeddings", embedded)
    print("ocr_summary", summary)
    print(f"seconds {time.perf_counter()-started:.2f}")


if __name__ == "__main__":
    main()
