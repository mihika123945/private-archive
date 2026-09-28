from __future__ import annotations

from pathlib import Path

import streamlit as st

from app.config import Settings
from app.connectors.credentials import KeyringCredentialStore
from app.connectors.dropbox import DropboxConnector
from app.connectors.dropbox_config import load_dropbox_oauth_config
from app.connectors.dropbox_oauth import DROPBOX_SCOPES, DropboxOAuthClient, load_dropbox_token
from app.connectors.gmail import GmailConnector
from app.connectors.google_config import google_setting
from app.connectors.google_drive import GoogleDriveConnector
from app.connectors.google_oauth import GoogleOAuthClient
from app.connectors.outlook import OutlookConnector
from app.connectors.outlook_config import load_outlook_oauth_config
from app.connectors.outlook_oauth import OUTLOOK_KEYRING_SERVICE, OUTLOOK_SCOPES, OutlookOAuthClient, load_outlook_token
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider, SentenceTransformerProvider
from app.ingestion.capabilities import support_status
from app.ingestion.file_availability import availability_label
from app.ingestion.promotion import IMAGE_EXTENSIONS, PromotionService
from app.parsers.registry import ParserRegistry
from app.ui.view_models import friendly_source, friendly_state, friendly_type, ocr_hint, status_group

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]
DRIVE_SERVICE = "local_archive_rag_google_drive"
# LEGACY ONLY: historical single-account Drive id. Tests and migration compatibility may still reference it.
DRIVE_CONNECTOR_ID = "google_drive:default"
DRIVE_ACCOUNT = "default"
GMAIL_SERVICE = "local_archive_rag_gmail"
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
DROPBOX_SERVICE = "PrivateArchiveRAG-Dropbox"


def render_processing_queue(repository: MetadataRepository, provider=None) -> None:
    st.header("Processing")
    source_filter = st.radio("Source", processing_source_filters(repository), horizontal=True, key="processing_queue_source_filter")
    account_filter = "All accounts"
    account_options = processing_account_filters(repository, source_filter)
    if len(account_options) > 1:
        account_filter = st.selectbox("Account", account_options, key="processing_queue_account_filter")
    type_filter = st.radio("Type", ["All", "Documents", "Spreadsheets", "Images", "Emails"], horizontal=True, key="processing_queue_type_filter")
    status_filter = st.radio("Status", ["Ready", "Needs Review", "Indexed", "Failed", "All"], horizontal=True, key="processing_queue_status_filter")
    rows = processing_queue_rows(repository, source_filter, include_indexed=status_filter in ("Indexed", "All"))
    rows = _filter_rows_by_account(rows, account_filter)
    rows = _filter_queue_rows(rows, type_filter, status_filter)
    ready = [row for row in rows if row["status"] == "Ready"]
    st.write(f"Queued for processing: {len(ready)}")
    if not rows:
        st.caption("No files are waiting for processing.")
        return

    selected = []
    for row in rows:
        cols = st.columns([0.45, 2.8, 1.1, 1.2, 1.25, 1.1, 1.2])
        disabled = row["status"] != "Ready"
        if cols[0].checkbox("", key=f"shared_queue_select_{row['queue_id']}", disabled=disabled):
            selected.append(row["queue_id"])
        cols[1].write(row["filename"])
        cols[2].write(row["source"])
        cols[3].write(row["display_type"])
        cols[4].write(row["display_status"])
        cols[5].write(row["privacy"])
        cols[6].write(row["ocr_needed"])
        if row["reason"]:
            st.caption(row["reason"])

    action_cols = st.columns([1, 1, 3])
    process_selected = action_cols[0].button("Process Selected", disabled=not selected)
    process_all = action_cols[1].button("Process All Ready", disabled=not ready)
    if process_selected or process_all:
        ids = selected if process_selected else [row["queue_id"] for row in ready]
        with st.spinner(f"Processing {len(ids)} item(s) locally..."):
            report = process_queue_items(repository, ids, provider or _default_embedding_provider(), processing_connectors(repository))
        st.session_state["last_processing_queue_run"] = report

    report = st.session_state.get("last_processing_queue_run")
    if report:
        st.write(f"Processed: {report['processed']}")
        st.write(f"Already searchable: {report.get('already_searchable', 0)}")
        st.write(f"Fully indexed: {report['fully_indexed']}")
        st.write(f"Needs review: {report['needs_review']}")
        st.write(f"Incomplete: {report['incomplete']}")
        st.write(f"Failed: {report['failed']}")
        st.write(f"New chunks: {report['new_chunks']}")
        st.write(f"New embeddings: {report['new_embeddings']}")
        st.dataframe(report["items"], use_container_width=True, hide_index=True)
    with st.expander("Advanced details"):
        st.dataframe([
            {
                "file": row["filename"],
                "source": row["source"],
                "target processing level": row["target_state"],
                "actual processing state": row["current_state"],
                "queue id": row["queue_id"],
                "status": row["status"],
            }
            for row in rows
        ], use_container_width=True, hide_index=True)


