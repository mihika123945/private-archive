from __future__ import annotations

import json
import re
from datetime import date, timedelta
from urllib.parse import parse_qs, urlparse

import streamlit as st

from app.connectors.base import ConnectorScope
from app.connectors.credentials import KeyringCredentialStore
from app.connectors.outlook import OutlookConnector, friendly_account_label
from app.connectors.outlook_config import OUTLOOK_NOT_CONFIGURED_MESSAGE, load_outlook_oauth_config, safe_outlook_oauth_diagnostics
from app.connectors.outlook_oauth import (
    OUTLOOK_KEYRING_SERVICE,
    OUTLOOK_SCOPES,
    OutlookOAuthClient,
    delete_outlook_token,
    store_outlook_token,
)
from app.connectors.outlook_policy import OUTLOOK_APP_CATEGORIES, OutlookAccessPolicy
from app.database import MetadataRepository
from app.ingestion.connectors import ConnectorSyncService
from app.ingestion.policy import IngestionPolicy, ProcessingBudget, ProcessingLevel, PrivacyLevel


OUTLOOK_CONNECTOR_TYPE = "outlook"
OUTLOOK_PENDING_ACCOUNT = "outlook:oauth_pending"
OUTLOOK_ADMIN_CONSENT_MESSAGE = (
    "Your organization requires administrator approval before Private Archive can access Outlook mail. "
    "Please contact your Microsoft 365 administrator and ask them to approve Private Archive, then try connecting again."
)


