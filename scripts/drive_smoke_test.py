from __future__ import annotations

import argparse
import json
import os
import time
from pathlib import Path

from app.config import Settings
from app.connectors.base import ConnectorScope
from app.connectors.credentials import KeyringCredentialStore
from app.connectors.google_drive import GoogleDriveConnector
from app.connectors.google_config import google_setting
from app.connectors.google_oauth import GoogleOAuthClient
from app.database import MetadataRepository
from app.ingestion import ConnectorSyncService, MetadataSearchService
from app.ingestion.policy import IngestionPolicy, ProcessingBudget, ProcessingLevel, PrivacyLevel

DRIVE_SERVICE = "local_archive_rag_google_drive"
DRIVE_ACCOUNT = "default"
DRIVE_CONNECTOR_ID = "google_drive:default"
DRIVE_SCOPE = "https://www.googleapis.com/auth/drive.file"


def counts(repo: MetadataRepository) -> dict[str, int]:
    tables = ("connectors","connector_accounts","sync_runs","source_items","document_sources","documents","parsed_documents","chunks","embeddings")
    out = {}
    with repo.connect() as db:
        for table in tables:
            exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
            out[table] = db.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if exists else 0
    return out


def oauth_client(store: KeyringCredentialStore) -> GoogleOAuthClient:
    client_id = google_setting("GOOGLE_OAUTH_CLIENT_ID")
    if not client_id:
        raise SystemExit("Set GOOGLE_OAUTH_CLIENT_ID first. Token storage uses OS keyring; tokens are not stored in SQLite.")
    return GoogleOAuthClient(
        client_id=client_id,
        client_secret=google_setting("GOOGLE_OAUTH_CLIENT_SECRET"),
        redirect_uri=google_setting("GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:8501"),
        scopes=[DRIVE_SCOPE],
        store=store,
        service=DRIVE_SERVICE,
        account=DRIVE_ACCOUNT,
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--folder-id", action="append", default=[])
    parser.add_argument("--file-id", action="append", default=[])
    parser.add_argument("--max-files", type=int, default=20)
    parser.add_argument("--metadata-search", action="append", default=[])
    args = parser.parse_args()
    folder_ids = [x.strip() for x in args.folder_id if x.strip()]
    file_ids = [x.strip() for x in args.file_id if x.strip()]
    if not folder_ids and not file_ids:
        raise SystemExit("No Google Drive files or folders have been authorized. Full account sync is disabled for safety.")
    settings = Settings.from_environment()
    repo = MetadataRepository(args.db or settings.database_path)
    repo.initialize()
    store = KeyringCredentialStore()
    client = oauth_client(store)
    if store.get(DRIVE_SERVICE, DRIVE_ACCOUNT) is None:
        session = client.begin()
        print("Open this URL and authorize Google Drive:")
        print(session.authorization_url)
        code = input("Paste the returned OAuth code: ").strip()
        client.exchange_code(code, session.code_verifier)
    repo.ensure_connector(DRIVE_CONNECTOR_ID, "google_drive", "Google Drive", "CONNECTED")
    repo.ensure_connector_account("google_drive:default", DRIVE_CONNECTOR_ID, DRIVE_ACCOUNT, "CONNECTED", f"keyring:{DRIVE_SERVICE}:{DRIVE_ACCOUNT}", {"scopes": [DRIVE_SCOPE], "folder_ids": folder_ids, "file_ids": file_ids, "selection_type": "explicit_user_selection"})
    before = counts(repo)
    started = time.perf_counter()
    connector = GoogleDriveConnector(DRIVE_CONNECTOR_ID, token_provider=client.access_token)
    metrics = ConnectorSyncService(
        repo,
        policy=IngestionPolicy(processing_level=ProcessingLevel.METADATA_ONLY, privacy_level=PrivacyLevel.LOCAL_ONLY),
        budget=ProcessingBudget(max_files_per_sync=args.max_files),
    ).sync(connector, ConnectorScope(folder_ids=folder_ids, file_ids=file_ids), "google_drive:default")
    elapsed = time.perf_counter() - started
    after = counts(repo)
    with repo.connect() as db:
        rows = db.execute("""SELECT source_item_id,external_id,display_name,mime_type,size_bytes,modified_at_source,processing_level,privacy_level,progressive_state,policy_reason
            FROM source_items WHERE connector_id=? ORDER BY display_name""", (DRIVE_CONNECTOR_ID,)).fetchall()
    print("\nMETADATA_ONLY SYNC")
    print(json.dumps({"status": metrics.status, "items_discovered": metrics.items_listed, "content_files_downloaded": 0 if metrics.bytes_downloaded == 0 else "nonzero", "content_bytes_downloaded": metrics.bytes_downloaded, "failures": metrics.failures, "paused_reason": metrics.paused_reason, "seconds": elapsed}, indent=2))
    print("\nDISCOVERED ITEMS")
    for row in rows:
        print(json.dumps(dict(row), ensure_ascii=False))
    print("\nMETADATA SEARCH")
    search = MetadataSearchService(repo)
    for query in args.metadata_search:
        print(json.dumps({"query": query, "matches": [r.get("display_name") or r.get("filename") for r in search.search(query, 10, include_do_not_process=False)]}, ensure_ascii=False))
    print("\nDATABASE COUNTS")
    print(json.dumps({"before": before, "after": after}, indent=2))


if __name__ == "__main__":
    main()
