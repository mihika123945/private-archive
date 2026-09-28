from __future__ import annotations

import base64
import io
import copy
import pickle
import sqlite3

from app.connectors.base import ConnectorScope
from app.connectors.fake import FakeConnector, FakeObject
from app.connectors.gmail import GmailConnector, html_to_text
from app.connectors.gmail_policy import GmailAccessPolicy, category_queries, classify_metadata, gmail_date_query
from app.connectors.google_drive import GoogleDriveConnector
from app.connectors.google_oauth import GoogleOAuthClient
from app.connectors.credentials import RefusingPlaintextCredentialStore
from app.connectors.models import SourceItem
from app.database import MetadataRepository
from app.ingestion import ConnectorSyncService, FolderScanner
from app.ingestion.capabilities import capability_for, support_status
from app.ingestion.policy import IngestionPolicy, ProcessingLevel


def repo(tmp_path):
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    return r


def count(r, sql):
    with r.connect() as db:
        return db.execute(sql).fetchone()[0]


def _gmail_b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii")


class FakeGmailAPI:
    def __init__(self):
        self.calls = []
        self.attachment_bytes = {
            ("approved", "att-pdf"): b"%PDF approved statement",
            ("approved", "att-msg"): b"unsupported",
        }
        self.messages = {
            "approved": self._message(
                "approved",
                "t-approved",
                "Bank statement",
                "alerts@bank.example",
                ["INBOX"],
                parts=[
                    {"mimeType": "text/plain", "body": {"data": _gmail_b64("Plain bank statement body")}},
                    {"filename": "statement.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att-pdf", "size": 23}},
                    {"filename": "legacy.msg", "mimeType": "application/vnd.ms-outlook", "body": {"attachmentId": "att-msg", "size": 11}},
                ],
            ),
            "social": self._message(
                "social",
                "t-social",
                "Party photos",
                "friend@example.com",
                ["CATEGORY_SOCIAL"],
                parts=[{"mimeType": "text/plain", "body": {"data": _gmail_b64("Social body must not download")}}],
            ),
        }

    def _message(self, message_id, thread_id, subject, sender, labels, parts):
        return {
            "id": message_id,
            "threadId": thread_id,
            "labelIds": labels,
            "payload": {
                "headers": [
                    {"name": "Subject", "value": subject},
                    {"name": "From", "value": sender},
                    {"name": "To", "value": "me@example.com"},
                    {"name": "Cc", "value": "audit@example.com"},
                    {"name": "Date", "value": "Wed, 19 Aug 2026 10:00:00 +0000"},
                ],
                "parts": parts,
            },
        }

    def request(self, method, path, params=None, body=None):
        self.calls.append((method, path, params))
        if path == "/users/me/messages":
            query = params.get("q", "")
            if "bank" in query or "statement" in query:
                return {"messages": [{"id": "approved"}, {"id": "social"}]}
            if "category:social" in query:
                return {"messages": [{"id": "social"}]}
            return {"messages": []}
        if "/attachments/" in path:
            message_id = path.split("/messages/")[1].split("/attachments/")[0]
            attachment_id = path.rsplit("/", 1)[-1]
            return {"data": base64.urlsafe_b64encode(self.attachment_bytes[(message_id, attachment_id)]).decode("ascii")}
        if "/messages/" in path:
            message_id = path.rsplit("/", 1)[-1]
            return self.messages[message_id]
        raise AssertionError(path)


