from __future__ import annotations

import os
import json
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import streamlit as st
import streamlit.components.v1 as components

from app.connectors.credentials import KeyringCredentialStore
from app.connectors.google_config import google_setting
from app.connectors.google_drive import GoogleDriveConnector
from app.connectors.google_oauth import GoogleOAuthClient
from app.connectors.base import ConnectorScope
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider, SentenceTransformerProvider
from app.ingestion.connectors import ConnectorSyncService
from app.ingestion.capabilities import support_status
from app.ingestion.policy import IngestionPolicy, ProcessingBudget, ProcessingLevel, PrivacyLevel
from app.ingestion.promotion import PromotionService
from app.parsers.registry import ParserRegistry

DRIVE_SCOPES = ["https://www.googleapis.com/auth/drive.file"]
DRIVE_SERVICE = "local_archive_rag_google_drive"
# LEGACY ONLY: used to migrate old single-account installs. Do not use for new Drive accounts.
DRIVE_ACCOUNT = "default"
DRIVE_PENDING_ACCOUNT = "google_drive:oauth_pending"
# LEGACY ONLY: historical connector/account id before Drive became multi-account aware.
DRIVE_CONNECTOR_ID = "google_drive:default"
MAX_DRIVE_SELECTION_ITEMS = 100
DRIVE_IMAGE_EXTENSIONS = {".jpg",".jpeg",".png",".tiff",".tif",".bmp"}
_drive_picker_component = components.declare_component("drive_picker", path=str(Path(__file__).parent / "drive_picker_component"))


def oauth_client(store, account: str = DRIVE_ACCOUNT) -> GoogleOAuthClient | None:
    client_id = google_setting("GOOGLE_OAUTH_CLIENT_ID")
    redirect_uri = google_setting("GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:8501")
    if not client_id:
        return None
    return GoogleOAuthClient(
        client_id=client_id,
        client_secret=google_setting("GOOGLE_OAUTH_CLIENT_SECRET"),
        redirect_uri=redirect_uri,
        scopes=DRIVE_SCOPES,
        store=store,
        service=DRIVE_SERVICE,
        account=account,
    )


def render_google_drive_panel(repository: MetadataRepository) -> None:
    st.subheader("Google Drive")
    try:
        store = KeyringCredentialStore()
    except RuntimeError as error:
        st.warning(str(error))
        return
    if oauth_client(store, DRIVE_PENDING_ACCOUNT) is None:
        st.info("Set GOOGLE_OAUTH_CLIENT_ID before connecting Google Drive.")
        return

    _handle_drive_callback(repository, store)
    legacy = migrate_legacy_drive_account(repository, store)
    if legacy.get("migrated"):
        st.info("Migrated existing Google Drive connection to account-specific storage.")
    accounts = drive_accounts(repository)
    st.write("Google Drive Accounts")
    connected = [account for account in accounts if account["auth_status"] == "CONNECTED"]
    if connected:
        for account in connected:
            summary = drive_account_summary(repository, account)
            cols = st.columns([2.4, 1.2, 1.2, 1, 1])
            cols[0].write(account.get("email_address") or account.get("account_identifier") or account["account_id"])
            cols[1].write("Connected")
            cols[2].write(f"Selected: {summary['selected']} item(s)")
            if cols[3].button("Manage files", key=f"gdrive_manage_{account['account_id']}"):
                st.session_state["gdrive_manage_account"] = account["account_id"]
            if cols[4].button("Disconnect", key=f"gdrive_disconnect_{account['account_id']}"):
                store.delete(DRIVE_SERVICE, account["account_id"])
                with repository.connect() as db:
                    db.execute("UPDATE connector_accounts SET auth_status='DISCONNECTED',status='DISCONNECTED',updated_at=CURRENT_TIMESTAMP WHERE account_id=?", (account["account_id"],))
                    db.execute("UPDATE connectors SET status='DISCONNECTED',updated_at=CURRENT_TIMESTAMP WHERE connector_id=?", (account["connector_id"],))
                st.success("Google Drive account disconnected.")
                st.rerun()
    else:
        st.caption("No Google Drive accounts connected yet.")
    st.caption("Requested scope: https://www.googleapis.com/auth/drive.file")

    if st.button("+ Connect another Google Drive account" if connected else "Connect Google Drive"):
        try:
            client = oauth_client(store, DRIVE_PENDING_ACCOUNT)
            session = client.begin()
            pending = {"verifier": session.code_verifier, "state": session.state, "authorization_url": session.authorization_url}
            st.session_state["gdrive_oauth"] = pending
            store.set(DRIVE_SERVICE, DRIVE_PENDING_ACCOUNT, pending)
            print(f"Google Drive OAuth authorization URL generated: {_safe_authorization_url(session.authorization_url)}")
        except Exception as error:
            st.error(f"Could not generate Google Drive authorization URL: {type(error).__name__}: {error}")
    auth = st.session_state.get("gdrive_oauth") or store.get(DRIVE_SERVICE, DRIVE_PENDING_ACCOUNT)
    if auth and auth.get("authorization_url"):
        st.success("Google authorization URL is ready.")
        st.link_button("Authorize Google Drive", auth["authorization_url"])
        st.caption("If the button does not open a new tab, copy this URL into your browser.")
        st.code(auth["authorization_url"])
        st.info("After approving access, return to this Streamlit tab.")

    selected_account_id = st.session_state.get("gdrive_manage_account")
    if not selected_account_id and len(connected) == 1:
        selected_account_id = connected[0]["account_id"]
    elif not selected_account_id and len(connected) > 1:
        st.info("Choose Manage files for the Google Drive account you want to work with.")
        return
    account = next((a for a in connected if a["account_id"] == selected_account_id), None)
    if not account:
        return
    _render_drive_account_manager(repository, store, account)


