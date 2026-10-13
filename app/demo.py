from __future__ import annotations

import hashlib
import json
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

from app.database import KnowledgeRepository, MetadataRepository
from app.embeddings import HashEmbeddingProvider


DEMO_ENV_VAR = "PRIVATE_ARCHIVE_DEMO_MODE"
DEMO_RUNTIME_ENV_VAR = "PRIVATE_ARCHIVE_DEMO_RUNTIME"
DEMO_SEED_VERSION = "portfolio-demo-v1"


@dataclass(frozen=True)
class DemoQuery:
    question: str
    expected_source: str


EXAMPLE_QUERIES = [
    DemoQuery("What was the total on the March invoice?", "Gmail"),
    DemoQuery("Which recruiter asked for interview availability?", "Gmail"),
    DemoQuery("What date is the Denver trip?", "Outlook"),
    DemoQuery("What did the research report say about retrieval accuracy?", "Google Drive"),
    DemoQuery("Where else does this document appear?", "Local + Google Drive"),
    DemoQuery("What is the policy renewal date?", "Dropbox"),
    DemoQuery("Which source contains the project deadline?", "Local + Google Drive"),
]


def is_demo_mode() -> bool:
    return os.getenv(DEMO_ENV_VAR, "").strip().lower() in {"1", "true", "yes", "on"}


def project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def demo_runtime_root() -> Path:
    override = os.getenv(DEMO_RUNTIME_ENV_VAR, "").strip()
    return Path(override).expanduser() if override else project_root() / "demo_runtime"


def demo_status_cards() -> list[dict[str, str]]:
    return [
        {"Source": "Local Files", "Status": "Synthetic demo files", "Access": "No filesystem scan required"},
        {"Source": "iCloud Drive", "Status": "Synthetic iCloud-style item", "Access": "No iCloud account required"},
        {"Source": "Google Drive", "Status": "Synthetic selected files", "Access": "OAuth disabled in demo"},
        {"Source": "Gmail", "Status": "Synthetic email metadata/content", "Access": "OAuth disabled in demo"},
        {"Source": "Outlook", "Status": "Synthetic mail item", "Access": "OAuth disabled in demo"},
        {"Source": "Dropbox", "Status": "Synthetic selected file", "Access": "OAuth disabled in demo"},
    ]


def ensure_demo_seed(repository: MetadataRepository) -> None:
    if not is_demo_mode():
        return
    KnowledgeRepository(repository).initialize()
    runtime = demo_runtime_root()
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "data").mkdir(parents=True, exist_ok=True)
    _write_demo_files(runtime / "demo_files")
    with repository.connect() as db:
        seeded = db.execute("SELECT value FROM settings WHERE key='portfolio_demo_seed_version'").fetchone()
        if seeded and seeded["value"] == DEMO_SEED_VERSION:
            return
        _clear_previous_demo_seed(db)
        _seed_demo_rows(db, runtime)
        db.execute(
            "INSERT OR REPLACE INTO settings(key,value) VALUES('portfolio_demo_seed_version',?)",
            (DEMO_SEED_VERSION,),
        )


def reset_demo_runtime() -> None:
    root = demo_runtime_root().resolve()
    repo = project_root().resolve()
    if not os.getenv(DEMO_RUNTIME_ENV_VAR, "").strip() and not _is_relative_to(root, repo):
        raise ValueError("Demo runtime must stay inside the project directory unless explicitly overridden for tests.")
    if root.name != "demo_runtime":
        raise ValueError("Refusing to reset a path that is not named demo_runtime.")
    if root.exists():
        shutil.rmtree(root)


def demo_answer_mode_options() -> list[str]:
    return ["Local answer engine"]


def _write_demo_files(root: Path) -> None:
    root.mkdir(parents=True, exist_ok=True)
    files = {
        "Project_Deadline_Memo.md": "Project deadline is May 15, 2026. This document also appears in Google Drive.",
        "Retrieval_Research_Report.md": "Retrieval accuracy improved to Recall@3 1.0000 with MRR 0.9556.",
        "Scanned_Receipt_OCR.txt": "Synthetic OCR text: Cafe receipt total $18.42 on March 5, 2026.",
    }
    for name, text in files.items():
        path = root / name
        if not path.exists():
            path.write_text(text, encoding="utf-8")


