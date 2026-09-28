from __future__ import annotations

import json
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import streamlit as st

from app.connectors.credentials import KeyringCredentialStore
from app.connectors.gmail import GmailConnector
from app.connectors.gmail_policy import GmailAccessPolicy, base_query, category_queries
from app.connectors.google_config import google_setting
from app.connectors.google_oauth import GoogleOAuthClient
from app.database import MetadataRepository
from app.ingestion.connectors import ConnectorSyncService
from app.ingestion.policy import IngestionPolicy, ProcessingBudget, ProcessingLevel, PrivacyLevel

GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
GMAIL_SERVICE = "local_archive_rag_gmail"
GMAIL_PENDING_ACCOUNT = "gmail:oauth_pending"
GMAIL_CONNECTOR_TYPE = "gmail"
GMAIL_CATEGORY_LABELS = {
    "PERSONAL": "Personal",
    "FINANCIAL": "Financial",
    "JOB_CAREER": "Job / Career",
    "SOCIAL": "Social",
    "PROMOTIONS": "Promotions",
    "UPDATES": "Updates",
    "FORUMS": "Forums",
    "OTHER_CUSTOM": "Other / Custom",
}
CONTENT_ACCESS_LABELS = {
    "metadata_only": "Metadata only",
    "email_body": "Email body",
    "attachments_only": "Attachments only",
    "email_body_attachments": "Email body + attachments",
}


def render_gmail_panel(repository: MetadataRepository) -> None:
    st.subheader("Gmail")
    try:
        store = KeyringCredentialStore()
    except RuntimeError as error:
        st.warning(str(error))
        return
    client = _pending_oauth_client(store)
    if client is None:
        st.info("Set GOOGLE_OAUTH_CLIENT_ID before connecting Gmail.")
        return

    _handle_callback(repository, store)
    accounts = gmail_accounts(repository)
    if accounts:
        st.write("Connected accounts")
        for account in accounts:
            cols = st.columns([2.5, 1.2, 1])
            cols[0].write(account["email_address"] or account["account_identifier"])
            cols[1].write(account["auth_status"])
            if cols[2].button("Disconnect", key=f"gmail_disconnect_{account['account_id']}"):
                store.delete(GMAIL_SERVICE, account["account_id"])
                with repository.connect() as db:
                    db.execute("UPDATE connector_accounts SET auth_status='DISCONNECTED',status='DISCONNECTED',updated_at=CURRENT_TIMESTAMP WHERE account_id=?", (account["account_id"],))
                    db.execute("UPDATE connectors SET status='DISCONNECTED',updated_at=CURRENT_TIMESTAMP WHERE connector_id=?", (account["connector_id"],))
                st.success("Gmail account disconnected.")
                st.rerun()
    else:
        st.caption("No Gmail accounts connected yet.")

    if st.button("Connect Gmail Account"):
        try:
            session = client.begin()
            store.set(GMAIL_SERVICE, GMAIL_PENDING_ACCOUNT, {"verifier": session.code_verifier, "state": session.state, "authorization_url": session.authorization_url})
            st.session_state["gmail_oauth"] = {"verifier": session.code_verifier, "state": session.state, "authorization_url": session.authorization_url}
            print(f"Gmail OAuth authorization URL generated: {_safe_authorization_url(session.authorization_url)}")
        except Exception as error:
            st.error(f"Could not generate Gmail authorization URL: {type(error).__name__}: {error}")
    pending = st.session_state.get("gmail_oauth") or store.get(GMAIL_SERVICE, GMAIL_PENDING_ACCOUNT)
    if pending and pending.get("authorization_url"):
        st.success("Gmail authorization URL is ready.")
        st.link_button("Authorize Gmail", pending["authorization_url"])
        st.info("After approving Gmail read-only access, return to this Streamlit tab.")

    connected = [account for account in gmail_accounts(repository) if account["auth_status"] == "CONNECTED"]
    if connected:
        accounts_by_id = {account["account_id"]: account for account in connected}
        account_options, account_labels = gmail_account_options(connected)
        selected_account_id = st.selectbox("Preview account", account_options, format_func=lambda account_id: account_labels[account_id])
        account = accounts_by_id[selected_account_id]
        policy = _render_access_settings(repository, store, account)
        limit = st.number_input("Preview matching emails", min_value=1, max_value=50, value=20, key=f"gmail_preview_limit_{selected_account_id}")
        st.caption("Preview Matching Emails: see which emails match your access settings without downloading their content.")
        if st.button("Preview Matching Emails", key=f"gmail_preview_{selected_account_id}"):
            try:
                connector = _connector_for_account(store, account)
                messages = connector.preview_matching_metadata(policy, int(limit))
                st.caption(f"Resolved Gmail base query: {base_query(policy) or '(none)'}")
                counts = {}
                for message in messages:
                    for category in message.matched_categories or []:
                        counts[category] = counts.get(category, 0) + 1
                if counts:
                    st.caption("Preview counts are approximate and limited to the displayed metadata sample.")
                    st.json(counts)
                st.dataframe([{"Date": m.date, "From": m.sender, "Subject": m.subject, "Matched category": ", ".join(m.matched_categories or []), "Match reason": "; ".join(m.match_reasons or []), "Gmail labels": ", ".join(m.label_ids)} for m in messages], use_container_width=True, hide_index=True)
                st.success(f"Metadata preview returned {len(messages)} message(s). Bodies retrieved: 0. Attachments downloaded: 0.")
            except Exception as error:
                st.error(f"Gmail metadata preview failed: {type(error).__name__}: {error}")
        st.caption("Sync Approved Emails: add approved email content and attachments to your private archive.")
        if st.button("Sync Approved Emails", type="primary", key=f"gmail_sync_{selected_account_id}"):
            try:
                save_gmail_policy(repository, policy)
                connector = _connector_for_account(store, account)
                metrics = sync_approved_gmail(repository, connector, account, policy)
                ready = _gmail_ready_count(repository, account["connector_id"])
                st.success("Approved Gmail content synced.")
                st.json({
                    "Approved messages found": metrics.messages_found,
                    "Email bodies added": metrics.email_bodies_added,
                    "Attachments found": metrics.attachments_found,
                    "Attachments downloaded": metrics.attachments_downloaded,
                    "Deferred/unsupported": metrics.deferred_unsupported,
                    "Already known": metrics.duplicates_found,
                    "Ready for processing": ready,
                    "Bytes downloaded": metrics.bytes_downloaded,
                })
                if st.button("Go to Processing", key=f"gmail_go_processing_{selected_account_id}"):
                    st.session_state["page_next"] = "Processing"
                    st.rerun()
            except Exception as error:
                st.error(f"Gmail approved sync failed: {type(error).__name__}: {error}")