def render_outlook_panel(repository: MetadataRepository) -> None:
    st.subheader("Outlook")
    config = load_outlook_oauth_config()
    with st.expander("Outlook configuration diagnostics"):
        st.json(safe_outlook_oauth_diagnostics())
    if not config.is_configured:
        st.info(OUTLOOK_NOT_CONFIGURED_MESSAGE)
        return
    try:
        store = KeyringCredentialStore()
    except RuntimeError as error:
        st.warning(str(error))
        return

    _handle_callback(repository, store, config)
    accounts = outlook_accounts(repository)
    connected = [account for account in accounts if account["auth_status"] == "CONNECTED"]
    if connected:
        st.write("Outlook Accounts")
        for account in connected:
            cols = st.columns([2.5, 1.2, 1])
            cols[0].write(_account_label(account))
            cols[1].write("Connected")
            if cols[2].button("Disconnect", key=f"outlook_disconnect_{account['account_id']}"):
                delete_outlook_token(store, account["account_id"])
                with repository.connect() as db:
                    db.execute("UPDATE connector_accounts SET auth_status='DISCONNECTED',status='DISCONNECTED',updated_at=CURRENT_TIMESTAMP WHERE account_id=?", (account["account_id"],))
                    db.execute("UPDATE connectors SET status='DISCONNECTED',updated_at=CURRENT_TIMESTAMP WHERE connector_id=?", (account["connector_id"],))
                st.success("Outlook account disconnected.")
                st.rerun()
    else:
        st.caption("No Outlook accounts connected yet.")

    if st.button("+ Connect another Outlook account" if connected else "Connect Outlook"):
        try:
            client = OutlookOAuthClient(config, store, account=OUTLOOK_PENDING_ACCOUNT)
            session = client.begin()
            pending = {"state": session.state, "authorization_url": session.authorization_url}
            store.set(OUTLOOK_KEYRING_SERVICE, OUTLOOK_PENDING_ACCOUNT, pending)
            st.session_state["outlook_oauth"] = pending
            print(f"Outlook OAuth authorization URL generated: {_safe_authorization_url(session.authorization_url)}")
        except Exception as error:
            st.error(f"Could not generate Outlook authorization URL: {type(error).__name__}: {error}")

    pending = st.session_state.get("outlook_oauth") or store.get(OUTLOOK_KEYRING_SERVICE, OUTLOOK_PENDING_ACCOUNT)
    if pending and pending.get("authorization_url"):
        st.success("Outlook authorization URL is ready.")
        st.link_button("Authorize Outlook", pending["authorization_url"])
        st.info("After approving Outlook read-only access, return to this Streamlit tab.")

    connected = [account for account in outlook_accounts(repository) if account["auth_status"] == "CONNECTED"]
    if not connected:
        return
    accounts_by_id = {account["account_id"]: account for account in connected}
    options, labels = outlook_account_options(connected)
    selected_account_id = st.selectbox("Preview Outlook account", options, format_func=lambda account_id: labels[account_id])
    account = accounts_by_id[selected_account_id]
    policy = _render_outlook_policy(repository, account)
    limit = st.number_input("Preview recent mail", min_value=5, max_value=20, value=10, key=f"outlook_preview_limit_{selected_account_id}")
    sync_limit = st.number_input("Max messages to sync", min_value=1, max_value=100, value=5, key=f"outlook_sync_limit_{selected_account_id}")
    if st.button("Preview recent mail", key=f"outlook_preview_{selected_account_id}"):
        try:
            connector = _connector_for_account(store, config, account)
            messages = _preview_policy_messages(connector, policy, int(limit))
            st.dataframe([
                {
                    "Date": message.received_datetime,
                    "From": message.sender,
                    "Subject": message.subject,
                    "Categories": ", ".join(message.categories),
                    "Has attachment": "Yes" if message.has_attachments else "No",
                }
                for message in messages
            ], use_container_width=True, hide_index=True)
            st.success(f"Metadata preview returned {len(messages)} message(s). Bodies retrieved: 0. Attachments downloaded: 0.")
        except Exception as error:
            st.error(f"Outlook metadata preview failed: {type(error).__name__}: {error}")
    if st.button("Run Outlook zero-message diagnostic", key=f"outlook_zero_diag_{selected_account_id}"):
        try:
            connector = _connector_for_account(store, config, account)
            diagnostic = connector.sync_diagnostic(policy, int(sync_limit))
            selected_label = _account_label(account)
            authenticated_label = str(diagnostic.get("authenticated_account_label") or "")
            controlled = diagnostic["controlled"]
            st.json({
                "selected account label": selected_label,
                "authenticated account label": authenticated_label,
                "accounts match": "YES" if selected_label.lower() == authenticated_label.lower() else "NO",
                "folders": controlled["folders"],
                "endpoints": controlled["endpoints"],
                "date_from": controlled["date_from"],
                "date_to": controlled["date_to"],
                "filter": controlled["filter"],
                "select": controlled["select"],
                "graph status codes": controlled["status_codes"],
                "direct Inbox count": diagnostic["direct_inbox"]["raw_metadata_message_count"],
                "direct Inbox has-attachment count": diagnostic["direct_inbox"]["has_attachment_count"],
                "direct Sent count": diagnostic["direct_sent"]["raw_metadata_message_count"],
                "controlled pre-filter count": controlled["raw_metadata_message_count"],
                "controlled after sender/subject count": controlled["after_sender_subject_filter_count"],
                "controlled post-filter count": controlled["post_filter_count"],
                "content mode": controlled["content_mode"],
                "attachment-enabled": "YES" if controlled["attachment_enabled"] else "NO",
                "likely zero-message cause": outlook_zero_message_cause(controlled),
            })
            cause = outlook_zero_message_cause(controlled)
            if cause:
                st.warning(cause)
        except Exception as error:
            st.error(f"Outlook zero-message diagnostic failed: {type(error).__name__}: {error}")
    if st.button("Save Outlook policy", key=f"outlook_save_policy_{selected_account_id}"):
        save_outlook_policy(repository, policy)
        st.success("Outlook access settings saved for this account.")
    if st.button("Sync selected Outlook mail", type="primary", key=f"outlook_sync_{selected_account_id}"):
        try:
            save_outlook_policy(repository, policy)
            connector = _connector_for_account(store, config, account)
            metrics = sync_selected_outlook(repository, connector, account, policy, max_messages=int(sync_limit))
            ready = _outlook_ready_count(repository, account["connector_id"])
            st.success("Selected Outlook mail synced.")
            diagnostic = connector.last_sync_diagnostic
            st.json({
                "Messages found": metrics.messages_found,
                "Items listed": metrics.items_listed,
                "New": metrics.items_new,
                "Modified": metrics.items_modified,
                "Bodies downloaded": metrics.email_bodies_added,
                "Attachments found": metrics.attachments_found,
                "Attachments downloaded": metrics.attachments_downloaded,
                "Ready for processing": ready,
                "Bytes downloaded": metrics.bytes_downloaded,
                "Diagnostic": {
                    "Selected account": _account_label(account),
                    "Folders": diagnostic.get("folders"),
                    "Endpoints": diagnostic.get("endpoints"),
                    "Date from": diagnostic.get("date_from"),
                    "Date to": diagnostic.get("date_to"),
                    "Filter": diagnostic.get("filter"),
                    "Graph status codes": diagnostic.get("status_codes"),
                    "Controlled pre-filter count": diagnostic.get("raw_metadata_message_count"),
                    "Controlled after sender/subject count": diagnostic.get("after_sender_subject_filter_count"),
                    "Controlled post-filter count": diagnostic.get("post_filter_count"),
                    "Content mode": diagnostic.get("content_mode"),
                    "Attachment enabled": diagnostic.get("attachment_enabled"),
                    "Likely zero-message cause": outlook_zero_message_cause(diagnostic),
                },
            })
            cause = outlook_zero_message_cause(diagnostic)
            if cause:
                st.warning(cause)
            if st.button("Go to Processing", key=f"outlook_go_processing_{selected_account_id}"):
                st.session_state["page_next"] = "Processing"
                st.rerun()
        except Exception as error:
            st.error(f"Outlook sync failed: {type(error).__name__}: {error}")


