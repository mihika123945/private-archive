from __future__ import annotations

import base64
import json
from pathlib import Path

from app.connectors.base import ConnectorScope
from app.connectors.outlook import OutlookConnector
from app.connectors.outlook_policy import OutlookAccessPolicy
from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider
from app.ingestion.connectors import ConnectorSyncService
from app.ingestion.policy import IngestionPolicy, ProcessingBudget, ProcessingLevel, PrivacyLevel
from app.ui.outlook_ui import outlook_zero_message_cause, save_outlook_policy, sync_selected_outlook
from app.ui.processing_queue import process_queue_items, processing_queue_rows


class FakeOutlookAPI:
    def __init__(self) -> None:
        self.calls = []
        self.messages = [
            {
                "id": "m1",
                "conversationId": "c1",
                "receivedDateTime": "2026-08-21T10:00:00Z",
                "sentDateTime": "2026-08-21T09:59:00Z",
                "from": {"emailAddress": {"address": "recruiter@company.com"}},
                "toRecipients": [{"emailAddress": {"address": "me@outlook.com"}}],
                "ccRecipients": [],
                "subject": "Job interview details",
                "categories": ["Blue"],
                "hasAttachments": True,
                "internetMessageId": "<m1@example>",
                "webLink": "https://outlook.office.com/mail/m1",
                "parentFolderId": "inbox",
            },
            {
                "id": "m2",
                "conversationId": "c2",
                "receivedDateTime": "2026-08-20T10:00:00Z",
                "sentDateTime": "2026-08-20T09:59:00Z",
                "from": {"emailAddress": {"address": "bank@example.com"}},
                "toRecipients": [{"emailAddress": {"address": "me@outlook.com"}}],
                "ccRecipients": [],
                "subject": "Bank statement",
                "categories": ["Finance"],
                "hasAttachments": False,
                "internetMessageId": "<m2@example>",
                "webLink": "https://outlook.office.com/mail/m2",
                "parentFolderId": "inbox",
            },
        ]
        self.attachment_bytes = b"Outlook attachment text"

    def request(self, method: str, path: str, params: dict | None = None, body: bytes | None = None):
        params = params or {}
        self.calls.append((method, path, dict(params), body))
        if path in {"/me/messages", "/me/mailFolders/inbox/messages", "/me/mailFolders/sentitems/messages"}:
            assert "body" not in params.get("$select", "")
            return {"value": self.messages}
        if path == "/me":
            return {"id": "acct", "displayName": "Me Outlook", "mail": "me@outlook.com", "userPrincipalName": "me@outlook.com"}
        if path == "/me/messages/m1":
            row = dict(self.messages[0])
            if "body" in params.get("$select", ""):
                row["body"] = {"contentType": "html", "content": "<html><body><p>Visible Outlook body text</p><img src='track'></body></html>"}
            return row
        if path == "/me/messages/m2":
            row = dict(self.messages[1])
            if "body" in params.get("$select", ""):
                row["body"] = {"contentType": "text", "content": "Statement body text"}
            return row
        if path == "/me/messages/m1/attachments":
            assert "contentBytes" not in params.get("$select", "")
            return {"value": [{"id": "a1", "name": "attachment.txt", "contentType": "text/plain", "size": len(self.attachment_bytes), "isInline": False}]}
        if path == "/me/messages/m1/attachments/a1":
            return {"id": "a1", "name": "attachment.txt", "contentType": "text/plain", "size": len(self.attachment_bytes), "contentBytes": base64.b64encode(self.attachment_bytes).decode("ascii")}
        raise AssertionError((method, path, params, body))


def repo(tmp_path: Path) -> MetadataRepository:
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    r.ensure_connector("outlook:acct", "outlook", "Outlook (me@outlook.com)", "CONNECTED")
    r.ensure_connector_account("outlook:acct", "outlook:acct", "acct", "CONNECTED", "keyring:outlook:acct", {"scopes": ["Mail.Read"]})
    with r.connect() as db:
        db.execute("UPDATE connector_accounts SET email_address='me@outlook.com' WHERE account_id='outlook:acct'")
    return r


def connector() -> OutlookConnector:
    c = OutlookConnector("outlook:acct", token_provider=lambda: "token", account_email="me@outlook.com")
    c.api = FakeOutlookAPI()
    return c