def processing_queue_rows(repository: MetadataRepository, source_filter: str = "All", include_indexed: bool = False) -> list[dict]:
    queue = []
    normalized = source_filter.lower().replace(" ", "_")
    if normalized in ("all", "local"):
        queue.extend(_local_processing_queue_rows(repository, include_indexed))
    if normalized in ("all", "google_drive"):
        queue.extend(_connector_processing_queue_rows(repository, "google_drive", "Google Drive", include_indexed))
    if normalized in ("all", "gmail"):
        queue.extend(_gmail_processing_queue_rows(repository, include_indexed))
    if normalized in ("all", "dropbox"):
        queue.extend(_connector_processing_queue_rows(repository, "dropbox", "Dropbox", include_indexed))
    if normalized in ("all", "outlook"):
        queue.extend(_connector_processing_queue_rows(repository, "outlook", "Outlook", include_indexed))
    return queue


def processing_source_filters(repository: MetadataRepository) -> list[str]:
    labels = ["All", "Local"]
    with repository.connect() as db:
        types = [row[0] for row in db.execute("SELECT DISTINCT connector_type FROM source_items UNION SELECT DISTINCT connector_type FROM connectors").fetchall()]
    for connector_type in sorted(t for t in types if t and t != "local"):
        label = friendly_source(connector_type)
        if label not in labels:
            labels.append(label)
    for label in ("Google Drive", "Gmail", "Dropbox", "Outlook"):
        if label not in labels:
            labels.append(label)
    return labels


def processing_account_filters(repository: MetadataRepository, source_filter: str) -> list[str]:
    if source_filter in {"All", "Local"}:
        return ["All accounts"]
    connector_type = source_filter.lower().replace(" ", "_")
    with repository.connect() as db:
        rows = db.execute("""SELECT DISTINCT COALESCE(ca.email_address,ca.display_name,ca.account_identifier,ca.account_id) AS label
            FROM source_items si LEFT JOIN connector_accounts ca ON ca.connector_id=si.connector_id
            WHERE si.connector_type=?
            ORDER BY label""", (connector_type,)).fetchall()
    labels = [row["label"] for row in rows if row["label"]]
    return ["All accounts"] + labels


def _filter_rows_by_account(rows: list[dict], account_filter: str) -> list[dict]:
    if account_filter == "All accounts":
        return rows
    return [row for row in rows if row.get("account_label") == account_filter]


def _filter_queue_rows(rows: list[dict], type_filter: str, status_filter: str) -> list[dict]:
    filtered = rows
    if type_filter != "All":
        wanted = type_filter[:-1] if type_filter.endswith("s") else type_filter
        filtered = [row for row in filtered if row["display_type"] == wanted]
    if status_filter != "All":
        filtered = [row for row in filtered if status_group(row["display_status"]) == status_filter]
    return filtered