def outlook_accounts(repository: MetadataRepository) -> list[dict]:
    with repository.connect() as db:
        rows = db.execute("""SELECT ca.*,c.connector_type,c.display_name AS connector_display_name
            FROM connector_accounts ca JOIN connectors c USING(connector_id)
            WHERE c.connector_type=?
            ORDER BY COALESCE(ca.email_address,ca.display_name,ca.account_identifier),ca.created_at""", (OUTLOOK_CONNECTOR_TYPE,)).fetchall()
    return [dict(row) for row in rows]


def outlook_account_options(accounts: list[dict]) -> tuple[list[str], dict[str, str]]:
    connected = [account for account in accounts if account.get("auth_status") == "CONNECTED"]
    options = [str(account["account_id"]) for account in connected]
    labels = {str(account["account_id"]): _account_label(account) for account in connected}
    return options, labels


def _render_outlook_policy(repository: MetadataRepository, account: dict) -> OutlookAccessPolicy:
    st.subheader("Outlook Access Settings")
    saved = load_outlook_policy(repository, account["account_id"])
    folder_options = {"Inbox": "inbox", "Sent Items": "sentitems", "All mail": "all"}
    selected_folder_labels = st.multiselect(
        "Folders",
        list(folder_options),
        default=[label for label, value in folder_options.items() if value in saved.folder_ids or (saved.all_mail and value == "all")] or ["Inbox"],
        key=f"outlook_folders_{account['account_id']}",
    )
    folder_ids = [folder_options[label] for label in selected_folder_labels if folder_options[label] != "all"]
    all_mail = "All mail" in selected_folder_labels
    preset = st.selectbox("Date range", ["Last 7 days", "Last 30 days", "Last 90 days", "Custom", "All mail"], index=1, key=f"outlook_date_preset_{account['account_id']}")
    today = date.today()
    date_from = saved.date_from
    date_to = saved.date_to
    if preset == "Last 7 days":
        date_from, date_to = (today - timedelta(days=7)).isoformat(), today.isoformat()
    elif preset == "Last 30 days":
        date_from, date_to = (today - timedelta(days=30)).isoformat(), today.isoformat()
    elif preset == "Last 90 days":
        date_from, date_to = (today - timedelta(days=90)).isoformat(), today.isoformat()
    elif preset == "All mail":
        date_from, date_to = None, None
    else:
        default_from = date.fromisoformat(saved.date_from) if saved.date_from else today - timedelta(days=30)
        default_to = date.fromisoformat(saved.date_to) if saved.date_to else today
        cols = st.columns(2)
        date_from = cols[0].date_input("From", value=default_from, key=f"outlook_from_{account['account_id']}").isoformat()
        date_to = cols[1].date_input("To", value=default_to, key=f"outlook_to_{account['account_id']}").isoformat()
    modes = {
        "metadata_only": "Metadata only",
        "email_body": "Email body",
        "attachments_only": "Attachments only",
        "email_body_attachments": "Email body + attachments",
    }
    mode_values = list(modes)
    mode = st.radio("Content mode", mode_values, index=mode_values.index(saved.content_access_mode) if saved.content_access_mode in mode_values else 0, format_func=lambda value: modes[value], key=f"outlook_mode_{account['account_id']}")
    app_categories = st.multiselect("App-defined categories", list(OUTLOOK_APP_CATEGORIES), default=saved.app_categories, key=f"outlook_app_categories_{account['account_id']}")
    native_categories = [x.strip() for x in st.text_input("Outlook categories", value=", ".join(saved.categories), key=f"outlook_native_categories_{account['account_id']}").split(",") if x.strip()]
    sender_domain = st.text_input("Sender/domain filter", value=saved.sender_domain, key=f"outlook_sender_{account['account_id']}")
    subject_keyword = st.text_input("Subject keyword", value=saved.subject_keyword, key=f"outlook_subject_{account['account_id']}")
    st.caption("Outlook categories are Microsoft metadata. App-defined categories are transparent local filters.")
    return OutlookAccessPolicy(account["account_id"], folder_ids or ["inbox"], native_categories, app_categories, sender_domain.strip(), subject_keyword.strip(), mode, date_from, date_to, all_mail)