def _render_drive_account_manager(repository: MetadataRepository, store: KeyringCredentialStore, account: dict) -> None:
    client = oauth_client(store, account["account_id"])
    if client is None:
        return

    token = store.get(DRIVE_SERVICE, account["account_id"]) or {}
    scope_record = repository.connector_account(account["account_id"])
    saved_scope = json.loads(scope_record["scope_json"]) if scope_record and scope_record["scope_json"] else {}
    saved_files = saved_scope.get("file_ids", [])
    saved_folders = saved_scope.get("folder_ids", [])
    saved_items = saved_scope.get("selected_items", [])
    draft_prefix = f"gdrive_{account['account_id']}"
    _initialize_drive_selection_draft(saved_items, saved_files, saved_folders, draft_prefix)
    selected_items = st.session_state[f"{draft_prefix}_selection_items"]
    selected_files = st.session_state[f"{draft_prefix}_selection_files"]
    selected_folders = st.session_state[f"{draft_prefix}_selection_folders"]
    with st.expander("OAuth diagnostics"):
        st.json({
            "connected_account": account["email_address"] or account["account_identifier"],
            "token_present": bool(token),
            "token_expiry": token.get("expires_at"),
            "refresh_capability": bool(token.get("refresh_token")),
            "requested_scopes": DRIVE_SCOPES,
            "authorized_selection_count": len(selected_files) + len(selected_folders),
        })
    st.subheader("Authorized Drive scope")
    st.write(f"Selected folders: {len(selected_folders)}")
    st.write(f"Selected files: {len(selected_files)}")

    picker_result = _render_picker(client, len(selected_items), account["account_id"])
    if picker_result and picker_result.get("selected"):
        if _would_exceed_selection_limit(selected_items, picker_result["selected"]):
            st.warning("Selection limit reached. Remove some items before adding more.")
        else:
            selected_items,selected_files,selected_folders=_merge_picker_selection(selected_items,selected_files,selected_folders,picker_result["selected"])
            _set_drive_selection_draft(selected_items, selected_files, selected_folders, draft_prefix)
            st.success(f"Selection returned: {len(picker_result['selected'])} item(s) added.")
    elif picker_result and picker_result.get("cancelled"):
        st.info("Picker selection cancelled.")
    elif picker_result and picker_result.get("error"):
        st.error(f"Picker JS error: {picker_result['error']}")

    st.caption("You can select multiple files in the Picker. To collect files from different folders, reopen the chooser and add more items. Folder selection availability depends on Google Picker behavior.")
    if selected_files or selected_folders:
        st.write("Selected Items")
        for row in _selection_rows(selected_items,selected_files,selected_folders):
            name_col,type_col,id_col,remove_col=st.columns([3,1.4,3,1])
            name_col.write(row["Name"])
            type_col.write(row["Type"])
            id_col.code(row["Drive ID"], language="text")
            if remove_col.button("Remove", key=f"gdrive_remove_{account['account_id']}_{row['Drive ID']}"):
                selected_items,selected_files,selected_folders=_remove_selected_item(selected_items,selected_files,selected_folders,row["Drive ID"])
                _set_drive_selection_draft(selected_items, selected_files, selected_folders, draft_prefix)
                st.rerun()
        if st.button("Confirm Selection", key=f"gdrive_confirm_selection_{account['account_id']}"):
            _save_drive_selection(repository,account["account_id"],selected_items,selected_files,selected_folders)
            st.success("Selection saved. Run Metadata-Only Sync when you are ready.")
            saved_files, saved_folders, saved_items = selected_files, selected_folders, selected_items
    else:
        st.warning("SYNC DISABLED\n\nNo Google Drive files or folders have been authorized.")

    confirm_clear=st.checkbox("Confirm clearing saved Drive selection",key=f"gdrive_confirm_clear_{account['account_id']}")
    if st.button("Clear Selection",disabled=not confirm_clear,key=f"gdrive_clear_{account['account_id']}"):
        _save_drive_selection(repository,account["account_id"],[],[],[])
        _set_drive_selection_draft([], [], [], draft_prefix)
        st.warning("Selection cleared. Existing metadata/source records were not deleted. Sync is disabled until a new selection is saved.")
        selected_files, selected_folders, selected_items = [], [], []
        saved_files, saved_folders, saved_items = [], [], []
    if (selected_files != saved_files or selected_folders != saved_folders) and (selected_files or selected_folders):
        st.info("Selection has unsaved changes. Confirm Selection before running sync.")
    if not saved_files and not saved_folders:
        return

    processing = st.selectbox("Drive initial sync processing", ["METADATA_ONLY", "FULL_INDEX", "EXTRACT_TEXT"], index=0, key=f"gdrive_processing_{account['account_id']}")
    privacy = st.selectbox("Drive privacy", ["LOCAL_ONLY", "CLOUD_ALLOWED"], index=0, key=f"gdrive_privacy_{account['account_id']}")
    max_files = st.number_input("Max files per sync", min_value=1, value=20, key=f"gdrive_max_files_{account['account_id']}")
    if st.button("Run Metadata-Only Sync", key=f"gdrive_sync_{account['account_id']}"):
        policy = IngestionPolicy(processing_level=ProcessingLevel(processing), privacy_level=PrivacyLevel(privacy))
        budget = ProcessingBudget(max_files_per_sync=int(max_files))
        connector = GoogleDriveConnector(account["connector_id"], token_provider=client.access_token)
        metrics = ConnectorSyncService(repository, policy=policy, budget=budget).sync(connector, ConnectorScope(folder_ids=saved_folders, file_ids=saved_files), account["account_id"])
        st.json({
            "status": metrics.status,
            "items_listed": metrics.items_listed,
            "new": metrics.items_new,
            "modified": metrics.items_modified,
            "deleted": metrics.items_deleted,
            "content_bytes_downloaded": metrics.bytes_downloaded,
            "failures": metrics.failures,
            "paused_reason": metrics.paused_reason,
        })

    st.caption("Use the Processing page to make selected Drive files searchable.")


