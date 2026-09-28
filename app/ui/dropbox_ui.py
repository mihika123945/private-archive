from __future__ import annotations

import json
from urllib.parse import parse_qs, urlparse

import streamlit as st

from app.connectors.credentials import KeyringCredentialStore
from app.connectors.base import ConnectorScope
from app.connectors.dropbox import DropboxConnector
from app.connectors.dropbox_config import DROPBOX_NOT_CONFIGURED_MESSAGE, load_dropbox_oauth_config
from app.connectors.dropbox_oauth import (
    DROPBOX_KEYRING_SERVICE,
    DROPBOX_SCOPES,
    DropboxOAuthClient,
    credential_write_diagnostic,
    delete_dropbox_token,
    dropbox_refresh_username,
    store_dropbox_token,
    validate_dropbox_token_response,
    validate_windows_keyring_roundtrip,
)
from app.database import MetadataRepository
from app.ingestion.connectors import ConnectorSyncService
from app.ingestion.capabilities import support_status
from app.ingestion.policy import IngestionPolicy, ProcessingBudget, ProcessingLevel, PrivacyLevel


DROPBOX_SERVICE = DROPBOX_KEYRING_SERVICE
DROPBOX_PENDING_ACCOUNT = "dropbox:oauth_pending"
DROPBOX_CONNECTOR_TYPE = "dropbox"


def render_dropbox_panel(repository: MetadataRepository) -> None:
    st.subheader("Dropbox")
    config = load_dropbox_oauth_config()
    if not config.is_configured:
        st.info(DROPBOX_NOT_CONFIGURED_MESSAGE)
        return
    try:
        store = KeyringCredentialStore()
    except RuntimeError as error:
        st.warning(str(error))
        return
    _handle_callback(repository, store, config)
    accounts = dropbox_accounts(repository)
    if accounts:
        st.write("Connected accounts")
        for account in accounts:
            cols = st.columns([2.5, 1.2, 1])
            cols[0].write(account["email_address"] or account["account_identifier"])
            cols[1].write(account["auth_status"])
            if cols[2].button("Disconnect", key=f"dropbox_disconnect_{account['account_id']}"):
                delete_dropbox_token(store, account["account_id"])
                with repository.connect() as db:
                    db.execute("UPDATE connector_accounts SET auth_status='DISCONNECTED',status='DISCONNECTED',updated_at=CURRENT_TIMESTAMP WHERE account_id=?", (account["account_id"],))
                    db.execute("UPDATE connectors SET status='DISCONNECTED',updated_at=CURRENT_TIMESTAMP WHERE connector_id=?", (account["connector_id"],))
                st.success("Dropbox account disconnected.")
                st.rerun()
    else:
        st.write("Status: Not connected")

    if st.button("+ Connect another Dropbox account" if accounts else "Connect Dropbox"):
        try:
            client = _oauth_client(store, DROPBOX_PENDING_ACCOUNT, config)
            session = client.begin()
            pending = {"state": session.state, "authorization_url": session.authorization_url}
            store.set(DROPBOX_SERVICE, DROPBOX_PENDING_ACCOUNT, pending)
            st.session_state["dropbox_oauth"] = pending
            print(f"Dropbox OAuth authorization URL generated: {_safe_authorization_url(session.authorization_url)}")
        except Exception as error:
            st.error(f"Could not generate Dropbox authorization URL: {type(error).__name__}: {error}")
    pending = st.session_state.get("dropbox_oauth") or store.get(DROPBOX_SERVICE, DROPBOX_PENDING_ACCOUNT)
    if pending and pending.get("authorization_url"):
        st.success("Dropbox authorization URL is ready.")
        st.link_button("Authorize Dropbox", pending["authorization_url"])
        st.info("After approving Dropbox read-only access, return to this Streamlit tab.")

    connected = [account for account in dropbox_accounts(repository) if account["auth_status"] == "CONNECTED"]
    if connected:
        options = [account["account_id"] for account in connected]
        labels = {account["account_id"]: account["email_address"] or account["account_identifier"] for account in connected}
        selected_account_id = st.selectbox("Browse Dropbox account", options, format_func=lambda account_id: labels[account_id])
        account = next(a for a in connected if a["account_id"] == selected_account_id)
        _render_browser(repository, store, config, account)