def load_outlook_policy(repository: MetadataRepository, account_id: str) -> OutlookAccessPolicy:
    row = repository.connector_account(account_id)
    if not row:
        return OutlookAccessPolicy(account_id)
    try:
        scope = json.loads(row["scope_json"] or "{}")
    except Exception:
        scope = {}
    raw = scope.get("outlook_policy") or {}
    return OutlookAccessPolicy(
        account_id=account_id,
        folder_ids=list(raw.get("folder_ids") or ["inbox"]),
        categories=list(raw.get("categories") or []),
        app_categories=list(raw.get("app_categories") or []),
        sender_domain=str(raw.get("sender_domain") or ""),
        subject_keyword=str(raw.get("subject_keyword") or ""),
        content_access_mode=str(raw.get("content_access_mode") or "metadata_only"),
        date_from=raw.get("date_from"),
        date_to=raw.get("date_to"),
        all_mail=bool(raw.get("all_mail")),
    )


def save_outlook_policy(repository: MetadataRepository, policy: OutlookAccessPolicy) -> None:
    row = repository.connector_account(policy.account_id)
    try:
        scope = json.loads(row["scope_json"] or "{}") if row else {}
    except Exception:
        scope = {}
    scope["outlook_policy"] = {
        "folder_ids": policy.folder_ids,
        "categories": policy.categories,
        "app_categories": policy.app_categories,
        "sender_domain": policy.sender_domain,
        "subject_keyword": policy.subject_keyword,
        "content_access_mode": policy.content_access_mode,
        "date_from": policy.date_from,
        "date_to": policy.date_to,
        "all_mail": policy.all_mail,
    }
    with repository.connect() as db:
        db.execute("UPDATE connector_accounts SET scope_json=?,updated_at=CURRENT_TIMESTAMP WHERE account_id=?", (json.dumps(scope), policy.account_id))