def test_fake_connector_initial_sync_creates_source_items_and_parse_jobs(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("1", "note.txt", b"hello")])
    m = ConnectorSyncService(r, tmp_path / "cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)
    assert m.status == "COMPLETE" and m.items_new == 1 and m.parse_jobs_created == 1
    assert count(r, "select count(*) from source_items") == 1
    assert count(r, "select count(*) from processing_jobs where job_type='PARSE'") == 1


def test_connector_modified_and_deleted_items_are_incremental(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[FakeObject("1", "note.txt", b"hello", etag="1")])
    service = ConnectorSyncService(r, tmp_path / "cache")
    service.sync(c)
    c.upsert(FakeObject("1", "note.txt", b"changed", etag="2"))
    modified = service.sync(c)
    assert modified.items_modified == 1
    c.delete("1")
    deleted = service.sync(c)
    assert deleted.items_deleted == 1
    assert count(r, "select count(*) from document_sources where availability_status='MISSING'") == 1


def test_local_and_connector_duplicate_reuse_one_canonical_document(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    data = b"same exact content"
    (root / "statement.pdf").write_bytes(data)
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    c = FakeConnector(objects=[FakeObject("cloud1", "statement-final.pdf", data, "application/pdf")])
    ConnectorSyncService(r, tmp_path / "cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)
    assert count(r, "select count(distinct document_id) from document_sources where availability_status='AVAILABLE'") == 1
    assert count(r, "select count(*) from document_sources where availability_status='AVAILABLE'") == 2


def test_same_name_different_content_remains_separate(tmp_path):
    r = repo(tmp_path)
    c = FakeConnector(objects=[
        FakeObject("a", "statement.pdf", b"one", "application/pdf"),
        FakeObject("b", "statement.pdf", b"two", "application/pdf"),
    ])
    ConnectorSyncService(r, tmp_path / "cache").sync(c)
    assert count(r, "select count(distinct document_id) from document_sources") == 2


def test_connector_failure_does_not_abort_remaining_items(tmp_path):
    class BrokenOne(FakeConnector):
        def open_content(self, item: SourceItem):
            if item.external_id == "bad":
                raise TimeoutError("simulated timeout")
            return io.BytesIO(self.objects[item.external_id].content)

    r = repo(tmp_path)
    c = BrokenOne(objects=[FakeObject("bad", "bad.txt", b"x"), FakeObject("ok", "ok.txt", b"y")])
    m = ConnectorSyncService(r, tmp_path / "cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)
    assert m.status == "COMPLETE" and m.failures == 1
    assert count(r, "select count(*) from source_items") == 1


def test_auth_failure_is_recorded(tmp_path):
    class NoAuth(FakeConnector):
        def authenticate(self): return False

    r = repo(tmp_path)
    m = ConnectorSyncService(r, tmp_path / "cache").sync(NoAuth())
    assert m.status == "FAILED" and m.failures == 1
    assert count(r, "select count(*) from sync_runs where status='FAILED'") == 1


def test_capability_registry_classifies_required_formats():
    assert support_status(".pdf") == "SUPPORTED"
    assert support_status(".xlsx") == "SUPPORTED"
    assert capability_for(".mov").status == "DEFERRED_MEDIA"
    assert capability_for(".pages").status == "DEFERRED"
    assert support_status(".unknown") == "UNSUPPORTED"


def test_gmail_connector_normalizes_message_body_and_attachment():
    class API:
        def request(self, method, path, params=None, body=None):
            if path.endswith("/messages"):
                return {"messages": [{"id": "m1"}], "nextPageToken": None}
            if "/attachments/" in path:
                return {"data": base64.urlsafe_b64encode(b"attachment bytes").decode("ascii")}
            return {
                "id": "m1",
                "threadId": "t1",
                "payload": {
                    "headers": [
                        {"name": "Subject", "value": "Project notes"},
                        {"name": "From", "value": "a@example.com"},
                        {"name": "To", "value": "b@example.com"},
                        {"name": "Date", "value": "Mon, 17 Aug 2026 10:00:00 +0000"},
                    ],
                    "parts": [
                        {"mimeType": "text/html", "body": {"data": base64.urlsafe_b64encode(b"<p>Hello</p>").decode("ascii")}},
                        {"filename": "report.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "att1"}},
                    ],
                },
            }

    c = GmailConnector("gmail:test", token_provider=lambda: "token", account_email="user@example.com")
    c.api = API()
    items, cursor = c.list_items(ConnectorScope(include_message_bodies=True, attachments_only=False))
    assert cursor is None
    assert [x.metadata["kind"] for x in items] == ["message", "attachment"]
    assert items[1].metadata["message_id"] == "m1"
    assert items[1].metadata["attachment_id"] == "att1"
    assert c.open_content(items[0]).read() == b"Hello"
    assert c.open_content(items[1]).read() == b"attachment bytes"


def test_gmail_profile_identity_retrieval():
    class API:
        def request(self, method, path, params=None, body=None):
            assert path == "/users/me/profile"
            return {"emailAddress": "user@example.com", "messagesTotal": 12, "threadsTotal": 4, "historyId": "99"}

    c = GmailConnector("gmail:user@example.com", token_provider=lambda: "token")
    c.api = API()
    profile = c.profile()
    assert profile["email_address"] == "user@example.com"
    assert profile["history_id"] == "99"


def test_gmail_metadata_only_message_retrieval_does_not_fetch_bodies_or_attachments():
    class API:
        def __init__(self):
            self.calls = []

        def request(self, method, path, params=None, body=None):
            self.calls.append((method, path, params))
            if path == "/users/me/messages":
                return {"messages": [{"id": "m1"}, {"id": "m2"}]}
            assert params["format"] == "metadata"
            assert params["metadataHeaders"] == ["From", "To", "Subject", "Date"]
            return {
                "id": path.rsplit("/", 1)[-1],
                "threadId": "t1",
                "labelIds": ["INBOX", "IMPORTANT"],
                "payload": {
                    "headers": [
                        {"name": "Subject", "value": "Metadata only"},
                        {"name": "From", "value": "a@example.com"},
                        {"name": "To", "value": "b@example.com"},
                        {"name": "Date", "value": "Tue, 18 Aug 2026 10:00:00 +0000"},
                    ],
                    "body": {"data": "must-not-read"},
                    "parts": [{"filename": "secret.pdf", "body": {"attachmentId": "att1"}}],
                },
            }

    c = GmailConnector("gmail:user@example.com", token_provider=lambda: "token")
    api = API()
    c.api = api
    messages = c.recent_message_metadata(20)
    assert len(messages) == 2
    assert messages[0].subject == "Metadata only"
    assert messages[0].label_ids == ["INBOX", "IMPORTANT"]
    assert not any("/attachments/" in path for _, path, _ in api.calls)
    assert all(params is None or params.get("format") != "full" for _, _, params in api.calls)
    assert c._content == {}


def test_gmail_connector_account_creation_keeps_tokens_out_of_sqlite(tmp_path):
    r = repo(tmp_path)
    for email in ("one@example.com", "two@example.com"):
        connector_id = f"gmail:{email}"
        account_id = f"gmail:{email}"
        r.ensure_connector(connector_id, "gmail", f"Gmail ({email})", "CONNECTED")
        r.ensure_connector_account(account_id, connector_id, email, "CONNECTED", f"keyring:local_archive_rag_gmail:{account_id}", {"scopes": ["https://www.googleapis.com/auth/gmail.readonly"]})
        with r.connect() as db:
            db.execute("UPDATE connector_accounts SET email_address=?,display_name=?,connected_at=CURRENT_TIMESTAMP WHERE account_id=?", (email, email, account_id))
    with r.connect() as db:
        accounts = db.execute("SELECT account_id,email_address,credential_ref,scope_json FROM connector_accounts ORDER BY email_address").fetchall()
        raw = "\n".join(str(dict(row)) for row in accounts)
    assert [row["email_address"] for row in accounts] == ["one@example.com", "two@example.com"]
    assert "access_token" not in raw
    assert "refresh_token" not in raw
    assert all(row["credential_ref"].startswith("keyring:local_archive_rag_gmail:gmail:") for row in accounts)


def test_gmail_ui_account_options_are_streamlit_session_safe(tmp_path):
    from app.ui.gmail_ui import gmail_account_options, gmail_accounts

    r = repo(tmp_path)
    email = "safe@example.com"
    r.ensure_connector(f"gmail:{email}", "gmail", f"Gmail ({email})", "CONNECTED")
    r.ensure_connector_account(f"gmail:{email}", f"gmail:{email}", email, "CONNECTED", f"keyring:local_archive_rag_gmail:gmail:{email}", {"scopes": ["https://www.googleapis.com/auth/gmail.readonly"]})
    with r.connect() as db:
        db.execute("UPDATE connector_accounts SET email_address=?,display_name=?,connected_at=CURRENT_TIMESTAMP WHERE account_id=?", (email, email, f"gmail:{email}"))

    accounts = gmail_accounts(r)
    options, labels = gmail_account_options(accounts)
    assert accounts and isinstance(accounts[0], dict)
    assert not any(isinstance(option, sqlite3.Row) for option in options)
    assert options == [f"gmail:{email}"]
    assert labels[options[0]] == email
    assert pickle.loads(pickle.dumps(options)) == options
    assert copy.deepcopy(options) == options


def test_gmail_native_category_queries_and_spam_trash_date_filters():
    policy = GmailAccessPolicy("gmail:a@example.com", ["PERSONAL", "SOCIAL", "PROMOTIONS", "UPDATES", "FORUMS"], date_from="2025-01-01", date_to="2026-08-19")
    queries = {category: query for category, _, query in category_queries(policy)}
    assert queries["PERSONAL"].endswith("category:personal")
    assert queries["SOCIAL"].endswith("category:social")
    assert queries["PROMOTIONS"].endswith("category:promotions")
    assert queries["UPDATES"].endswith("category:updates")
    assert queries["FORUMS"].endswith("category:forums")
    assert all("after:2024/12/31" in query and "before:2026/08/20" in query for query in queries.values())
    assert all("-in:spam" in query and "-in:trash" in query for query in queries.values())
    assert gmail_date_query("2025-01-01", "2025-01-31") == ["after:2024/12/31", "before:2025/02/01"]


def test_gmail_financial_and_job_metadata_heuristics_with_reasons():
    categories, reasons = classify_metadata("Your bank statement is ready", "alerts@bank.example", [], ["FINANCIAL"], [])
    assert categories == ["FINANCIAL"]
    assert "subject contains statement" in reasons
    categories, reasons = classify_metadata("Interview schedule", "recruiter@example.com", [], ["JOB_CAREER"], [])
    assert categories == ["JOB_CAREER"]
    assert "subject contains interview" in reasons


def test_gmail_bank_employer_job_alert_is_not_financial_false_positive():
    categories, reasons = classify_metadata(
        "Business Analyst at IndusInd Bank",
        "LinkedIn Job Alerts <jobs-noreply@linkedin.com>",
        [],
        ["FINANCIAL", "JOB_CAREER"],
        [],
    )
    assert categories == ["JOB_CAREER"]
    assert any("linkedin job alerts" in reason for reason in reasons)


def test_gmail_actual_bank_statement_remains_financial():
    categories, reasons = classify_metadata("Your monthly bank statement is ready", "alerts@bank.example", [], ["FINANCIAL", "JOB_CAREER"], [])
    assert categories == ["FINANCIAL"]
    assert any("statement" in reason for reason in reasons)


def test_gmail_financial_job_can_be_multi_label_when_both_intents_exist():
    categories, reasons = classify_metadata("Tax reporting analyst role interview", "recruiter@example.com", [], ["FINANCIAL", "JOB_CAREER"], [])
    assert categories == ["FINANCIAL", "JOB_CAREER"]
    assert any("tax" in reason for reason in reasons)
    assert any("interview" in reason or "recruiter" in reason for reason in reasons)


def test_gmail_preview_uses_or_across_categories_and_deduplicates_metadata_only():
    class API:
        def __init__(self):
            self.calls = []

        def request(self, method, path, params=None, body=None):
            self.calls.append((method, path, params))
            if path == "/users/me/messages":
                if "category:personal" in params["q"]:
                    return {"messages": [{"id": "m1"}, {"id": "shared"}]}
                if "interview" in params["q"]:
                    return {"messages": [{"id": "m2"}, {"id": "shared"}]}
                return {"messages": []}
            message_id = path.rsplit("/", 1)[-1]
            data = {
                "m1": ("Family update", "mom@example.com", ["CATEGORY_PERSONAL"]),
                "m2": ("Interview invitation", "recruiter@example.com", []),
                "shared": ("Interview with family office", "recruiter@example.com", ["CATEGORY_PERSONAL"]),
            }[message_id]
            return {
                "id": message_id,
                "threadId": f"t-{message_id}",
                "labelIds": data[2],
                "payload": {"headers": [
                    {"name": "Subject", "value": data[0]},
                    {"name": "From", "value": data[1]},
                    {"name": "Date", "value": "Wed, 19 Aug 2026 10:00:00 +0000"},
                ]},
            }

    connector = GmailConnector("gmail:test", token_provider=lambda: "token")
    api = API()
    connector.api = api
    messages = connector.preview_matching_metadata(GmailAccessPolicy("gmail:test", ["PERSONAL", "JOB_CAREER"], date_from="2026-01-01"), 50)
    assert [m.message_id for m in messages] == ["m1", "shared", "m2"]
    assert len({m.message_id for m in messages}) == 3
    assert next(m for m in messages if m.message_id == "shared").matched_categories == ["PERSONAL", "JOB_CAREER"]
    assert not any("/attachments/" in path for _, path, _ in api.calls)
    assert all(params is None or params.get("format") != "full" for _, _, params in api.calls)
    assert connector._content == {}


def test_gmail_custom_label_preview_and_label_listing():
    class API:
        def request(self, method, path, params=None, body=None):
            if path == "/users/me/labels":
                return {"labels": [{"id": "Label_1", "name": "Taxes", "type": "user"}, {"id": "INBOX", "name": "INBOX", "type": "system"}]}
            if path == "/users/me/messages":
                assert "label:Label_1" in params["q"]
                return {"messages": [{"id": "tax1"}]}
            return {"id": "tax1", "threadId": "t1", "labelIds": ["Label_1"], "payload": {"headers": [{"name": "Subject", "value": "Tax form"}, {"name": "From", "value": "tax@example.com"}]}}

    connector = GmailConnector("gmail:test", token_provider=lambda: "token")
    connector.api = API()
    assert connector.labels()[0]["name"] == "Taxes"
    messages = connector.preview_matching_metadata(GmailAccessPolicy("gmail:test", ["OTHER_CUSTOM"], ["Label_1"]), 50)
    assert messages[0].matched_categories == ["LABEL:Label_1"]
    assert messages[0].match_reasons == ["Gmail label Label_1"]


def test_gmail_html_only_extraction_and_plain_preference():
    assert html_to_text("<html><style>x</style><body><p>Hello <b>there</b></p><script>bad()</script></body></html>") == "Hello there"
    c = GmailConnector("gmail:test", token_provider=lambda: "token")
    payload = {"parts": [
        {"mimeType": "text/html", "body": {"data": _gmail_b64("<p>HTML version</p>")}},
        {"mimeType": "text/plain", "body": {"data": _gmail_b64("Plain version")}},
    ]}
    assert c._body_text(payload) == "Plain version"


def test_gmail_approved_body_fetched_and_unapproved_never_fetched():
    api = FakeGmailAPI()
    c = GmailConnector("gmail:me@example.com", token_provider=lambda: "token", account_email="me@example.com")
    c.api = api
    items, _ = c.approved_items(GmailAccessPolicy("gmail:me@example.com", ["FINANCIAL"], [], "email_body"))
    assert [item.external_id for item in items] == ["message:approved"]
    assert items[0].extension == ".html"
    assert c.open_content(items[0]).read() == b"Plain bank statement body"
    full_calls = [path for _, path, params in api.calls if "/messages/" in path and params and params.get("format") == "full"]
    assert full_calls == ["/users/me/messages/approved"]
    assert not any("/messages/social" in path and params and params.get("format") == "full" for _, path, params in api.calls)
    assert not any("/attachments/" in path for _, path, _ in api.calls)


def test_gmail_content_access_modes():
    for mode, expected in {
        "metadata_only": [""],
        "email_body": [".html"],
        "attachments_only": ["", ".pdf", ".msg"],
        "email_body_attachments": [".html", ".pdf", ".msg"],
    }.items():
        api = FakeGmailAPI()
        c = GmailConnector("gmail:me@example.com", token_provider=lambda: "token")
        c.api = api
        items, _ = c.approved_items(GmailAccessPolicy("gmail:me@example.com", ["FINANCIAL"], [], mode))
        assert [item.extension for item in items] == expected


def test_gmail_attachment_child_item_and_provenance():
    api = FakeGmailAPI()
    c = GmailConnector("gmail:me@example.com", token_provider=lambda: "token", account_email="me@example.com")
    c.api = api
    items, _ = c.approved_items(GmailAccessPolicy("gmail:me@example.com", ["FINANCIAL"], [], "attachments_only"))
    attachment = next(item for item in items if item.extension == ".pdf")
    assert attachment.parent_external_id == "approved"
    assert attachment.metadata["parent_gmail_message_id"] == "approved"
    assert attachment.metadata["gmail_attachment_id"] == "att-pdf"
    assert attachment.metadata["gmail_thread_id"] == "t-approved"
    assert attachment.metadata["from"] == "alerts@bank.example"
    assert attachment.metadata["cc"] == "audit@example.com"
    assert c.open_content(attachment).read() == b"%PDF approved statement"


def test_gmail_controlled_sync_creates_ready_items_and_is_idempotent(tmp_path):
    from app.ui.gmail_ui import sync_approved_gmail
    from app.ui.processing_queue import processing_queue_rows

    r = repo(tmp_path)
    account = {"account_id": "gmail:me@example.com", "connector_id": "gmail:me@example.com", "email_address": "me@example.com"}
    policy = GmailAccessPolicy(account["account_id"], ["FINANCIAL"], [], "email_body_attachments", "2026-08-01", "2026-08-31")
    c = GmailConnector(account["connector_id"], token_provider=lambda: "token", account_email=account["email_address"])
    c.api = FakeGmailAPI()
    first = sync_approved_gmail(r, c, account, policy)
    second = sync_approved_gmail(r, c, account, policy)
    assert first.messages_found == 1
    assert first.attachments_found == 2
    assert count(r, "SELECT COUNT(*) FROM source_items WHERE connector_type='gmail'") == 3
    assert count(r, "SELECT COUNT(*) FROM source_items WHERE connector_type='gmail' AND processing_level='FULL_INDEX'") == 2
    assert count(r, "SELECT COUNT(*) FROM source_items WHERE connector_type='gmail' AND progressive_state='DEFERRED'") == 1
    assert second.items_new == 0
    rows = processing_queue_rows(r, "Gmail")
    assert {row["filename"] for row in rows} == {"Bank statement", "statement.pdf"}
    assert {row["source"] for row in rows} == {"Gmail"}


def test_gmail_metadata_only_sync_never_queues_full_index(tmp_path):
    from app.ui.gmail_ui import sync_approved_gmail
    from app.ui.processing_queue import processing_queue_rows

    r = repo(tmp_path)
    account = {"account_id": "gmail:me@example.com", "connector_id": "gmail:me@example.com", "email_address": "me@example.com"}
    c = GmailConnector(account["connector_id"], token_provider=lambda: "token", account_email=account["email_address"])
    c.api = FakeGmailAPI()
    sync_approved_gmail(r, c, account, GmailAccessPolicy(account["account_id"], ["FINANCIAL"], [], "metadata_only"))
    assert count(r, "SELECT COUNT(*) FROM source_items WHERE connector_type='gmail'") == 1
    assert count(r, "SELECT COUNT(*) FROM source_items WHERE connector_type='gmail' AND processing_level='METADATA_ONLY'") == 1
    assert processing_queue_rows(r, "Gmail") == []


def test_gmail_file_size_budget_prevents_large_attachment_download(tmp_path):
    from app.ui.gmail_ui import sync_approved_gmail

    r = repo(tmp_path)
    api = FakeGmailAPI()
    api.messages["approved"]["payload"]["parts"][1]["body"]["size"] = 30 * 1024 * 1024
    c = GmailConnector("gmail:me@example.com", token_provider=lambda: "token", account_email="me@example.com")
    c.api = api
    account = {"account_id": "gmail:me@example.com", "connector_id": "gmail:me@example.com", "email_address": "me@example.com"}
    sync_approved_gmail(r, c, account, GmailAccessPolicy(account["account_id"], ["FINANCIAL"], [], "attachments_only"))
    assert not any("/attachments/att-pdf" in path for _, path, _ in api.calls)


def test_gmail_account_policy_isolation(tmp_path):
    from app.ui.gmail_ui import sync_approved_gmail

    r = repo(tmp_path)
    a = {"account_id": "gmail:a@example.com", "connector_id": "gmail:a@example.com", "email_address": "a@example.com"}
    b = {"account_id": "gmail:b@example.com", "connector_id": "gmail:b@example.com", "email_address": "b@example.com"}
    ca = GmailConnector(a["connector_id"], token_provider=lambda: "token", account_email=a["email_address"])
    cb = GmailConnector(b["connector_id"], token_provider=lambda: "token", account_email=b["email_address"])
    ca.api = FakeGmailAPI()
    cb.api = FakeGmailAPI()
    sync_approved_gmail(r, ca, a, GmailAccessPolicy(a["account_id"], ["FINANCIAL"], [], "email_body"))
    sync_approved_gmail(r, cb, b, GmailAccessPolicy(b["account_id"], ["SOCIAL"], [], "email_body"))
    with r.connect() as db:
        rows = db.execute("SELECT connector_id,metadata_json FROM source_items WHERE connector_type='gmail' ORDER BY connector_id").fetchall()
    assert {row["connector_id"] for row in rows} == {"gmail:a@example.com", "gmail:b@example.com"}
    assert any("FINANCIAL" in row["metadata_json"] for row in rows if row["connector_id"] == a["connector_id"])
    assert any("SOCIAL" in row["metadata_json"] for row in rows if row["connector_id"] == b["connector_id"])


def test_gmail_attachment_exact_byte_dedup_with_local_file(tmp_path):
    from app.ui.gmail_ui import sync_approved_gmail

    root = tmp_path / "local"
    root.mkdir()
    (root / "statement.pdf").write_bytes(b"%PDF approved statement")
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    account = {"account_id": "gmail:me@example.com", "connector_id": "gmail:me@example.com", "email_address": "me@example.com"}
    c = GmailConnector(account["connector_id"], token_provider=lambda: "token", account_email=account["email_address"])
    c.api = FakeGmailAPI()
    sync_approved_gmail(r, c, account, GmailAccessPolicy(account["account_id"], ["FINANCIAL"], [], "attachments_only"))
    assert count(r, "SELECT COUNT(DISTINCT document_id) FROM document_sources WHERE canonical_hash IS NOT NULL") == 1
    assert count(r, "SELECT COUNT(*) FROM document_sources WHERE filename='statement.pdf' AND availability_status='AVAILABLE'") == 2


def test_gmail_policy_persistence_is_per_account(tmp_path):
    from app.ui.gmail_ui import load_gmail_policy, save_gmail_policy

    r = repo(tmp_path)
    for email in ("a@example.com", "b@example.com"):
        r.ensure_connector(f"gmail:{email}", "gmail", f"Gmail ({email})", "CONNECTED")
        r.ensure_connector_account(f"gmail:{email}", f"gmail:{email}", email, "CONNECTED", f"keyring:local_archive_rag_gmail:gmail:{email}", {})
    save_gmail_policy(r, GmailAccessPolicy("gmail:a@example.com", ["PERSONAL"], [], "metadata_only", "2025-01-01", None, True, True))
    save_gmail_policy(r, GmailAccessPolicy("gmail:b@example.com", ["JOB_CAREER"], ["Label_2"], "email_body", None, "2026-08-19", False, True))
    a = load_gmail_policy(r, "gmail:a@example.com")
    b = load_gmail_policy(r, "gmail:b@example.com")
    assert a.selected_categories == ["PERSONAL"]
    assert a.date_from == "2025-01-01"
    assert b.selected_categories == ["JOB_CAREER"]
    assert b.selected_custom_label_ids == ["Label_2"]
    assert b.content_access_mode == "email_body"
    assert not b.exclude_spam and b.exclude_trash


def test_google_drive_connector_exports_native_docs_and_downloads_binary():
    class API:
        def __init__(self): self.downloads = []
        def request(self, method, path, params=None, body=None):
            return {
                "files": [
                    {"id": "bin1", "name": "scan.pdf", "mimeType": "application/pdf", "size": "3", "md5Checksum": "abc", "version": "1", "webViewLink": "https://drive/bin1", "parents": ["root"], "trashed": False},
                    {"id": "doc1", "name": "Notes", "mimeType": "application/vnd.google-apps.document", "version": "2", "webViewLink": "https://drive/doc1", "parents": ["root"], "trashed": False},
                ]
            }
        def download(self, path, params=None):
            self.downloads.append((path, params))
            return b"docx bytes" if path.endswith("/export") else b"pdf"

    c = GoogleDriveConnector("drive:test", token_provider=lambda: "token")
    api = API()
    c.api = api
    items, _ = c.list_items(ConnectorScope(folder_ids=["root"]))
    assert items[0].extension == ".pdf"
    assert items[1].extension == ".docx"
    assert items[1].metadata["export_mime_type"].endswith("wordprocessingml.document")
    assert c.open_content(items[0]).read() == b"pdf"
    assert c.open_content(items[1]).read() == b"docx bytes"
    assert api.downloads[1][1]["mimeType"].endswith("wordprocessingml.document")


def test_google_drive_refuses_full_drive_listing_without_folder_scope():
    class API:
        def request(self, method, path, params=None, body=None):
            return {"files": []}

    c = GoogleDriveConnector("drive:test", token_provider=lambda: "token")
    c.api = API()
    try:
        c.list_items(ConnectorScope())
        assert False
    except Exception as error:
        assert "Full account sync is disabled" in str(error)


def test_google_drive_explicit_file_selection_uses_files_get_only():
    class API:
        def __init__(self): self.paths = []
        def request(self, method, path, params=None, body=None):
            self.paths.append(path)
            return {"id": path.rsplit("/", 1)[-1], "name": "picked.pdf", "mimeType": "application/pdf", "size": "3", "md5Checksum": "abc", "version": "1", "parents": ["folder"], "trashed": False}

    c = GoogleDriveConnector("drive:test", token_provider=lambda: "token")
    api = API()
    c.api = api
    items, cursor = c.list_items(ConnectorScope(file_ids=["picked-id"]))
    assert cursor is None
    assert items[0].external_id == "picked-id"
    assert api.paths == ["/files/picked-id"]


def test_oauth_helper_generates_google_authorization_url_without_plaintext_tokens():
    store = RefusingPlaintextCredentialStore()
    client = GoogleOAuthClient("client-id", None, "http://127.0.0.1/callback", ["scope-a"], store, "gmail", "user@example.com")
    session = client.begin()
    assert "accounts.google.com" in session.authorization_url
    assert "code_challenge=" in session.authorization_url
    try:
        store.set("gmail", "user@example.com", {"access_token": "secret"})
        assert False
    except RuntimeError as error:
        assert "Plaintext credential storage is disabled" in str(error)