def dropbox_accounts(repository: MetadataRepository) -> list[dict]:
    with repository.connect() as db:
        rows = db.execute("""SELECT ca.*,c.connector_type,c.display_name AS connector_display_name
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE c.connector_type=?
            ORDER BY COALESCE(ca.email_address,ca.account_identifier),ca.created_at""", (DROPBOX_CONNECTOR_TYPE,)).fetchall()
    return [dict(row) for row in rows]


def selected_dropbox_folders(repository: MetadataRepository, account_id: str) -> list[dict]:
    return [item for item in selected_dropbox_items(repository, account_id) if item.get("type") == "FOLDER"]


def selected_dropbox_items(repository: MetadataRepository, account_id: str) -> list[dict]:
    row = repository.connector_account(account_id)
    if not row:
        return []
    try:
        scope = json.loads(row["scope_json"] or "{}")
    except json.JSONDecodeError:
        return []
    if scope.get("selected_items"):
        return [normalize_dropbox_selection_item(item) for item in scope.get("selected_items") or []]
    folders = [
        normalize_dropbox_selection_item({**item, "type": "FOLDER"})
        for item in scope.get("selected_folders") or []
    ]
    files = [
        normalize_dropbox_selection_item({**item, "type": "FILE"})
        for item in scope.get("selected_files") or []
    ]
    return merge_dropbox_selection([], folders + files)


def save_dropbox_selection(repository: MetadataRepository, account: dict, selected_items: list[dict]) -> None:
    items = merge_dropbox_selection([], selected_items)
    folders = [item for item in items if item.get("type") == "FOLDER"]
    files = [item for item in items if item.get("type") == "FILE"]
    scope = {
        "scopes": DROPBOX_SCOPES,
        "selection_type": "explicit_user_selection" if items else "none",
        "selected_items": items,
        "selected_folders": folders,
        "selected_files": files,
        "folder_ids": [value for item in folders for value in (item["id"], item.get("path_lower")) if value],
        "file_ids": [value for item in files for value in (item["id"], item.get("path_lower")) if value],
    }
    repository.update_connector_scope(account["account_id"], scope)