def sync_selected_outlook(repository: MetadataRepository, connector: OutlookConnector, account: dict, policy: OutlookAccessPolicy, max_messages: int = 100):
    processing = ProcessingLevel.METADATA_ONLY if policy.normalized_mode() == "metadata_only" else ProcessingLevel.FULL_INDEX
    ingestion_policy = IngestionPolicy(processing_level=processing, privacy_level=PrivacyLevel.LOCAL_ONLY)
    budget = ProcessingBudget(max_files_per_sync=max(1, int(max_messages)) * 5, max_individual_file_size=25 * 1024 * 1024)
    scope = ConnectorScope(include_message_bodies=policy.normalized_mode() in {"email_body", "email_body_attachments"}, attachments_only=policy.normalized_mode() == "attachments_only", date_from=policy.date_from, date_to=policy.date_to, metadata={"outlook_policy": policy, "outlook_limit": max(1, int(max_messages))})
    return ConnectorSyncService(repository, policy=ingestion_policy, budget=budget).sync(connector, scope, account["account_id"])


def _preview_policy_messages(connector: OutlookConnector, policy: OutlookAccessPolicy, limit: int):
    preview_policy = OutlookAccessPolicy(policy.account_id, policy.folder_ids, policy.categories, policy.app_categories, policy.sender_domain, policy.subject_keyword, "metadata_only", policy.date_from, policy.date_to, policy.all_mail)
    items, _ = connector.list_items(ConnectorScope(metadata={"outlook_policy": preview_policy}))
    return [
        type("PreviewMessage", (), {
            "received_datetime": item.metadata.get("received_datetime", ""),
            "sender": item.metadata.get("from", ""),
            "subject": item.metadata.get("subject", item.display_name),
            "categories": item.metadata.get("categories", []),
            "has_attachments": item.metadata.get("has_attachments", False),
        })
        for item in items[:limit]
    ]


def _outlook_ready_count(repository: MetadataRepository, connector_id: str) -> int:
    with repository.connect() as db:
        return db.execute("""SELECT COUNT(*) FROM source_items
            WHERE connector_id=? AND connector_type='outlook' AND processing_level='FULL_INDEX'
              AND progressive_state<>'FULLY_INDEXED'""", (connector_id,)).fetchone()[0]


def outlook_zero_message_cause(diagnostic: dict | None) -> str:
    if not diagnostic:
        return ""
    raw = int(diagnostic.get("raw_metadata_message_count") or 0)
    after_sender_subject = int(diagnostic.get("after_sender_subject_filter_count") or 0)
    post = int(diagnostic.get("post_filter_count") or 0)
    if raw == 0:
        return "Microsoft Graph returned zero messages for the selected folder/date range."
    if after_sender_subject == 0 and (diagnostic.get("sender_domain_filter") or diagnostic.get("subject_keyword_filter")):
        return "Sender/domain or subject keyword filters excluded all returned Outlook messages."
    if post == 0 and diagnostic.get("app_category_filter"):
        return "App-defined category filters excluded all returned Outlook messages. Clear app-defined categories to sync all messages in the selected folder/date range."
    return ""