def gmail_accounts(repository: MetadataRepository) -> list[dict]:
    with repository.connect() as db:
        rows = db.execute("""SELECT ca.*,c.connector_type,c.display_name AS connector_display_name
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE c.connector_type=?
            ORDER BY COALESCE(ca.email_address,ca.account_identifier),ca.created_at""", (GMAIL_CONNECTOR_TYPE,)).fetchall()
    return [dict(row) for row in rows]


def gmail_account_options(accounts: list[dict]) -> tuple[list[str], dict[str, str]]:
    connected = [account for account in accounts if account.get("auth_status") == "CONNECTED"]
    options = [str(account["account_id"]) for account in connected]
    labels = {str(account["account_id"]): _account_label(account) for account in connected}
    return options, labels


def _account_label(account: dict) -> str:
    return str(account.get("email_address") or account.get("account_identifier") or account.get("account_id") or "")


def _render_access_settings(repository: MetadataRepository, store: KeyringCredentialStore, account: dict) -> GmailAccessPolicy:
    st.subheader("Gmail Access Settings")
    saved = load_gmail_policy(repository, account["account_id"])
    selected_categories = []
    cols = st.columns(2)
    for index, (category, label) in enumerate(GMAIL_CATEGORY_LABELS.items()):
        if cols[index % 2].checkbox(label, value=category in saved.selected_categories, key=f"gmail_cat_{account['account_id']}_{category}"):
            selected_categories.append(category)
    content_values = list(CONTENT_ACCESS_LABELS)
    content_mode = st.radio("Content access", content_values, index=content_values.index(saved.content_access_mode) if saved.content_access_mode in content_values else 0, format_func=lambda value: CONTENT_ACCESS_LABELS[value], key=f"gmail_content_{account['account_id']}")
    st.caption("Body and attachment choices are saved as consent settings only. This step still previews metadata only.")
    today = date.today()
    preset = st.selectbox("Date preset", ["Last 30 days", "Last 6 months", "Last 1 year", "All available mail", "Custom"], key=f"gmail_date_preset_{account['account_id']}")
    default_from = date.fromisoformat(saved.date_from) if saved.date_from else today - timedelta(days=365)
    default_to = date.fromisoformat(saved.date_to) if saved.date_to else today
    if preset == "Last 30 days":
        date_from, date_to = today - timedelta(days=30), today
    elif preset == "Last 6 months":
        date_from, date_to = today - timedelta(days=183), today
    elif preset == "Last 1 year":
        date_from, date_to = today - timedelta(days=365), today
    elif preset == "All available mail":
        date_from, date_to = None, None
    else:
        date_cols = st.columns(2)
        date_from = date_cols[0].date_input("From", value=default_from, key=f"gmail_from_{account['account_id']}")
        date_to = date_cols[1].date_input("To", value=default_to, key=f"gmail_to_{account['account_id']}")
    exclude_spam = st.checkbox("Exclude Spam", value=saved.exclude_spam, key=f"gmail_exclude_spam_{account['account_id']}")
    exclude_trash = st.checkbox("Exclude Trash", value=saved.exclude_trash, key=f"gmail_exclude_trash_{account['account_id']}")
    custom_label_ids = _render_custom_labels(store, account, saved.selected_custom_label_ids)
    policy = GmailAccessPolicy(account["account_id"], selected_categories, custom_label_ids, content_mode, date_from.isoformat() if date_from else None, date_to.isoformat() if date_to else None, exclude_spam, exclude_trash)
    resolved = category_queries(policy)
    st.caption(f"Resolved date query: {base_query(policy) or '(none)'}")
    with st.expander("Resolved Gmail category queries"):
        st.json([{"category": category, "kind": kind, "query": query} for category, kind, query in resolved])
    if st.button("Save Access Settings", key=f"gmail_save_policy_{account['account_id']}"):
        save_gmail_policy(repository, policy)
        st.success("Gmail access settings saved for this account.")
    return policy


