from __future__ import annotations

import argparse

from app.chunking import ChunkingService
from app.config import Settings
from app.database import MetadataRepository
from app.embeddings import EmbeddingService, HashEmbeddingProvider, SentenceTransformerProvider
from app.connectors.gmail_policy import classify_metadata
from app.parsers.registry import ParserRegistry
from app.parsers.service import ParseWorker


def provider(name: str):
    if name == "hash":
        return HashEmbeddingProvider()
    try:
        return SentenceTransformerProvider()
    except Exception:
        return HashEmbeddingProvider()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--title-like", default="", help="Optional Gmail display-name substring.")
    parser.add_argument("--provider", choices=["sentence-transformer", "hash"], default="sentence-transformer")
    args = parser.parse_args()

    settings = Settings.from_environment()
    settings.ensure_directories()
    repo = MetadataRepository(settings.database_path)
    repo.initialize()
    params = []
    title_filter = ""
    if args.title_like:
        title_filter = " AND si.display_name LIKE ?"
        params.append(f"%{args.title_like}%")
    with repo.connect() as db:
        rows = db.execute(f"""SELECT DISTINCT ds.document_id,ds.source_id,si.display_name
            FROM source_items si JOIN document_sources ds ON ds.source_item_id=si.source_item_id
            LEFT JOIN parsed_documents pd ON pd.document_id=ds.document_id
            WHERE si.connector_type='gmail' AND si.extension IN ('.html','.htm')
              AND ds.processing_level='FULL_INDEX'
              {title_filter}
              AND (pd.parser_name IS NULL OR pd.parser_name<>'gmail_email_body' OR pd.parser_version<>'2.2')
            ORDER BY si.display_name""", params).fetchall()
        for row in rows:
            _reclassify_gmail_metadata(db, row["document_id"])
            db.execute("""INSERT INTO processing_jobs(document_id,source_id,job_type,status)
                VALUES(?,?,'PARSE','PENDING')
                ON CONFLICT(document_id,job_type) DO UPDATE SET source_id=excluded.source_id,status='PENDING',last_error=NULL,updated_at=CURRENT_TIMESTAMP""", (row["document_id"], row["source_id"]))
            db.execute("UPDATE documents SET progressive_state='DISCOVERED' WHERE document_id=?", (row["document_id"],))
            db.execute("UPDATE document_sources SET progressive_state='DISCOVERED' WHERE document_id=?", (row["document_id"],))
            db.execute("UPDATE source_items SET progressive_state='DISCOVERED' WHERE document_id=?", (row["document_id"],))
    document_ids = {row["document_id"] for row in rows}
    if not document_ids:
        print({"matched": 0, "parsed": 0, "chunks": 0, "embedded": 0})
        return
    parsed = ParseWorker(repo, ParserRegistry()).run(100000, document_ids)
    chunks = ChunkingService(repo).run(document_ids)
    embedded = 0
    if chunks:
        embedded = EmbeddingService(repo, provider(args.provider)).run(document_ids)[0]
    print({"matched": len(document_ids), "parsed": parsed["parsed"], "failed": parsed["failed"], "chunks": chunks, "embedded": embedded, "titles": [row["display_name"] for row in rows]})


def _reclassify_gmail_metadata(db, document_id: str) -> None:
    source = db.execute("SELECT metadata_json FROM document_sources WHERE document_id=? LIMIT 1", (document_id,)).fetchone()
    if not source:
        return
    import json
    try:
        metadata = json.loads(source["metadata_json"] or "{}")
    except json.JSONDecodeError:
        return
    selected = sorted(set((metadata.get("matched_categories") or []) + ["FINANCIAL", "JOB_CAREER"]))
    categories, reasons = classify_metadata(
        str(metadata.get("subject") or ""),
        str(metadata.get("from") or ""),
        list(metadata.get("gmail_label_ids") or metadata.get("labels") or []),
        selected,
        [],
    )
    if not categories:
        return
    metadata["matched_categories"] = categories
    metadata["match_reasons"] = reasons
    payload = json.dumps(metadata, ensure_ascii=False)
    db.execute("UPDATE document_sources SET metadata_json=? WHERE document_id=?", (payload, document_id))
    db.execute("UPDATE source_items SET metadata_json=? WHERE document_id=?", (payload, document_id))


if __name__ == "__main__":
    main()