def _local_processing_queue_rows(repository: MetadataRepository, include_indexed: bool = False) -> list[dict]:
    indexed_filter = "" if include_indexed else "AND progressive_state<>'FULLY_INDEXED'"
    with repository.connect() as db:
        rows = db.execute(f"""SELECT source_id,filename,absolute_path,extension,support_status,availability_status,privacy_level,processing_level,progressive_state,source_location,policy_reason
            FROM document_sources
            WHERE connector_type='local'
              AND processing_level='FULL_INDEX'
              {indexed_filter}
              AND support_status='SUPPORTED'
              AND privacy_level<>'DO_NOT_PROCESS'
            ORDER BY filename,absolute_path""").fetchall()
    queue = []
    for row in rows:
        exists = Path(row["absolute_path"]).exists()
        state = row["progressive_state"]
        target = row["processing_level"]
        display_status = friendly_state(state, target)
        availability = row["availability_status"]
        is_waiting = availability in {"ONLINE_ONLY", "HYDRATING", "WAITING_FOR_DOWNLOAD"}
        is_available = availability == "AVAILABLE" and exists
        status = "Ready" if (is_available or is_waiting) and display_status == "Ready" else ("Unavailable" if availability in {"MISSING", "UNAVAILABLE", "ERROR"} else display_status)
        reason = ""
        if is_waiting:
            reason = row["policy_reason"] or "Ready after download."
        elif status != "Ready":
            reason = "This PDF is password protected." if state == "PASSWORD_REQUIRED" else "Local file is missing or unavailable; rescan the folder after restoring it."
        if state == "FULLY_INDEXED":
            reason = "Already searchable."
        if availability in {"ONLINE_ONLY", "HYDRATING", "WAITING_FOR_DOWNLOAD", "MISSING", "UNAVAILABLE", "ERROR"}:
            reason = f"{availability_label(availability)}. {reason}".strip()
        display_status = friendly_state(state, target)
        queue.append({
            "queue_id": f"local:{row['source_id']}",
            "source_id": row["source_id"],
            "source_item_id": None,
            "filename": row["filename"],
            "source": row["source_location"] or "Local",
            "type": row["extension"] or "(unknown)",
            "current_state": row["progressive_state"],
            "target_state": target,
            "display_status": display_status,
            "display_type": friendly_type(row["extension"]),
            "ocr_needed": ocr_hint(row["extension"] or ""),
            "privacy": row["privacy_level"],
            "status": status,
            "reason": reason,
            "account_label": "",
        })
    return queue


def _drive_processing_queue_rows(repository: MetadataRepository, include_indexed: bool = False) -> list[dict]:
    indexed_filter = "" if include_indexed else "AND progressive_state<>'FULLY_INDEXED'"
    with repository.connect() as db:
        rows = db.execute(f"""SELECT si.source_item_id,si.connector_id,si.external_id,si.display_name,si.mime_type,si.extension,si.size_bytes,si.privacy_level,si.processing_level,si.progressive_state,si.scope_status,
                   COALESCE(ca.email_address,ca.display_name,ca.account_identifier,ca.account_id,'') AS account_label
            FROM source_items si LEFT JOIN connector_accounts ca ON ca.connector_id=si.connector_id
            WHERE si.connector_type='google_drive' AND si.scope_status='ACTIVE_SCOPE' AND si.is_folder=0
              AND si.processing_level='FULL_INDEX'
              {indexed_filter}
              AND si.privacy_level<>'DO_NOT_PROCESS'
            ORDER BY si.display_name""").fetchall()
    queue = []
    for row in rows:
        if support_status(row["extension"] or "") != "SUPPORTED":
            continue
        state = row["progressive_state"] or row["processing_level"]
        target = row["processing_level"]
        display_status = friendly_state(state, target)
        queue.append({
            "queue_id": f"google_drive:{row['source_item_id']}",
            "source_id": None,
            "source_item_id": row["source_item_id"],
            "connector_id": row["connector_id"],
            "drive_id": row["external_id"],
            "filename": row["display_name"],
            "source": "Google Drive",
            "type": row["extension"] or row["mime_type"] or "(unknown)",
            "current_state": state,
            "target_state": target,
            "display_status": display_status,
            "display_type": friendly_type(row["extension"], row["mime_type"]),
            "ocr_needed": ocr_hint(row["extension"] or ""),
            "privacy": row["privacy_level"],
            "status": "Ready" if display_status == "Ready" else display_status,
            "reason": "Already searchable." if state == "FULLY_INDEXED" else ("This PDF is password protected." if state == "PASSWORD_REQUIRED" else ""),
            "account_label": row["account_label"],
        })
    return queue