def _handle_drive_callback(repository: MetadataRepository, store: KeyringCredentialStore) -> None:
    query = st.query_params
    if _query_value(query, "error"):
        st.error(f"Google OAuth callback received with error: {_query_value(query, 'error')}")
    code = _query_value(query, "code")
    state = _query_value(query, "state")
    pending = _pending_oauth(store)
    if not code or not pending or state != pending.get("state"):
        return
    st.info("Google Drive OAuth callback received.")
    pending_account = f"pending:{state}"
    try:
        pending_client = oauth_client(store, pending_account)
        pending_client.exchange_code(code, pending["verifier"])
        profile = GoogleDriveConnector("google_drive:pending", token_provider=pending_client.access_token).health_check().get("user", {})
        email = str(profile.get("emailAddress") or profile.get("email") or "").lower()
        account_key = email or str(profile.get("permissionId") or "default")
        account_id = f"google_drive:{account_key}"
        connector_id = f"google_drive:{account_key}"
        token = store.get(DRIVE_SERVICE, pending_account)
        store.set(DRIVE_SERVICE, account_id, token or {})
        store.delete(DRIVE_SERVICE, pending_account)
        store.delete(DRIVE_SERVICE, DRIVE_PENDING_ACCOUNT)
        repository.ensure_connector(connector_id, "google_drive", f"Google Drive ({email or account_key})", "CONNECTED")
        repository.ensure_connector_account(account_id, connector_id, account_key, "CONNECTED", f"keyring:{DRIVE_SERVICE}:{account_id}", {"scopes": DRIVE_SCOPES, "selection_type": "none", "file_ids": [], "folder_ids": [], "selected_items": []})
        with repository.connect() as db:
            db.execute("""UPDATE connector_accounts SET email_address=?,display_name=?,connected_at=CURRENT_TIMESTAMP,status='ACTIVE',updated_at=CURRENT_TIMESTAMP WHERE account_id=?""", (email, email or account_key, account_id))
        st.session_state.pop("gdrive_oauth", None)
        st.success("Google OAuth token exchange succeeded.")
        st.success(f"Google Drive account connected: {email or account_key}")
        st.query_params.clear()
    except Exception as error:
        st.error(f"Google OAuth token exchange failed: {type(error).__name__}: {error}")