def _clear_previous_demo_seed(db) -> None:
    doc_ids = [row["document_id"] for row in db.execute("SELECT document_id FROM documents WHERE document_id LIKE 'demo_%'").fetchall()]
    source_ids = [row["source_id"] for row in db.execute("SELECT source_id FROM document_sources WHERE source_id LIKE 'demo_%'").fetchall()]
    chunk_ids = [row["chunk_id"] for row in db.execute("SELECT chunk_id FROM chunks WHERE chunk_id LIKE 'demo_%'").fetchall()]
    source_item_ids = [row["source_item_id"] for row in db.execute("SELECT source_item_id FROM source_items WHERE source_item_id LIKE 'demo_%'").fetchall()]
    for chunk_id in chunk_ids:
        db.execute("DELETE FROM chunks_fts WHERE chunk_id=?", (chunk_id,))
    _delete_where_in(db, "embeddings", "chunk_id", chunk_ids)
    _delete_where_in(db, "chunks", "chunk_id", chunk_ids)
    _delete_where_in(db, "document_sections", "document_id", doc_ids)
    _delete_where_in(db, "parsed_documents", "document_id", doc_ids)
    _delete_where_in(db, "processing_jobs", "document_id", doc_ids)
    _delete_where_in(db, "document_sources", "source_id", source_ids)
    _delete_where_in(db, "source_items", "source_item_id", source_item_ids)
    _delete_where_in(db, "documents", "document_id", doc_ids)
    for source_item_id in source_item_ids:
        db.execute("DELETE FROM source_items_fts WHERE source_item_id=?", (source_item_id,))
    db.execute("DELETE FROM connector_accounts WHERE account_id LIKE 'demo_%'")
    db.execute("DELETE FROM connectors WHERE connector_id LIKE 'demo_%'")
    db.execute("DELETE FROM roots WHERE root_id LIKE 'demo_%'")


def _seed_demo_rows(db, runtime: Path) -> None:
    connectors = [
        ("demo_google_drive", "google_drive", "Google Drive Demo", "demo_drive_account", "demo-drive@example.invalid"),
        ("demo_gmail", "gmail", "Gmail Demo", "demo_gmail_account", "demo.sender@example.invalid"),
        ("demo_outlook", "outlook", "Outlook Demo", "demo_outlook_account", "demo.outlook@example.invalid"),
        ("demo_dropbox", "dropbox", "Dropbox Demo", "demo_dropbox_account", "demo.dropbox@example.invalid"),
    ]
    for connector_id, connector_type, display_name, account_id, email in connectors:
        _insert(db, "connectors", {"connector_id": connector_id, "connector_type": connector_type, "display_name": display_name, "status": "CONNECTED"})
        _insert(
            db,
            "connector_accounts",
            {
                "account_id": account_id,
                "connector_id": connector_id,
                "account_identifier": email,
                "auth_status": "CONNECTED",
                "credential_ref": "demo-no-keyring",
                "scope_json": json.dumps({"demo": True}),
                "status": "ACTIVE",
                "email_address": email,
                "display_name": display_name,
                "connected_at": "2026-03-01T12:00:00Z",
            },
        )
    roots = [
        ("demo_root_local", str(runtime / "demo_files"), "local"),
        ("demo_root_icloud", str(runtime / "demo_files" / "iCloud Drive"), "icloud"),
        ("demo_root_drive", "connector://demo_google_drive", "google_drive"),
        ("demo_root_gmail", "connector://demo_gmail", "gmail"),
        ("demo_root_outlook", "connector://demo_outlook", "outlook"),
        ("demo_root_dropbox", "connector://demo_dropbox", "dropbox"),
    ]
    for root_id, absolute_path, storage_hint in roots:
        _insert(db, "roots", {"root_id": root_id, "absolute_path": absolute_path, "storage_hint": storage_hint})

    docs = _demo_documents(runtime)
    provider = HashEmbeddingProvider()
    all_chunk_texts = [doc["text"] for doc in docs]
    vectors = provider.encode(all_chunk_texts)
    for doc, vector in zip(docs, vectors):
        _seed_document(db, doc, provider, vector)