def source_items(r: MetadataRepository):
    with r.connect() as db:
        return [dict(row) for row in db.execute("SELECT * FROM source_items WHERE connector_type='outlook' ORDER BY external_id").fetchall()]


def test_outlook_metadata_only_sync_downloads_no_body_or_attachments(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], content_access_mode="metadata_only")

    metrics = sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)

    assert metrics.messages_found == 2
    assert metrics.bytes_downloaded == 0
    assert metrics.email_bodies_added == 0
    assert metrics.attachments_downloaded == 0
    assert len(source_items(r)) == 2
    assert all(row["processing_level"] == "METADATA_ONLY" for row in source_items(r))
    assert all("body" not in call[2].get("$select", "") for call in c.api.calls if "/messages" in call[1])
    assert processing_queue_rows(r, "Outlook") == []


def test_outlook_zero_message_diagnostic_reports_direct_and_controlled_counts(tmp_path):
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], content_access_mode="email_body_attachments", date_from="2026-08-01", date_to="2026-08-31")

    diagnostic = c.sync_diagnostic(policy, 5)

    assert diagnostic["authenticated_account_label"] == "me@outlook.com"
    assert diagnostic["direct_inbox"]["raw_metadata_message_count"] == 2
    assert diagnostic["direct_inbox"]["has_attachment_count"] == 1
    assert diagnostic["direct_sent"]["raw_metadata_message_count"] == 2
    assert diagnostic["controlled"]["raw_metadata_message_count"] == 2
    assert diagnostic["controlled"]["post_filter_count"] == 2
    assert diagnostic["controlled"]["content_mode"] == "email_body_attachments"
    assert diagnostic["controlled"]["attachment_enabled"] is True
    assert "body" not in diagnostic["controlled"]["select"]


def test_outlook_zero_message_cause_identifies_app_category_filter():
    cause = outlook_zero_message_cause({
        "raw_metadata_message_count": 4,
        "after_sender_subject_filter_count": 4,
        "post_filter_count": 0,
        "app_category_filter": True,
    })

    assert "App-defined category filters excluded all returned Outlook messages" in cause


def test_outlook_sync_limit_is_passed_to_graph_top(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], content_access_mode="metadata_only")

    sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy, max_messages=5)

    calls = [call for call in c.api.calls if call[1] == "/me/mailFolders/inbox/messages"]
    assert calls[0][2]["$top"] == 5


def test_outlook_body_mode_sync_queues_body_without_downloading_until_processing(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], app_categories=["JOB_CAREER"], content_access_mode="email_body")

    metrics = sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)
    rows = processing_queue_rows(r, "Outlook")

    assert metrics.email_bodies_added == 0
    assert metrics.bytes_downloaded == 0
    assert len(rows) == 1
    assert rows[0]["filename"] == "Job interview details"
    report = process_queue_items(r, [rows[0]["queue_id"]], HashEmbeddingProvider(), {"outlook:acct": c})
    assert report["fully_indexed"] == 1
    assert c.bodies_retrieved == 1
    with r.connect() as db:
        assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] >= 1
        assert db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] >= 1
        cache_state = db.execute("SELECT cache_state FROM source_items WHERE external_id='message:m1'").fetchone()[0]
    assert cache_state == "RELEASED"


def test_outlook_attachment_only_sync_lazily_downloads_attachment_in_processing(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], app_categories=["JOB_CAREER"], content_access_mode="attachments_only")

    metrics = sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)
    rows = processing_queue_rows(r, "Outlook")

    assert metrics.attachments_found == 1
    assert metrics.attachments_downloaded == 0
    assert len(rows) == 1
    assert rows[0]["filename"] == "attachment.txt"
    report = process_queue_items(r, [rows[0]["queue_id"]], HashEmbeddingProvider(), {"outlook:acct": c})
    assert report["fully_indexed"] == 1
    assert c.attachments_downloaded == 1
    with r.connect() as db:
        meta = json.loads(db.execute("SELECT metadata_json FROM source_items WHERE external_id LIKE '%attachment%'").fetchone()[0])
        assert meta["parent_outlook_message_id"] == "m1"
        assert meta["subject"] == "Job interview details"