def _gmail_processing_queue_rows(repository: MetadataRepository, include_indexed: bool = False) -> list[dict]:
    indexed_filter = "" if include_indexed else "AND progressive_state<>'FULLY_INDEXED'"
    with repository.connect() as db:
        rows = db.execute(f"""SELECT si.source_item_id,si.connector_id,si.external_id,si.display_name,si.mime_type,si.extension,si.size_bytes,si.privacy_level,si.processing_level,si.progressive_state,si.scope_status,si.metadata_json,
                   COALESCE(ca.email_address,ca.display_name,ca.account_identifier,ca.account_id,'') AS account_label
            FROM source_items si LEFT JOIN connector_accounts ca ON ca.connector_id=si.connector_id
            WHERE si.connector_type='gmail'
              AND si.is_folder=0
              AND si.processing_level='FULL_INDEX'
              {indexed_filter}
              AND si.privacy_level<>'DO_NOT_PROCESS'
            ORDER BY si.display_name""").fetchall()
    queue = []
    for row in rows:
        if support_status(row["extension"] or "") != "SUPPORTED":
            continue
        state = row["progressive_state"] or row["processing_level"]
        target = row["processing_level"]
        display_status = friendly_state(state, target)
        queue.append({
            "queue_id": f"gmail:{row['source_item_id']}",
            "source_id": None,
            "source_item_id": row["source_item_id"],
            "connector_id": row["connector_id"],
            "filename": row["display_name"],
            "source": "Gmail",
            "type": row["extension"] or row["mime_type"] or "(unknown)",
            "current_state": state,
            "target_state": target,
            "display_status": display_status,
            "display_type": friendly_type(row["extension"], row["mime_type"]),
            "ocr_needed": ocr_hint(row["extension"] or ""),
            "privacy": row["privacy_level"],
            "status": "Ready" if display_status == "Ready" else display_status,
            "reason": "Already searchable." if state == "FULLY_INDEXED" else ("This PDF is password protected." if state == "PASSWORD_REQUIRED" else ""),
            "account_label": row["account_label"],
        })
    return queue


def _connector_processing_queue_rows(repository: MetadataRepository, connector_type: str, source_label: str, include_indexed: bool = False) -> list[dict]:
    indexed_filter = "" if include_indexed else "AND progressive_state<>'FULLY_INDEXED'"
    with repository.connect() as db:
        rows = db.execute(f"""SELECT si.source_item_id,si.connector_id,si.external_id,si.display_name,si.mime_type,si.extension,si.size_bytes,si.privacy_level,si.processing_level,si.progressive_state,si.scope_status,si.metadata_json,
                   COALESCE(ca.email_address,ca.display_name,ca.account_identifier,ca.account_id,'') AS account_label
            FROM source_items si LEFT JOIN connector_accounts ca ON ca.connector_id=si.connector_id
            WHERE si.connector_type=?
              AND si.is_folder=0
              AND si.scope_status='ACTIVE_SCOPE'
              AND si.processing_level='FULL_INDEX'
              {indexed_filter}
              AND si.privacy_level<>'DO_NOT_PROCESS'
            ORDER BY si.display_name""", (connector_type,)).fetchall()
    queue = []
    for row in rows:
        if support_status(row["extension"] or "") != "SUPPORTED":
            continue
        state = row["progressive_state"] or row["processing_level"]
        target = row["processing_level"]
        display_status = friendly_state(state, target)
        queue.append({
            "queue_id": f"{connector_type}:{row['source_item_id']}",
            "source_id": None,
            "source_item_id": row["source_item_id"],
            "connector_id": row["connector_id"],
            "filename": row["display_name"],
            "source": source_label,
            "type": row["extension"] or row["mime_type"] or "(unknown)",
            "current_state": state,
            "target_state": target,
            "display_status": display_status,
            "display_type": friendly_type(row["extension"], row["mime_type"]),
            "ocr_needed": ocr_hint(row["extension"] or ""),
            "privacy": row["privacy_level"],
            "status": "Ready" if display_status == "Ready" else display_status,
            "reason": "Already searchable." if state == "FULLY_INDEXED" else ("This PDF is password protected." if state == "PASSWORD_REQUIRED" else ""),
            "account_label": row["account_label"],
        })
    return queue