def _handle_callback(repository: MetadataRepository, store: KeyringCredentialStore, config) -> None:
    query = st.query_params
    code = _query_value(query, "code")
    state = _query_value(query, "state")
    error = _query_value(query, "error")
    error_description = _query_value(query, "error_description")
    pending = st.session_state.get("outlook_oauth") or store.get(OUTLOOK_KEYRING_SERVICE, OUTLOOK_PENDING_ACCOUNT)
    if error and pending:
        if is_outlook_admin_consent_error(error, error_description):
            st.error(OUTLOOK_ADMIN_CONSENT_MESSAGE)
            with st.expander("Advanced Outlook OAuth diagnostics"):
                st.write(safe_outlook_oauth_error(error, error_description))
        else:
            st.error(f"Outlook OAuth callback received with error: {error}")
        return
    if not code or not pending:
        return
    if not outlook_state_matches(pending, state):
        st.error("Outlook OAuth state mismatch. Please retry the connection.")
        return
    st.info("Outlook OAuth callback received.")
    try:
        token = OutlookOAuthClient(config, store, account=OUTLOOK_PENDING_ACCOUNT).exchange_code(code)
        connector = OutlookConnector("outlook:pending", token_provider=lambda: str(token["access_token"]))
        profile = connector.profile()
        account_key = str(profile.get("id") or "").strip()
        label = friendly_account_label(profile).lower()
        if not account_key:
            raise RuntimeError("Microsoft Graph /me did not return an account ID.")
        account_id = f"outlook:{account_key}"
        connector_id = f"outlook:{account_key}"
        store_outlook_token(store, account_id, token)
        store.delete(OUTLOOK_KEYRING_SERVICE, OUTLOOK_PENDING_ACCOUNT)
        repository.ensure_connector(connector_id, OUTLOOK_CONNECTOR_TYPE, f"Outlook ({label or account_key})", "CONNECTED")
        repository.ensure_connector_account(account_id, connector_id, account_key, "CONNECTED", f"keyring:{OUTLOOK_KEYRING_SERVICE}:{account_id}", {"scopes": OUTLOOK_SCOPES, "tenant": config.tenant, "metadata_only": True})
        with repository.connect() as db:
            db.execute("""UPDATE connector_accounts SET email_address=?,display_name=?,connected_at=CURRENT_TIMESTAMP,status='ACTIVE',updated_at=CURRENT_TIMESTAMP WHERE account_id=?""", (str(profile.get("mail") or profile.get("user_principal_name") or "").lower(), str(profile.get("display_name") or label), account_id))
        st.session_state.pop("outlook_oauth", None)
        st.success("Outlook token exchange succeeded.")
        st.success(f"Outlook account connected: {label or account_key}")
        st.query_params.clear()
    except Exception as error:
        if is_outlook_admin_consent_error(error):
            st.error(OUTLOOK_ADMIN_CONSENT_MESSAGE)
            with st.expander("Advanced Outlook OAuth diagnostics"):
                st.write(safe_outlook_oauth_error(error))
        else:
            st.error(f"Outlook OAuth connection failed: {type(error).__name__}: {error}")


def _connector_for_account(store: KeyringCredentialStore, config, account: dict) -> OutlookConnector:
    client = OutlookOAuthClient(config, store, account=account["account_id"])
    return OutlookConnector(account["connector_id"], token_provider=client.access_token, account_email=account.get("email_address"))


def _account_label(account: dict) -> str:
    return str(account.get("email_address") or account.get("display_name") or account.get("account_identifier") or account.get("account_id") or "")


def _query_value(query, name: str) -> str | None:
    value = query.get(name)
    if isinstance(value, list):
        return value[0] if value else None
    return value


def outlook_state_matches(pending: dict | None, state: str | None) -> bool:
    return bool(pending and state and state == pending.get("state"))


def is_outlook_admin_consent_error(*values: object) -> bool:
    text = " ".join(str(value or "") for value in values).lower()
    markers = (
        "aadsts65001",
        "consent_required",
        "admin_consent_required",
        "admin approval",
        "administrator approval",
        "admin consent",
        "requires administrator",
        "requires admin",
        "user consent is disabled",
        "user consent has been disabled",
        "consent disabled",
        "organization policy",
        "organisational policy",
        "organizational policy",
        "permission to access resources",
        "needs permission to access resources",
    )
    return any(marker in text for marker in markers)


def safe_outlook_oauth_error(*values: object) -> str:
    text = " ".join(str(value or "") for value in values)
    text = re.sub(r"(?i)(code|client_secret|access_token|refresh_token|id_token)=([^&\s]+)", r"\1=<redacted>", text)
    return text[:1000]


def _safe_authorization_url(url: str) -> str:
    parsed = urlparse(url)
    query = parse_qs(parsed.query)
    safe_query = {key: ("<redacted>" if key in {"client_secret", "code"} else value) for key, value in query.items()}
    return parsed._replace(query="&".join(f"{key}={value[0] if isinstance(value, list) else value}" for key, value in safe_query.items())).geturl()