def _demo_documents(runtime: Path) -> list[dict[str, Any]]:
    return [
        {
            "document_id": "demo_doc_march_invoice",
            "filename": "March_Invoice_Email.html",
            "extension": ".html",
            "connector_type": "gmail",
            "connector_id": "demo_gmail",
            "root_id": "demo_root_gmail",
            "source_location": "Gmail (demo)",
            "metadata": {"subject": "March invoice", "from": "billing@northwind.example", "date": "2026-03-07", "matched_categories": ["FINANCIAL"]},
            "absolute_path": "connector://demo_gmail/messages/march-invoice",
            "text": "March invoice INV-2026-03 from Northwind Labs. Total due: $1,250.00. The invoice was marked paid for the demo account.",
        },
        {
            "document_id": "demo_doc_recruiter_availability",
            "filename": "Interview_Availability_Email.html",
            "extension": ".html",
            "connector_type": "gmail",
            "connector_id": "demo_gmail",
            "root_id": "demo_root_gmail",
            "source_location": "Gmail (demo)",
            "metadata": {"subject": "Interview availability", "from": "alex.rivera@talent.example", "date": "2026-03-12", "matched_categories": ["JOB_CAREER"]},
            "absolute_path": "connector://demo_gmail/messages/interview-availability",
            "text": "Recruiter Alex Rivera asked for interview availability for the Applied AI Engineer role. The email requested two time windows for next week.",
        },
        {
            "document_id": "demo_doc_denver_trip",
            "filename": "Denver_Trip_Confirmation.eml",
            "extension": ".eml",
            "connector_type": "outlook",
            "connector_id": "demo_outlook",
            "root_id": "demo_root_outlook",
            "source_location": "Outlook (demo)",
            "metadata": {"subject": "Denver trip confirmation", "from": "travel@example.invalid", "date": "2026-03-15"},
            "absolute_path": "connector://demo_outlook/messages/denver-trip",
            "text": "Denver trip confirmation. The Denver trip date is April 18, 2026. Flight and hotel details are synthetic demo content.",
        },
        {
            "document_id": "demo_doc_retrieval_report",
            "filename": "Retrieval_Research_Report.md",
            "extension": ".md",
            "connector_type": "google_drive",
            "connector_id": "demo_google_drive",
            "root_id": "demo_root_drive",
            "source_location": "Google Drive (demo)",
            "metadata": {"title": "Retrieval research report"},
            "absolute_path": "connector://demo_google_drive/files/retrieval-report",
            "text": "The research report said retrieval accuracy improved to Recall@3 1.0000 and MRR 0.9556 after hybrid retrieval and reranking. The report uses synthetic benchmark notes.",
        },
        {
            "document_id": "demo_doc_policy_renewal",
            "filename": "Policy_Renewal_Notice.txt",
            "extension": ".txt",
            "connector_type": "dropbox",
            "connector_id": "demo_dropbox",
            "root_id": "demo_root_dropbox",
            "source_location": "Dropbox (demo)",
            "metadata": {"title": "Policy renewal notice"},
            "absolute_path": "connector://demo_dropbox/files/policy-renewal",
            "text": "Example Mutual policy renewal notice. The policy renewal date is June 30, 2026. Coverage details are synthetic.",
        },
        {
            "document_id": "demo_doc_project_deadline",
            "filename": "Project_Deadline_Memo.md",
            "extension": ".md",
            "connector_type": "local",
            "connector_id": None,
            "root_id": "demo_root_local",
            "source_location": "Local Files (demo)",
            "metadata": {"title": "Project deadline memo"},
            "absolute_path": str(runtime / "demo_files" / "Project_Deadline_Memo.md"),
            "duplicate_sources": [
                {
                    "source_id": "demo_source_project_deadline_drive",
                    "source_item_id": "demo_item_project_deadline_drive",
                    "connector_type": "google_drive",
                    "connector_id": "demo_google_drive",
                    "root_id": "demo_root_drive",
                    "source_location": "Google Drive (demo)",
                    "absolute_path": "connector://demo_google_drive/files/project-deadline",
                }
            ],
            "text": "The project deadline is May 15, 2026. This same project deadline memo appears in Local Files and Google Drive demo sources.",
        },
        {
            "document_id": "demo_doc_scanned_receipt",
            "filename": "Scanned_Receipt.png",
            "extension": ".png",
            "connector_type": "local",
            "connector_id": None,
            "root_id": "demo_root_icloud",
            "source_location": "iCloud Drive (demo)",
            "metadata": {"title": "Synthetic OCR receipt"},
            "absolute_path": str(runtime / "demo_files" / "iCloud Drive" / "Scanned_Receipt.png"),
            "ocr": True,
            "text": "Synthetic OCR extracted text from a scanned receipt. Cafe receipt total: $18.42. Receipt date: March 5, 2026. OCR state: HIGH_CONFIDENCE.",
        },
    ]