def _render_custom_labels(store: KeyringCredentialStore, account: dict, saved_label_ids: list[str]) -> list[str]:
    try:
        labels = _connector_for_account(store, account).labels()
    except Exception as error:
        st.warning(f"Could not load Gmail labels: {type(error).__name__}: {error}")
        return saved_label_ids
    user_labels = [label for label in labels if label.get("type") == "user"]
    if not user_labels:
        st.caption("No custom Gmail labels found.")
        return []
    selected = []
    st.write("Custom Gmail labels")
    for label in user_labels:
        label_id = str(label.get("id") or "")
        label_name = str(label.get("name") or label_id)
        if st.checkbox(label_name, value=label_id in saved_label_ids, key=f"gmail_label_{account['account_id']}_{label_id}"):
            selected.append(label_id)
    return selected


def load_gmail_policy(repository: MetadataRepository, account_id: str) -> GmailAccessPolicy:
    with repository.connect() as db:
        row = db.execute("SELECT * FROM gmail_access_policies WHERE account_id=?", (account_id,)).fetchone()
    if not row:
        return GmailAccessPolicy(account_id)
    return GmailAccessPolicy(
        account_id=account_id,
        selected_categories=json.loads(row["selected_categories"] or "[]"),
        selected_custom_label_ids=json.loads(row["selected_custom_label_ids"] or "[]"),
        content_access_mode=row["content_access_mode"],
        date_from=row["date_from"],
        date_to=row["date_to"],
        exclude_spam=bool(row["exclude_spam"]),
        exclude_trash=bool(row["exclude_trash"]),
    )


def save_gmail_policy(repository: MetadataRepository, policy: GmailAccessPolicy) -> None:
    with repository.connect() as db:
        db.execute("""INSERT INTO gmail_access_policies(account_id,selected_categories,selected_custom_label_ids,content_access_mode,date_from,date_to,exclude_spam,exclude_trash)
            VALUES(?,?,?,?,?,?,?,?)
            ON CONFLICT(account_id) DO UPDATE SET selected_categories=excluded.selected_categories,selected_custom_label_ids=excluded.selected_custom_label_ids,content_access_mode=excluded.content_access_mode,date_from=excluded.date_from,date_to=excluded.date_to,exclude_spam=excluded.exclude_spam,exclude_trash=excluded.exclude_trash,updated_at=CURRENT_TIMESTAMP""", (policy.account_id, json.dumps(policy.selected_categories), json.dumps(policy.selected_custom_label_ids), policy.content_access_mode, policy.date_from, policy.date_to, int(policy.exclude_spam), int(policy.exclude_trash)))


def sync_approved_gmail(repository: MetadataRepository, connector: GmailConnector, account: dict, policy: GmailAccessPolicy):
    processing = ProcessingLevel.METADATA_ONLY if policy.content_access_mode == "metadata_only" else ProcessingLevel.FULL_INDEX
    ingestion_policy = IngestionPolicy(processing_level=processing, privacy_level=PrivacyLevel.LOCAL_ONLY)
    scope = _gmail_sync_scope(policy)
    budget = ProcessingBudget(max_files_per_sync=100, max_individual_file_size=25 * 1024 * 1024)
    return ConnectorSyncService(repository, policy=ingestion_policy, budget=budget).sync(connector, scope, account["account_id"])