def test_outlook_body_plus_attachment_sync_creates_both_item_types(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], app_categories=["JOB_CAREER"], content_access_mode="email_body_attachments")

    sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)
    rows = processing_queue_rows(r, "Outlook")

    assert {row["filename"] for row in rows} == {"Job interview details", "attachment.txt"}


def test_outlook_attachment_parent_external_id_directly_matches_message(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], app_categories=["JOB_CAREER"], content_access_mode="email_body_attachments")

    sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)

    with r.connect() as db:
        attachment = db.execute("SELECT external_id,parent_external_id FROM source_items WHERE external_id LIKE '%:attachment:%'").fetchone()
        parent = db.execute("SELECT external_id FROM source_items WHERE external_id=?", (attachment["parent_external_id"],)).fetchone()
    assert attachment["parent_external_id"] == "message:m1"
    assert parent["external_id"] == attachment["parent_external_id"]


def test_outlook_cached_html_uses_email_body_parser(tmp_path):
    from app.parsers.registry import ParserRegistry

    path = tmp_path / "connector-cache" / "outlook" / "outlook_acct" / "message.html"
    path.parent.mkdir(parents=True)
    path.write_text("<html><body><p>Visible Outlook body text</p></body></html>", encoding="utf-8")

    assert ParserRegistry().get(path).name == "gmail_email_body"


def test_outlook_folder_date_sender_subject_filters_are_sent_to_graph(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["sentitems"], sender_domain="company.com", subject_keyword="interview", content_access_mode="metadata_only", date_from="2026-08-01", date_to="2026-08-31")

    sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)

    calls = [call for call in c.api.calls if call[1] == "/me/mailFolders/sentitems/messages"]
    assert calls
    assert "receivedDateTime ge 2026-08-01T00:00:00Z" in calls[0][2]["$filter"]
    assert "receivedDateTime le 2026-08-31T23:59:59Z" in calls[0][2]["$filter"]
    assert [row["external_id"] for row in source_items(r)] == ["message:m1"]


def test_outlook_repeated_sync_is_idempotent(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], content_access_mode="metadata_only")

    first = sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)
    second = sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)

    assert first.items_new == 2
    assert second.duplicates_found >= 0
    assert len(source_items(r)) == 2


def test_outlook_policy_save_does_not_mark_items_out_of_scope(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], content_access_mode="email_body")
    sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)

    save_outlook_policy(r, policy)

    with r.connect() as db:
        statuses = {row[0] for row in db.execute("SELECT DISTINCT scope_status FROM source_items WHERE connector_type='outlook'").fetchall()}
    assert statuses == {"ACTIVE_SCOPE"}


def test_outlook_items_remain_active_scope_after_repository_initialize(tmp_path):
    r = repo(tmp_path)
    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], content_access_mode="email_body")
    sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)

    MetadataRepository(tmp_path / "state.db").initialize()

    with r.connect() as db:
        statuses = {row[0] for row in db.execute("SELECT DISTINCT scope_status FROM source_items WHERE connector_type='outlook'").fetchall()}
    assert statuses == {"ACTIVE_SCOPE"}


def test_outlook_cross_source_duplicate_attachment_reuses_canonical(tmp_path):
    from app.ingestion import FolderScanner

    r = repo(tmp_path)
    local = tmp_path / "local"
    local.mkdir()
    (local / "attachment.txt").write_bytes(b"Outlook attachment text")
    FolderScanner(r).scan(local)
    local_id = processing_queue_rows(r, "Local")[0]["queue_id"]
    assert process_queue_items(r, [local_id], HashEmbeddingProvider())["fully_indexed"] == 1

    c = connector()
    policy = OutlookAccessPolicy("outlook:acct", ["inbox"], app_categories=["JOB_CAREER"], content_access_mode="attachments_only")
    sync_selected_outlook(r, c, {"account_id": "outlook:acct", "connector_id": "outlook:acct"}, policy)
    outlook_id = processing_queue_rows(r, "Outlook")[0]["queue_id"]
    report = process_queue_items(r, [outlook_id], HashEmbeddingProvider(), {"outlook:acct": c})

    assert report["already_searchable"] == 1 or report["fully_indexed"] == 1
    with r.connect() as db:
        docs = db.execute("SELECT DISTINCT document_id FROM document_sources WHERE filename='attachment.txt' AND availability_status='AVAILABLE'").fetchall()
        assert len(docs) == 1