def migrate_legacy_drive_account(repository: MetadataRepository, store: KeyringCredentialStore) -> dict:
    """LEGACY ONLY: move old google_drive:default rows to a real account id when identity is knowable."""
    legacy_token = store.get(DRIVE_SERVICE, DRIVE_ACCOUNT)
    if not legacy_token:
        return {"migrated": False, "reason": "no legacy token"}
    with repository.connect() as db:
        legacy = db.execute("""SELECT ca.*
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE ca.account_id=? AND ca.connector_id=? AND c.connector_type='google_drive'""", (DRIVE_CONNECTOR_ID, DRIVE_CONNECTOR_ID)).fetchone()
        if not legacy:
            return {"migrated": False, "reason": "no legacy account row"}
    try:
        client = oauth_client(store, DRIVE_ACCOUNT)
        profile = GoogleDriveConnector("google_drive:legacy-migration", token_provider=client.access_token).health_check().get("user", {})
    except Exception as error:
        return {"migrated": False, "reason": f"identity unavailable: {type(error).__name__}"}
    email = str(profile.get("emailAddress") or profile.get("email") or "").lower()
    account_key = email or str(profile.get("permissionId") or "").strip()
    if not account_key:
        return {"migrated": False, "reason": "profile has no stable account key"}
    account_id = f"google_drive:{account_key}"
    connector_id = account_id
    if account_id == DRIVE_CONNECTOR_ID:
        return {"migrated": False, "reason": "already legacy id"}
    scope = json.loads(legacy["scope_json"] or "{}")
    with repository.connect() as db:
        destination_sources = db.execute("SELECT COUNT(*) FROM source_items WHERE connector_id=?", (connector_id,)).fetchone()[0]
        if destination_sources:
            return {"migrated": False, "reason": "destination account already has source rows; manual merge required"}
    token = store.get(DRIVE_SERVICE, account_id) or legacy_token
    store.set(DRIVE_SERVICE, account_id, token)
    repository.ensure_connector(connector_id, "google_drive", f"Google Drive ({email or account_key})", "CONNECTED")
    repository.ensure_connector_account(account_id, connector_id, account_key, "CONNECTED", f"keyring:{DRIVE_SERVICE}:{account_id}", scope)
    with repository.connect() as db:
        db.execute("""UPDATE connector_accounts SET email_address=?,display_name=?,connected_at=COALESCE(connected_at,CURRENT_TIMESTAMP),status='ACTIVE',updated_at=CURRENT_TIMESTAMP
            WHERE account_id=?""", (email, email or account_key, account_id))
        db.execute("UPDATE source_items SET connector_id=? WHERE connector_id=?", (connector_id, DRIVE_CONNECTOR_ID))
        db.execute("UPDATE source_changes SET connector_id=? WHERE connector_id=?", (connector_id, DRIVE_CONNECTOR_ID))
        db.execute("UPDATE sync_runs SET connector_id=?,account_id=? WHERE connector_id=? OR account_id IN (?,?)", (connector_id, account_id, DRIVE_CONNECTOR_ID, DRIVE_ACCOUNT, DRIVE_CONNECTOR_ID))
        db.execute("UPDATE connectors SET status='DISCONNECTED',display_name='Google Drive legacy account',updated_at=CURRENT_TIMESTAMP WHERE connector_id=?", (DRIVE_CONNECTOR_ID,))
        db.execute("UPDATE connector_accounts SET auth_status='DISCONNECTED',status='DISCONNECTED',updated_at=CURRENT_TIMESTAMP WHERE account_id=?", (DRIVE_CONNECTOR_ID,))
    return {"migrated": True, "account_id": account_id}