def _render_browser(repository: MetadataRepository, store: KeyringCredentialStore, config, account: dict) -> None:
    st.subheader("Choose Dropbox files / folders")
    path_key = f"dropbox_path_{account['account_id']}"
    cursor_key = f"dropbox_cursor_{account['account_id']}"
    history_key = f"dropbox_cursor_history_{account['account_id']}"
    basket_key = f"dropbox_selection_basket_{account['account_id']}"
    current_path = st.session_state.get(path_key, "")
    _initialize_dropbox_selection_basket(repository, account["account_id"], basket_key)
    connector = _connector_for_account(store, config, account)
    st.write("Dropbox picker")
    st.caption("Browse one folder at a time. Selected folders include descendants during a future metadata sync; nothing is downloaded or indexed here.")
    nav_cols = st.columns([1, 4, 1])
    if nav_cols[0].button("Back", disabled=current_path in {"", "/"}, key=f"dropbox_up_{account['account_id']}"):
        st.session_state[path_key] = _parent_path(current_path)
        st.session_state[cursor_key] = None
        st.session_state[history_key] = []
        st.rerun()
    nav_cols[1].write(f"Current folder: {'/' if not current_path else current_path}")
    page_size = nav_cols[2].selectbox("Page size", [25, 50, 100], index=1, key=f"dropbox_page_size_{account['account_id']}")
    try:
        page = connector.list_folder_page(current_path, st.session_state.get(cursor_key), int(page_size))
    except Exception as error:
        st.error(f"Dropbox folder metadata failed: {type(error).__name__}: {error}")
        return
    entries = page.entries
    folders = [entry for entry in entries if entry.kind == "folder"]
    files = [entry for entry in entries if entry.kind == "file"]
    basket = st.session_state[basket_key]
    st.write("Folders")
    if not folders:
        st.caption("No folders on this page.")
    for entry in folders:
        cols = st.columns([3, 1, 1.2])
        cols[0].write(entry.name)
        if cols[1].button("Open", key=f"dropbox_open_{account['account_id']}_{entry.entry_id}"):
            st.session_state[path_key] = entry.path_lower
            st.session_state[cursor_key] = None
            st.session_state[history_key] = []
            st.rerun()
        folder_item = dropbox_item_from_entry(entry)
        included = included_by_selected_folder(folder_item, basket)
        if included:
            cols[2].caption(f"Already included through {included}")
        elif cols[2].button("Select folder", key=f"dropbox_select_folder_{account['account_id']}_{entry.entry_id}"):
            st.session_state[basket_key] = merge_dropbox_selection(basket, [folder_item])
            st.rerun()
    st.write("Files")
    if not files:
        st.caption("No files on this page.")
    selected_file_ids = []
    for entry in files:
        cols = st.columns([0.4, 3, 1.2, 1.4])
        file_item = dropbox_item_from_entry(entry)
        included = included_by_selected_folder(file_item, basket)
        disabled = bool(included)
        checked = cols[0].checkbox("", key=f"dropbox_file_checked_{account['account_id']}_{entry.entry_id}", disabled=disabled)
        if checked and not disabled:
            selected_file_ids.append(entry.entry_id)
        cols[1].write(entry.name)
        cols[2].write(_format_bytes(entry.size))
        cols[3].caption(f"Already included through {included}" if included else "")
    file_items = [dropbox_item_from_entry(entry) for entry in files if entry.entry_id in selected_file_ids]
    if st.button("Add selected files", disabled=not file_items, key=f"dropbox_add_files_{account['account_id']}"):
        st.session_state[basket_key] = merge_dropbox_selection(basket, file_items)
        st.rerun()
    page_cols = st.columns([1, 1, 3])
    history = list(st.session_state.get(history_key) or [])
    if page_cols[0].button("Previous", disabled=not history, key=f"dropbox_prev_{account['account_id']}"):
        st.session_state[cursor_key] = history.pop()
        st.session_state[history_key] = history
        st.rerun()
    if page_cols[1].button("Next", disabled=not page.has_more, key=f"dropbox_next_{account['account_id']}"):
        history.append(st.session_state.get(cursor_key))
        st.session_state[history_key] = history
        st.session_state[cursor_key] = page.cursor
        st.rerun()
    page_cols[2].caption(f"Showing {len(entries)} direct child item(s). Metadata only until Sync.")
    _render_dropbox_selection_basket(repository, account, basket_key)
    st.caption(f"File content bytes downloaded: {connector.content_downloads}. No parsing, chunks, embeddings, or Processing Queue work runs from this picker.")


def _render_dropbox_selection_basket(repository: MetadataRepository, account: dict, basket_key: str) -> None:
    basket = list(st.session_state.get(basket_key) or [])
    folders = [item for item in basket if item.get("type") == "FOLDER"]
    files = [item for item in basket if item.get("type") == "FILE"]
    st.subheader("Selected Dropbox items")
    st.write(f"Selected: {len(folders)} folders, {len(files)} files")
    st.caption("Estimated scope: metadata-only until Sync")
    if basket:
        for item in basket:
            label = item.get("path_display") or item.get("path_lower") or item.get("name") or item.get("id")
            cols = st.columns([1, 4, 1])
            cols[0].write(item.get("type", ""))
            cols[1].write(label)
            if cols[2].button("Remove", key=f"dropbox_remove_{account['account_id']}_{selection_identity(item)}"):
                st.session_state[basket_key] = [row for row in basket if selection_identity(row) != selection_identity(item)]
                st.rerun()
    else:
        st.info("No Dropbox files or folders selected yet.")
    action_cols = st.columns([1, 1, 3])
    if action_cols[0].button("Save selection", key=f"dropbox_save_selection_{account['account_id']}"):
        save_dropbox_selection(repository, account, basket)
        st.success("Dropbox selection saved.")
    confirm_clear = action_cols[1].checkbox("Confirm clear", key=f"dropbox_confirm_clear_{account['account_id']}")
    if action_cols[1].button("Clear selection", disabled=not confirm_clear, key=f"dropbox_clear_selection_{account['account_id']}"):
        st.session_state[basket_key] = []
        save_dropbox_selection(repository, account, [])
        st.warning("Dropbox selection cleared. Existing metadata records were not deleted.")
    if basket:
        max_files = st.number_input("Max Dropbox metadata items per sync", min_value=1, value=100, key=f"dropbox_max_sync_{account['account_id']}")
        if st.button("Sync Dropbox", key=f"dropbox_sync_{account['account_id']}"):
            with st.spinner("Syncing Dropbox metadata for selected files and folders..."):
                metrics = sync_dropbox_selection(repository, account, basket, max_files=int(max_files))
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