def process_queue_items(repository: MetadataRepository, queue_ids: list[str], provider, connectors: dict[str, object] | None = None, parser_registry_factory=None, availability_provider=None) -> dict:
    service = PromotionService(repository, availability_provider=availability_provider)
    settings = Settings.from_environment()
    queue_ids = _bounded_queue_ids(repository, queue_ids, settings.processing_batch_max_items, settings.processing_batch_max_bytes)
    connectors = connectors or {}
    parser_registry_factory = parser_registry_factory or (lambda is_image: ParserRegistry(image_ocr=is_image))
    items = []
    already_searchable = fully_indexed = needs_review = incomplete = failed = new_chunks = new_embeddings = 0
    for queue_id in queue_ids:
        target = _queue_target(repository, queue_id)
        if target is None:
            failed += 1
            items.append(_failed_item(queue_id, "missing queue item"))
            continue
        before = _processing_counts(repository, target)
        try:
            is_image = (target["extension"] or "").lower() in IMAGE_EXTENSIONS
            if target["kind"] == "local":
                result = service.promote_local_source(target["id"], "FULL_INDEX", parser_registry_factory(is_image), provider, image_ocr_enabled=is_image)
            else:
                connector = connectors.get(target["connector_id"])
                if connector is None:
                    raise RuntimeError(f"{target['source']} connector is not connected")
                result = service.promote_source_item(connector, target["id"], "FULL_INDEX", parser_registry_factory(is_image), provider, image_ocr_enabled=is_image)
            after = _processing_counts(repository, target)
            details = _item_processing_details(repository, target)
            category, reason = result_category("FULL_INDEX", details, result)
            already_searchable += 1 if category == "ALREADY_SEARCHABLE" else 0
            fully_indexed += 1 if category == "FULLY_INDEXED" else 0
            needs_review += 1 if category == "NEEDS_REVIEW" else 0
            incomplete += 1 if category == "INCOMPLETE" else 0
            failed += 1 if category == "FAILED" else 0
            created_chunks = 0 if result.get("duplicate_processing_avoided") else int(result.get("chunks", 0) or 0)
            created_embeddings = 0 if result.get("duplicate_processing_avoided") else int(result.get("embedded", 0) or 0)
            new_chunks += created_chunks
            new_embeddings += created_embeddings
            items.append({
                "filename": target["filename"],
                "source": target["source"],
                "target": "FULL_INDEX",
                "downloaded bytes": result.get("download_bytes", 0),
                "parser/OCR provider": details["provider"],
                "sections": details["sections"],
                "chunks": created_chunks,
                "embeddings": created_embeddings,
                "final state": details["state"],
                "result category": category,
                "reason": reason,
            })
        except Exception as error:
            failed += 1
            items.append(_failed_item(target["filename"], f"{type(error).__name__}: {error}", target["source"]))
    return {"processed": len(queue_ids), "already_searchable": already_searchable, "fully_indexed": fully_indexed, "needs_review": needs_review, "incomplete": incomplete, "failed": failed, "new_chunks": new_chunks, "new_embeddings": new_embeddings, "items": items}