def drive_accounts(repository: MetadataRepository) -> list[dict]:
    with repository.connect() as db:
        rows = db.execute("""SELECT ca.*,c.connector_type,c.display_name AS connector_display_name
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE c.connector_type='google_drive'
            ORDER BY COALESCE(ca.email_address,ca.account_identifier),ca.created_at""").fetchall()
    return [dict(row) for row in rows]


def drive_account_summary(repository: MetadataRepository, account: dict) -> dict:
    try:
        scope = json.loads(account.get("scope_json") or "{}")
    except json.JSONDecodeError:
        scope = {}
    with repository.connect() as db:
        last = db.execute("SELECT MAX(finished_at) FROM sync_runs WHERE connector_id=? AND account_id=?", (account["connector_id"], account["account_id"])).fetchone()[0]
    return {"selected": len(scope.get("file_ids") or []) + len(scope.get("folder_ids") or []), "last_sync": last}


def _render_picker(client: GoogleOAuthClient, selected_count: int = 0, account_id: str = DRIVE_ACCOUNT) -> dict | None:
    api_key = google_setting("GOOGLE_PICKER_API_KEY")
    app_id = google_setting("GOOGLE_PICKER_APP_ID") or google_setting("GOOGLE_CLOUD_PROJECT_NUMBER")
    if not api_key or not app_id:
        st.info("Google Picker needs GOOGLE_PICKER_API_KEY and GOOGLE_PICKER_APP_ID/GOOGLE_CLOUD_PROJECT_NUMBER. Manual explicit ID entry is available for the small smoke test.")
        return
    try:
        access_token = client.access_token()
    except Exception as error:
        st.warning(f"Picker unavailable until token refresh succeeds: {error}")
        return
    st.caption("Choose or change Drive files and folders. Secrets and tokens are not displayed.")
    return _drive_picker_component(
        developerKey=api_key,
        appId=app_id,
        oauthToken=access_token,
        existingSelectionCount=selected_count,
        maxSelectedItems=MAX_DRIVE_SELECTION_ITEMS,
        key=f"google_drive_picker_{account_id}",
        default={"selected": [], "cancelled": False, "error": None},
    )


def _render_drive_promotion_controls(repository: MetadataRepository, client: GoogleOAuthClient) -> None:
    rows=_drive_processing_queue_rows(repository)
    st.subheader("Processing")
    st.write(f"Queued for processing: {len(rows)}")
    if not rows:
        st.caption("No active selected Drive items are ready for processing.")
        return
    st.caption("Select Drive items to extract text or build a full local index. Images run OCR only when processed here; PDFs use selective OCR automatically for image-only pages.")
    selected=[]
    for row in rows:
        cols=st.columns([0.45,2.6,1.2,1.4,1.2,1.1,1.2])
        if cols[0].checkbox("",key=f"queue_select_{row['source_item_id']}"):
            selected.append(row["source_item_id"])
        cols[1].write(row["filename"])
        cols[2].write(row["source"])
        cols[3].write(f"{row['current_state']} -> {row['target_state']}")
        cols[4].write(row["ocr_needed"])
        cols[5].write(row["privacy"])
        cols[6].write(row["status"])
    action_cols=st.columns([1,1,3])
    process_selected=action_cols[0].button("Process Selected",disabled=not selected)
    process_all=action_cols[1].button("Process All Ready Items",disabled=not rows)
    if process_selected or process_all:
        ids=selected if process_selected else [row["source_item_id"] for row in rows]
        with st.spinner(f"Processing {len(ids)} Drive item(s) locally..."):
            report=_process_drive_queue_items(repository,client,ids, account["connector_id"])
        st.session_state["last_drive_processing_run"]=report
    report=st.session_state.get("last_drive_processing_run")
    if report:
        st.write(f"Processed: {report['processed']}")
        st.write(f"Fully indexed: {report['fully_indexed']}")
        st.write(f"Needs review: {report['needs_review']}")
        st.write(f"Incomplete: {report['incomplete']}")
        st.write(f"Failed: {report['failed']}")
        st.write(f"New chunks: {report['new_chunks']}")
        st.write(f"New embeddings: {report['new_embeddings']}")
        st.dataframe(report["items"],use_container_width=True,hide_index=True)


def _default_embedding_provider():
    try:
        return SentenceTransformerProvider()
    except Exception as error:
        st.warning(f"Could not load the local sentence-transformer; using offline fallback. {error}")
        return HashEmbeddingProvider()