def _initialize_dropbox_selection_basket(repository: MetadataRepository, account_id: str, basket_key: str) -> None:
    if basket_key not in st.session_state:
        st.session_state[basket_key] = selected_dropbox_items(repository, account_id)


def sync_dropbox_selection(repository: MetadataRepository, account: dict, selected_items: list[dict], max_files: int = 100):
    config = load_dropbox_oauth_config()
    store = KeyringCredentialStore()
    connector = _connector_for_account(store, config, account)
    scope = ConnectorScope(metadata={"selected_items": json.dumps(merge_dropbox_selection([], selected_items))})
    policy = IngestionPolicy(processing_level=ProcessingLevel.METADATA_ONLY, privacy_level=PrivacyLevel.LOCAL_ONLY)
    budget = ProcessingBudget(max_files_per_sync=max_files)
    metrics = ConnectorSyncService(repository, policy=policy, budget=budget).sync(connector, scope, account["account_id"])
    mark_dropbox_items_ready_for_processing(repository, account["connector_id"])
    return metrics


def mark_dropbox_items_ready_for_processing(repository: MetadataRepository, connector_id: str) -> int:
    with repository.connect() as db:
        rows = db.execute("""SELECT source_item_id,extension FROM source_items
            WHERE connector_id=? AND connector_type='dropbox' AND is_folder=0 AND is_deleted=0""", (connector_id,)).fetchall()
        ready = [row["source_item_id"] for row in rows if support_status(row["extension"] or "") == "SUPPORTED"]
        for source_item_id in ready:
            db.execute("""UPDATE source_items
                SET processing_level='FULL_INDEX',progressive_state='DISCOVERED',last_seen=CURRENT_TIMESTAMP
                WHERE source_item_id=? AND progressive_state IN ('DISCOVERED','METADATA_INDEXED')""", (source_item_id,))
            db.execute("""UPDATE document_sources
                SET processing_level='FULL_INDEX',progressive_state='DISCOVERED'
                WHERE source_item_id=? AND progressive_state IN ('DISCOVERED','METADATA_INDEXED')""", (source_item_id,))
    return len(ready)


def dropbox_item_from_entry(entry) -> dict:
    item_type = "FOLDER" if entry.kind == "folder" else "FILE"
    return normalize_dropbox_selection_item({
        "id": entry.entry_id,
        "path_lower": entry.path_lower,
        "path_display": entry.path_lower,
        "name": entry.name,
        "type": item_type,
    })


def normalize_dropbox_selection_item(item: dict) -> dict:
    item_type = str(item.get("type") or item.get("kind") or "").upper()
    if item_type == "FOLDER" or item.get("is_folder"):
        item_type = "FOLDER"
    elif item_type == "FILE" or item_type == "FILE_METADATA":
        item_type = "FILE"
    else:
        item_type = "FOLDER" if item.get(".tag") == "folder" else "FILE"
    path_lower = str(item.get("path_lower") or item.get("path_display") or "").lower()
    path_display = str(item.get("path_display") or item.get("path_lower") or path_lower)
    name = str(item.get("name") or path_display.strip("/").split("/")[-1] or path_display or item.get("id") or "")
    return {
        "id": str(item.get("id") or item.get("entry_id") or path_lower or name),
        "path_lower": path_lower,
        "path_display": path_display,
        "name": name,
        "type": item_type,
    }