def _bounded_queue_ids(repository: MetadataRepository, queue_ids: list[str], max_items: int, max_bytes: int) -> list[str]:
    selected = []
    active_bytes = 0
    for queue_id in queue_ids:
        if len(selected) >= max_items:
            break
        target = _queue_target(repository, queue_id)
        size = int(target.get("size_bytes") or 0) if target else 0
        if selected and max_bytes and active_bytes + size > max_bytes:
            break
        selected.append(queue_id)
        active_bytes += size
    return selected


def result_category(target_level: str, details: dict, result: dict) -> tuple[str, str]:
    state = details.get("state") or "UNKNOWN"
    if result.get("already_searchable") or result.get("skipped") or result.get("duplicate_processing_avoided"):
        return "ALREADY_SEARCHABLE", result.get("reason") or "Canonical content is already searchable; duplicate processing avoided"
    if details.get("availability") in {"MISSING", "UNAVAILABLE", "ERROR"}:
        return "INCOMPLETE", result.get("reason") or "source is unavailable"
    if details.get("availability") in {"ONLINE_ONLY", "HYDRATING", "WAITING_FOR_DOWNLOAD"}:
        return "INCOMPLETE", result.get("reason") or availability_label(details.get("availability"))
    if state == "FAILED":
        return "FAILED", result.get("reason") or details.get("parse_error") or "processing failed"
    if state in ("LOW_CONFIDENCE", "NEEDS_REVIEW"):
        return "NEEDS_REVIEW", "OCR/text quality gate blocked trusted indexing"
    if state == "PASSWORD_REQUIRED":
        return "NEEDS_REVIEW", "This PDF is password protected."
    if target_level == "FULL_INDEX" and state == "FULLY_INDEXED":
        return "FULLY_INDEXED", ""
    if target_level == "FULL_INDEX":
        return "INCOMPLETE", f"Requested FULL_INDEX but final state is {state}; parse job={details.get('parse_job')}, sections={details.get('sections')}, chunks={details.get('chunks')}, embeddings={details.get('embeddings')}"
    return "FULLY_INDEXED", ""


def processing_status(target: str, state: str) -> str:
    if state == "FULLY_INDEXED":
        return "READY"
    if state in ("LOW_CONFIDENCE", "NEEDS_REVIEW", "PASSWORD_REQUIRED"):
        return "NEEDS_REVIEW"
    if state == "FAILED":
        return "FAILED"
    if target == "FULL_INDEX":
        return "INCOMPLETE"
    if target == "EXTRACT_TEXT" and state != "TEXT_EXTRACTED":
        return "INCOMPLETE"
    return state or "UNKNOWN"


def _queue_target(repository: MetadataRepository, queue_id: str) -> dict | None:
    kind, raw_id = queue_id.split(":", 1)
    with repository.connect() as db:
        if kind == "local":
            row = db.execute("SELECT * FROM document_sources WHERE source_id=?", (raw_id,)).fetchone()
            if not row:
                return None
            return {"kind": "local", "id": raw_id, "filename": row["filename"], "source": "Local", "extension": row["extension"], "document_id": row["document_id"], "size_bytes": row["size_bytes"]}
        if kind in {"google_drive", "gmail", "dropbox", "outlook"}:
            row = db.execute("SELECT * FROM source_items WHERE source_item_id=?", (raw_id,)).fetchone()
            if not row:
                return None
            source = friendly_source(kind)
            return {"kind": kind, "id": raw_id, "filename": row["display_name"], "source": source, "extension": row["extension"], "document_id": row["document_id"], "connector_id": row["connector_id"], "size_bytes": row["size_bytes"]}
    return None


