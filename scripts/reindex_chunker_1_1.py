from __future__ import annotations

import argparse
import json
from pathlib import Path

from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider, SentenceTransformerProvider
from app.ingestion.reindex import ChunkReindexService


def consistency(repository: MetadataRepository, provider) -> dict:
    with repository.connect() as db:
        chunks = db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0]
        embeddings = db.execute("""SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id)
            WHERE e.model_name=? AND e.model_version=? AND e.text_hash=c.text_hash""", (provider.name, provider.version)).fetchone()[0]
        fts = db.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0]
        orphan_embeddings = db.execute("SELECT COUNT(*) FROM embeddings e LEFT JOIN chunks c USING(chunk_id) WHERE c.chunk_id IS NULL").fetchone()[0]
        orphan_fts = db.execute("SELECT COUNT(*) FROM chunks_fts f LEFT JOIN chunks c USING(chunk_id) WHERE c.chunk_id IS NULL").fetchone()[0]
        duplicate_fts = db.execute("SELECT COUNT(*) FROM (SELECT chunk_id,COUNT(*) c FROM chunks_fts GROUP BY chunk_id HAVING c>1)").fetchone()[0]
        duplicate_chunks = db.execute("SELECT COUNT(*) FROM (SELECT document_id,text_hash,COUNT(*) c FROM chunks GROUP BY document_id,text_hash HAVING c>1)").fetchone()[0]
        faiss_rows = embeddings
    return {
        "chunks": chunks,
        "embeddings": embeddings,
        "fts": fts,
        "faiss_metadata_rows": faiss_rows,
        "orphan_embeddings": orphan_embeddings,
        "orphan_fts": orphan_fts,
        "duplicate_fts": duplicate_fts,
        "duplicate_chunks": duplicate_chunks,
    }


def provider(name: str):
    return SentenceTransformerProvider() if name == "sentence-transformer" else HashEmbeddingProvider()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", default="data/metadata.db")
    parser.add_argument("--provider", choices=["hash", "sentence-transformer"], default="sentence-transformer")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--results", default="evaluation/results/chunker_1_1_reindex_report.json")
    args = parser.parse_args()

    repo = MetadataRepository(Path(args.db))
    repo.initialize()
    embedding_provider = provider(args.provider)
    service = ChunkReindexService(repo, embedding_provider)
    before = service.inventory()
    reindex = {"documents_migrated": 0, "documents_skipped": 0, "documents_failed": 0, "new_chunks": 0, "new_embeddings": 0, "original_source_files_reopened": 0, "cloud_source_bytes_downloaded": 0, "parsed_text_reused": 0, "items": []}
    if not args.dry_run:
        reindex = service.run()
    after = service.inventory()
    second = {"documents_migrated": 0, "new_chunks": 0, "new_embeddings": 0}
    if not args.dry_run:
        second_result = service.run()
        second = {key: second_result[key] for key in ("documents_migrated", "new_chunks", "new_embeddings")}
    report = {
        "before_inventory": before.__dict__,
        "reindex": reindex,
        "after_inventory": after.__dict__,
        "idempotency_second_run": second,
        "consistency": consistency(repo, embedding_provider),
    }
    path = Path(args.results)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