def _gmail_sync_scope(policy: GmailAccessPolicy):
    from app.connectors.base import ConnectorScope

    mode = policy.content_access_mode
    return ConnectorScope(
        include_message_bodies=mode in {"email_body", "email_body_attachments"},
        attachments_only=mode == "attachments_only",
        exclude_spam_trash=policy.exclude_spam and policy.exclude_trash,
        date_from=policy.date_from,
        date_to=policy.date_to,
        labels=policy.selected_custom_label_ids,
        metadata={"gmail_policy": policy},
    )


def _gmail_ready_count(repository: MetadataRepository, connector_id: str) -> int:
    with repository.connect() as db:
        return db.execute("""SELECT COUNT(*) FROM source_items
            WHERE connector_id=? AND connector_type='gmail' AND processing_level='FULL_INDEX'
              AND progressive_state<>'FULLY_INDEXED' AND extension IN ('.html','.htm','.pdf','.txt','.md','.docx','.rtf','.csv','.tsv','.xlsx','.xls','.json','.xml','.jpg','.jpeg','.png','.tiff','.tif','.bmp','.pptx')""", (connector_id,)).fetchone()[0]




def _handle_callback(repository: MetadataRepository, store: KeyringCredentialStore) -> None:
    query = st.query_params
    code = _query_value(query, "code")
    state = _query_value(query, "state")
    error = _query_value(query, "error")
    pending = st.session_state.get("gmail_oauth") or store.get(GMAIL_SERVICE, GMAIL_PENDING_ACCOUNT)
    if error and pending:
        st.error(f"Gmail OAuth callback received with error: {error}")
        return
    if not code or not pending or state != pending.get("state"):
        return
    st.info("Gmail OAuth callback received.")
    pending_account = f"pending:{state}"
    try:
        exchange_client = _oauth_client(store, pending_account)
        exchange_client.exchange_code(code, pending["verifier"])
        profile_connector = GmailConnector("gmail:pending", token_provider=exchange_client.access_token)
        profile = profile_connector.profile()
        email = str(profile.get("email_address") or "").lower()
        if not email:
            raise RuntimeError("Gmail profile did not return an email address.")
        account_id = f"gmail:{email}"
        connector_id = f"gmail:{email}"
        token = store.get(GMAIL_SERVICE, pending_account)
        store.set(GMAIL_SERVICE, account_id, token or {})
        store.delete(GMAIL_SERVICE, pending_account)
        store.delete(GMAIL_SERVICE, GMAIL_PENDING_ACCOUNT)
        repository.ensure_connector(connector_id, GMAIL_CONNECTOR_TYPE, f"Gmail ({email})", "CONNECTED")
        repository.ensure_connector_account(account_id, connector_id, email, "CONNECTED", f"keyring:{GMAIL_SERVICE}:{account_id}", {"scopes": GMAIL_SCOPES, "metadata_only": True})
        with repository.connect() as db:
            db.execute("""UPDATE connector_accounts SET email_address=?,display_name=?,connected_at=CURRENT_TIMESTAMP,status='ACTIVE',updated_at=CURRENT_TIMESTAMP WHERE account_id=?""", (email, email, account_id))
        st.session_state.pop("gmail_oauth", None)
        st.success("Gmail token exchange succeeded.")
        st.success(f"Gmail account connected: {email}")
        st.query_params.clear()
    except Exception as error:
        st.error(f"Gmail OAuth token exchange failed: {type(error).__name__}: {error}")


def _connector_for_account(store: KeyringCredentialStore, account) -> GmailConnector:
    client = _oauth_client(store, account["account_id"])
    return GmailConnector(account["connector_id"], token_provider=client.access_token, account_email=account["email_address"])


def _pending_oauth_client(store: KeyringCredentialStore) -> GoogleOAuthClient | None:
    return _oauth_client(store, GMAIL_PENDING_ACCOUNT)


def _oauth_client(store: KeyringCredentialStore, account: str) -> GoogleOAuthClient | None:
    client_id = google_setting("GOOGLE_OAUTH_CLIENT_ID")
    if not client_id:
        return None
    return GoogleOAuthClient(
        client_id=client_id,
        client_secret=google_setting("GOOGLE_OAUTH_CLIENT_SECRET"),
        redirect_uri=google_setting("GOOGLE_OAUTH_REDIRECT_URI", "http://localhost:8501"),
        scopes=GMAIL_SCOPES,
        store=store,
        service=GMAIL_SERVICE,
        account=account,
    )


def _query_value(query, name: str) -> str | None:
    value = query.get(name)
    if isinstance(value, list):
        return value[0] if value else None
    return value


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