def merge_dropbox_selection(existing: list[dict], additions: list[dict]) -> list[dict]:
    selected = [normalize_dropbox_selection_item(item) for item in existing]
    for raw in additions:
        item = normalize_dropbox_selection_item(raw)
        if included_by_selected_folder(item, selected):
            continue
        if item["type"] == "FOLDER":
            selected = [
                row for row in selected
                if selection_identity(row) == selection_identity(item) or not _is_same_or_descendant(row.get("path_lower", ""), item.get("path_lower", ""))
            ]
        selected = [row for row in selected if selection_identity(row) != selection_identity(item)]
        selected.append(item)
    return selected


def included_by_selected_folder(item: dict, selected_items: list[dict]) -> str | None:
    path = item.get("path_lower") or ""
    for selected in selected_items:
        if selected.get("type") != "FOLDER":
            continue
        folder_path = selected.get("path_lower") or ""
        if selection_identity(selected) == selection_identity(item):
            return None
        if _is_same_or_descendant(path, folder_path):
            return selected.get("path_display") or folder_path or selected.get("name")
    return None


def selection_identity(item: dict) -> str:
    return str(item.get("id") or item.get("path_lower") or item.get("path_display") or item.get("name"))


def _is_same_or_descendant(path: str, folder_path: str) -> bool:
    path = (path or "").rstrip("/").lower()
    folder_path = (folder_path or "").rstrip("/").lower()
    if not folder_path:
        return bool(path)
    return path == folder_path or path.startswith(folder_path + "/")


def _handle_callback(repository: MetadataRepository, store: KeyringCredentialStore, config) -> None:
    query = st.query_params
    code = _query_value(query, "code")
    state = _query_value(query, "state")
    error = _query_value(query, "error")
    pending = st.session_state.get("dropbox_oauth") or store.get(DROPBOX_SERVICE, DROPBOX_PENDING_ACCOUNT)
    if error and pending:
        st.error(f"Dropbox OAuth callback received with error: {error}")
        return
    if not code or not pending:
        return
    if not oauth_state_matches(pending, state):
        st.error("Dropbox OAuth state mismatch. Please retry the connection.")
        return
    st.info("Stage 1: Dropbox authorization code received.")
    pending_account = f"pending:{state}"
    token = None
    normalized = None
    try:
        exchange_client = _oauth_client(store, pending_account, config)
        token = exchange_client.exchange_code(code)
        st.success("Stage 2: Dropbox code exchanged.")
    except Exception as error:
        st.error(f"Dropbox code exchange failed: {type(error).__name__}: {error}")
        return
    try:
        normalized = validate_dropbox_token_response(token)
        st.success("Stage 3: Dropbox token response validated.")
        refresh_diag = credential_write_diagnostic("Dropbox refresh token", normalized["refresh_token"])
        access_diag = credential_write_diagnostic("Dropbox access token", normalized["access_token"])
        st.caption(f"{refresh_diag['logical_name']}: type={refresh_diag['type']}; length={refresh_diag['length']}")
        st.caption(f"{access_diag['logical_name']}: type={access_diag['type']}; length={access_diag['length']}; persisted=NO")
    except Exception as error:
        st.error(f"Dropbox token response validation failed: {type(error).__name__}: {error}")
        return
    try:
        synthetic = validate_windows_keyring_roundtrip(store, len(normalized["refresh_token"]))
        st.caption(f"Windows synthetic keyring write: {'PASS' if synthetic['write'] else 'FAIL'}")
        st.caption(f"Windows synthetic keyring read: {'PASS' if synthetic['read'] else 'FAIL'}")
        st.caption(f"Windows synthetic keyring delete: {'PASS' if synthetic['delete'] else 'FAIL'}")
    except Exception as error:
        st.error(f"Dropbox authorization succeeded, but Windows could not securely save the connection: synthetic keyring test failed: {type(error).__name__}: {error}")
        return
    try:
        profile = DropboxConnector("dropbox:pending", token_provider=lambda: normalized["access_token"]).current_account()
        st.success("Stage 5: Dropbox account profile verified.")
    except Exception as error:
        st.error(f"Dropbox account verification failed: {type(error).__name__}: {error}")
        return
    try:
        dropbox_account_id = str(profile.get("account_id") or "")
        email = str(profile.get("email") or "").lower()
        display_name = str(profile.get("display_name") or email or dropbox_account_id)
        if not dropbox_account_id:
            raise RuntimeError("Dropbox profile did not return an account ID.")
        account_id = f"dropbox:{dropbox_account_id}"
        connector_id = f"dropbox:{dropbox_account_id}"
        credential_name = dropbox_refresh_username(account_id)
        st.caption(f"Exact credential write: Dropbox refresh token -> service={DROPBOX_SERVICE}; username={credential_name}; type=str; length={len(normalized['refresh_token'])}")
        store_dropbox_token(store, account_id, normalized)
        store.delete(DROPBOX_SERVICE, DROPBOX_PENDING_ACCOUNT)
        repository.ensure_connector(connector_id, DROPBOX_CONNECTOR_TYPE, f"Dropbox ({email or display_name})", "CONNECTED")
        repository.ensure_connector_account(account_id, connector_id, dropbox_account_id, "CONNECTED", f"keyring:{DROPBOX_SERVICE}:{account_id}", {"scopes": DROPBOX_SCOPES, "selected_folders": []})
        with repository.connect() as db:
            db.execute("""UPDATE connector_accounts SET email_address=?,display_name=?,connected_at=CURRENT_TIMESTAMP,status='ACTIVE',updated_at=CURRENT_TIMESTAMP WHERE account_id=?""", (email, display_name, account_id))
        st.session_state.pop("dropbox_oauth", None)
        st.success("Stage 6: Dropbox connector account persisted.")
        st.success(f"Dropbox account connected: {email or display_name}")
        st.query_params.clear()
    except Exception as error:
        st.error(f"Dropbox authorization succeeded, but Windows could not securely save the connection: {type(error).__name__}: {error}")