def _drive_processing_queue_rows(repository:MetadataRepository)->list[dict]:
    with repository.connect() as db:
        rows=db.execute("""SELECT si.source_item_id,si.connector_id,si.external_id,si.display_name,si.mime_type,si.extension,si.size_bytes,si.privacy_level,si.processing_level,si.progressive_state,si.scope_status,
                   COALESCE(ca.email_address,ca.display_name,ca.account_identifier,ca.account_id,'') AS account_label
            FROM source_items si LEFT JOIN connector_accounts ca ON ca.connector_id=si.connector_id
            WHERE si.connector_type='google_drive' AND si.scope_status='ACTIVE_SCOPE' AND si.is_folder=0
            ORDER BY si.display_name""").fetchall()
    queue=[]
    for row in rows:
        if row["processing_level"]=="FULL_INDEX" and row["progressive_state"]=="FULLY_INDEXED":
            continue
        if support_status(row["extension"] or "")!="SUPPORTED":
            continue
        current=row["progressive_state"] or row["processing_level"]
        queue.append({
            "source_item_id": row["source_item_id"],
            "connector_id": row["connector_id"],
            "drive_id": row["external_id"],
            "filename": row["display_name"],
            "source": "Google Drive",
            "type": row["extension"] or row["mime_type"] or "(unknown)",
            "current_state": current,
            "target_state": "FULL_INDEX",
            "ocr_needed": _ocr_mode_for_extension(row["extension"] or ""),
            "privacy": row["privacy_level"],
            "status": "Ready",
            "account_label": row["account_label"],
        })
    return queue


def _ocr_mode_for_extension(extension:str)->str:
    ext=extension.lower()
    if ext in DRIVE_IMAGE_EXTENSIONS: return "yes"
    if ext==".pdf": return "selective"
    return "no"


def _process_drive_queue_items(repository:MetadataRepository,client:GoogleOAuthClient,source_item_ids:list[str],connector_id:str)->dict:
    provider=_default_embedding_provider()
    connector=GoogleDriveConnector(connector_id, token_provider=client.access_token)
    return _process_queue_with_connector(repository,connector,source_item_ids,provider)


def _process_queue_with_connector(repository:MetadataRepository,connector,source_item_ids:list[str],provider,parser_registry_factory=None)->dict:
    service=PromotionService(repository)
    parser_registry_factory=parser_registry_factory or (lambda is_image: ParserRegistry(image_ocr=is_image))
    items=[]; fully_indexed=needs_review=incomplete=failed=new_chunks=new_embeddings=0
    for source_item_id in source_item_ids:
        with repository.connect() as db:
            row=db.execute("SELECT * FROM source_items WHERE source_item_id=?",(source_item_id,)).fetchone()
        if row is None:
            failed+=1; items.append({"filename":source_item_id,"status":"FAILED","failure":"missing source item"}); continue
        is_image=(row["extension"] or "").lower() in DRIVE_IMAGE_EXTENSIONS
        before=_drive_processing_counts(repository,source_item_id)
        try:
            result=service.promote_source_item(connector,source_item_id,"FULL_INDEX",parser_registry_factory(is_image),provider,image_ocr_enabled=is_image)
            after=_drive_processing_counts(repository,source_item_id)
            details=_drive_item_processing_details(repository,source_item_id)
            category,reason=_result_category("FULL_INDEX",details,result)
            fully_indexed+=1 if category=="FULLY_INDEXED" else 0
            needs_review+=1 if category=="NEEDS_REVIEW" else 0
            incomplete+=1 if category=="INCOMPLETE" else 0
            failed+=1 if category=="FAILED" else 0
            new_chunks+=int(result.get("chunks",0) or 0); new_embeddings+=int(result.get("embedded",0) or 0)
            items.append({
                "filename": row["display_name"],
                "target": "FULL_INDEX",
                "downloaded bytes": result.get("download_bytes",0),
                "parser/OCR provider": details["provider"],
                "sections": after["target_sections"],
                "chunks": int(result.get("chunks",0) or 0),
                "embeddings": int(result.get("embedded",0) or 0),
                "final state": details["state"],
                "result category": category,
                "reason": reason,
            })
        except Exception as error:
            failed+=1
            items.append({"filename":row["display_name"],"target":"FULL_INDEX","downloaded bytes":0,"parser/OCR provider":"","sections":0,"chunks":0,"embeddings":0,"final state":"FAILED","result category":"FAILED","reason":f"{type(error).__name__}: {error}"})
    return {"processed":len(source_item_ids),"fully_indexed":fully_indexed,"needs_review":needs_review,"incomplete":incomplete,"failed":failed,"new_chunks":new_chunks,"new_embeddings":new_embeddings,"items":items}


