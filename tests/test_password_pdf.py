from __future__ import annotations

import io

import pytest

from app.database import MetadataRepository
from app.embeddings import HashEmbeddingProvider
from app.ingestion import ConnectorSyncService, FolderScanner
from app.ingestion.policy import IngestionPolicy, ProcessingLevel
from app.parsers.pdf_parser import PDFIncorrectPasswordError, PDFParser, PDFPasswordRequiredError
from app.parsers.registry import ParserRegistry
from app.ui.processing_queue import DRIVE_CONNECTOR_ID, process_queue_items, processing_queue_rows, result_category


def repo(tmp_path):
    r = MetadataRepository(tmp_path / "state.db")
    r.initialize()
    return r


def encrypted_pdf_bytes(password: str = "secret") -> bytes:
    import fitz

    doc = fitz.open()
    page = doc.new_page(width=300, height=200)
    page.insert_text((36, 72), "Private statement text with enough readable characters for native extraction")
    data = doc.tobytes(encryption=fitz.PDF_ENCRYPT_AES_256, owner_pw=password, user_pw=password)
    doc.close()
    return data


def test_encrypted_pdf_detected_without_password(tmp_path):
    path = tmp_path / "locked.pdf"
    path.write_bytes(encrypted_pdf_bytes())
    with pytest.raises(PDFPasswordRequiredError):
        PDFParser().parse(path, "doc")


def test_incorrect_password_raises_recoverable_error(tmp_path):
    path = tmp_path / "locked.pdf"
    path.write_bytes(encrypted_pdf_bytes())
    with pytest.raises(PDFIncorrectPasswordError):
        PDFParser(passwords={str(path): "wrong"}).parse(path, "doc")


def test_correct_password_parses_pdf(tmp_path):
    path = tmp_path / "locked.pdf"
    path.write_bytes(encrypted_pdf_bytes())
    parsed = PDFParser(passwords={str(path): "secret"}).parse(path, "doc")
    assert "Private statement text" in parsed.sections[0].text


def test_local_encrypted_pdf_without_password_becomes_needs_review(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    (root / "locked.pdf").write_bytes(encrypted_pdf_bytes())
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    source_id = processing_queue_rows(r, "Local")[0]["queue_id"]
    report = process_queue_items(r, [source_id], HashEmbeddingProvider())
    assert report["needs_review"] == 1
    assert report["failed"] == 0
    assert report["new_chunks"] == 0
    assert report["new_embeddings"] == 0
    with r.connect() as db:
        assert db.execute("SELECT progressive_state FROM document_sources").fetchone()[0] == "PASSWORD_REQUIRED"
        assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0
        raw = "\n".join(str(dict(row)) for row in db.execute("SELECT * FROM document_sources UNION ALL SELECT * FROM document_sources").fetchall())
    assert "secret" not in raw


def test_local_encrypted_pdf_correct_password_full_indexes(tmp_path):
    root = tmp_path / "local"
    root.mkdir()
    path = root / "locked.pdf"
    path.write_bytes(encrypted_pdf_bytes())
    r = repo(tmp_path)
    FolderScanner(r).scan(root)
    queue_id = processing_queue_rows(r, "Local")[0]["queue_id"]
    first = process_queue_items(r, [queue_id], HashEmbeddingProvider())
    assert first["needs_review"] == 1
    report = process_queue_items(
        r,
        [queue_id],
        HashEmbeddingProvider(),
        parser_registry_factory=lambda is_image: ParserRegistry(image_ocr=is_image, pdf_passwords={str(path): "secret"}),
    )
    assert report["fully_indexed"] == 1
    with r.connect() as db:
        assert db.execute("SELECT progressive_state FROM document_sources").fetchone()[0] == "FULLY_INDEXED"
        assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] > 0
        assert db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] > 0


def test_result_category_password_required_is_needs_review():
    category, reason = result_category("FULL_INDEX", {"state": "PASSWORD_REQUIRED"}, {})
    assert category == "NEEDS_REVIEW"
    assert "password" in reason.lower()


def test_drive_encrypted_pdf_password_required(tmp_path):
    from app.connectors.fake import FakeConnector, FakeObject

    r = repo(tmp_path)
    class FakeDrive(FakeConnector):
        connector_type = "google_drive"

    c = FakeDrive(connector_id=DRIVE_CONNECTOR_ID, objects=[FakeObject("locked", "locked.pdf", encrypted_pdf_bytes(), "application/pdf")])
    ConnectorSyncService(r, tmp_path / "cache", IngestionPolicy(processing_level=ProcessingLevel.FULL_INDEX)).sync(c)
    queue_id = processing_queue_rows(r, "Google Drive")[0]["queue_id"]
    report = process_queue_items(r, [queue_id], HashEmbeddingProvider(), {DRIVE_CONNECTOR_ID: c})
    assert report["needs_review"] == 1
    assert report["failed"] == 0


def test_gmail_encrypted_pdf_password_required_preserves_provenance(tmp_path):
    from app.connectors.gmail import GmailConnector
    from app.connectors.gmail_policy import GmailAccessPolicy
    from app.ui.gmail_ui import sync_approved_gmail

    class API:
        def request(self, method, path, params=None, body=None):
            if path == "/users/me/messages":
                return {"messages": [{"id": "m"}]}
            if "/attachments/" in path:
                import base64
                return {"data": base64.urlsafe_b64encode(encrypted_pdf_bytes()).decode("ascii")}
            return {"id": "m", "threadId": "t", "labelIds": [], "payload": {"headers": [
                {"name": "Subject", "value": "Bank statement"},
                {"name": "From", "value": "bank@example.com"},
                {"name": "Date", "value": "Wed, 19 Aug 2026 10:00:00 +0000"},
            ], "parts": [{"filename": "locked.pdf", "mimeType": "application/pdf", "body": {"attachmentId": "a", "size": len(encrypted_pdf_bytes())}}]}}

    r = repo(tmp_path)
    account = {"account_id": "gmail:me@example.com", "connector_id": "gmail:me@example.com", "email_address": "me@example.com"}
    c = GmailConnector(account["connector_id"], token_provider=lambda: "token", account_email=account["email_address"])
    c.api = API()
    sync_approved_gmail(r, c, account, GmailAccessPolicy(account["account_id"], ["FINANCIAL"], [], "attachments_only"))
    queue_id = processing_queue_rows(r, "Gmail")[0]["queue_id"]
    report = process_queue_items(r, [queue_id], HashEmbeddingProvider(), {account["connector_id"]: c})
    assert report["needs_review"] == 1
    with r.connect() as db:
        row = db.execute("SELECT metadata_json,progressive_state FROM source_items WHERE display_name='locked.pdf'").fetchone()
    assert row["progressive_state"] == "PASSWORD_REQUIRED"
    assert "Bank statement" in row["metadata_json"]
    assert "bank@example.com" in row["metadata_json"]