def _oauth_client(store: KeyringCredentialStore, account: str, config) -> DropboxOAuthClient:
    return DropboxOAuthClient(config.app_key, config.app_secret, config.redirect_uri, store, DROPBOX_SERVICE, account, DROPBOX_SCOPES)


def _connector_for_account(store: KeyringCredentialStore, config, account: dict) -> DropboxConnector:
    client = _oauth_client(store, account["account_id"], config)
    return DropboxConnector(account["connector_id"], token_provider=client.access_token, account_email=account.get("email_address"))


def _query_value(query, name: str) -> str | None:
    value = query.get(name)
    if isinstance(value, list):
        return value[0] if value else None
    return value


def oauth_state_matches(pending: dict | None, state: str | None) -> bool:
    return bool(pending and state and state == pending.get("state"))


def _safe_authorization_url(url: str) -> str:
    parsed = urlparse(url)
    params = parse_qs(parsed.query)
    safe_params = {
        "client_id": "***" if params.get("client_id") else None,
        "redirect_uri": params.get("redirect_uri", [""])[0],
        "response_type": params.get("response_type", [""])[0],
        "token_access_type": params.get("token_access_type", [""])[0],
        "scope": params.get("scope", [""])[0],
        "state": "***" if params.get("state") else None,
    }
    rendered = "&".join(f"{key}={value}" for key, value in safe_params.items() if value)
    return f"{parsed.scheme}://{parsed.netloc}{parsed.path}?{rendered}"


def _parent_path(path: str) -> str:
    if not path or path == "/":
        return ""
    return "/".join(path.rstrip("/").split("/")[:-1])


def _format_bytes(value: int | None) -> str:
    if value is None:
        return ""
    units = ["B", "KB", "MB", "GB"]
    amount = float(value)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:.1f} {unit}" if unit != "B" else f"{int(amount)} B"
        amount /= 1024