def _item_processing_details(repository: MetadataRepository, target: dict) -> dict:
    with repository.connect() as db:
        if target["kind"] == "local":
            source_row = db.execute("SELECT document_id,progressive_state,availability_status FROM document_sources WHERE source_id=?", (target["id"],)).fetchone()
        else:
            source_row = db.execute("SELECT document_id,progressive_state,'AVAILABLE' AS availability_status FROM source_items WHERE source_item_id=?", (target["id"],)).fetchone()
        document_id = source_row["document_id"] if source_row else None
        if not document_id:
            return {"provider": "", "state": "FAILED", "availability": "MISSING", "parse_job": "", "sections": 0, "chunks": 0, "embeddings": 0}
        parsed = db.execute("SELECT parser_name,parser_version FROM parsed_documents WHERE document_id=?", (document_id,)).fetchone() if _table_exists(db, "parsed_documents") else None
        ocr = db.execute("SELECT ocr_provider,ocr_model_version,ocr_state FROM document_sections WHERE document_id=? AND ocr_provider IS NOT NULL ORDER BY section_index LIMIT 1", (document_id,)).fetchone() if _table_exists(db, "document_sections") else None
        job = db.execute("SELECT status,last_error FROM processing_jobs WHERE document_id=? AND job_type='PARSE'", (document_id,)).fetchone()
        sections = db.execute("SELECT COUNT(*) FROM document_sections WHERE document_id=?", (document_id,)).fetchone()[0] if _table_exists(db, "document_sections") else 0
        chunks = db.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?", (document_id,)).fetchone()[0] if _table_exists(db, "chunks") else 0
        embeddings = db.execute("SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id) WHERE c.document_id=?", (document_id,)).fetchone()[0] if _table_exists(db, "embeddings") else 0
    provider = ""
    if ocr:
        provider = f"{ocr['ocr_provider']} {ocr['ocr_model_version'] or ''}".strip()
    elif parsed:
        provider = f"{parsed['parser_name']} {parsed['parser_version']}".strip()
    return {"provider": provider, "state": source_row["progressive_state"] if source_row else "UNKNOWN", "availability": source_row["availability_status"] if source_row else "MISSING", "parse_job": job["status"] if job else "NONE", "parse_error": job["last_error"] if job else None, "sections": sections, "chunks": chunks, "embeddings": embeddings}


def _processing_counts(repository: MetadataRepository, target: dict) -> dict:
    with repository.connect() as db:
        if target["kind"] == "local":
            row = db.execute("SELECT document_id FROM document_sources WHERE source_id=?", (target["id"],)).fetchone()
        else:
            row = db.execute("SELECT document_id FROM source_items WHERE source_item_id=?", (target["id"],)).fetchone()
        document_id = row["document_id"] if row else None
        return {
            "document_id": document_id,
            "sections": db.execute("SELECT COUNT(*) FROM document_sections WHERE document_id=?", (document_id,)).fetchone()[0] if document_id and _table_exists(db, "document_sections") else 0,
            "chunks": db.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?", (document_id,)).fetchone()[0] if document_id and _table_exists(db, "chunks") else 0,
            "embeddings": db.execute("SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id) WHERE c.document_id=?", (document_id,)).fetchone()[0] if document_id and _table_exists(db, "embeddings") else 0,
        }


def _default_embedding_provider():
    try:
        return SentenceTransformerProvider()
    except Exception as error:
        st.warning(f"Could not load the local sentence-transformer; using offline fallback. {error}")
        return HashEmbeddingProvider()


def _google_drive_connectors(repository: MetadataRepository) -> dict[str, object]:
    try:
        store = KeyringCredentialStore()
    except RuntimeError:
        return {}
    client_id = google_setting("GOOGLE_OAUTH_CLIENT_ID")
    if not client_id:
        return {}
    with repository.connect() as db:
        accounts = db.execute("""SELECT account_id,connector_id,email_address
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE c.connector_type='google_drive' AND ca.auth_status='CONNECTED'""").fetchall()
    connectors = {}
    for account in accounts:
        if not store.get(DRIVE_SERVICE, account["account_id"]):
            continue
        client = GoogleOAuthClient(
            client_id=client_id,
            client_secret=google_setting("GOOGLE_OAUTH_CLIENT_SECRET"),
            redirect_uri=google_setting("GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:8501"),
            scopes=DRIVE_SCOPES,
            store=store,
            service=DRIVE_SERVICE,
            account=account["account_id"],
        )
        connectors[account["connector_id"]] = GoogleDriveConnector(account["connector_id"], token_provider=client.access_token)
    return connectors


