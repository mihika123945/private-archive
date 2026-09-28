from __future__ import annotations

import base64
import io
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath

from app.connectors.base import ConnectorError, ConnectorScope
from app.connectors.http import BearerAPI
from app.connectors.models import SourceItem
from app.connectors.gmail import html_to_text, normalize_body_text, safe_filename
from app.connectors.outlook_policy import OutlookAccessPolicy, classify_outlook_metadata, graph_filter


@dataclass(frozen=True)
class OutlookMessageMetadata:
    message_id: str
    conversation_id: str
    received_datetime: str
    sender: str
    recipients: str
    subject: str
    categories: list[str]
    has_attachments: bool


class OutlookConnector:
    connector_type = "outlook"

    def __init__(self, connector_id: str, token_provider=None, account_email: str | None = None) -> None:
        self.connector_id = connector_id
        self.display_name = "Outlook"
        self.account_email = account_email or connector_id
        self._token_provider = token_provider
        self.api = BearerAPI(token_provider, "https://graph.microsoft.com/v1.0") if token_provider else None
        self.bodies_retrieved = 0
        self.attachments_downloaded = 0
        self.last_sync_diagnostic: dict[str, object] = {}

    def authenticate(self) -> bool:
        return self._token_provider is not None

    def profile(self) -> dict[str, object]:
        if not self.api:
            raise ConnectorError("Outlook requires an OAuth token provider; tokens are not stored in SQLite.")
        profile = self.api.request("GET", "/me", {"$select": "id,displayName,mail,userPrincipalName"})
        return {
            "id": profile.get("id"),
            "display_name": profile.get("displayName"),
            "mail": profile.get("mail"),
            "user_principal_name": profile.get("userPrincipalName"),
        }

    def health_check(self) -> dict[str, object]:
        profile = self.profile()
        return {"ok": True, "id": profile.get("id"), "email": friendly_account_label(profile)}

    def recent_message_metadata(self, limit: int = 10) -> list[OutlookMessageMetadata]:
        if not self.api:
            raise ConnectorError("Outlook requires an OAuth token provider; tokens are not stored in SQLite.")
        limit = max(5, min(int(limit), 20))
        response = self.api.request("GET", "/me/messages", {
            "$top": limit,
            "$orderby": "receivedDateTime desc",
            "$select": "id,conversationId,receivedDateTime,from,toRecipients,subject,categories,hasAttachments",
        })
        messages = []
        for row in list(response.get("value", []))[:limit]:
            messages.append(OutlookMessageMetadata(
                message_id=str(row.get("id") or ""),
                conversation_id=str(row.get("conversationId") or ""),
                received_datetime=str(row.get("receivedDateTime") or ""),
                sender=_email_address(row.get("from") or {}),
                recipients=", ".join(_email_address(item) for item in row.get("toRecipients") or [] if _email_address(item)),
                subject=str(row.get("subject") or ""),
                categories=[str(category) for category in row.get("categories") or []],
                has_attachments=bool(row.get("hasAttachments")),
            ))
        return messages

    def list_items(self, scope: ConnectorScope | None = None, cursor: str | None = None) -> tuple[list[SourceItem], str | None]:
        if not self.api:
            raise ConnectorError("Outlook requires an OAuth token provider; tokens are not stored in SQLite.")
        scope = scope or ConnectorScope()
        policy = scope.metadata.get("outlook_policy") if scope.metadata else None
        if not isinstance(policy, OutlookAccessPolicy):
            policy = OutlookAccessPolicy(account_id=self.connector_id, content_access_mode="metadata_only")
        mode = policy.normalized_mode()
        include_body = mode in {"email_body", "email_body_attachments"}
        include_attachments = mode in {"attachments_only", "email_body_attachments"}
        limit = int(scope.metadata.get("outlook_limit", 100)) if scope.metadata else 100
        items: list[SourceItem] = []
        next_cursor = None
        diagnostics = self._policy_messages(policy, cursor, include_diagnostics=True, limit=limit)
        raw_messages = diagnostics["messages"]
        post_app_filter = 0
        for message in raw_messages:
            metadata = self._message_metadata_from_row(message)
            matched, reasons = classify_outlook_metadata(metadata.subject, metadata.sender, metadata.categories, policy.app_categories)
            if policy.app_categories and not matched:
                continue
            post_app_filter += 1
            metadata = OutlookMessageMetadata(metadata.message_id, metadata.conversation_id, metadata.received_datetime, metadata.sender, metadata.recipients, metadata.subject, metadata.categories, metadata.has_attachments)
            message_item = self._message_source_item(metadata, include_body, matched, reasons)
            items.append(message_item)
            if include_attachments and metadata.has_attachments:
                items.extend(self._attachment_items(metadata))
        self.last_sync_diagnostic = {**diagnostics["diagnostic"], "post_filter_count": post_app_filter, "items_returned": len(items), "content_mode": mode, "attachment_enabled": include_attachments}
        return items, next_cursor

    def get_changes(self, cursor: str | None = None, scope: ConnectorScope | None = None) -> tuple[list[SourceItem], str | None]:
        # Graph delta can replace this later. For now, repeat scoped inventory with stable IDs.
        return self.list_items(scope, cursor)

    def get_item_metadata(self, external_id: str) -> SourceItem:
        if external_id.startswith("message:") and ":attachment:" in external_id:
            message_id, attachment_id = _split_attachment_external_id(external_id)
            message = self._message(message_id)
            metadata = self._message_metadata_from_row(message)
            for item in self._attachment_items(metadata):
                if item.metadata.get("outlook_attachment_id") == attachment_id:
                    return item
            raise FileNotFoundError(external_id)
        if external_id.startswith("message:"):
            message_id = external_id.split(":", 1)[1]
            message = self._message(message_id)
            return self._message_source_item(self._message_metadata_from_row(message), include_body=True)
        message = self._message(external_id)
        return self._message_source_item(self._message_metadata_from_row(message), include_body=False)

    def open_content(self, item: SourceItem) -> io.BytesIO:
        if item.external_id.startswith("message:") and ":attachment:" in item.external_id:
            message_id, attachment_id = _split_attachment_external_id(item.external_id)
            response = self.api.request("GET", f"/me/messages/{message_id}/attachments/{attachment_id}")
            encoded = response.get("contentBytes")
            if not encoded:
                raise FileNotFoundError(item.external_id)
            self.attachments_downloaded += 1
            return io.BytesIO(base64.b64decode(encoded))
        if item.external_id.startswith("message:"):
            message_id = item.external_id.split(":", 1)[1]
            message = self.api.request("GET", f"/me/messages/{message_id}", {"$select": "id,conversationId,receivedDateTime,sentDateTime,from,toRecipients,ccRecipients,subject,categories,hasAttachments,internetMessageId,webLink,parentFolderId,body"})
            text = self._body_text(message)
            self.bodies_retrieved += 1
            return io.BytesIO(text.encode("utf-8"))
        raise FileNotFoundError(item.external_id)

    def direct_folder_metadata_count(self, folder: str = "inbox", limit: int = 10) -> dict[str, object]:
        if not self.api:
            raise ConnectorError("Outlook requires an OAuth token provider; tokens are not stored in SQLite.")
        endpoint = f"/me/mailFolders/{folder}/messages"
        params = _metadata_query_params(limit)
        response = self.api.request("GET", endpoint, params)
        messages = list(response.get("value", []))
        return {
            "folder": folder,
            "endpoint": endpoint,
            "status_code": getattr(self.api, "last_status_code", None),
            "raw_metadata_message_count": len(messages),
            "has_attachment_count": sum(1 for row in messages if row.get("hasAttachments")),
            "select": params["$select"],
        }

    def sync_diagnostic(self, policy: OutlookAccessPolicy, limit: int = 100) -> dict[str, object]:
        profile = self.profile()
        direct_inbox = self.direct_folder_metadata_count("inbox", 10)
        direct_sent = self.direct_folder_metadata_count("sentitems", 10)
        diagnostics = self._policy_messages(policy, None, include_diagnostics=True, limit=limit)
        post_filter = []
        for message in diagnostics["messages"]:
            metadata = self._message_metadata_from_row(message)
            matched, _ = classify_outlook_metadata(metadata.subject, metadata.sender, metadata.categories, policy.app_categories)
            if policy.app_categories and not matched:
                continue
            post_filter.append(message)
        return {
            "authenticated_account_label": friendly_account_label(profile),
            "authenticated_account_id": profile.get("id"),
            "direct_inbox": direct_inbox,
            "direct_sent": direct_sent,
            "controlled": {**diagnostics["diagnostic"], "post_filter_count": len(post_filter), "attachment_enabled": policy.normalized_mode() in {"attachments_only", "email_body_attachments"}, "content_mode": policy.normalized_mode()},
        }

    def _policy_messages(self, policy: OutlookAccessPolicy, cursor: str | None = None, include_diagnostics: bool = False, limit: int = 100):
        params = {
            "$top": limit,
            "$orderby": "receivedDateTime desc",
            "$select": "id,conversationId,receivedDateTime,sentDateTime,from,toRecipients,ccRecipients,subject,categories,hasAttachments,internetMessageId,webLink,parentFolderId",
        }
        filter_text = graph_filter(policy)
        if filter_text:
            params["$filter"] = filter_text
        messages: list[dict] = []
        raw_count = 0
        endpoints = []
        status_codes = []
        folders = policy.folder_ids if not policy.all_mail else [""]
        if not folders:
            folders = [""]
        for folder in folders:
            endpoint = "/me/messages" if folder in {"", "all"} else f"/me/mailFolders/{folder}/messages"
            endpoints.append(endpoint)
            response = self.api.request("GET", endpoint, params)
            status_codes.append(getattr(self.api, "last_status_code", None))
            raw_rows = list(response.get("value", []))
            raw_count += len(raw_rows)
            for row in raw_rows:
                if policy.sender_domain and not self._sender_matches(row, policy.sender_domain):
                    continue
                if policy.subject_keyword and policy.subject_keyword.lower() not in str(row.get("subject") or "").lower():
                    continue
                messages.append(row)
        if include_diagnostics:
            return {
                "messages": messages,
                "diagnostic": {
                    "folders": folders,
                    "endpoints": endpoints,
                    "status_codes": status_codes,
                    "date_from": policy.date_from,
                    "date_to": policy.date_to,
                    "filter": params.get("$filter", ""),
                    "select": params["$select"],
                    "raw_metadata_message_count": raw_count,
                    "after_sender_subject_filter_count": len(messages),
                    "sender_domain_filter": bool(policy.sender_domain),
                    "subject_keyword_filter": bool(policy.subject_keyword),
                    "app_category_filter": bool(policy.app_categories),
                },
            }
        return messages

    def _message(self, message_id: str) -> dict:
        return self.api.request("GET", f"/me/messages/{message_id}", {"$select": "id,conversationId,receivedDateTime,sentDateTime,from,toRecipients,ccRecipients,subject,categories,hasAttachments,internetMessageId,webLink,parentFolderId"})

    def _attachment_items(self, metadata: OutlookMessageMetadata) -> list[SourceItem]:
        response = self.api.request("GET", f"/me/messages/{metadata.message_id}/attachments", {"$select": "id,name,contentType,size,isInline"})
        items = []
        for row in response.get("value", []):
            if row.get("isInline"):
                continue
            name = str(row.get("name") or "attachment")
            attachment_id = str(row.get("id") or "")
            if not attachment_id:
                continue
            ext = "." + name.rsplit(".", 1)[-1].lower() if "." in name else ""
            external_id = f"message:{metadata.message_id}:attachment:{attachment_id}"
            items.append(SourceItem(
                source_item_id=f"{self.connector_id}:{external_id}",
                connector_id=self.connector_id,
                connector_type=self.connector_type,
                external_id=external_id,
                parent_external_id=f"message:{metadata.message_id}",
                display_name=name,
                original_filename=name,
                mime_type=row.get("contentType"),
                extension=ext,
                size_bytes=row.get("size"),
                modified_at=self._date(metadata.received_datetime),
                source_location=f"outlook://{metadata.message_id}/{attachment_id}",
                relative_path=str(PurePosixPath(metadata.subject or metadata.message_id) / name),
                web_url="",
                metadata={**self._provenance(metadata), "kind": "attachment", "attachment_id": attachment_id, "outlook_attachment_id": attachment_id, "parent_outlook_message_id": metadata.message_id, "defer_materialization": True},
            ))
        return items

    def _message_source_item(self, metadata: OutlookMessageMetadata, include_body: bool, matched_categories: list[str] | None = None, match_reasons: list[str] | None = None) -> SourceItem:
        display = metadata.subject or f"Email from {metadata.sender or 'unknown sender'} on {metadata.received_datetime or 'unknown date'}"
        filename = f"{safe_filename(display) or metadata.message_id}.html" if include_body else None
        return SourceItem(
            source_item_id=f"{self.connector_id}:message:{metadata.message_id}",
            connector_id=self.connector_id,
            connector_type=self.connector_type,
            external_id=f"message:{metadata.message_id}",
            display_name=display,
            original_filename=filename,
            mime_type="text/html" if include_body else "message/rfc822",
            extension=".html" if include_body else "",
            modified_at=self._date(metadata.received_datetime),
            source_location=f"outlook://{metadata.message_id}",
            relative_path=filename or display,
            web_url="",
            metadata={**self._provenance(metadata), "kind": "message", "body_materialized": False, "defer_materialization": include_body, "matched_categories": matched_categories or [], "match_reasons": match_reasons or []},
        )

    def _message_metadata_from_row(self, row: dict) -> OutlookMessageMetadata:
        return OutlookMessageMetadata(
            message_id=str(row.get("id") or ""),
            conversation_id=str(row.get("conversationId") or ""),
            received_datetime=str(row.get("receivedDateTime") or ""),
            sender=_email_address(row.get("from") or {}),
            recipients=", ".join(_email_address(item) for item in row.get("toRecipients") or [] if _email_address(item)),
            subject=str(row.get("subject") or ""),
            categories=[str(category) for category in row.get("categories") or []],
            has_attachments=bool(row.get("hasAttachments")),
        )

    def _body_text(self, message: dict) -> str:
        body = message.get("body") or {}
        content = str(body.get("content") or "")
        if str(body.get("contentType") or "").lower() == "html":
            text = html_to_text(content)
        else:
            text = normalize_body_text(content)
        metadata = self._message_metadata_from_row(message)
        header = "\n".join([
            f"Subject: {metadata.subject}",
            f"From: {metadata.sender}",
            f"To: {metadata.recipients}",
            f"Date: {metadata.received_datetime}",
            "",
        ])
        return normalize_body_text(header + "\n" + text)

    def _provenance(self, metadata: OutlookMessageMetadata) -> dict:
        return {
            "account": self.account_email,
            "account_id": self.connector_id,
            "message_id": metadata.message_id,
            "outlook_message_id": metadata.message_id,
            "conversation_id": metadata.conversation_id,
            "outlook_conversation_id": metadata.conversation_id,
            "from": metadata.sender,
            "to": metadata.recipients,
            "subject": metadata.subject,
            "date": metadata.received_datetime,
            "received_datetime": metadata.received_datetime,
            "categories": metadata.categories,
            "labels": metadata.categories,
            "has_attachments": metadata.has_attachments,
        }

    def _sender_matches(self, row: dict, sender_domain: str) -> bool:
        sender = _email_address(row.get("from") or {}).lower()
        wanted = sender_domain.lower().lstrip("@")
        return sender.endswith("@" + wanted) or wanted in sender

    def _date(self, value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except Exception:
            return datetime.now(timezone.utc)


def friendly_account_label(profile: dict[str, object]) -> str:
    return str(profile.get("mail") or profile.get("user_principal_name") or profile.get("display_name") or profile.get("id") or "")


def _metadata_query_params(limit: int = 10) -> dict[str, object]:
    return {
        "$top": max(1, min(int(limit), 100)),
        "$orderby": "receivedDateTime desc",
        "$select": "id,subject,receivedDateTime,from,hasAttachments,categories",
    }


def _email_address(value: dict) -> str:
    email = value.get("emailAddress") if isinstance(value, dict) else None
    if not isinstance(email, dict):
        return ""
    return str(email.get("address") or email.get("name") or "")


def _split_attachment_external_id(external_id: str) -> tuple[str, str]:
    prefix = "message:"
    marker = ":attachment:"
    if not external_id.startswith(prefix) or marker not in external_id:
        raise ValueError(f"not an Outlook attachment external id: {external_id}")
    rest = external_id[len(prefix):]
    message_id, attachment_id = rest.split(marker, 1)
    return message_id, attachment_id