def _seed_document(db, doc: dict[str, Any], provider: HashEmbeddingProvider, vector: np.ndarray) -> None:
    text = doc["text"]
    doc_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    source_id = doc.get("source_id") or f"demo_source_{doc['document_id'].removeprefix('demo_doc_')}"
    source_item_id = doc.get("source_item_id") or f"demo_item_{doc['document_id'].removeprefix('demo_doc_')}"
    size = len(text.encode("utf-8"))
    _insert(
        db,
        "documents",
        {
            "document_id": doc["document_id"],
            "canonical_hash": doc_hash,
            "size_bytes": size,
            "document_status": "FULLY_INDEXED",
            "partial_fingerprint": doc_hash,
            "availability_status": "AVAILABLE",
            "processing_level": "FULL_INDEX",
            "privacy_level": "LOCAL_ONLY" if doc["connector_type"] == "local" else "CLOUD_ALLOWED",
            "progressive_state": "FULLY_INDEXED",
            "sensitivity": "demo",
        },
    )
    _seed_source(db, doc, source_id, source_item_id, doc_hash, size)
    for duplicate in doc.get("duplicate_sources", []):
        dup_doc = {**doc, **duplicate}
        _seed_source(db, dup_doc, duplicate["source_id"], duplicate["source_item_id"], doc_hash, size)
    _insert(
        db,
        "parsed_documents",
        {
            "document_id": doc["document_id"],
            "parser_name": "portfolio_demo_parser",
            "parser_version": "1.0",
            "content_hash": doc_hash,
            "metadata_json": json.dumps(doc.get("metadata") or {}),
            "warnings_json": "[]",
            "status": "PARSED",
            "parse_seconds": 0.0,
        },
    )
    section_data = {
        "document_id": doc["document_id"],
        "section_index": 0,
        "section_type": "ocr_text" if doc.get("ocr") else "body",
        "raw_text": text,
        "cleaned_text": text,
        "extraction_method": "OCR_COMPLETE" if doc.get("ocr") else "TEXT",
        "confidence": 0.98 if doc.get("ocr") else 1.0,
        "structured_data": json.dumps({"demo": True, **(doc.get("metadata") or {})}),
        "ocr_provider": "synthetic-demo-ocr" if doc.get("ocr") else None,
        "ocr_model_version": "1.0" if doc.get("ocr") else None,
        "ocr_quality_score": 0.97 if doc.get("ocr") else None,
        "ocr_raw_text": text if doc.get("ocr") else None,
        "ocr_cleaned_text": text if doc.get("ocr") else None,
        "ocr_fallback_history": json.dumps([{"provider": "synthetic-demo-ocr", "quality_score": 0.97}]) if doc.get("ocr") else None,
        "ocr_state": "HIGH_CONFIDENCE" if doc.get("ocr") else None,
    }
    section_id = _insert(db, "document_sections", section_data)
    chunk_id = f"demo_chunk_{doc['document_id'].removeprefix('demo_doc_')}_0"
    text_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
    _insert(
        db,
        "chunks",
        {
            "chunk_id": chunk_id,
            "document_id": doc["document_id"],
            "section_id": section_id,
            "chunk_index": 0,
            "text": text,
            "text_hash": text_hash,
            "filename": doc["filename"],
            "relative_path": doc["filename"],
            "extension": doc["extension"],
            "confidence": 0.98 if doc.get("ocr") else 1.0,
            "chunker_version": "portfolio-demo-1.0",
            "processing_level": "FULL_INDEX",
            "privacy_level": "LOCAL_ONLY" if doc["connector_type"] == "local" else "CLOUD_ALLOWED",
            "progressive_state": "FULLY_INDEXED",
            "sensitivity": "demo",
            "source_item_id": source_item_id,
            "source_location": doc["source_location"],
            "ocr_provider": "synthetic-demo-ocr" if doc.get("ocr") else None,
            "ocr_quality_score": 0.97 if doc.get("ocr") else None,
            "ocr_state": "HIGH_CONFIDENCE" if doc.get("ocr") else None,
        },
    )
    db.execute("INSERT INTO chunks_fts(chunk_id,text,filename,relative_path) VALUES(?,?,?,?)", (chunk_id, text, doc["filename"], doc["filename"]))
    _insert(
        db,
        "embeddings",
        {
            "chunk_id": chunk_id,
            "model_name": provider.name,
            "model_version": provider.version,
            "text_hash": text_hash,
            "dimension": provider.dimension,
            "vector": np.asarray(vector, dtype="float32").tobytes(),
        },
    )