def _drive_item_processing_details(repository:MetadataRepository,source_item_id:str)->dict:
    with repository.connect() as db:
        source_row=db.execute("SELECT document_id,progressive_state FROM source_items WHERE source_item_id=?",(source_item_id,)).fetchone()
        document_id=source_row["document_id"] if source_row else None
        if not document_id: return {"provider":"","state":"FAILED","parse_job":"","sections":0,"chunks":0,"embeddings":0}
        parsed=db.execute("SELECT parser_name,parser_version FROM parsed_documents WHERE document_id=?",(document_id,)).fetchone() if _table_exists(db,"parsed_documents") else None
        ocr=db.execute("SELECT ocr_provider,ocr_model_version,ocr_state FROM document_sections WHERE document_id=? AND ocr_provider IS NOT NULL ORDER BY section_index LIMIT 1",(document_id,)).fetchone() if _table_exists(db,"document_sections") else None
        job=db.execute("SELECT status,last_error FROM processing_jobs WHERE document_id=? AND job_type='PARSE'",(document_id,)).fetchone()
        sections=db.execute("SELECT COUNT(*) FROM document_sections WHERE document_id=?",(document_id,)).fetchone()[0] if _table_exists(db,"document_sections") else 0
        chunks=db.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?",(document_id,)).fetchone()[0] if _table_exists(db,"chunks") else 0
        embeddings=db.execute("SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id) WHERE c.document_id=?",(document_id,)).fetchone()[0] if _table_exists(db,"embeddings") else 0
    provider=""
    if ocr: provider=f"{ocr['ocr_provider']} {ocr['ocr_model_version'] or ''}".strip()
    elif parsed: provider=f"{parsed['parser_name']} {parsed['parser_version']}".strip()
    return {"provider":provider,"state":source_row["progressive_state"] if source_row else "UNKNOWN","parse_job":job["status"] if job else "NONE","parse_error":job["last_error"] if job else None,"sections":sections,"chunks":chunks,"embeddings":embeddings}


def _result_category(target_level:str,details:dict,result:dict)->tuple[str,str]:
    state=details.get("state") or "UNKNOWN"
    if state=="FAILED":
        return "FAILED", result.get("reason") or details.get("parse_error") or "processing failed"
    if state in ("LOW_CONFIDENCE","NEEDS_REVIEW"):
        return "NEEDS_REVIEW", "OCR/text quality gate blocked trusted indexing"
    if target_level=="FULL_INDEX" and state=="FULLY_INDEXED":
        return "FULLY_INDEXED", ""
    if target_level=="FULL_INDEX":
        return "INCOMPLETE", f"Requested FULL_INDEX but final state is {state}; parse job={details.get('parse_job')}, sections={details.get('sections')}, chunks={details.get('chunks')}, embeddings={details.get('embeddings')}"
    return "FULLY_INDEXED", ""


def _drive_processing_counts(repository:MetadataRepository,source_item_id:str)->dict:
    with repository.connect() as db:
        row=db.execute("SELECT document_id FROM source_items WHERE source_item_id=?",(source_item_id,)).fetchone()
        document_id=row["document_id"] if row else None
        return {
            "target_document_id": document_id,
            "drive_full_index_items": db.execute("SELECT COUNT(*) FROM source_items WHERE connector_type='google_drive' AND processing_level='FULL_INDEX'").fetchone()[0],
            "drive_parsed_documents": db.execute("""SELECT COUNT(DISTINCT s.document_id) FROM source_items s JOIN parsed_documents p ON p.document_id=s.document_id
                WHERE s.connector_type='google_drive'""").fetchone()[0] if _table_exists(db,"parsed_documents") else 0,
            "target_chunks": db.execute("SELECT COUNT(*) FROM chunks WHERE document_id=?",(document_id,)).fetchone()[0] if document_id and _table_exists(db,"chunks") else 0,
            "target_embeddings": db.execute("""SELECT COUNT(*) FROM embeddings e JOIN chunks c USING(chunk_id) WHERE c.document_id=?""",(document_id,)).fetchone()[0] if document_id and _table_exists(db,"embeddings") else 0,
            "target_sections": db.execute("SELECT COUNT(*) FROM document_sections WHERE document_id=?",(document_id,)).fetchone()[0] if document_id and _table_exists(db,"document_sections") else 0,
        }


def _table_exists(db,name:str)->bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",(name,)).fetchone() is not None