def processing_connectors(repository: MetadataRepository) -> dict[str, object]:
    connectors = {}
    connectors.update(_google_drive_connectors(repository))
    connectors.update(_gmail_connectors(repository))
    connectors.update(_dropbox_connectors(repository))
    connectors.update(_outlook_connectors(repository))
    return connectors


def _dropbox_connectors(repository: MetadataRepository) -> dict[str, object]:
    try:
        store = KeyringCredentialStore()
    except RuntimeError:
        return {}
    config = load_dropbox_oauth_config()
    if not config.is_configured:
        return {}
    with repository.connect() as db:
        accounts = db.execute("""SELECT account_id,connector_id,email_address
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE c.connector_type='dropbox' AND ca.auth_status='CONNECTED'""").fetchall()
    connectors = {}
    for account in accounts:
        try:
            load_dropbox_token(store, account["account_id"])
        except Exception:
            continue
        client = DropboxOAuthClient(config.app_key, config.app_secret, config.redirect_uri, store, DROPBOX_SERVICE, account["account_id"], DROPBOX_SCOPES)
        connectors[account["connector_id"]] = DropboxConnector(account["connector_id"], token_provider=client.access_token, account_email=account["email_address"])
    return connectors


def _gmail_connectors(repository: MetadataRepository) -> dict[str, object]:
    try:
        store = KeyringCredentialStore()
    except RuntimeError:
        return {}
    client_id = google_setting("GOOGLE_OAUTH_CLIENT_ID")
    if not client_id:
        return {}
    with repository.connect() as db:
        accounts = db.execute("""SELECT account_id,connector_id,email_address
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE c.connector_type='gmail' AND ca.auth_status='CONNECTED'""").fetchall()
    connectors = {}
    for account in accounts:
        if not store.get(GMAIL_SERVICE, account["account_id"]):
            continue
        client = GoogleOAuthClient(
            client_id=client_id,
            client_secret=google_setting("GOOGLE_OAUTH_CLIENT_SECRET"),
            redirect_uri=google_setting("GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:8501"),
            scopes=GMAIL_SCOPES,
            store=store,
            service=GMAIL_SERVICE,
            account=account["account_id"],
        )
        connectors[account["connector_id"]] = GmailConnector(account["connector_id"], token_provider=client.access_token, account_email=account["email_address"])
    return connectors


def _outlook_connectors(repository: MetadataRepository) -> dict[str, object]:
    try:
        store = KeyringCredentialStore()
    except RuntimeError:
        return {}
    config = load_outlook_oauth_config()
    if not config.is_configured:
        return {}
    with repository.connect() as db:
        accounts = db.execute("""SELECT account_id,connector_id,email_address
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE c.connector_type='outlook' AND ca.auth_status='CONNECTED'""").fetchall()
    connectors = {}
    for account in accounts:
        try:
            load_outlook_token(store, account["account_id"])
        except Exception:
            continue
        client = OutlookOAuthClient(config, store, OUTLOOK_KEYRING_SERVICE, account["account_id"], OUTLOOK_SCOPES)
        connectors[account["connector_id"]] = OutlookConnector(account["connector_id"], token_provider=client.access_token, account_email=account["email_address"])
    return connectors


def _table_exists(db, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (name,)).fetchone() is not None


def _failed_item(filename: str, reason: str, source: str = "") -> dict:
    return {"filename": filename, "source": source, "target": "FULL_INDEX", "downloaded bytes": 0, "parser/OCR provider": "", "sections": 0, "chunks": 0, "embeddings": 0, "final state": "FAILED", "result category": "FAILED", "reason": reason}
