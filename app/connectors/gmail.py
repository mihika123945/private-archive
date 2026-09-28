from __future__ import annotations

import base64
import io
import re
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from dataclasses import dataclass
from html.parser import HTMLParser

from app.connectors.base import ConnectorError, ConnectorScope
from app.connectors.http import BearerAPI
from app.connectors.gmail_policy import GmailAccessPolicy, category_queries, classify_metadata
from app.connectors.models import SourceItem
from app.parsers.email_body_parser import normalize_email_blocks


@dataclass(frozen=True)
class GmailMessageMetadata:
    message_id: str
    thread_id: str
    sender: str
    recipients: str
    cc: str
    subject: str
    date: str
    label_ids: list[str]
    matched_categories: list[str] | None = None
    match_reasons: list[str] | None = None


class GmailConnector:
    connector_type = "gmail"

    def __init__(self, connector_id: str, token_provider=None, account_email: str | None = None) -> None:
        self.connector_id = connector_id
        self.display_name = "Gmail"
        self.account_email = account_email or connector_id
        self._token_provider = token_provider
        self.api = BearerAPI(token_provider, "https://gmail.googleapis.com/gmail/v1") if token_provider else None
        self._content: dict[str, bytes] = {}

    def authenticate(self) -> bool:
        return self._token_provider is not None

    def health_check(self) -> dict[str, object]:
        if not self.api:
            return {"ok": False, "reason": "No OAuth token provider configured"}
        profile = self.api.request("GET", "/users/me/profile")
        return {"ok": True, "email": profile.get("emailAddress"), "messages_total": profile.get("messagesTotal")}

    def profile(self) -> dict[str, object]:
        if not self.api:
            raise ConnectorError("Gmail requires an OAuth token provider; tokens are not stored in SQLite.")
        profile = self.api.request("GET", "/users/me/profile")
        return {
            "email_address": profile.get("emailAddress"),
            "messages_total": profile.get("messagesTotal"),
            "threads_total": profile.get("threadsTotal"),
            "history_id": profile.get("historyId"),
        }

    def recent_message_metadata(self, limit: int = 10) -> list[GmailMessageMetadata]:
        if not self.api:
            raise ConnectorError("Gmail requires an OAuth token provider; tokens are not stored in SQLite.")
        limit = max(1, min(int(limit), 20))
        response = self.api.request("GET", "/users/me/messages", {"maxResults": limit})
        messages = []
        for row in response.get("messages", [])[:limit]:
            message = self.api.request("GET", f"/users/me/messages/{row['id']}", {
                "format": "metadata",
                "metadataHeaders": ["From", "To", "Subject", "Date"],
            })
            headers = {h.get("name", "").lower(): h.get("value", "") for h in message.get("payload", {}).get("headers", [])}
            messages.append(GmailMessageMetadata(
                message_id=message.get("id") or row["id"],
                thread_id=message.get("threadId") or row.get("threadId") or "",
                sender=headers.get("from", ""),
                recipients=headers.get("to", ""),
                cc=headers.get("cc", ""),
                subject=headers.get("subject", ""),
                date=headers.get("date", ""),
                label_ids=list(message.get("labelIds", [])),
            ))
        return messages

    def labels(self) -> list[dict[str, object]]:
        if not self.api:
            raise ConnectorError("Gmail requires an OAuth token provider; tokens are not stored in SQLite.")
        response = self.api.request("GET", "/users/me/labels")
        return list(response.get("labels", []))

    def preview_matching_metadata(self, policy: GmailAccessPolicy, limit: int = 50) -> list[GmailMessageMetadata]:
        if not self.api:
            raise ConnectorError("Gmail requires an OAuth token provider; tokens are not stored in SQLite.")
        limit = max(1, min(int(limit), 50))
        seen: set[str] = set()
        messages: list[GmailMessageMetadata] = []
        for _, _, query in category_queries(policy):
            if len(messages) >= limit:
                break
            response = self.api.request("GET", "/users/me/messages", {"q": query, "maxResults": limit})
            for row in response.get("messages", []):
                if len(messages) >= limit:
                    break
                message_id = row["id"]
                if message_id in seen:
                    continue
                metadata = self._message_metadata(message_id)
                matched, reasons = classify_metadata(metadata.subject, metadata.sender, metadata.label_ids, policy.selected_categories, policy.selected_custom_label_ids)
                if not matched and policy.selected_categories:
                    continue
                seen.add(message_id)
                messages.append(GmailMessageMetadata(metadata.message_id, metadata.thread_id, metadata.sender, metadata.recipients, metadata.cc, metadata.subject, metadata.date, metadata.label_ids, matched, reasons))
        return messages

    def list_items(self, scope: ConnectorScope | None = None, cursor: str | None = None) -> tuple[list[SourceItem], str | None]:
        if not self.api:
            raise ConnectorError("Gmail requires an OAuth token provider; tokens are not stored in SQLite.")
        scope = scope or ConnectorScope()
        policy = scope.metadata.get("gmail_policy") if scope.metadata else None
        if policy:
            return self.approved_items(policy, cursor)
        query = self._query(scope)
        response = self.api.request("GET", "/users/me/messages", {"q": query, "maxResults": 100, "pageToken": cursor} if cursor else {"q": query, "maxResults": 100})
        items: list[SourceItem] = []
        for row in response.get("messages", []):
            items.extend(self._message_items(row["id"], scope))
        return items, response.get("nextPageToken")

    def get_changes(self, cursor: str | None = None, scope: ConnectorScope | None = None) -> tuple[list[SourceItem], str | None]:
        # Gmail history IDs are account-specific cursors. If one is unavailable or expired,
        # callers can fall back to scoped listing by clearing the cursor.
        if not cursor:
            return self.list_items(scope, None)
        try:
            response = self.api.request("GET", "/users/me/history", {"startHistoryId": cursor, "historyTypes": "messageAdded"})
        except Exception:
            return self.list_items(scope, None)
        items: list[SourceItem] = []
        for history in response.get("history", []):
            for added in history.get("messagesAdded", []):
                items.extend(self._message_items(added["message"]["id"], scope or ConnectorScope()))
        return items, response.get("historyId")

    def get_item_metadata(self, external_id: str) -> SourceItem:
        if external_id.startswith("message:") and ":attachment:" in external_id:
            message_id, attachment_id = _split_attachment_external_id(external_id)
            message = self._full_message(message_id)
            metadata = self._message_metadata_from_full(message)
            for part in self._attachment_parts(message.get("payload", {})):
                if part.get("body", {}).get("attachmentId") == attachment_id:
                    return self._attachment_item(message_id, part, metadata)
            raise FileNotFoundError(external_id)
        if external_id.startswith("message:"):
            message_id = external_id.split(":", 1)[1]
            message = self._full_message(message_id)
            metadata = self._message_metadata_from_full(message)
            return self._message_source_item(metadata, message, include_body=True)
        return self._message_items(external_id, ConnectorScope())[0]

    def open_content(self, item: SourceItem) -> io.BytesIO:
        content = self._content.get(item.external_id)
        if content is None and item.external_id.startswith("message:") and ":attachment:" in item.external_id:
            message_id, attachment_id = _split_attachment_external_id(item.external_id)
            data = self.api.request("GET", f"/users/me/messages/{message_id}/attachments/{attachment_id}")
            content = base64.urlsafe_b64decode(data.get("data", "").encode("ascii"))
            self._content[item.external_id] = content
        if content is None and item.external_id.startswith("message:"):
            message_id = item.external_id.split(":", 1)[1]
            message = self._full_message(message_id)
            content = self._body_text(message.get("payload", {})).encode("utf-8")
            self._content[item.external_id] = content
        if content is None:
            raise FileNotFoundError(item.external_id)
        return io.BytesIO(content)

    def approved_items(self, policy: GmailAccessPolicy, cursor: str | None = None, limit: int = 100) -> tuple[list[SourceItem], str | None]:
        if not self.api:
            raise ConnectorError("Gmail requires an OAuth token provider; tokens are not stored in SQLite.")
        mode = policy.content_access_mode
        include_body = mode in {"email_body", "email_body_attachments"}
        include_attachments = mode in {"attachments_only", "email_body_attachments"}
        items: list[SourceItem] = []
        seen: set[str] = set()
        next_cursor = None
        for _, _, query in category_queries(policy):
            response = self.api.request("GET", "/users/me/messages", {"q": query, "maxResults": limit, "pageToken": cursor} if cursor else {"q": query, "maxResults": limit})
            next_cursor = response.get("nextPageToken") or next_cursor
            for row in response.get("messages", []):
                message_id = row["id"]
                if message_id in seen:
                    continue
                metadata = self._message_metadata(message_id)
                matched, reasons = classify_metadata(metadata.subject, metadata.sender, metadata.label_ids, policy.selected_categories, policy.selected_custom_label_ids)
                if not matched and (policy.selected_categories or policy.selected_custom_label_ids):
                    continue
                seen.add(message_id)
                metadata = GmailMessageMetadata(metadata.message_id, metadata.thread_id, metadata.sender, metadata.recipients, metadata.cc, metadata.subject, metadata.date, metadata.label_ids, matched, reasons)
                full = self._full_message(message_id) if include_body or include_attachments else None
                items.append(self._message_source_item(metadata, full, include_body))
                if include_attachments and full:
                    for part in self._attachment_parts(full.get("payload", {})):
                        items.append(self._attachment_item(message_id, part, metadata))
        return items, next_cursor

    def _query(self, scope: ConnectorScope) -> str:
        parts = []
        if scope.exclude_spam_trash:
            parts.append("-in:spam -in:trash -category:promotions")
        if scope.attachments_only:
            parts.append("has:attachment")
        if scope.date_from:
            parts.append(f"after:{scope.date_from}")
        if scope.date_to:
            parts.append(f"before:{scope.date_to}")
        for label in scope.labels:
            parts.append(f"label:{label}")
        return " ".join(parts).strip()

    def _message_items(self, message_id: str, scope: ConnectorScope) -> list[SourceItem]:
        message = self._full_message(message_id)
        metadata = self._message_metadata_from_full(message)
        items: list[SourceItem] = []
        if scope.include_message_bodies and not scope.attachments_only:
            items.append(self._message_source_item(metadata, message, include_body=True))
        for part in self._attachment_parts(message.get("payload", {})):
            item = self._attachment_item(message_id, part, metadata)
            data = self.api.request("GET", f"/users/me/messages/{message_id}/attachments/{item.metadata['gmail_attachment_id']}")
            self._content[item.external_id] = base64.urlsafe_b64decode(data.get("data", "").encode("ascii"))
            items.append(item)
        return items

    def _full_message(self, message_id: str) -> dict:
        return self.api.request("GET", f"/users/me/messages/{message_id}", {"format": "full"})

    def _message_source_item(self, metadata: GmailMessageMetadata, message: dict | None, include_body: bool) -> SourceItem:
        sent_at = self._date(metadata.date)
        body = self._body_text(message.get("payload", {})).encode("utf-8") if include_body and message else b""
        external_id = f"message:{metadata.message_id}"
        if include_body:
            self._content[external_id] = body
        display = metadata.subject or f"Email from {metadata.sender or 'unknown sender'} on {metadata.date or 'unknown date'}"
        return SourceItem(
            f"{self.connector_id}:{external_id}",
            self.connector_id,
            self.connector_type,
            external_id,
            display,
            original_filename=f"{safe_filename(display) or metadata.message_id}.html" if include_body else None,
            mime_type="text/html" if include_body else "message/rfc822",
            extension=".html" if include_body else "",
            size_bytes=len(body) if include_body else None,
            modified_at=sent_at,
            source_location=f"gmail://{metadata.message_id}",
            web_url=f"https://mail.google.com/mail/u/0/#all/{metadata.message_id}",
            metadata={**self._provenance(metadata), "kind": "message", "body_materialized": include_body},
        )

    def _attachment_item(self, message_id: str, part: dict, metadata: GmailMessageMetadata) -> SourceItem:
        filename = part.get("filename") or "attachment"
        attachment_id = part.get("body", {}).get("attachmentId") or ""
        external_id = f"message:{message_id}:attachment:{attachment_id}"
        ext = "." + filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
        return SourceItem(
            f"{self.connector_id}:{external_id}",
            self.connector_id,
            self.connector_type,
            external_id,
            filename,
            parent_external_id=message_id,
            original_filename=filename,
            mime_type=part.get("mimeType"),
            extension=ext,
            size_bytes=part.get("body", {}).get("size"),
            modified_at=self._date(metadata.date),
            source_location=f"gmail://{message_id}/{attachment_id}",
            web_url=f"https://mail.google.com/mail/u/0/#all/{message_id}",
            metadata={**self._provenance(metadata), "kind": "attachment", "attachment_id": attachment_id, "gmail_attachment_id": attachment_id, "parent_gmail_message_id": message_id},
        )

    def _message_metadata_from_full(self, message: dict) -> GmailMessageMetadata:
        headers = {h.get("name","").lower(): h.get("value","") for h in message.get("payload", {}).get("headers", [])}
        return GmailMessageMetadata(
            message_id=message.get("id") or "",
            thread_id=message.get("threadId") or "",
            sender=headers.get("from", ""),
            recipients=headers.get("to", ""),
            cc=headers.get("cc", ""),
            subject=headers.get("subject", ""),
            date=headers.get("date", ""),
            label_ids=list(message.get("labelIds", [])),
        )

    def _provenance(self, metadata: GmailMessageMetadata) -> dict:
        return {
            "account": self.account_email,
            "account_id": self.connector_id,
            "message_id": metadata.message_id,
            "gmail_message_id": metadata.message_id,
            "gmail_thread_id": metadata.thread_id,
            "from": metadata.sender,
            "to": metadata.recipients,
            "cc": metadata.cc,
            "subject": metadata.subject,
            "date": metadata.date,
            "gmail_label_ids": metadata.label_ids,
            "labels": metadata.label_ids,
            "matched_categories": metadata.matched_categories or [],
            "match_reasons": metadata.match_reasons or [],
        }

    def _message_metadata(self, message_id: str) -> GmailMessageMetadata:
        message = self.api.request("GET", f"/users/me/messages/{message_id}", {
            "format": "metadata",
            "metadataHeaders": ["From", "To", "Cc", "Subject", "Date"],
        })
        headers = {h.get("name", "").lower(): h.get("value", "") for h in message.get("payload", {}).get("headers", [])}
        return GmailMessageMetadata(
            message_id=message.get("id") or message_id,
            thread_id=message.get("threadId") or "",
            sender=headers.get("from", ""),
            recipients=headers.get("to", ""),
            cc=headers.get("cc", ""),
            subject=headers.get("subject", ""),
            date=headers.get("date", ""),
            label_ids=list(message.get("labelIds", [])),
        )

    def _attachment_parts(self, payload) -> list[dict]:
        return [p for p in self._walk_parts(payload) if (p.get("filename") or "") and p.get("body", {}).get("attachmentId")]

    def _walk_parts(self, part):
        yield part
        for child in part.get("parts", []) or []:
            yield from self._walk_parts(child)

    def _body_text(self, payload) -> str:
        plain = []
        html = []
        for part in self._walk_parts(payload):
            if part.get("mimeType") not in {"text/html", "text/plain"} or not part.get("body", {}).get("data"):
                continue
            text = base64.urlsafe_b64decode(part["body"]["data"].encode("ascii")).decode("utf-8", errors="replace")
            if part.get("mimeType") == "text/plain":
                plain.append(text)
            else:
                html.append("\n\n".join(normalize_email_blocks(text)))
        chosen = "\n\n".join("\n\n".join(normalize_email_blocks(x)) for x in plain if x.strip()) or "\n\n".join(x for x in html if x.strip())
        return normalize_body_text(chosen)

    def _date(self, value: str | None) -> datetime | None:
        if not value:
            return None
        try:
            return parsedate_to_datetime(value)
        except Exception:
            return datetime.now(timezone.utc)


class _HTMLTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.hidden = 0
        self.parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        if tag in {"script", "style"}:
            self.hidden += 1
        if tag in {"br", "p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"} and self.hidden:
            self.hidden -= 1
        if tag in {"p", "div", "li", "tr"}:
            self.parts.append("\n")

    def handle_data(self, data: str) -> None:
        if not self.hidden:
            self.parts.append(data)

    def text(self) -> str:
        return "".join(self.parts)


def html_to_text(html: str) -> str:
    parser = _HTMLTextExtractor()
    parser.feed(html)
    return normalize_body_text(parser.text())


def normalize_body_text(text: str) -> str:
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in text.replace("\r", "\n").split("\n")]
    return "\n".join(line for line in lines if line).strip()


def safe_filename(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._ -]+", "_", value).strip(" ._")[:120]


def _split_attachment_external_id(external_id: str) -> tuple[str, str]:
    prefix = "message:"
    marker = ":attachment:"
    if not external_id.startswith(prefix) or marker not in external_id:
        raise ValueError(f"not a Gmail attachment external id: {external_id}")
    rest = external_id[len(prefix):]
    message_id, attachment_id = rest.split(marker, 1)
    return message_id, attachment_id