def _selection_rows(selected_items:list[dict],selected_files:list[str],selected_folders:list[str])->list[dict]:
    by_id={item.get("id"):item for item in selected_items if item.get("id")}
    rows=[]
    for drive_id in selected_folders:
        item=by_id.get(drive_id,{})
        rows.append({"Name":item.get("name") or "(selected folder)","Type":"folder","Drive ID":drive_id})
    for drive_id in selected_files:
        item=by_id.get(drive_id,{})
        rows.append({"Name":item.get("name") or "(selected file)","Type":item.get("mimeType") or item.get("type") or "file","Drive ID":drive_id})
    return rows


def _merge_picker_selection(selected_items:list[dict],selected_files:list[str],selected_folders:list[str],picked:list[dict])->tuple[list[dict],list[str],list[str]]:
    items={item.get("id"):item for item in selected_items if item.get("id")}
    files=list(selected_files)
    folders=list(selected_folders)
    for item in picked:
        drive_id=item.get("id")
        if not drive_id: continue
        normalized={"id":drive_id,"name":item.get("name") or "","mimeType":item.get("mimeType") or "","type":item.get("type") or "","isFolder":bool(item.get("isFolder"))}
        items[drive_id]=normalized
        target=folders if normalized["isFolder"] else files
        if drive_id not in target:
            target.append(drive_id)
    return list(items.values()),files,folders


def _remove_selected_item(selected_items:list[dict],selected_files:list[str],selected_folders:list[str],drive_id:str)->tuple[list[dict],list[str],list[str]]:
    return [item for item in selected_items if item.get("id") != drive_id],[fid for fid in selected_files if fid != drive_id],[fid for fid in selected_folders if fid != drive_id]


def _would_exceed_selection_limit(selected_items:list[dict],picked:list[dict],limit:int=MAX_DRIVE_SELECTION_ITEMS)->bool:
    selected_ids={item.get("id") for item in selected_items if item.get("id")}
    picked_ids={item.get("id") for item in picked if item.get("id")}
    return len(selected_ids | picked_ids) > limit


def _initialize_drive_selection_draft(selected_items:list[dict],selected_files:list[str],selected_folders:list[str],prefix:str="gdrive")->None:
    if f"{prefix}_selection_items" not in st.session_state:
        _set_drive_selection_draft(selected_items, selected_files, selected_folders, prefix)


def _set_drive_selection_draft(selected_items:list[dict],selected_files:list[str],selected_folders:list[str],prefix:str="gdrive")->None:
    st.session_state[f"{prefix}_selection_items"]=list(selected_items)
    st.session_state[f"{prefix}_selection_files"]=list(selected_files)
    st.session_state[f"{prefix}_selection_folders"]=list(selected_folders)


def _save_drive_selection(repository:MetadataRepository,account_id_or_items,selected_items:list[dict]|None=None,selected_files:list[str]|None=None,selected_folders:list[str]|None=None)->None:
    if isinstance(account_id_or_items, str):
        account_id = account_id_or_items
        items = selected_items or []
        files = selected_files or []
        folders = selected_folders or []
    else:
        # LEGACY ONLY: old tests/tools called this helper with selection data only.
        account_id = "google_drive:default"
        items = account_id_or_items or []
        files = selected_items or []
        folders = selected_files or []
    repository.update_connector_scope(account_id,{"scopes":DRIVE_SCOPES,"file_ids":files,"folder_ids":folders,"selected_items":items,"selection_type":"explicit_user_selection" if files or folders else "none"})


def _safe_authorization_url(url: str) -> str:
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    safe_params = {
        "client_id": "***" if params.get("client_id") else None,
        "redirect_uri": params.get("redirect_uri", [""])[0],
        "response_type": params.get("response_type", [""])[0],
        "scope": params.get("scope", [""])[0],
        "access_type": params.get("access_type", [""])[0],
        "prompt": params.get("prompt", [""])[0],
        "code_challenge": "***" if params.get("code_challenge") else None,
        "code_challenge_method": params.get("code_challenge_method", [""])[0],
        "state": "***" if params.get("state") else None,
    }
    rendered = "&".join(f"{key}={value}" for key, value in safe_params.items() if value)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{rendered}"


def _query_value(query, name: str) -> str | None:
    value = query.get(name)
    if isinstance(value, list):
        return value[0] if value else None
    return value


def _pending_oauth(store: KeyringCredentialStore) -> dict | None:
    pending = st.session_state.get("gdrive_oauth")
    if pending:
        return pending
    return store.get(DRIVE_SERVICE, DRIVE_PENDING_ACCOUNT)