def _seed_source(db, doc: dict[str, Any], source_id: str, source_item_id: str, doc_hash: str, size: int) -> None:
    metadata = json.dumps(doc.get("metadata") or {})
    connector_id = doc.get("connector_id") or "demo_local"
    connector_type = doc["connector_type"]
    if connector_type != "local":
        _insert(
            db,
            "source_items",
            {
                "source_item_id": source_item_id,
                "connector_id": connector_id,
                "connector_type": connector_type,
                "external_id": source_item_id,
                "display_name": doc["filename"],
                "original_filename": doc["filename"],
                "mime_type": _mime_type(doc["extension"]),
                "extension": doc["extension"],
                "size_bytes": size,
                "content_hash": doc_hash,
                "source_location": doc["source_location"],
                "relative_path": doc["filename"],
                "web_url": "",
                "is_folder": 0,
                "is_deleted": 0,
                "metadata_json": metadata,
                "document_id": doc["document_id"],
                "source_id": None,
                "processing_level": "FULL_INDEX",
                "privacy_level": "CLOUD_ALLOWED",
                "progressive_state": "FULLY_INDEXED",
                "sensitivity": "demo",
                "scope_status": "ACTIVE_SCOPE",
                "storage_mode": "PROCESS_AND_RELEASE",
                "cache_state": "RELEASED",
            },
        )
        db.execute(
            "INSERT INTO source_items_fts(source_item_id,display_name,original_filename,relative_path,source_location,mime_type,metadata) VALUES(?,?,?,?,?,?,?)",
            (source_item_id, doc["filename"], doc["filename"], doc["filename"], doc["source_location"], _mime_type(doc["extension"]), metadata),
        )
    _insert(
        db,
        "document_sources",
        {
            "source_id": source_id,
            "document_id": doc["document_id"],
            "root_id": doc["root_id"],
            "absolute_path": doc["absolute_path"],
            "filename": doc["filename"],
            "extension": doc["extension"],
            "size_bytes": size,
            "modified_time": 1770000000.0,
            "created_time": 1770000000.0,
            "availability_status": "AVAILABLE",
            "support_status": "SUPPORTED",
            "change_status": "UNCHANGED",
            "partial_fingerprint": doc_hash,
            "canonical_hash": doc_hash,
            "relative_path": doc["filename"],
            "parent_folder": doc["source_location"],
            "source_item_id": source_item_id if connector_type != "local" else None,
            "connector_type": connector_type,
            "source_location": doc["source_location"],
            "web_url": "",
            "metadata_json": metadata,
            "processing_level": "FULL_INDEX",
            "privacy_level": "LOCAL_ONLY" if connector_type == "local" else "CLOUD_ALLOWED",
            "progressive_state": "FULLY_INDEXED",
            "sensitivity": "demo",
            "scope_status": "ACTIVE_SCOPE",
            "storage_mode": "KEEP_IN_PLACE" if connector_type == "local" else "PROCESS_AND_RELEASE",
            "cache_state": "MATERIALIZED" if connector_type == "local" else "RELEASED",
            "cache_bytes": size if connector_type == "local" else 0,
        },
    )
    if connector_type != "local":
        db.execute("UPDATE source_items SET source_id=? WHERE source_item_id=?", (source_id, source_item_id))


def _insert(db, table: str, values: dict[str, Any]) -> int | None:
    columns = {row["name"] for row in db.execute(f"PRAGMA table_info({table})").fetchall()}
    data = {key: value for key, value in values.items() if key in columns}
    names = list(data)
    placeholders = ",".join("?" for _ in names)
    sql = f"INSERT OR REPLACE INTO {table}({','.join(names)}) VALUES({placeholders})"
    cursor = db.execute(sql, [data[name] for name in names])
    return cursor.lastrowid


def _delete_where_in(db, table: str, column: str, values: list[str]) -> None:
    if not values:
        return
    db.execute(f"DELETE FROM {table} WHERE {column} IN ({','.join('?' for _ in values)})", values)


def _mime_type(extension: str) -> str:
    return {
        ".html": "text/html",
        ".eml": "message/rfc822",
        ".md": "text/markdown",
        ".txt": "text/plain",
        ".png": "image/png",
    }.get(extension.lower(), "application/octet-stream")


def _is_relative_to(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False
